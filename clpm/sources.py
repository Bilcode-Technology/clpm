"""Akuisisi data read-only (Fase 2).

Dua sumber data:
- SimulatorSource : membangkitkan data realistis + skenario gangguan untuk demo.
- OpcUaSource     : koneksi OPC UA strictly read-only (tidak pernah menulis ke DCS).
"""
from __future__ import annotations

import logging
import math
import random
import threading
import time
from datetime import datetime
from typing import Iterable, Optional

from .config import AcquisitionSettings
from .models import LoopConfig, Sample
from .validation import normalize_mode, normalize_timestamp

logger = logging.getLogger(__name__)


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


class SimulatorSource:
    """Sumber data simulasi, satu skenario per loop (lihat config.sim_scenario)."""

    def __init__(self, loops: Iterable[LoopConfig]):
        self.loops = list(loops)
        self._t0 = time.monotonic()
        self._pv: dict[str, float] = {
            l.tag: l.pv_min + (l.pv_max - l.pv_min) * 0.5 for l in self.loops
        }
        self._rng = random.Random(42)

    @property
    def name(self) -> str:
        return "Simulator"

    def read(self) -> list[Sample]:
        now = datetime.now()
        t = time.monotonic() - self._t0
        out: list[Sample] = []

        for i, loop in enumerate(self.loops):
            span = loop.pv_span
            center = loop.pv_min + span * 0.5
            sp = center + 0.05 * span * math.sin(2 * math.pi * t / 600 + i)
            noise = self._rng.gauss(0, 0.004 * span)
            scen = loop.sim_scenario
            mode = "AUTO"
            quality = "Good"
            reason = ""

            if scen == "deviation":
                pv = sp - 0.08 * span + noise
                op = _clip(25 + 5 * math.sin(t / 30), loop.op_min, loop.op_max)
            elif scen == "oscillation":
                amp = 0.06 * span
                pv = sp + amp * math.sin(2 * math.pi * 0.02 * t) + noise
                op = _clip(50 + 18 * math.sin(2 * math.pi * 0.02 * t + 2), loop.op_min, loop.op_max)
            elif scen == "saturation":
                pv = sp - 0.10 * span + noise
                op = loop.op_max
            elif scen == "slow":
                alpha = 0.02
                prev = self._pv[loop.tag]
                pv = prev + alpha * (sp - prev) + noise
                op = _clip(50 + 40 * (sp - pv) / span, loop.op_min, loop.op_max)
                # Manual berkala: 20 detik setiap 120 detik
                if (t % 120) < 20:
                    mode = "MAN"
            elif scen == "invalid":
                pv = sp + noise
                op = _clip(50 + 5 * math.sin(t / 20), loop.op_min, loop.op_max)
                # Data tidak valid berkala: 12 detik setiap 60 detik
                if (t % 60) < 12:
                    quality = "Bad"
                    reason = "simulated_sensor_fault"
                    pv = None
            else:  # normal
                pv = sp + noise
                op = _clip(50 + 8 * math.sin(t / 45 + i), loop.op_min, loop.op_max)

            if pv is not None:
                pv = _clip(pv, loop.pv_min, loop.pv_max)
                self._pv[loop.tag] = pv

            out.append(Sample(now, loop.tag, pv, sp, op, mode, quality, reason, now))

        return out


