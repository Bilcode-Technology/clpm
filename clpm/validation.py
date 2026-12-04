"""Validasi dan normalisasi data (Fase 2 & 3).

Menangani pemeriksaan kualitas data sebelum masuk ke penyimpanan permanen
dan analytics engine:
- Null, NaN, Infinite
- Tipe data salah (bool/string/objek non-numerik)
- Status/kualitas OPC UA buruk (Bad / Uncertain)
- Timestamp hilang atau duplikat
- Pembacaan stale (timestamp sumber tidak berubah / terlalu tua)
- Nilai di luar batas instrumen yang dikonfigurasi (out-of-range)
- Normalisasi mode operasi (tidak pernah mengklasifikasikan mode hilang sebagai Auto)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Optional

from .config import DetectorSettings
from .models import LoopConfig, Sample, is_valid_number

_KNOWN_MODES = {
    "AUTO": "AUTO",
    "AUTOMATIC": "AUTO",
    "MAN": "MAN",
    "MANUAL": "MAN",
    "CAS": "CAS",
    "CASCADE": "CAS",
}


def normalize_timestamp(ts: Optional[datetime]) -> Optional[datetime]:
    """Konversi datetime (termasuk UTC aware dari OPC UA) ke local naive datetime."""
    if ts is None:
        return None
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo is not None:
        return ts.astimezone().replace(tzinfo=None)
    return ts


def normalize_mode(raw: Optional[Any]) -> str:
    """Normalisasi mode operasi tanpa menganggap mode hilang/asing sebagai AUTO."""
    if raw is None:
        return "UNKNOWN"
    if isinstance(raw, bool):
        return "UNKNOWN"
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)):
            return "UNKNOWN"
        code_map = {0: "MAN", 1: "AUTO", 2: "CAS", 3: "AUTO"}
        return code_map.get(int(raw), "UNKNOWN")
    text = str(raw).strip().upper()
    if not text:
        return "UNKNOWN"
    return _KNOWN_MODES.get(text, "UNKNOWN")


def _check_numeric(value: Any, name: str, lo: float, hi: float,
                   margin: float, required: bool) -> tuple[Optional[float], list[str]]:
    """Periksa satu sinyal numerik; kembalikan (nilai_bersih, daftar_alasan_invalid)."""
    if value is None:
        return None, ([f"null_{name}"] if required else [])
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, [f"type_error_{name}"]
    fval = float(value)
    if math.isnan(fval):
        return None, [f"nan_{name}"]
    if math.isinf(fval):
        return None, [f"inf_{name}"]
    span = max(hi - lo, 1e-9)
    tol = span * max(margin, 0.0)
    if fval < (lo - tol) or fval > (hi + tol):
        return fval, [f"out_of_range_{name}"]
    return fval, []


@dataclass
class ValidationResult:
    samples: list[Sample]
    quality_events: list[dict]


def validate_series(
    samples: Iterable[Sample],
    loop: LoopConfig,
    cfg: DetectorSettings,
    now: Optional[datetime] = None,
    previous_ts: Optional[datetime] = None,
    check_stale_age: bool = False,
) -> tuple[list[Sample], list[str]]:
    """Validasi daftar sampel satu loop secara berurutan.

    Mengembalikan (daftar_sampel_tervalidasi, daftar_alasan_per_sampel).
    Sampel tidak valid ditandai quality='Bad' beserta quality_reason agar tidak
    diam-diam masuk ke perhitungan analitik sebagai data valid.
    """
    lcfg = cfg.for_loop(loop)
    ref_now = normalize_timestamp(now) or datetime.now()
    seen_ts: set[datetime] = set()
    last_ts = normalize_timestamp(previous_ts)
    last_source_ts: Optional[datetime] = None
    stale_since: Optional[datetime] = None

    validated: list[Sample] = []
    reasons_out: list[str] = []

    for s in samples:
        reasons: list[str] = []
        ts = normalize_timestamp(s.ts)
        src_ts = normalize_timestamp(s.source_ts)

        if ts is None:
            reasons.append("missing_ts")
        else:
            if ts in seen_ts or (last_ts is not None and ts <= last_ts):
                reasons.append("duplicate_ts")
            seen_ts.add(ts)
            if last_ts is None or ts > last_ts:
                last_ts = ts

            if check_stale_age and lcfg.stale_seconds > 0:
                age = (ref_now - ts).total_seconds()
                if age > lcfg.stale_seconds:
                    reasons.append("stale_data")

        if src_ts is not None and ts is not None and lcfg.stale_seconds > 0:
            if last_source_ts is not None and src_ts == last_source_ts:
                if stale_since is None:
                    stale_since = ts
                if (ts - stale_since).total_seconds() >= lcfg.stale_seconds:
                    if "stale_data" not in reasons:
                        reasons.append("stale_data")
            else:
                last_source_ts = src_ts
                stale_since = ts

        if s.quality != "Good":
            reasons.append(f"bad_quality:{s.quality}")

        pv_clean, pv_r = _check_numeric(
            s.pv, "pv", loop.pv_min, loop.pv_max, lcfg.range_margin_pct, required=True
        )
        sp_clean, sp_r = _check_numeric(
            s.sp, "sp", loop.pv_min, loop.pv_max, lcfg.range_margin_pct, required=True
        )
        op_clean, op_r = _check_numeric(
            s.op, "op", loop.op_min, loop.op_max, lcfg.range_margin_pct, required=False
        )
        reasons.extend(pv_r)
        reasons.extend(sp_r)
        reasons.extend(op_r)

        if s.quality_reason:
            for part in s.quality_reason.split(","):
                part = part.strip()
                if part and part not in reasons:
                    reasons.append(part)

        # Deduplicate reasons preserving order
        uniq_reasons = list(dict.fromkeys(reasons))
        reason_str = ",".join(uniq_reasons)
        quality = "Good" if not uniq_reasons else "Bad"
        mode_clean = normalize_mode(s.mode)

        validated.append(replace(
            s,
            ts=ts,
            pv=pv_clean if is_valid_number(pv_clean) else None,
            sp=sp_clean if is_valid_number(sp_clean) else None,
            op=op_clean if is_valid_number(op_clean) else None,
            mode=mode_clean,
            quality=quality,
            quality_reason=reason_str,
            source_ts=src_ts,
        ))
        reasons_out.append(reason_str)

    return validated, reasons_out


class StreamValidator:
    """Validator stateful untuk pipeline akuisisi kontinu lintas siklus polling."""

    def __init__(self, loops: Iterable[LoopConfig], cfg: DetectorSettings):
        self.loops = {l.tag: l for l in loops}
        self.cfg = cfg
        self._last_ts: dict[str, datetime] = {}
        self._last_source_ts: dict[str, datetime] = {}
        self._stale_since: dict[str, datetime] = {}

    def validate_batch(self, samples: Iterable[Sample],
                       now: Optional[datetime] = None) -> ValidationResult:
        ref_now = normalize_timestamp(now) or datetime.now()
        out_samples: list[Sample] = []
        events: list[dict] = []

        # Group preserving order per tag
        seen_in_batch: dict[str, set[datetime]] = {}
        for s in samples:
            loop = self.loops.get(s.tag)
            if loop is None:
                continue
            lcfg = self.cfg.for_loop(loop)
            reasons: list[str] = []
            ts = normalize_timestamp(s.ts)
            src_ts = normalize_timestamp(s.source_ts)

            if ts is None:
                reasons.append("missing_ts")
            else:
                tag_seen = seen_in_batch.setdefault(s.tag, set())
                prev = self._last_ts.get(s.tag)
                if ts in tag_seen or (prev is not None and ts <= prev):
                    reasons.append("duplicate_ts")
                tag_seen.add(ts)
                if prev is None or ts > prev:
                    self._last_ts[s.tag] = ts

                if lcfg.stale_seconds > 0:
                    age = (ref_now - ts).total_seconds()
                    if age > lcfg.stale_seconds:
                        reasons.append("stale_data")

            if src_ts is not None and lcfg.stale_seconds > 0:
                prev_src = self._last_source_ts.get(s.tag)
                if prev_src is not None and src_ts == prev_src:
                    since = self._stale_since.setdefault(s.tag, ref_now)
                    if (ref_now - since).total_seconds() >= lcfg.stale_seconds:
                        if "stale_data" not in reasons:
                            reasons.append("stale_data")
                else:
                    self._last_source_ts[s.tag] = src_ts
                    self._stale_since[s.tag] = ref_now

            if s.quality != "Good":
                reasons.append(f"bad_quality:{s.quality}")

            pv_clean, pv_r = _check_numeric(
                s.pv, "pv", loop.pv_min, loop.pv_max, lcfg.range_margin_pct, required=True
            )
            sp_clean, sp_r = _check_numeric(
                s.sp, "sp", loop.pv_min, loop.pv_max, lcfg.range_margin_pct, required=True
            )
            op_clean, op_r = _check_numeric(
                s.op, "op", loop.op_min, loop.op_max, lcfg.range_margin_pct, required=False
            )
            reasons.extend(pv_r)
            reasons.extend(sp_r)
            reasons.extend(op_r)

            if s.quality_reason:
                for part in s.quality_reason.split(","):
                    part = part.strip()
                    if part and part not in reasons:
                        reasons.append(part)

            uniq_reasons = list(dict.fromkeys(reasons))
            reason_str = ",".join(uniq_reasons)
            quality = "Good" if not uniq_reasons else "Bad"
            mode_clean = normalize_mode(s.mode)

            clean_sample = replace(
                s,
                ts=ts if ts is not None else ref_now,
                pv=pv_clean if is_valid_number(pv_clean) else None,
                sp=sp_clean if is_valid_number(sp_clean) else None,
                op=op_clean if is_valid_number(op_clean) else None,
                mode=mode_clean,
                quality=quality,
                quality_reason=reason_str,
                source_ts=src_ts,
            )

            if uniq_reasons:
                events.append({
                    "ts": clean_sample.ts,
                    "tag": s.tag,
                    "reason": reason_str,
                    "quality": quality,
                    "raw_pv": None if s.pv is None else str(s.pv)[:64],
                    "raw_sp": None if s.sp is None else str(s.sp)[:64],
                    "raw_op": None if s.op is None else str(s.op)[:64],
                })

            # Jangan masukkan duplikat ts ke tabel time-series samples (sudah dicatat di quality_events)
            if "duplicate_ts" not in uniq_reasons and "missing_ts" not in uniq_reasons:
                out_samples.append(clean_sample)

        return ValidationResult(samples=out_samples, quality_events=events)
