"""Integration tests: OPC UA (mock + asyncua DataValue), pipeline, storage, findings, notifications."""
from __future__ import annotations

import logging
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from asyncua import ua

from clpm.analyzer import Analyzer
from clpm.config import AcquisitionSettings, DetectorSettings, NotificationSettings, Settings
from clpm.models import LoopConfig
from clpm.notifications import Notifier
from clpm.pipeline import DataPipeline
from clpm.sources import OpcUaSource
from clpm.store import Store


def _make_dv(value, status_code=ua.StatusCodes.Good, ts=None):
    dv = ua.DataValue(ua.Variant(value)) if value is not None else ua.DataValue()
    dv.StatusCode = ua.StatusCode(status_code)
    dv.SourceTimestamp = ts or datetime.now(timezone.utc)
    dv.ServerTimestamp = dv.SourceTimestamp
    return dv


class _FakeNode:
    def __init__(self, state, node_id):
        self._state = state
        self._node_id = node_id

    def read_data_value(self):
        res = self._state["nodes"][self._node_id]()
        if isinstance(res, Exception):
            raise res
        return res

    def read_raw_history(self, start, end, numvalues=1000):
        fn = self._state.get("history", {}).get(self._node_id)
        if fn is None:
            raise ua.UaStatusCodeError(ua.StatusCodes.BadHistoryOperationUnsupported)
        return fn(start, end, numvalues)


class _FakeClient:
    def __init__(self, state):
        self.state = state

    def connect(self):
        if self.state.get("connect_error"):
            raise self.state["connect_error"]
        self.state["connects"] = self.state.get("connects", 0) + 1

    def disconnect(self):
        self.state["disconnects"] = self.state.get("disconnects", 0) + 1

    def get_node(self, node_id):
        if node_id not in self.state["nodes"]:
            raise RuntimeError(f"Unknown node {node_id}")
        return _FakeNode(self.state, node_id)


class TestOpcUaIntegration(unittest.TestCase):
    def setUp(self):
        self.loops = [
            LoopConfig("L1", "Loop 1", "Kiln", 0, 100, pv_node="L1.PV", sp_node="L1.SP",
                       op_node="L1.OP", mode_node="L1.MODE"),
            LoopConfig("L2", "Loop 2", "Mill", 0, 100, pv_node="L2.PV", sp_node="L2.SP",
                       op_node="", mode_node=""),
        ]
        self.acq = AcquisitionSettings(source="opcua", opc_url="opc.tcp://mock:4840", connect_timeout=1.0)

    def test_mock_opcua_all_scenarios_and_read_only(self):
        now_utc = datetime.now(timezone.utc)
        state = {
            "connect_error": None,
            "nodes": {
                "L1.PV": lambda: _make_dv(55.0, ts=now_utc),
                "L1.SP": lambda: _make_dv(50.0, ts=now_utc),
                "L1.OP": lambda: _make_dv(45.0, ts=now_utc),
                "L1.MODE": lambda: _make_dv(1, ts=now_utc),
                "L2.PV": lambda: _make_dv(60.0, ts=now_utc),
                "L2.SP": lambda: _make_dv(60.0, ts=now_utc),
            },
        }
        src = OpcUaSource(self.loops, self.acq, client_factory=lambda _s: _FakeClient(state))

        # Verify strictly read-only interface (no write methods on source)
        self.assertFalse(hasattr(src, "write"))
        self.assertFalse(hasattr(src, "write_value"))

        # 1. Successful connection & UTC SourceTimestamp normalization
        samples = src.read()
        self.assertTrue(src.connected)
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[0].pv, 55.0)
        self.assertEqual(samples[0].mode, "AUTO")
        self.assertIsNone(samples[0].ts.tzinfo)
        # L2 has no mode_node -> MUST NOT be classified as AUTO
        self.assertEqual(samples[1].mode, "UNKNOWN")

        # 2. Invalid tag value (string / bool / NaN) & bad OPC UA status quality
        state["nodes"]["L1.PV"] = lambda: _make_dv("FAULT", ts=now_utc)
        state["nodes"]["L2.PV"] = lambda: _make_dv(60.0, status_code=ua.StatusCodes.BadSensorFailure, ts=now_utc)
        samples = src.read()
        self.assertEqual(samples[0].quality, "Bad")
        self.assertIn("type_error_pv", samples[0].quality_reason)
        self.assertEqual(samples[1].quality, "Bad")
        self.assertIn("opc_status_bad_pv", samples[1].quality_reason)

        # 3. Stale timestamp preserved via source_ts
        stale_ts = now_utc - timedelta(minutes=10)
        state["nodes"]["L1.PV"] = lambda: _make_dv(55.0, ts=stale_ts)
        state["nodes"]["L2.PV"] = lambda: _make_dv(60.0, ts=now_utc)
        samples = src.read()
        self.assertEqual(samples[0].quality, "Good")
        self.assertLess((datetime.now() - samples[0].source_ts).total_seconds(), 700)
        self.assertGreater((datetime.now() - samples[0].source_ts).total_seconds(), 500)

        # 4. Partial tag failure (L1 fails, L2 succeeds)
        state["nodes"]["L1.PV"] = lambda: RuntimeError("Node timeout")
        samples = src.read()
        self.assertEqual(len(samples), 2)
        self.assertIsNone(samples[0].pv)
        self.assertEqual(samples[1].pv, 60.0)

        # 5. Missing SP node must NOT fabricate SP = PV
        loop_no_sp = [LoopConfig("L3", "No SP", "Kiln", 0, 100, pv_node="L1.PV", sp_node="")]
        state["nodes"]["L1.PV"] = lambda: _make_dv(50.0, ts=now_utc)
        src_no_sp = OpcUaSource(loop_no_sp, self.acq, client_factory=lambda _s: _FakeClient(state))
        s_no_sp = src_no_sp.read()[0]
        self.assertIsNone(s_no_sp.sp)
        self.assertIn("missing_sp_node", s_no_sp.quality_reason)

        # 6. Connection interruption -> disconnects cleanly
        for k in list(state["nodes"]):
            state["nodes"][k] = lambda: ConnectionError("Socket dropped")
        samples = src.read()
        self.assertEqual(samples, [])
        self.assertFalse(src.connected)

        # 7. Connection timeout during reconnect
        state["connect_error"] = TimeoutError("Connect timed out")
        samples = src.read()
        self.assertEqual(samples, [])
        self.assertFalse(src.connected)

        # 8. Automatic reconnection when server recovers
        state["connect_error"] = None
        state["nodes"]["L1.PV"] = lambda: _make_dv(50.0, ts=now_utc)
        state["nodes"]["L1.SP"] = lambda: _make_dv(50.0, ts=now_utc)
        state["nodes"]["L1.OP"] = lambda: _make_dv(45.0, ts=now_utc)
        state["nodes"]["L1.MODE"] = lambda: _make_dv(1, ts=now_utc)
        state["nodes"]["L2.PV"] = lambda: _make_dv(60.0, ts=now_utc)
        state["nodes"]["L2.SP"] = lambda: _make_dv(60.0, ts=now_utc)
        samples = src.read()
        self.assertTrue(src.connected)
        self.assertEqual(len(samples), 2)
        self.assertGreaterEqual(state["connects"], 2)

        # 9. Historical Access fallback & retrieval
        self.assertEqual(src.read_history(now_utc - timedelta(minutes=5), now_utc), [])
        state["history"] = {
            "L1.PV": lambda s, e, numvalues=1000: [_make_dv(51.0, ts=now_utc)],
            "L1.SP": lambda s, e, numvalues=1000: [_make_dv(50.0, ts=now_utc)],
            "L1.OP": lambda s, e, numvalues=1000: [_make_dv(40.0, ts=now_utc)],
            "L1.MODE": lambda s, e, numvalues=1000: [_make_dv(1, ts=now_utc)],
        }
        hist = src.read_history(now_utc - timedelta(minutes=5), now_utc)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0].pv, 51.0)
        self.assertEqual(hist[0].mode, "AUTO")

    def test_missing_opc_url_fails_safely(self):
        acq_empty = AcquisitionSettings(source="opcua", opc_url="")
        src = OpcUaSource(self.loops, acq_empty)
        self.assertEqual(src.read(), [])
        self.assertFalse(src.connected)
        self.assertIn("CLPM_OPC_URL", src.last_error)


