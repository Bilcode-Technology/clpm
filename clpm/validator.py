"""Fase 5 & 6: Pilot Testing / Operation & Evaluation.

Membandingkan temuan sistem dengan label skenario (mode simulator) untuk
mengukur false positive, false positive rate, detection latency, ketersediaan
sistem, dan KPI pilot serta menyusun rekomendasi dan rencana perluasan plant.
Pada data live, metrik akurasi dilewati karena tidak ada ground truth otomatis.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta

from .config import PILOT_LOOPS, SETTINGS, load_loops
from .models import LoopConfig
from .store import Store

EXPECTED = {
    "deviation": "deviation",
    "oscillation": "oscillation",
    "saturation": "saturation",
    "slow": "mode",
    "invalid": "invalid",
    "normal": None,
}

RECOMMENDATION = {
    "deviation": "Cek tuning PID, kalibrasi sensor, dan respons aktuator.",
    "oscillation": "Periksa tuning PID, interaksi antar-loop, dan stiction valve.",
    "saturation": "Cek kapasitas valve/aktuator, batas OP, dan kebutuhan retuning.",
    "mode": "Review alasan operator melepas mode Auto dan prosedur operasi.",
    "invalid": "Periksa komunikasi, status sensor, dan kualitas sinyal.",
    None: "Pertahankan pemantauan rutin; tidak ada temuan signifikan.",
}

KPI_FORMULAS = {
    "avg_pi": "mean(PI_loop) dengan PI_loop = 100 * (1 - sum(w_k * badness_k) / sum(w_k)) [provisional]",
    "data_availability_pct": "100 - (invalid_samples / total_samples * 100)",
    "auto_mode_availability_pct": "sum(auto_duration_s) / sum(auto_duration_s + manual_duration_s) * 100",
    "false_positive_rate": "FP / (FP + TN) pada skenario uji berlabel (mode simulator)",
    "avg_detection_latency_s": "mean(finding_created_ts - window_first_sample_ts)",
    "system_availability_pct": "successful_pipeline_cycles / total_pipeline_cycles * 100",
}

EXPANSION_PLAN = [
    {
        "phase": "Tahap 1 - Pilot & Kalibrasi",
        "scope": "6 loop pilot kritis (Kiln, Calciner, Raw Mill, Cooler)",
        "criteria": "Data availability >= 95%, validasi engineering selesai, false positive terkendali",
    },
    {
        "phase": "Tahap 2 - Perluasan Area Prioritas",
        "scope": "Seluruh loop utama Kiln & Raw Mill via file konfigurasi CLPM_LOOPS_FILE",
        "criteria": "Ambang batas terkalibrasi per tipe loop (flow, pressure, level, temperature)",
    },
    {
        "phase": "Tahap 3 - Skala Plant & Historian",
        "scope": "Integrasi OPC UA Historical Access / TimescaleDB untuk seluruh area plant",
        "criteria": "System availability >= 99% dengan retensi historis jangka panjang",
    },
]


def build_report(store: Store, loops: list[LoopConfig], hours: int = 1,
                 simulated: bool = True) -> dict:
    since = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    findings = [f for f in store.list_findings(limit=2000) if str(f["start_ts"]) >= since]
    status = {s["tag"]: s for s in store.all_status()}
    transitions = store.list_mode_transitions(limit=1000)

    per_loop = []
    detector_stats = {k: {"tp": 0, "fp": 0, "fn": 0, "tn": 0} for k in RECOMMENDATION if k}
    counts_by_category = {k: 0 for k in RECOMMENDATION if k}
    for f in findings:
        counts_by_category[f["kind"]] = counts_by_category.get(f["kind"], 0) + 1

    total_auto_s = 0.0
    total_man_s = 0.0
    has_mode_duration = False

    for loop in loops:
        loop_findings = [f for f in findings if f["tag"] == loop.tag]
        actual = {f["kind"] for f in loop_findings}
        expected = EXPECTED.get(loop.sim_scenario) if simulated else None
        st = status.get(loop.tag, {})
        stats = store.sample_stats(loop.tag, hours * 3600)
        effective_kind = st.get("worst_kind") if st.get("status") != "Normal" else None

        mode_det = (st.get("detail") or {}).get("mode", {})
        auto_s = mode_det.get("auto_duration_s")
        man_s = mode_det.get("manual_duration_s")
        if auto_s is not None and man_s is not None and (auto_s + man_s) > 0:
            total_auto_s += float(auto_s)
            total_man_s += float(man_s)
            has_mode_duration = True

        tp = fp = fn = tn = None
        if simulated:
            tp = 1 if (expected and expected in actual) else 0
            fp = sum(1 for k in actual if k != expected)
            fn = 1 if (expected and expected not in actual) else 0
            tn = sum(1 for k in detector_stats if k != expected and k not in actual)

            if expected:
                detector_stats[expected]["tp"] += tp
                detector_stats[expected]["fn"] += fn
            for k in detector_stats:
                if k != expected:
                    if k in actual:
                        detector_stats[k]["fp"] += 1
                    else:
                        detector_stats[k]["tn"] += 1

        per_loop.append({
            "tag": loop.tag,
            "name": loop.name,
            "area": loop.area,
            "pi": st.get("pi"),
            "status": st.get("status", "N/A"),
            "worst_kind": st.get("worst_kind"),
            "findings": sorted(actual),
            "expected": expected if simulated else None,
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "data_availability_pct": round(100 - stats["bad_pct"], 1) if stats["count"] else 0.0,
            "auto_availability_pct": mode_det.get("auto_availability_pct"),
            "recommendation": RECOMMENDATION.get(effective_kind),
        })

    for kind, s in detector_stats.items():
        tp, fp, fn, tn = s["tp"], s["fp"], s["fn"], s["tn"]
        s["precision"] = round(tp / (tp + fp), 3) if (tp + fp) else None
        s["recall"] = round(tp / (tp + fn), 3) if (tp + fn) else None
        s["fpr"] = round(fp / (fp + tn), 3) if (fp + tn) else None

    pi_values = [p["pi"] for p in per_loop if p["pi"] is not None]
    latencies = [
        float(f["detection_latency_s"])
        for f in findings
        if f.get("detection_latency_s") is not None
    ]
    total_fp = sum(s["fp"] for s in detector_stats.values())
    total_tn = sum(s["tn"] for s in detector_stats.values())
    overall_fpr = (
        round(total_fp / (total_fp + total_tn), 3)
        if simulated and (total_fp + total_tn) > 0
        else None
    )

    if has_mode_duration and (total_auto_s + total_man_s) > 0:
        auto_mode_avail = round(total_auto_s / (total_auto_s + total_man_s) * 100.0, 1)
    else:
        avail_vals = [
            p["auto_availability_pct"]
            for p in per_loop
            if p["auto_availability_pct"] is not None
        ]
        auto_mode_avail = round(sum(avail_vals) / len(avail_vals), 1) if avail_vals else None

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "window_hours": hours,
        "simulated": simulated,
        "kpi": {
            "loops": len(loops),
            "avg_pi": round(sum(pi_values) / len(pi_values), 1) if pi_values else None,
            "poor_loops": sum(1 for p in per_loop if p["pi"] is not None and p["pi"] < 60),
            "auto_mode_availability_pct": auto_mode_avail,
            "avg_data_availability_pct": round(
                sum(p["data_availability_pct"] for p in per_loop) / len(per_loop), 1
            ) if per_loop else 0.0,
            "total_findings": len(findings),
            "findings_by_category": counts_by_category,
            "mode_transitions": len(transitions),
            "false_positive_rate": overall_fpr,
            "avg_detection_latency_s": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "system_availability_pct": store.system_availability(hours=hours),
        },
        "kpi_formulas": KPI_FORMULAS,
        "detectors": detector_stats,
        "loops": per_loop,
        "expansion_plan": EXPANSION_PLAN,
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="CLPM pilot validation & KPI")
    parser.add_argument("--hours", type=int, default=1)
    parser.add_argument("--out", default="pilot_validation.json")
    parser.add_argument("--loops-file", default=None)
    parser.add_argument("--live", action="store_true", help="lewati metrik akurasi (data live)")
    args = parser.parse_args()

    loops = load_loops(args.loops_file) if args.loops_file else PILOT_LOOPS
    store = Store(SETTINGS.db_path)
    report = build_report(store, loops, args.hours, simulated=not args.live)
    store.close()

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    k = report["kpi"]
    print("\n=== KPI Pilot ===")
    print(f"Loop: {k['loops']} | Avg PI: {k['avg_pi']} | Poor: {k['poor_loops']}")
    print(f"Data availability: {k['avg_data_availability_pct']}% | "
          f"Auto availability: {k['auto_mode_availability_pct']}% | "
          f"System availability: {k['system_availability_pct']}%")
    print(f"Findings: {k['total_findings']} | FPR: {k['false_positive_rate']} | "
          f"Avg latency: {k['avg_detection_latency_s']}s")

    if report["simulated"]:
        print("\n=== Akurasi Detektor ===")
        print(f"{'Jenis':12} {'TP':>3} {'FP':>3} {'FN':>3} {'TN':>3} {'Precision':>10} {'Recall':>7} {'FPR':>6}")
        for kind, s in report["detectors"].items():
            print(f"{kind:12} {s['tp']:>3} {s['fp']:>3} {s['fn']:>3} {s['tn']:>3} "
                  f"{str(s['precision']):>10} {str(s['recall']):>7} {str(s['fpr']):>6}")

    print("\n=== Rekomendasi per Loop ===")
    for p in report["loops"]:
        print(f"{p['tag']:10} PI={str(p['pi']):>5} {p['status']:8} -> {p['recommendation']}")
    print(f"\nTersimpan: {args.out}")


if __name__ == "__main__":
    main()
