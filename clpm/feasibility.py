"""Fase 1: Initiation & Feasibility Study.

Memeriksa kelayakan tiap loop pilot: mapping tag, akses node, dan kualitas
data awal menggunakan validator standar. Hasil ditulis ke feasibility_report.json.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from typing import Optional

from .config import PILOT_LOOPS, SETTINGS, load_loops
from .models import LoopConfig
from .sources import OpcUaSource, SimulatorSource
from .validation import StreamValidator


def run(
    source_name: str,
    seconds: int,
    out_path: str,
    loops: Optional[list[LoopConfig]] = None,
) -> dict:
    settings = SETTINGS
    settings.acquisition.source = source_name
    target_loops = loops if loops is not None else PILOT_LOOPS
    if source_name == "opcua":
        source = OpcUaSource(target_loops, settings.acquisition)
    else:
        source = SimulatorSource(target_loops)

    validator = StreamValidator(target_loops, settings.detectors)
    collected: dict[str, list] = {l.tag: [] for l in target_loops}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        raw = source.read()
        res = validator.validate_batch(raw)
        for s in res.samples:
            collected[s.tag].append(s)
        time.sleep(settings.acquisition.poll_interval)

    if hasattr(source, "close"):
        source.close()

    rows = []
    for loop in target_loops:
        samples = collected[loop.tag]
        n = len(samples)
        valid = [s for s in samples if s.valid]
        bad = n - len(valid)
        pvs = [float(s.pv) for s in valid if s.pv is not None]
        known_modes = sum(1 for s in samples if s.mode in ("AUTO", "MAN", "CAS"))
        rows.append({
            "tag": loop.tag,
            "name": loop.name,
            "area": loop.area,
            "unit": loop.unit,
            "scenario": loop.sim_scenario if source_name == "simulator" else None,
            "pv_node": bool(loop.pv_node),
            "sp_node": bool(loop.sp_node),
            "op_node": bool(loop.op_node),
            "mode_node": bool(loop.mode_node),
            "samples": n,
            "valid": len(valid),
            "invalid_pct": round(bad / n * 100, 1) if n else 100.0,
            "mode_available_pct": round(known_modes / n * 100, 1) if n else 0.0,
            "pv_min_seen": round(min(pvs), 2) if pvs else None,
            "pv_max_seen": round(max(pvs), 2) if pvs else None,
            "accessible": len(valid) > 0,
        })

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": source_name,
        "duration_s": seconds,
        "scope": {
            "plant": settings.plant,
            "read_only": True,
            "pilot_loop_count": len(rows),
        },
        "loops": rows,
        "summary": {
            "total_loops": len(rows),
            "accessible": sum(1 for r in rows if r["accessible"]),
            "avg_invalid_pct": round(
                sum(r["invalid_pct"] for r in rows) / len(rows), 1) if rows else 0.0,
        },
    }

    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    print(f"\n=== Laporan Kelayakan ({source_name}) ===")
    print(f"{'Tag':10} {'Area':12} {'Sampel':>7} {'Invalid%':>9} {'Akses':>6}")
    for r in rows:
        print(f"{r['tag']:10} {r['area']:12} {r['samples']:>7} "
              f"{r['invalid_pct']:>8}% {'OK' if r['accessible'] else 'NO':>6}")
    print(f"\nTersimpan: {out_path}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="CLPM feasibility study")
    parser.add_argument("--source", choices=["simulator", "opcua"], default="simulator")
    parser.add_argument("--seconds", type=int, default=5)
    parser.add_argument("--loops-file", default=None)
    parser.add_argument("--out", default="feasibility_report.json")
    args = parser.parse_args()
    loops = load_loops(args.loops_file) if args.loops_file else None
    run(args.source, args.seconds, args.out, loops=loops)


if __name__ == "__main__":
    main()