class TestPipelineStorageNotifications(unittest.TestCase):
    def test_pipeline_and_mock_notifications(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.sqlite3"
            loops = [
                LoopConfig("TI-1", "Temp", "Kiln", 0, 100, unit="degC", sim_scenario="deviation"),
            ]
            cfg = DetectorSettings(min_samples=30, deviation_min_duration_s=15.0)
            ncfg = NotificationSettings(
                enabled=True, min_severity="Warning", cooldown_seconds=900,
                webhook_url="https://mock.invalid/hook",
            )
            settings = Settings(db_path=db, detectors=cfg, notifications=ncfg)

            delivered = []

            def fake_sender(channel, payload):
                delivered.append((channel, payload))

            store = Store(db)
            analyzer = Analyzer(store, loops, cfg)
            notifier = Notifier(store, ncfg, http_sender=fake_sender)

            class _StepSource:
                name = "MockStep"

                def __init__(self):
                    self.t = datetime(2026, 1, 1, 10, 0, 0)

                def read(self):
                    from clpm.models import Sample
                    self.t += timedelta(seconds=1)
                    return [Sample(self.t, "TI-1", 40.0, 50.0, 50.0, "AUTO", "Good", source_ts=self.t)]

            src = _StepSource()
            pipeline = DataPipeline(settings, loops, analyzer, notifier, source=src, store=store)

            # Collect 40 samples -> run analytics once
            for _ in range(40):
                pipeline.collector.collect_once(now=src.t)
            new_findings = pipeline.engine.run_once(now=src.t)

            self.assertEqual(len(new_findings), 1)
            self.assertEqual(new_findings[0]["kind"], "deviation")
            self.assertEqual(len(delivered), 1)
            self.assertIn("@ 2026-01-01 10:00:40", delivered[0][1]["message"])

            # Run engine again -> no duplicate finding or notification (cooldown + Open finding)
            new_again = pipeline.engine.run_once(now=src.t)
            self.assertEqual(new_again, [])
            self.assertEqual(len(delivered), 1)

            # Acknowledge finding
            fid = new_findings[0]["id"]
            store.acknowledge_finding(fid, by="Engineer A", note="Checking fuel valve")
            stored = store.list_findings()[0]
            self.assertTrue(stored["acknowledged"])
            self.assertEqual(stored["acknowledged_by"], "Engineer A")
            self.assertEqual(stored["pv_ref"], 40.0)
            self.assertEqual(stored["sp_ref"], 50.0)

            # Notification failure logging test
            def failing_sender(_ch, _p):
                raise ConnectionError("Webhook unreachable")

            notifier_fail = Notifier(store, ncfg, http_sender=failing_sender)
            with self.assertLogs("clpm.notifications", level=logging.ERROR) as cm:
                notifier_fail.notify({
                    "tag": "TI-2", "kind": "saturation", "severity": "Alarm",
                    "metrics": {"at_limit_pct": 90.0}, "start_ts": src.t,
                }, now=src.t)
            self.assertTrue(any("webhook" in msg.lower() for msg in cm.output))
            store.close()


if __name__ == "__main__":
    unittest.main()
