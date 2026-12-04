"""End-to-End tests: Simulated DCS -> Pipeline -> Store -> Analytics -> Dashboard -> Validation."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from clpm.analyzer import Analyzer
from clpm.config import DEFAULT_PILOT_LOOPS, DetectorSettings, NotificationSettings, Settings
from clpm.dashboard import create_app
from clpm.notifications import Notifier
from clpm.pipeline import DataPipeline
from clpm.sources import SimulatorSource
from clpm.store import Store
from clpm.validator import build_report


class TestEndToEndFlow(unittest.TestCase):
    def test_full_end_to_end_pipeline_dashboard_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "e2e.sqlite3"
            loops = list(DEFAULT_PILOT_LOOPS)
            cfg = DetectorSettings(min_samples=30, deviation_min_duration_s=15.0,
                                   saturation_min_duration_s=15.0)
            ncfg = NotificationSettings(enabled=True, min_severity="Warning", cooldown_seconds=900)
            settings = Settings(db_path=db, detectors=cfg, notifications=ncfg)

            store = Store(db)
            analyzer = Analyzer(store, loops, cfg)
            notifier = Notifier(store, ncfg)
            source = SimulatorSource(loops)
            pipeline = DataPipeline(settings, loops, analyzer, notifier, source=source, store=store)

            # Simulate 210 seconds of deterministic timeline ticks so all scenarios manifest
            base_now = datetime.now() - timedelta(seconds=210)
            real_read = source.read
            for step in range(210):
                ts = base_now + timedelta(seconds=step)
                # Shift simulator monotonic clock offset cleanly
                source._t0 -= 1.0
                batch = real_read()
                for s in batch:
                    s.ts = ts
                    s.source_ts = ts
                res = pipeline.validator.validate_batch(batch, now=ts)
                if res.quality_events:
                    store.insert_quality_events(res.quality_events)
                store.insert_samples(res.samples)
                pipeline.collector.status.update(
                    ok=True, message="OK", last_ts=ts,
                    count=pipeline.collector.status["count"] + len(res.samples),
                )
                store.record_health("collector", True, "OK", len(res.samples))

            new_findings = pipeline.engine.run_once(now=base_now + timedelta(seconds=209))
            self.assertGreaterEqual(len(new_findings), 4)

            # Verify notification count matches triggered findings without duplicate spam
            notif_count_1 = len(store.list_notifications(limit=100))
            self.assertGreaterEqual(notif_count_1, 4)

            # Build Dash app & test HTTP + callbacks
            app = create_app(settings, loops, store, pipeline)
            client = app.server.test_client()
            resp = client.get("/")
            self.assertEqual(resp.status_code, 200)

            # Invoke callbacks directly via Dash callback_map
            cb_map = app.callback_map
            # 1. Overview callback
            ov_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "kpi-row.children" in k
            )
            kpis, ov_body = ov_fn(1)
            self.assertEqual(len(kpis), 5)
            self.assertIn("6", str(kpis[0]))  # 6 total loops monitored

            # 2. Trend callback
            tr_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "trend-graph.figure" in k
            )
            fig, _info = tr_fn("TI-1025", 900, 1)
            self.assertEqual(len(fig.data), 3)  # SP, PV, OP
            self.assertFalse(fig.data[0].connectgaps)
            self.assertFalse(fig.data[1].connectgaps)
            self.assertFalse(fig.data[2].connectgaps)
            self.assertGreater(len(fig.data[1].x), 100)

            # 3. Ranking callback
            rk_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "ranking-table.children" in k
            )
            ranking_tbl = rk_fn(1)
            self.assertIn("TI-1025", str(ranking_tbl))

            # 4. History & Acknowledge callbacks
            hist_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "history-table.children" in k
            )
            hist_tbl = hist_fn("", "", "", 1, "")
            self.assertIn("Kiln Inlet Temperature", str(hist_tbl))
            hist_filtered = hist_fn("TI-1025", "deviation", "Open", 1, "")
            self.assertIn("TI-1025", str(hist_filtered))

            ack_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "ack-msg.children" in k
            )
            first_id = new_findings[0]["id"]
            ack_res = ack_fn(1, first_id, "QA Engineer", "Verified in trend")
            self.assertIn(f"#{first_id}", ack_res)
            self.assertTrue(store.list_findings(tag=new_findings[0]["tag"])[0]["acknowledged"])

            # 5. Status & Evaluation callback + Clock callback
            status_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "acq-status.children" in k
            )
            acq_c, kpi_c, qual_c, trans_c, notif_c = status_fn(1)
            self.assertIn("Simulator", str(acq_c))
            self.assertIn("Data Availability", str(kpi_c))
            self.assertIn("TI-1025", str(qual_c))

            clock_fn = next(
                v["callback"].__wrapped__
                for k, v in cb_map.items()
                if "clock.children" in k
            )
            self.assertTrue(bool(clock_fn(1)))

            # Repeated dashboard refreshes must NOT trigger new notifications
            ov_fn(2)
            tr_fn("TI-1025", 900, 2)
            self.assertEqual(len(store.list_notifications(limit=100)), notif_count_1)

            # 6. Pilot validation report
            report = build_report(store, loops, hours=1, simulated=True)
            self.assertEqual(report["kpi"]["loops"], 6)
            self.assertIsNotNone(report["kpi"]["avg_pi"])
            self.assertIsNotNone(report["kpi"]["false_positive_rate"])
            self.assertLessEqual(report["kpi"]["false_positive_rate"], 0.2)
            self.assertEqual(report["kpi"]["system_availability_pct"], 100.0)
            self.assertGreaterEqual(report["kpi"]["mode_transitions"], 2)

            # 7. Feasibility report run
            from clpm.feasibility import run as run_feasibility
            feas_path = Path(tmp) / "feasibility.json"
            feas = run_feasibility("simulator", 1, str(feas_path), loops=loops)
            self.assertTrue(feas_path.exists())
            self.assertEqual(feas["summary"]["total_loops"], 6)

            store.close()


if __name__ == "__main__":
    unittest.main()
