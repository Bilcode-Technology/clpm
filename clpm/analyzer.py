"""Engine analitik (Fase 3): menjalankan deteksi + lifecycle temuan + transisi mode."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from .config import DetectorSettings
from .detectors import analyze_mode_series, performance_index, run_all, worst
from .models import LoopConfig, LoopStatus, Sample, is_valid_number
from .store import Store
from .validation import normalize_timestamp


def _ref_values(samples: list[Sample]) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Ambil nilai referensi SP/PV/OP terakhir yang valid (atau rata-rata jendela) untuk traceability."""
    valid_sp = [float(s.sp) for s in samples if is_valid_number(s.sp)]
    valid_pv = [float(s.pv) for s in samples if is_valid_number(s.pv)]
    valid_op = [float(s.op) for s in samples if is_valid_number(s.op)]
    sp_ref = round(valid_sp[-1], 3) if valid_sp else None
    pv_ref = round(valid_pv[-1], 3) if valid_pv else None
    op_ref = round(valid_op[-1], 3) if valid_op else None
    return sp_ref, pv_ref, op_ref


class Analyzer:
    def __init__(self, store: Store, loops: list[LoopConfig], cfg: DetectorSettings):
        self.store = store
        self.loops = [l for l in loops if l.enabled]
        self.cfg = cfg

    def analyze_all(self, now: Optional[datetime] = None) -> list[dict]:
        """Analisis seluruh loop. Kembalikan temuan baru (untuk notifikasi)."""
        ref_now = normalize_timestamp(now) or datetime.now()
        open_map = self.store.open_findings()
        new_findings: list[dict] = []

        for loop in self.loops:
            lcfg = self.cfg.for_loop(loop)
            samples = self.store.recent_samples(loop.tag, lcfg.window_seconds, ref_now)
            if not samples:
                continue

            detections = run_all(samples, loop, lcfg)
            _, transitions = analyze_mode_series(samples, loop, lcfg)
            if transitions:
                self.store.record_mode_transitions(transitions)

            pi = performance_index(detections, lcfg)
            worst_kind, worst_det = worst(detections)

            detail = {
                k: {
                    "badness": round(d.badness, 3),
                    "triggered": d.triggered,
                    "severity": d.severity,
                    **d.metrics,
                }
                for k, d in detections.items()
            }
            status = worst_det.severity if worst_det.triggered else "Normal"
            self.store.upsert_status(LoopStatus(
                tag=loop.tag, ts=ref_now, pi=pi, status=status,
                worst_kind=worst_kind, detail=detail,
            ))

            sp_ref, pv_ref, op_ref = _ref_values(samples)
            first_ts = normalize_timestamp(samples[0].ts) if samples[0].ts else ref_now
            latency_s = round(max((ref_now - first_ts).total_seconds(), 0.0), 1) if first_ts else None

            for kind, det in detections.items():
                key = (loop.tag, kind)
                existing = open_map.get(key)
                if det.triggered:
                    if existing:
                        self.store.update_finding(
                            existing["id"], det.severity, ref_now, det.metrics,
                            sp_ref=sp_ref, pv_ref=pv_ref, op_ref=op_ref,
                        )
                    else:
                        fid = self.store.create_finding(
                            loop.tag, kind, det.severity, ref_now, det.metrics,
                            loop_name=loop.name, sp_ref=sp_ref, pv_ref=pv_ref,
                            op_ref=op_ref, detection_latency_s=latency_s,
                        )
                        finding = {
                            "id": fid,
                            "tag": loop.tag,
                            "loop_name": loop.name,
                            "kind": kind,
                            "severity": det.severity,
                            "metrics": det.metrics,
                            "sp_ref": sp_ref,
                            "pv_ref": pv_ref,
                            "op_ref": op_ref,
                            "detection_latency_s": latency_s,
                            "start_ts": ref_now,
                        }
                        open_map[key] = finding
                        new_findings.append(finding)
                elif existing:
                    self.store.close_finding(existing["id"], ref_now)
                    del open_map[key]

        return new_findings
