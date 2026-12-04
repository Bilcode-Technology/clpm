"""Unit tests untuk seluruh algoritma deteksi, validasi, PI, dan konfigurasi."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from clpm.config import DetectorSettings, load_loops
from clpm.detectors import (
    analyze_mode_series,
    detect_deviation,
    detect_invalid,
    detect_mode,
    detect_oscillation,
    detect_saturation,
    performance_index,
    run_all,
    worst,
)
from clpm.models import LoopConfig, Sample


def _make_series(n: int, fn, dt_s: float = 1.0, start: datetime | None = None,
                 tag: str = "LOOP-1") -> list[Sample]:
    t0 = start or datetime(2026, 1, 1, 8, 0, 0)
    out = []
    for i in range(n):
        ts = t0 + timedelta(seconds=i * dt_s)
        pv, sp, op, mode, quality = fn(i, ts)
        out.append(Sample(ts=ts, tag=tag, pv=pv, sp=sp, op=op, mode=mode, quality=quality, source_ts=ts))
    return out


class TestDeviationDetector(unittest.TestCase):
    def setUp(self):
        self.loop = LoopConfig("TI-100", "Temp", "Kiln", 0.0, 100.0, unit="degC")
        self.cfg = DetectorSettings(min_samples=30, deviation_min_duration_s=15.0)

    def test_pv_consistently_below_sp(self):
        samples = _make_series(60, lambda i, _: (40.0, 50.0, 50.0, "AUTO", "Good"))
        det = detect_deviation(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertEqual(det.metrics["direction"], "below SP")
        self.assertAlmostEqual(det.metrics["mean_dev_pct"], 10.0, places=1)
        self.assertGreaterEqual(det.metrics["out_band_duration_s"], 15.0)

    def test_pv_consistently_above_sp(self):
        samples = _make_series(60, lambda i, _: (62.0, 50.0, 50.0, "AUTO", "Good"))
        det = detect_deviation(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertEqual(det.metrics["direction"], "above SP")
        self.assertAlmostEqual(det.metrics["mean_dev_pct"], 12.0, places=1)

    def test_pv_within_limits(self):
        samples = _make_series(60, lambda i, _: (50.5, 50.0, 50.0, "AUTO", "Good"))
        det = detect_deviation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)
        self.assertEqual(det.severity, "Normal")

    def test_short_deviation_spike_does_not_trigger(self):
        # 2-second massive spike inside 60s normal run
        def fn(i, _):
            pv = 95.0 if i in (20, 21) else 50.0
            return pv, 50.0, 50.0, "AUTO", "Good"
        samples = _make_series(60, fn)
        det = detect_deviation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_sustained_deviation_triggers(self):
        # 40s sustained out-of-band inside 60s window
        samples = _make_series(60, lambda i, _: (60.0 if i >= 20 else 50.0, 50.0, 50.0, "AUTO", "Good"))
        det = detect_deviation(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertIn(det.severity, ("Warning", "Alarm"))

    def test_missing_sp_or_pv_safe(self):
        samples = _make_series(60, lambda i, _: (None if i % 2 == 0 else 40.0, 50.0, 50.0, "AUTO", "Good"))
        # Only 30 valid, wait: test with < min_samples valid
        samples_few = _make_series(40, lambda i, _: (50.0 if i < 10 else None, None if i >= 10 else 50.0, 50.0, "AUTO", "Good"))
        det = detect_deviation(samples_few, self.loop, self.cfg)
        self.assertFalse(det.triggered)
        self.assertEqual(det.metrics.get("note"), "sampel kurang")

    def test_per_loop_threshold_override(self):
        custom_loop = LoopConfig(
            "TI-101", "Temp", "Kiln", 0.0, 100.0,
            thresholds={"deviation_band": 0.15, "deviation_threshold": 0.15},
        )
        samples = _make_series(60, lambda i, _: (60.0, 50.0, 50.0, "AUTO", "Good"))
        det_default = detect_deviation(samples, self.loop, self.cfg)
        det_custom = detect_deviation(samples, custom_loop, self.cfg)
        self.assertTrue(det_default.triggered)
        self.assertFalse(det_custom.triggered)


class TestOscillationDetector(unittest.TestCase):
    def setUp(self):
        self.loop = LoopConfig("PI-100", "Press", "Calciner", 100.0, 200.0, unit="kPa")
        self.cfg = DetectorSettings(min_samples=30)

    def test_normal_stable_pv(self):
        samples = _make_series(180, lambda i, _: (150.0, 150.0, 50.0, "AUTO", "Good"))
        det = detect_oscillation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_strong_periodic_oscillation(self):
        # f = 0.02 Hz (period 50s), amp = 8 kPa = 8% of 100 kPa span, 180s = 3.6 cycles
        samples = _make_series(
            180,
            lambda i, _: (150.0 + 8.0 * math.sin(2 * math.pi * 0.02 * i), 150.0, 50.0, "AUTO", "Good"),
        )
        det = detect_oscillation(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertAlmostEqual(det.metrics["frequency_hz"], 0.02, delta=0.006)
        self.assertGreater(det.metrics["amplitude_pct"], 5.0)

    def test_small_noise_fluctuations_no_trigger(self):
        import random
        rng = random.Random(7)
        samples = _make_series(180, lambda i, _: (150.0 + rng.gauss(0, 0.4), 150.0, 50.0, "AUTO", "Good"))
        det = detect_oscillation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_random_spikes_no_trigger(self):
        def fn(i, _):
            pv = 190.0 if i in (45, 130) else 150.0
            return pv, 150.0, 50.0, "AUTO", "Good"
        samples = _make_series(180, fn)
        det = detect_oscillation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_irregular_fluctuations_no_trigger(self):
        # Broadband random fluctuations without dominant periodic oscillation
        import random
        rng = random.Random(123)
        samples = _make_series(
            180,
            lambda i, _: (max(100.0, min(200.0, 150.0 + rng.uniform(-12.0, 12.0))), 150.0, 50.0, "AUTO", "Good"),
        )
        det = detect_oscillation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_insufficient_samples(self):
        samples = _make_series(10, lambda i, _: (150.0 + 8.0 * math.sin(i), 150.0, 50.0, "AUTO", "Good"))
        det = detect_oscillation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)
        self.assertEqual(det.metrics.get("note"), "sampel kurang")


class TestSaturationDetector(unittest.TestCase):
    def setUp(self):
        self.loop = LoopConfig("FC-100", "Flow", "Mill", 0.0, 400.0, op_min=4.0, op_max=20.0, op_unit="mA")
        self.cfg = DetectorSettings(min_samples=30, saturation_min_duration_s=15.0)

    def test_op_at_upper_limit(self):
        samples = _make_series(60, lambda i, _: (200.0, 220.0, 20.0, "AUTO", "Good"))
        det = detect_saturation(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertEqual(det.metrics["direction"], "high")
        self.assertGreaterEqual(det.metrics["saturated_duration_s"], 50.0)

    def test_op_at_lower_limit(self):
        samples = _make_series(60, lambda i, _: (200.0, 180.0, 4.0, "AUTO", "Good"))
        det = detect_saturation(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertEqual(det.metrics["direction"], "low")

    def test_op_normal_limits(self):
        samples = _make_series(60, lambda i, _: (200.0, 200.0, 12.0, "AUTO", "Good"))
        det = detect_saturation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_brief_saturation_does_not_trigger(self):
        # Saturated for only 5 seconds in 60s window
        samples = _make_series(60, lambda i, _: (200.0, 200.0, 20.0 if 10 <= i < 15 else 12.0, "AUTO", "Good"))
        det = detect_saturation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)

    def test_missing_or_out_of_range_op_not_treated_as_saturation(self):
        # OP=999 is out of [4, 20] range -> invalid OP, not saturation
        samples = _make_series(60, lambda i, _: (200.0, 200.0, 999.0 if i < 40 else 12.0, "AUTO", "Good"))
        det = detect_saturation(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)


class TestModeDetector(unittest.TestCase):
    def setUp(self):
        self.loop = LoopConfig("LC-100", "Level", "Mill", 0.0, 100.0)
        self.cfg = DetectorSettings(min_samples=30, max_mode_gap_seconds=30.0)

    def test_remains_in_auto(self):
        samples = _make_series(60, lambda i, _: (50.0, 50.0, 50.0, "AUTO", "Good"))
        det, trans = analyze_mode_series(samples, self.loop, self.cfg)
        self.assertFalse(det.triggered)
        self.assertEqual(det.metrics["auto_availability_pct"], 100.0)
        self.assertEqual(det.metrics["manual_duration_s"], 0.0)
        self.assertEqual(trans, [])

    def test_remains_in_manual(self):
        samples = _make_series(60, lambda i, _: (50.0, 50.0, 50.0, "MAN", "Good"))
        det, trans = analyze_mode_series(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertEqual(det.metrics["auto_availability_pct"], 0.0)
        self.assertGreater(det.metrics["manual_duration_s"], 50.0)

    def test_auto_to_manual_and_back_transitions(self):
        def fn(i, _):
            mode = "MAN" if 20 <= i < 40 else "AUTO"
            return 50.0, 50.0, 50.0, mode, "Good"
        samples = _make_series(60, fn)
        det, trans = analyze_mode_series(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        self.assertEqual(len(trans), 2)
        self.assertEqual((trans[0]["from_mode"], trans[0]["to_mode"]), ("AUTO", "MAN"))
        self.assertEqual((trans[1]["from_mode"], trans[1]["to_mode"]), ("MAN", "AUTO"))

    def test_missing_or_unknown_mode_never_classified_as_auto(self):
        samples_missing = _make_series(60, lambda i, _: (50.0, 50.0, 50.0, None, "Good"))
        det1 = detect_mode(samples_missing, self.loop, self.cfg)
        self.assertFalse(det1.triggered)
        self.assertIsNone(det1.metrics["auto_availability_pct"])
        self.assertEqual(det1.metrics["unknown_samples"], 60)

        samples_unknown = _make_series(60, lambda i, _: (50.0, 50.0, 50.0, "WEIRD_MODE", "Good"))
        det2 = detect_mode(samples_unknown, self.loop, self.cfg)
        self.assertIsNone(det2.metrics["auto_availability_pct"])

    def test_interruption_during_mode_transition(self):
        t0 = datetime(2026, 1, 1, 8, 0, 0)
        samples = []
        for i in range(20):
            samples.append(Sample(t0 + timedelta(seconds=i), "LC-100", 50.0, 50.0, 50.0, "AUTO", "Good"))
        # 120s outage gap (> max_mode_gap_seconds=30), resumes in MAN
        for i in range(20):
            samples.append(Sample(t0 + timedelta(seconds=140 + i), "LC-100", 50.0, 50.0, 50.0, "MAN", "Good"))
        det, trans = analyze_mode_series(samples, self.loop, self.cfg)
        self.assertEqual(len(trans), 1)
        self.assertEqual(trans[0]["gap_seconds"], 121.0)
        # 121s gap goes to unknown_duration_s, not Auto or Manual
        self.assertGreaterEqual(det.metrics["unknown_duration_s"], 120.0)
        self.assertAlmostEqual(det.metrics["auto_duration_s"], 19.0, places=1)
        self.assertAlmostEqual(det.metrics["manual_duration_s"], 19.0, places=1)


class TestInvalidDataDetector(unittest.TestCase):
    def setUp(self):
        self.loop = LoopConfig("LI-100", "Level", "Mill", 0.0, 100.0, op_min=0.0, op_max=100.0)
        self.cfg = DetectorSettings(min_samples=10, stale_seconds=10.0)

    def test_recognizes_all_invalid_categories(self):
        t0 = datetime(2026, 1, 1, 8, 0, 0)
        samples = [
            Sample(t0 + timedelta(seconds=0), "LI-100", None, 50.0, 50.0, "AUTO", "Good"),            # null
            Sample(t0 + timedelta(seconds=1), "LI-100", float("nan"), 50.0, 50.0, "AUTO", "Good"),    # nan
            Sample(t0 + timedelta(seconds=2), "LI-100", float("inf"), 50.0, 50.0, "AUTO", "Good"),    # inf
            Sample(t0 + timedelta(seconds=3), "LI-100", "bad_str", 50.0, 50.0, "AUTO", "Good"),       # type error
            Sample(t0 + timedelta(seconds=4), "LI-100", True, 50.0, 50.0, "AUTO", "Good"),            # bool type error
            Sample(t0 + timedelta(seconds=5), "LI-100", 50.0, 50.0, 50.0, "AUTO", "Bad"),             # bad quality
            Sample(None, "LI-100", 50.0, 50.0, 50.0, "AUTO", "Good"),                                 # missing ts
            Sample(t0 + timedelta(seconds=6), "LI-100", 50.0, 50.0, 50.0, "AUTO", "Good"),            # valid
            Sample(t0 + timedelta(seconds=6), "LI-100", 50.0, 50.0, 50.0, "AUTO", "Good"),            # duplicate ts
            Sample(t0 + timedelta(seconds=7), "LI-100", 250.0, 50.0, 50.0, "AUTO", "Good"),           # out of range
            Sample(t0 + timedelta(seconds=8), "LI-100", 50.0, 50.0, 50.0, "AUTO", "Good", source_ts=t0),
            Sample(t0 + timedelta(seconds=20), "LI-100", 50.0, 50.0, 50.0, "AUTO", "Good", source_ts=t0),  # stale
        ]
        det = detect_invalid(samples, self.loop, self.cfg)
        self.assertTrue(det.triggered)
        m = det.metrics
        self.assertGreaterEqual(m["null_count"], 1)
        self.assertGreaterEqual(m["nan_inf_count"], 2)
        self.assertGreaterEqual(m["type_error_count"], 2)
        self.assertGreaterEqual(m["bad_quality_count"], 1)
        self.assertGreaterEqual(m["missing_ts_count"], 1)
        self.assertGreaterEqual(m["duplicate_ts_count"], 1)
        self.assertGreaterEqual(m["out_of_range_count"], 1)
        self.assertGreaterEqual(m["stale_count"], 1)

    def test_invalid_readings_do_not_enter_deviation(self):
        # 50 valid samples on target + 20 NaN/out-of-range samples -> deviation stays Normal
        def fn(i, _):
            if i < 50:
                return 50.0, 50.0, 50.0, "AUTO", "Good"
            return 9999.0 if i % 2 == 0 else float("nan"), 50.0, 50.0, "AUTO", "Good"
        samples = _make_series(70, fn)
        res = run_all(samples, self.loop, self.cfg)
        self.assertFalse(res["deviation"].triggered)
        self.assertTrue(res["invalid"].triggered)


class TestPerformanceIndexAndConfig(unittest.TestCase):
    def test_performance_index_and_worst(self):
        loop = LoopConfig("TI-1", "Temp", "Kiln", 0.0, 100.0)
        cfg = DetectorSettings(min_samples=30, deviation_min_duration_s=15.0)
        healthy = _make_series(60, lambda i, _: (50.0, 50.0, 50.0, "AUTO", "Good"))
        sick = _make_series(60, lambda i, _: (80.0, 50.0, 50.0, "AUTO", "Good"))

        d_ok = run_all(healthy, loop, cfg)
        d_bad = run_all(sick, loop, cfg)
        pi_ok = performance_index(d_ok, cfg)
        pi_bad = performance_index(d_bad, cfg)

        self.assertGreater(pi_ok, 95.0)
        self.assertLess(pi_bad, pi_ok)
        wk, _ = worst(d_bad)
        self.assertEqual(wk, "deviation")

    def test_load_external_loops_file(self):
        data = {
            "loops": [{
                "tag": "FIC-900",
                "name": "External Feed",
                "area": "Kiln",
                "pv_min": 0,
                "pv_max": 200,
                "op_min": 4,
                "op_max": 20,
                "op_unit": "mA",
                "pv_node": "ns=2;s=FIC900.PV",
                "thresholds": {"deviation_threshold": 0.05},
            }]
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "loops.json"
            p.write_text(json.dumps(data), encoding="utf-8")
            loops = load_loops(p)
        self.assertEqual(len(loops), 1)
        self.assertEqual(loops[0].tag, "FIC-900")
        self.assertEqual(loops[0].op_min, 4.0)
        self.assertEqual(loops[0].op_unit, "mA")
        self.assertEqual(loops[0].thresholds["deviation_threshold"], 0.05)


if __name__ == "__main__":
    unittest.main()
