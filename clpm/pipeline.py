"""Pipeline & orkestrasi (Fase 2-4).

Alur pemrosesan:
DCS/Historian -> Akuisisi (Collector) -> Validasi & Normalisasi (StreamValidator)
-> Penyimpanan Persisten (Store) -> Analytics Engine (Analyzer) -> Notifikasi & Dashboard.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Optional

from .analyzer import Analyzer
from .config import Settings
from .models import LoopConfig
from .notifications import Notifier
from .sources import OpcUaSource, SimulatorSource
from .store import Store
from .validation import StreamValidator

logger = logging.getLogger(__name__)


def build_source(settings: Settings, loops: list[LoopConfig]):
    if settings.acquisition.source.lower() == "opcua":
        return OpcUaSource(loops, settings.acquisition)
    return SimulatorSource(loops)


class Collector(threading.Thread):
    def __init__(self, store: Store, source, interval: float,
                 validator: Optional[StreamValidator] = None):
        super().__init__(daemon=True, name="collector")
        self.store = store
        self.source = source
        self.interval = interval
        self.validator = validator
        self.stop_event = threading.Event()
        self.status = {
            "ok": False,
            "message": "Menunggu data...",
            "last_ts": None,
            "count": 0,
            "rejected": 0,
            "source": source.name,
        }

    def collect_once(self, now: Optional[datetime] = None) -> int:
        """Jalankan satu siklus akuisisi -> validasi -> penyimpanan."""
        raw_samples = self.source.read()
        if not raw_samples:
            msg = getattr(self.source, "last_error", None) or "Tidak ada data"
            self.status.update(ok=False, message=msg)
            self.store.record_health("collector", False, msg, 0)
            return 0

        if self.validator is not None:
            res = self.validator.validate_batch(raw_samples, now=now)
            samples_to_store = res.samples
            if res.quality_events:
                self.store.insert_quality_events(res.quality_events)
                self.status["rejected"] += len(res.quality_events)
        else:
            samples_to_store = raw_samples

        inserted = self.store.insert_samples(samples_to_store)
        self.status.update(
            ok=True,
            message="OK",
            last_ts=datetime.now(),
            count=self.status["count"] + inserted,
        )
        self.store.record_health("collector", True, "OK", inserted)
        return inserted

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.collect_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error pada Collector")
                self.status.update(ok=False, message=str(exc))
                try:
                    self.store.record_health("collector", False, str(exc), 0)
                except Exception:  # noqa: BLE001
                    pass
            self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()


class Engine(threading.Thread):
    def __init__(self, store: Store, analyzer: Analyzer, notifier: Notifier,
                 interval: int, retention_hours: int):
        super().__init__(daemon=True, name="engine")
        self.store = store
        self.analyzer = analyzer
        self.notifier = notifier
        self.interval = interval
        self.retention_hours = retention_hours
        self.stop_event = threading.Event()
        self.status = {
            "ok": False,
            "message": "Menunggu analisis...",
            "last_run": None,
            "cycles": 0,
        }
        self._last_purge = 0.0

    def run_once(self, now: Optional[datetime] = None) -> list[dict]:
        """Jalankan satu siklus analisis -> temuan -> notifikasi."""
        new = self.analyzer.analyze_all(now=now)
        for finding in new:
            self.notifier.notify(finding)
        self.status.update(
            ok=True,
            message="OK",
            last_run=datetime.now(),
            cycles=self.status["cycles"] + 1,
        )
        self.store.record_health("engine", True, "OK", len(new))
        if time.monotonic() - self._last_purge > 3600:
            self.store.purge_old_samples(self.retention_hours)
            self._last_purge = time.monotonic()
        return new

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error pada Engine")
                self.status.update(ok=False, message=f"{type(exc).__name__}: {exc}")
                try:
                    self.store.record_health("engine", False, str(exc), 0)
                except Exception:  # noqa: BLE001
                    pass
            self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()


class DataPipeline:
    def __init__(self, settings: Settings, loops: list[LoopConfig],
                 analyzer: Analyzer, notifier: Notifier,
                 source: Optional[object] = None, store: Optional[Store] = None):
        self.settings = settings
        self.loops = list(loops)
        self.store = store or Store(settings.db_path)
        self.store.upsert_loops(self.loops)
        self.source = source or build_source(settings, self.loops)
        self.validator = StreamValidator(self.loops, settings.detectors)
        self.collector = Collector(
            self.store,
            self.source,
            settings.acquisition.poll_interval,
            validator=self.validator,
        )
        self.engine = Engine(
            self.store,
            analyzer,
            notifier,
            settings.detectors.analyze_interval,
            settings.detectors.raw_retention_hours,
        )

    def start(self) -> None:
        self.collector.start()
        self.engine.start()

    def stop(self) -> None:
        self.collector.stop()
        self.engine.stop()
        self.collector.join(timeout=2)
        self.engine.join(timeout=2)
        if hasattr(self.source, "close"):
            try:
                self.source.close()
            except Exception:  # noqa: BLE001
                pass
        self.store.close()

    def status(self) -> dict:
        return {"collector": self.collector.status, "engine": self.engine.status}