class OpcUaSource:
    """Sumber OPC UA strictly read-only.

    Node Map:
      loop.pv_node, loop.sp_node, loop.op_node, loop.mode_node
    Mendukung deteksi putus koneksi, reconnect otomatis, penanganan tipe data,
    SourceTimestamp, StatusCode quality, dan read_history (jika server mendukung HA).
    Tidak pernah melakukan operasi write/method call ke DCS/PLC.
    """

    def __init__(self, loops: Iterable[LoopConfig], settings: AcquisitionSettings,
                 client_factory=None):
        self.loops = list(loops)
        self.settings = settings
        self._client_factory = client_factory
        self._client = None
        self._nodes: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.last_error: Optional[str] = None
        self.connected = False

    @property
    def name(self) -> str:
        return "OPC UA"

    def _make_client(self):
        if self._client_factory is not None:
            return self._client_factory(self.settings)
        from asyncua.sync import Client

        client = Client(self.settings.opc_url, timeout=self.settings.connect_timeout)
        if self.settings.opc_user:
            client.set_user(self.settings.opc_user)
        if self.settings.opc_password:
            client.set_password(self.settings.opc_password)
        return client

    def _connect(self) -> None:
        if not self.settings.opc_url and self._client_factory is None:
            raise ValueError("OPC UA endpoint belum dikonfigurasi (CLPM_OPC_URL)")

        client = self._make_client()
        client.connect()

        nodes: dict[str, dict] = {}
        for loop in self.loops:
            entry = {}
            for role, node_id in (
                ("pv", loop.pv_node), ("sp", loop.sp_node),
                ("op", loop.op_node), ("mode", loop.mode_node),
            ):
                if node_id:
                    try:
                        entry[role] = client.get_node(node_id)
                    except Exception as exc:  # noqa: BLE001
                        entry[role] = None
                        self.last_error = f"{loop.tag}.{role}: {exc}"
                        logger.warning("Gagal resolve node %s.%s: %s", loop.tag, role, exc)
                else:
                    entry[role] = None
            nodes[loop.tag] = entry

        self._client = client
        self._nodes = nodes
        self.connected = True
        self.last_error = None
        logger.info("Terhubung read-only ke OPC UA server")

    def _disconnect(self) -> None:
        self.connected = False
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self._client = None

    def close(self) -> None:
        with self._lock:
            self._disconnect()

    @staticmethod
    def _extract_quality(dv) -> str:
        sc = getattr(dv, "StatusCode", None)
        if sc is None:
            return "Good"
        try:
            if sc.is_good():
                return "Good"
            name = getattr(sc, "name", "") or str(sc)
            if "Uncertain" in name:
                return "Uncertain"
            return "Bad"
        except Exception:  # noqa: BLE001
            return "Bad"

    @staticmethod
    def _extract_ts(dv) -> Optional[datetime]:
        ts = getattr(dv, "SourceTimestamp", None) or getattr(dv, "ServerTimestamp", None)
        return normalize_timestamp(ts)

    def _read_numeric_role(self, node, role: str) -> tuple[Optional[float], str, str, Optional[datetime]]:
        if node is None:
            return None, "Missing", f"missing_node_{role}", None
        try:
            dv = node.read_data_value()
            ts = self._extract_ts(dv)
            quality = self._extract_quality(dv)
            raw_val = dv.Value.Value if getattr(dv, "Value", None) is not None else None
            if quality != "Good":
                return None, quality, f"opc_status_{quality.lower()}_{role}", ts
            if raw_val is None:
                return None, "Bad", f"null_{role}", ts
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                return None, "Bad", f"type_error_{role}", ts
            fval = float(raw_val)
            if not math.isfinite(fval):
                return None, "Bad", f"nan_inf_{role}", ts
            return fval, "Good", "", ts
        except (ConnectionError, TimeoutError, OSError) as exc:
            raise exc
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            logger.debug("Read error role=%s: %s", role, exc)
            return None, "Bad", f"read_error_{role}", None

    def _read_mode_role(self, node) -> tuple[str, str, str, Optional[datetime]]:
        if node is None:
            return "UNKNOWN", "Missing", "", None
        try:
            dv = node.read_data_value()
            ts = self._extract_ts(dv)
            quality = self._extract_quality(dv)
            raw_val = dv.Value.Value if getattr(dv, "Value", None) is not None else None
            if quality != "Good":
                return "UNKNOWN", quality, "opc_status_mode", ts
            mode = normalize_mode(raw_val)
            if mode == "UNKNOWN":
                return "UNKNOWN", "Good", "unknown_mode", ts
            return mode, "Good", "", ts
        except (ConnectionError, TimeoutError, OSError) as exc:
            raise exc
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return "UNKNOWN", "Bad", "read_error_mode", None

    def read(self) -> list[Sample]:
        with self._lock:
            if not self.connected:
                try:
                    self._connect()
                except Exception as exc:  # noqa: BLE001
                    self.last_error = str(exc)
                    logger.warning("Koneksi OPC UA gagal: %s", exc)
                    self._disconnect()
                    return []

            samples: list[Sample] = []
            any_node_ok = False
            any_node_configured = False

            try:
                for loop in self.loops:
                    entry = self._nodes.get(loop.tag, {})
                    if any(entry.get(r) is not None for r in ("pv", "sp", "op", "mode")):
                        any_node_configured = True

                    pv, q_pv, r_pv, ts_pv = self._read_numeric_role(entry.get("pv"), "pv")
                    sp, q_sp, r_sp, ts_sp = self._read_numeric_role(entry.get("sp"), "sp")
                    op, q_op, r_op, ts_op = self._read_numeric_role(entry.get("op"), "op")
                    mode, q_mode, r_mode, ts_mode = self._read_mode_role(entry.get("mode"))

                    if q_pv == "Good" or q_sp == "Good" or q_op == "Good" or q_mode == "Good":
                        any_node_ok = True

                    reasons: list[str] = []
                    if r_pv:
                        reasons.append(r_pv)
                    if loop.sp_node and r_sp:
                        reasons.append(r_sp)
                    elif not loop.sp_node:
                        sp = None
                        reasons.append("missing_sp_node")
                    if loop.op_node and r_op:
                        reasons.append(r_op)
                    elif not loop.op_node:
                        op = None
                    if loop.mode_node and r_mode:
                        reasons.append(r_mode)
                    elif not loop.mode_node:
                        mode = "UNKNOWN"

                    # Gunakan source timestamp dari node jika tersedia, fallback ke now
                    src_ts = ts_pv or ts_sp or ts_op or ts_mode
                    sample_ts = src_ts or datetime.now()

                    # Kualitas sampel utama: PV dan SP (jika dikonfigurasi) harus Good
                    checks = [q_pv]
                    if loop.sp_node:
                        checks.append(q_sp)
                    if loop.op_node and q_op != "Good":
                        checks.append(q_op)
                    quality = "Good" if all(c == "Good" for c in checks) else (
                        "Uncertain" if "Uncertain" in checks and "Bad" not in checks else "Bad"
                    )

                    samples.append(Sample(
                        ts=sample_ts,
                        tag=loop.tag,
                        pv=pv,
                        sp=sp,
                        op=op,
                        mode=mode,
                        quality=quality,
                        quality_reason=",".join(reasons),
                        source_ts=src_ts,
                    ))
            except (ConnectionError, TimeoutError, OSError) as exc:
                self.last_error = f"Koneksi OPC UA terputus: {exc}"
                logger.error(self.last_error)
                self._disconnect()
                return []

            if any_node_configured and not any_node_ok:
                self.last_error = "Semua node gagal dibaca (koneksi terputus?)"
                logger.error(self.last_error)
                self._disconnect()
                return []

            return samples

    def read_history(self, start: datetime, end: datetime,
                     numvalues: int = 1000) -> list[Sample]:
        """Ambil data historis read-only via OPC UA Historical Access (bila didukung server)."""
        with self._lock:
            if not self.connected:
                try:
                    self._connect()
                except Exception as exc:  # noqa: BLE001
                    self.last_error = str(exc)
                    self._disconnect()
                    return []

            out: list[Sample] = []
            for loop in self.loops:
                entry = self._nodes.get(loop.tag, {})
                pv_node = entry.get("pv")
                if pv_node is None:
                    continue
                try:
                    pv_hist = pv_node.read_raw_history(start, end, numvalues=numvalues)
                    sp_hist = (entry["sp"].read_raw_history(start, end, numvalues=numvalues)
                               if entry.get("sp") is not None else [])
                    op_hist = (entry["op"].read_raw_history(start, end, numvalues=numvalues)
                               if entry.get("op") is not None else [])
                    mode_hist = (entry["mode"].read_raw_history(start, end, numvalues=numvalues)
                                 if entry.get("mode") is not None else [])
                except Exception as exc:  # noqa: BLE001
                    self.last_error = f"Historical Access tidak tersedia ({loop.tag}): {exc}"
                    logger.warning(self.last_error)
                    continue

                sp_map = {self._extract_ts(d): d for d in sp_hist if self._extract_ts(d)}
                op_map = {self._extract_ts(d): d for d in op_hist if self._extract_ts(d)}
                mode_map = {self._extract_ts(d): d for d in mode_hist if self._extract_ts(d)}

                for dv in pv_hist:
                    ts = self._extract_ts(dv)
                    if ts is None:
                        continue
                    q_pv = self._extract_quality(dv)
                    pv_val = dv.Value.Value if getattr(dv, "Value", None) is not None else None
                    sp_dv = sp_map.get(ts)
                    op_dv = op_map.get(ts)
                    m_dv = mode_map.get(ts)
                    sp_val = sp_dv.Value.Value if sp_dv and getattr(sp_dv, "Value", None) else None
                    op_val = op_dv.Value.Value if op_dv and getattr(op_dv, "Value", None) else None
                    mode_val = normalize_mode(
                        m_dv.Value.Value if m_dv and getattr(m_dv, "Value", None) else None
                    )
                    out.append(Sample(
                        ts=ts, tag=loop.tag, pv=pv_val, sp=sp_val, op=op_val,
                        mode=mode_val, quality=q_pv, source_ts=ts,
                    ))
            return out
