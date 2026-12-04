"""Algoritma deteksi (Fase 3: Analytics Engine Development).

Setiap fungsi mengembalikan Detection dengan `badness` 0..1.
Ambang batas diambil dari DetectorSettings (dan dapat di-override per loop)
sehingga dapat dikalibrasi saat Pilot Testing tanpa mengubah kode.

Catatan Performance Index (PI):
  PI = 100 * (1 - sum(w_k * badness_k) / sum(w_k))
  Formula ini bersifat provisional dan transparan untuk divalidasi oleh
  Control/Instrumentation Engineer sebelum dipakai sebagai standar plant.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

import numpy as np

from .config import DetectorSettings
from .models import Detection, LoopConfig, Sample, is_valid_number
from .validation import normalize_mode, normalize_timestamp, validate_series


def _severity(badness: float, triggered: bool, cfg: DetectorSettings) -> str:
    if not triggered:
        return "Normal"
    if badness >= cfg.alarm_at:
        return "Alarm"
    return "Warning"


def _score(value: float, threshold: float, warning_at: float) -> float:
    """Petakan rasio ke badness agar tepat di ambang = level Warning."""
    if threshold <= 0:
        return 0.0
    return float(np.clip(value / (threshold / max(warning_at, 1e-6)), 0.0, 1.0))


def _duration_stats(timestamps: list[datetime], active: np.ndarray,
                    max_gap_s: float) -> tuple[float, float]:
    """Hitung total durasi aktif dan durasi kontinu terpanjang (detik)."""
    if len(timestamps) < 2 or len(active) != len(timestamps):
        return 0.0, 0.0
    total_s = 0.0
    max_run_s = 0.0
    cur_run_s = 0.0
    for i in range(1, len(timestamps)):
        dt = (timestamps[i] - timestamps[i - 1]).total_seconds()
        if dt <= 0:
            continue
        dt_eff = min(dt, max_gap_s) if max_gap_s > 0 else dt
        if active[i] and active[i - 1]:
            total_s += dt_eff
            cur_run_s += dt_eff
            if cur_run_s > max_run_s:
                max_run_s = cur_run_s
        elif active[i]:
            cur_run_s = 0.0
        else:
            cur_run_s = 0.0
    return total_s, max_run_s


def _prepare(samples: list[Sample], loop: LoopConfig,
             cfg: DetectorSettings) -> tuple[list[Sample], list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    validated, reasons = validate_series(samples, loop, cfg, check_stale_age=False)
    n = len(validated)
    pv = np.full(n, np.nan)
    sp = np.full(n, np.nan)
    op = np.full(n, np.nan)
    invalid = np.zeros(n, dtype=bool)
    for i, s in enumerate(validated):
        if s.pv is not None:
            pv[i] = s.pv
        if s.sp is not None:
            sp[i] = s.sp
        if s.op is not None:
            op[i] = s.op
        if not s.valid:
            invalid[i] = True
    return validated, reasons, pv, sp, op, invalid


def detect_deviation(samples: list[Sample], loop: LoopConfig,
                     cfg: DetectorSettings) -> Detection:
    lcfg = cfg.for_loop(loop)
    validated, _, pv, sp, _, invalid = _prepare(samples, loop, lcfg)
    mask = ~invalid & ~np.isnan(pv) & ~np.isnan(sp)
    if mask.sum() < lcfg.min_samples:
        return Detection("deviation", 0.0, False, "Normal",
                         {"n": int(mask.sum()), "note": "sampel kurang"})

    signed_err = pv[mask] - sp[mask]
    abs_err = np.abs(signed_err) / loop.pv_span
    mean_dev = float(np.mean(abs_err))
    mean_signed_eng = float(np.mean(signed_err))
    out_mask = abs_err > lcfg.deviation_band
    out_band_frac = float(np.mean(out_mask))

    ts_valid = [s.ts for s, m in zip(validated, mask) if m and s.ts is not None]
    out_dur_s, max_cont_s = _duration_stats(ts_valid, out_mask, lcfg.max_mode_gap_seconds)

    triggered = (
        mean_dev > lcfg.deviation_threshold
        and out_band_frac >= lcfg.deviation_min_duration_frac
        and out_dur_s >= lcfg.deviation_min_duration_s
    )
    badness = _score(mean_dev, lcfg.deviation_threshold, lcfg.warning_at)
    if not triggered:
        badness = min(badness, max(lcfg.warning_at - 0.01, 0.0))

    direction = "on target"
    if abs(mean_signed_eng) > 1e-9:
        direction = "above SP" if mean_signed_eng > 0 else "below SP"

    return Detection(
        "deviation", badness, triggered,
        _severity(badness, triggered, lcfg),
        {
            "tag": loop.tag,
            "mean_dev_pct": round(mean_dev * 100, 2),
            "mean_signed_dev": round(mean_signed_eng, 2),
            "direction": direction,
            "out_band_pct": round(out_band_frac * 100, 1),
            "out_band_duration_s": round(out_dur_s, 1),
            "max_continuous_s": round(max_cont_s, 1),
            "threshold_pct": round(lcfg.deviation_threshold * 100, 2),
        },
    )


def detect_oscillation(samples: list[Sample], loop: LoopConfig,
                       cfg: DetectorSettings) -> Detection:
    lcfg = cfg.for_loop(loop)
    # Izinkan analisis osilasi PV selama PV valid & kualitas bukan Bad/stale/duplicate
    ts_list: list[float] = []
    pv_list: list[float] = []
    sp_list: list[float] = []

    validated, reasons, _, _, _, _ = _prepare(samples, loop, lcfg)
    for s, r in zip(validated, reasons):
        if s.ts is None or not is_valid_number(s.pv):
            continue
        # Abaikan jika PV sendiri rusak/stale/duplicate/out-of-range atau status Bad eksplisit
        bad_pv = any(
            tok.startswith(("null_pv", "type_error_pv", "nan_pv", "inf_pv",
                            "out_of_range_pv", "stale_data", "duplicate_ts",
                            "bad_quality:", "opc_status_bad_pv", "opc_status_uncertain_pv"))
            for tok in (r.split(",") if r else [])
        )
        if bad_pv:
            continue
        ts_list.append(s.ts.timestamp())
        pv_list.append(float(s.pv))
        sp_list.append(float(s.sp) if is_valid_number(s.sp) else np.nan)

    if len(pv_list) < lcfg.min_samples:
        return Detection("oscillation", 0.0, False, "Normal",
                         {"n": len(pv_list), "note": "sampel kurang"})

    t_arr = np.asarray(ts_list, dtype=float)
    pv_arr = np.asarray(pv_list, dtype=float)
    sp_arr = np.asarray(sp_list, dtype=float)

    # Gunakan PV - SP bila SP stabil, atau PV langsung; kemudian detrend linear
    if not np.all(np.isnan(sp_arr)):
        sp_filled = np.where(np.isnan(sp_arr), np.nanmean(pv_arr), sp_arr)
        raw_signal = pv_arr - sp_filled
    else:
        raw_signal = pv_arr

    duration = float(t_arr[-1] - t_arr[0])
    if not np.isfinite(duration) or duration <= 0:
        return Detection("oscillation", 0.0, False, "Normal", {"note": "dt tidak valid"})

    n = len(raw_signal)
    t_grid = np.linspace(t_arr[0], t_arr[-1], n)
    dt = duration / (n - 1)
    uniform_sig = np.interp(t_grid, t_arr, raw_signal)

    # Hilangkan tren linear (agar step change / drift lambat tidak bocor ke spektrum)
    t_norm = t_grid - t_grid[0]
    if np.ptp(t_norm) > 0:
        slope, intercept = np.polyfit(t_norm, uniform_sig, 1)
        detrended = uniform_sig - (slope * t_norm + intercept)
    else:
        detrended = uniform_sig - np.mean(uniform_sig)

    window = np.hanning(n)
    cg = float(np.mean(window)) or 1.0
    freqs = np.fft.rfftfreq(n, d=dt)
    amp = 2.0 * np.abs(np.fft.rfft(detrended * window)) / (n * cg)

    band = (freqs >= lcfg.oscillation_fmin) & (freqs <= lcfg.oscillation_fmax)
    if not band.any():
        return Detection("oscillation", 0.0, False, "Normal", {"note": "pita frekuensi kosong"})

    idx = np.where(band)[0]
    local_peak = int(np.argmax(amp[idx]))
    peak = idx[local_peak]
    dominant_amp = float(amp[peak])
    dominant_f = float(freqs[peak])
    amp_ratio = dominant_amp / loop.pv_span
    cycles = dominant_f * duration

    # Energi terpusat pada puncak terhadap total energi AC (mencegah noise broadband memicu osilasi)
    full_power = amp[1:] ** 2
    p_idx = max(0, int(peak) - 1)
    lo_b = max(0, p_idx - 1)
    hi_b = min(len(full_power), p_idx + 2)
    regularity = float(full_power[lo_b:hi_b].sum() / (full_power.sum() + 1e-12)) if len(full_power) else 0.0

    # Hitung zero-crossing yang bermakna untuk menolak spike tunggal
    amp_gate = 0.25 * lcfg.oscillation_threshold * loop.pv_span
    signs = np.where(detrended > amp_gate, 1, np.where(detrended < -amp_gate, -1, 0))
    nonzero = signs[signs != 0]
    crossings = int(np.sum(nonzero[1:] != nonzero[:-1])) if len(nonzero) > 1 else 0
    min_crossings = max(3, int(2 * lcfg.oscillation_min_cycles) - 1)

    triggered = (
        amp_ratio > lcfg.oscillation_threshold
        and cycles >= lcfg.oscillation_min_cycles
        and regularity >= lcfg.oscillation_min_regularity
        and crossings >= min_crossings
    )
    raw_badness = amp_ratio * (0.5 + 0.5 * regularity)
    badness = _score(raw_badness, lcfg.oscillation_threshold, lcfg.warning_at) if triggered else 0.0

    return Detection(
        "oscillation", badness, triggered,
        _severity(badness, triggered, lcfg),
        {
            "tag": loop.tag,
            "amplitude_pct": round(amp_ratio * 100, 2),
            "amplitude": round(dominant_amp, 3),
            "frequency_hz": round(dominant_f, 4),
            "period_s": round(1.0 / dominant_f, 1) if dominant_f > 0 else None,
            "cycles": round(cycles, 1),
            "regularity": round(regularity * 100, 1),
            "crossings": crossings,
        },
    )


def detect_saturation(samples: list[Sample], loop: LoopConfig,
                      cfg: DetectorSettings) -> Detection:
    lcfg = cfg.for_loop(loop)
    validated, reasons, _, _, op, _ = _prepare(samples, loop, lcfg)
    # Abaikan sampel yang OP-nya invalid/out-of-range/bad quality
    op_ok = np.array([
        is_valid_number(s.op)
        and not any(
            tok.startswith(("type_error_op", "nan_op", "inf_op", "out_of_range_op",
                            "bad_quality:", "opc_status_bad_op", "stale_data", "duplicate_ts"))
            for tok in (r.split(",") if r else [])
        )
        for s, r in zip(validated, reasons)
    ], dtype=bool)
    mask = op_ok & ~np.isnan(op)
    if mask.sum() < lcfg.min_samples:
        return Detection("saturation", 0.0, False, "Normal",
                         {"n": int(mask.sum()), "note": "sampel kurang"})

    span = loop.op_span
    tol = lcfg.saturation_tolerance * span
    opv = op[mask]
    at_hi = opv >= (loop.op_max - tol)
    at_lo = opv <= (loop.op_min + tol)
    sat_mask = at_hi | at_lo
    frac = float(np.mean(sat_mask))

    ts_valid = [s.ts for s, m in zip(validated, mask) if m and s.ts is not None]
    sat_dur_s, max_cont_s = _duration_stats(ts_valid, sat_mask, lcfg.max_mode_gap_seconds)

    triggered = frac > lcfg.saturation_threshold and sat_dur_s >= lcfg.saturation_min_duration_s
    badness = _score(frac, lcfg.saturation_threshold, lcfg.warning_at)
    if not triggered:
        badness = min(badness, max(lcfg.warning_at - 0.01, 0.0))

    hi_frac = float(np.mean(at_hi))
    lo_frac = float(np.mean(at_lo))
    direction = "none"
    if hi_frac > 0 and lo_frac > 0:
        direction = "both"
    elif hi_frac > 0:
        direction = "high"
    elif lo_frac > 0:
        direction = "low"

    return Detection(
        "saturation", badness, triggered,
        _severity(badness, triggered, lcfg),
        {
            "tag": loop.tag,
            "at_limit_pct": round(frac * 100, 1),
            "high_pct": round(hi_frac * 100, 1),
            "low_pct": round(lo_frac * 100, 1),
            "saturated_duration_s": round(sat_dur_s, 1),
            "max_continuous_s": round(max_cont_s, 1),
            "direction": direction,
            "op_min": loop.op_min,
            "op_max": loop.op_max,
        },
    )


def analyze_mode_series(samples: list[Sample], loop: LoopConfig,
                        cfg: DetectorSettings) -> tuple[Detection, list[dict]]:
    """Analisis mode Auto/Manual sekaligus ekstrak transisi mode historis."""
    lcfg = cfg.for_loop(loop)
    if len(samples) < lcfg.min_samples:
        return Detection("mode", 0.0, False, "Normal",
                         {"n": len(samples), "note": "sampel kurang"}), []

    auto_s = 0.0
    manual_s = 0.0
    unknown_s = 0.0
    auto_cnt = 0
    manual_cnt = 0
    unknown_cnt = 0
    transitions: list[dict] = []

    ordered = sorted(
        [(normalize_timestamp(s.ts), normalize_mode(s.mode)) for s in samples if s.ts is not None],
        key=lambda x: x[0],
    )
    for _, mode in ordered:
        if mode in ("AUTO", "CAS"):
            auto_cnt += 1
        elif mode == "MAN":
            manual_cnt += 1
        else:
            unknown_cnt += 1

    # Sampel tanpa timestamp dihitung sebagai UNKNOWN
    missing_ts_cnt = sum(1 for s in samples if s.ts is None)
    unknown_cnt += missing_ts_cnt

    for i in range(1, len(ordered)):
        prev_ts, prev_m = ordered[i - 1]
        cur_ts, cur_m = ordered[i]
        dt = (cur_ts - prev_ts).total_seconds()
        if dt > 0:
            if lcfg.max_mode_gap_seconds > 0 and dt > lcfg.max_mode_gap_seconds:
                # Jeda akuisisi di atas batas tidak diklaim sebagai Auto maupun Manual
                unknown_s += dt
            else:
                if prev_m in ("AUTO", "CAS"):
                    auto_s += dt
                elif prev_m == "MAN":
                    manual_s += dt
                else:
                    unknown_s += dt
        if cur_m != prev_m:
            transitions.append({
                "tag": loop.tag,
                "from_mode": prev_m,
                "to_mode": cur_m,
                "ts": cur_ts,
                "prev_ts": prev_ts,
                "gap_seconds": round(max(dt, 0.0), 2),
            })

    known_s = auto_s + manual_s
    known_cnt = auto_cnt + manual_cnt

    if known_s > 0:
        manual_frac = manual_s / known_s
        auto_avail_pct = round(auto_s / known_s * 100.0, 1)
        manual_pct = round(manual_frac * 100.0, 1)
    elif known_cnt > 0:
        manual_frac = manual_cnt / known_cnt
        auto_avail_pct = round(auto_cnt / known_cnt * 100.0, 1)
        manual_pct = round(manual_frac * 100.0, 1)
    else:
        return Detection(
            "mode", 0.0, False, "Normal",
            {
                "tag": loop.tag,
                "auto_duration_s": 0.0,
                "manual_duration_s": 0.0,
                "unknown_duration_s": round(unknown_s, 1),
                "auto_availability_pct": None,
                "manual_pct": None,
                "unknown_samples": unknown_cnt,
                "transitions": len(transitions),
                "note": "mode operasi tidak tersedia",
            },
        ), transitions

    triggered = manual_frac > lcfg.manual_threshold
    badness = _score(manual_frac, lcfg.manual_threshold, lcfg.warning_at)
    if not triggered:
        badness = min(badness, max(lcfg.warning_at - 0.01, 0.0))

    return Detection(
        "mode", badness, triggered,
        _severity(badness, triggered, lcfg),
        {
            "tag": loop.tag,
            "auto_duration_s": round(auto_s, 1),
            "manual_duration_s": round(manual_s, 1),
            "unknown_duration_s": round(unknown_s, 1),
            "auto_availability_pct": auto_avail_pct,
            "manual_pct": manual_pct,
            "unknown_samples": unknown_cnt,
            "transitions": len(transitions),
        },
    ), transitions


def detect_mode(samples: list[Sample], loop: LoopConfig,
                cfg: DetectorSettings) -> Detection:
    det, _ = analyze_mode_series(samples, loop, cfg)
    return det


def detect_invalid(samples: list[Sample], loop: LoopConfig,
                   cfg: DetectorSettings) -> Detection:
    lcfg = cfg.for_loop(loop)
    if not samples:
        return Detection("invalid", 1.0, True, "Alarm",
                         {"tag": loop.tag, "invalid_pct": 100.0, "note": "tidak ada data"})

    validated, reasons = validate_series(samples, loop, lcfg, check_stale_age=False)
    invalid_flags = [bool(r) or not s.valid for s, r in zip(validated, reasons)]
    frac = float(np.mean(invalid_flags))

    counts = {
        "null_count": 0,
        "nan_inf_count": 0,
        "type_error_count": 0,
        "bad_quality_count": 0,
        "stale_count": 0,
        "missing_ts_count": 0,
        "duplicate_ts_count": 0,
        "out_of_range_count": 0,
    }
    for r in reasons:
        if not r:
            continue
        tokens = r.split(",")
        if any(t.startswith("null_") for t in tokens):
            counts["null_count"] += 1
        if any(t.startswith(("nan_", "inf_")) for t in tokens):
            counts["nan_inf_count"] += 1
        if any(t.startswith("type_error_") for t in tokens):
            counts["type_error_count"] += 1
        if any(t.startswith(("bad_quality:", "opc_status_")) for t in tokens):
            counts["bad_quality_count"] += 1
        if "stale_data" in tokens:
            counts["stale_count"] += 1
        if "missing_ts" in tokens:
            counts["missing_ts_count"] += 1
        if "duplicate_ts" in tokens:
            counts["duplicate_ts_count"] += 1
        if any(t.startswith("out_of_range_") for t in tokens):
            counts["out_of_range_count"] += 1

    if len(samples) < lcfg.min_samples:
        return Detection("invalid", 0.0, False, "Normal",
                         {"n": len(samples), "invalid_pct": round(frac * 100, 1),
                          "note": "sampel kurang", **counts})

    triggered = frac > lcfg.invalid_threshold
    badness = _score(frac, lcfg.invalid_threshold, lcfg.warning_at)
    if not triggered:
        badness = min(badness, max(lcfg.warning_at - 0.01, 0.0))

    return Detection(
        "invalid", badness, triggered,
        _severity(badness, triggered, lcfg),
        {
            "tag": loop.tag,
            "invalid_pct": round(frac * 100, 1),
            "invalid_count": int(sum(invalid_flags)),
            "total_samples": len(samples),
            **counts,
        },
    )


DETECTORS = {
    "deviation": detect_deviation,
    "oscillation": detect_oscillation,
    "saturation": detect_saturation,
    "mode": detect_mode,
    "invalid": detect_invalid,
}


def _native(value):
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:  # noqa: BLE001
            return value
    return value


def run_all(samples: list[Sample], loop: LoopConfig,
            cfg: DetectorSettings) -> dict[str, Detection]:
    out = {kind: fn(samples, loop, cfg) for kind, fn in DETECTORS.items()}
    for det in out.values():
        det.triggered = bool(det.triggered)
        det.badness = float(det.badness)
        det.metrics = {k: _native(v) for k, v in det.metrics.items()}
    return out


def performance_index(detections: dict[str, Detection],
                      cfg: DetectorSettings) -> float:
    """Hitung Performance Index (0..100) dari badness berbobot (formula provisional)."""
    total_w = sum(cfg.weights.get(k, 0.0) for k in detections) or 1.0
    weighted = sum(
        cfg.weights.get(k, 0.0) * d.badness for k, d in detections.items()
    ) / total_w
    return round(100.0 * (1.0 - weighted), 1)


def worst(detections: dict[str, Detection]) -> tuple[str, Detection]:
    triggered = [(k, d) for k, d in detections.items() if d.triggered]
    if triggered:
        return max(triggered, key=lambda kv: kv[1].badness)
    return max(detections.items(), key=lambda kv: kv[1].badness)
