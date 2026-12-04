"""Reliability tests: restart persistence, connection recovery, DB errors, large datasets."""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from clpm.analyzer import Analyzer
from clpm.config import DetectorSettings, NotificationSettings, Settings
from clpm.models import LoopConfig, Sample
from clpm.notifications import Notifier
from clpm.pipeline import Collector, DataPipeline
from clpm.store import Store


class TestReliability(unittest.TestCase):
    def test_restart_persistence_and_no_duplicate_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "restart.sqlite3"
            loop = LoopConfig("TI-1", "Temp", "Kiln", 0, 100, unit="degC")
            cfg = DetectorSettings(min_samples=30, deviation_min_duration_s=15.0)
            ncfg = NotificationSettings(enabled=True, min_severity="Warning", cooldown_seconds=900)

            store1 = Store(db)
            store1.upsert_loops([loop])
            t0 = datetime.now() - timedelta(seconds=60)
            samples = [
                Sample(t0 + timedelta(seconds=i), "TI-1", 40.0, 50.0, 50.0, "AUTO", "Good", source_ts=t0 + timedelta(seconds=i))
                for i in range(60)
            ]
            store1.insert_samples(samples)
            az1 = Analyzer(store1, [loop], cfg)
            nf1 = Notifier(store1, ncfg)
            f1 = az1.analyze_all(now=t0 + timedelta(seconds=59))
            for f in f1:
                nf1.notify(f)
            self.assertEqual(len(f1), 1)
            store1.close()

            # Simulate process restart with new Store, Analyzer, Notifier on same DB
            store2 = Store(db)
            self.assertEqual(len(store2.recent_samples("TI-1", 300, now=t0 + timedelta(seconds=60))), 60)
            self.assertEqual(len(store2.open_findings()), 1)

            az2 = Analyzer(store2, [loop], cfg)
            nf2 = Notifier(store2, ncfg)
            f2 = az2.analyze_all(now=t0 + timedelta(seconds=60))
            self.assertEqual(f2, [])  # must NOT recreate open finding
            self.assertEqual(len(store2.list_findings()), 1)
            store2.close()

    def test_connection_loss_and_recovery_and_db_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "rel.sqlite3"
            loop = LoopConfig("TI-1", "Temp", "Kiln", 0, 100)
            cfg = DetectorSettings(min_samples=10)
            ncfg = NotificationSettings(enabled=False)
            settings = Settings(db_path=db, detectors=cfg, notifications=ncfg)

            store = Store(db)
            store.upsert_loops([loop])

            class _FlakySource:
                name = "Flaky"

                def __init__(self):
                    self.fail = True
                    self.last_error = "link down"
                    self.t = datetime.now()

                def read(self):
                    if self.fail:
                        return []
                    self.t += timedelta(seconds=1)
                    return [Sample(self.t, "TI-1", 50.0, 50.0, 50.0, "AUTO", "Good", source_ts=self.t)]

            src = _FlakySource()
            collector = Collector(store, src, interval=0.1)

            # Connection down
            self.assertEqual(collector.collect_once(), 0)
            self.assertFalse(collector.status["ok"])

            # Connection recovers
            src.fail = False
            self.assertEqual(collector.collect_once(), 1)
            self.assertTrue(collector.status["ok"])

            # Simulated database write failure caught without crashing thread
            with patch.object(store, "insert_samples", side_effect=sqlite3.OperationalError("database locked")):
                with self.assertRaises(sqlite3.OperationalError):
                    collector.collect_once()

            # Normal operation resumes after DB unlocks
            self.assertEqual(collector.collect_once(), 1)
            store.close()

    def test_large_historical_dataset_performance(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "large.sqlite3"
            loop = LoopConfig("TI-1", "Temp", "Kiln", 0, 100)
            cfg = DetectorSettings(window_seconds=10000, min_samples=30)
            store = Store(db)
            store.upsert_loops([loop])

            t0 = datetime.now() - timedelta(seconds=5000)
            samples = [
                Sample(t0 + timedelta(seconds=i), "TI-1", 50.0 + (i % 3) * 0.1, 50.0, 50.0, "AUTO", "Good")
                for i in range(5000)
            ]
            t_start = time.monotonic()
            inserted = store.insert_samples(samples)
            # Duplicate insert must be safely ignored
            dup_inserted = store.insert_samples(samples[:500])
            az = Analyzer(store, [loop], cfg)
            az.analyze_all(now=t0 + timedelta(seconds=5000))
            elapsed = time.monotonic() - t_start

            self.assertEqual(inserted, 5000)
            self.assertEqual(dup_inserted, 0)
            self.assertLess(elapsed, 5.0)
            store.close()

    def test_v1_schema_migration_preserves_data_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.executescript("""
                CREATE TABLE loops (tag TEXT PRIMARY KEY, name TEXT, area TEXT, pv_min REAL, pv_max REAL, op_min REAL, op_max REAL, unit TEXT, enabled INTEGER);
                CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, tag TEXT, pv REAL, sp REAL, op REAL, mode TEXT, quality TEXT);
                CREATE TABLE findings (id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, kind TEXT, severity TEXT, start_ts TEXT, end_ts TEXT, status TEXT, metrics TEXT, created_ts TEXT);
                INSERT INTO samples(ts,tag,pv,sp,op,mode,quality) VALUES('2026-01-01T08:00:00.000000','TI-1',50,50,50,'AUTO','Good');
                INSERT INTO samples(ts,tag,pv,sp,op,mode,quality) VALUES('2026-01-01T08:00:00.000000','TI-1',50,50,50,'AUTO','Good');
                INSERT INTO findings(tag,kind,severity,start_ts,end_ts,status,metrics,created_ts) VALUES('TI-1','deviation','Warning','2026-01-01T08:00:00.000000','2026-01-01T08:01:00.000000','Open','{}','2026-01-01T08:00:00.000000');
            """)
            conn.commit()
            conn.close()

            store = Store(db)
            samples = store.samples_between("TI-1", datetime(2026, 1, 1, 7, 0), datetime(2026, 1, 1, 9, 0))
            self.assertEqual(len(samples), 1)
            findings = store.list_findings()
            self.assertEqual(len(findings), 1)
            self.assertFalse(findings[0]["acknowledged"])
            store.close()


if __name__ == "__main__":
    unittest.main()
