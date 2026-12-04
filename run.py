"""Entry point aplikasi CLPM.

Contoh:
    python run.py                          # simulator + dashboard
    python run.py --source opcua           # data live read-only
    python run.py --duration 30 --no-dashboard   # uji headless
"""
from __future__ import annotations

import argparse
import logging
import time

from clpm.analyzer import Analyzer
from clpm.config import PILOT_LOOPS, SETTINGS, load_loops
from clpm.dashboard import create_app
from clpm.notifications import Notifier
from clpm.pipeline import DataPipeline
from clpm.store import Store


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Control Loop Performance Monitoring")
    parser.add_argument("--source", choices=["simulator", "opcua"], default=None)
    parser.add_argument("--loops-file", default=None,
                        help="path JSON konfigurasi tag & ambang batas loop")
    parser.add_argument("--host", default=SETTINGS.dashboard_host)
    parser.add_argument("--port", type=int, default=SETTINGS.dashboard_port)
    parser.add_argument("--duration", type=int, default=0,
                        help="jalankan sekian detik lalu berhenti (uji headless)")
    parser.add_argument("--no-dashboard", action="store_true")
    args = parser.parse_args()

    settings = SETTINGS
    if args.source:
        settings.acquisition.source = args.source
    settings.dashboard_port = args.port

    loops = load_loops(args.loops_file) if args.loops_file else PILOT_LOOPS
    store = Store(settings.db_path)
    store.upsert_loops(loops)

    analyzer = Analyzer(store, loops, settings.detectors)
    notifier = Notifier(store, settings.notifications)
    pipeline = DataPipeline(settings, loops, analyzer, notifier, store=store)
    pipeline.start()

    print(f"[CLPM] source={settings.acquisition.source} db={settings.db_path}", flush=True)

    if args.duration or args.no_dashboard:
        duration = args.duration or 15
        try:
            time.sleep(duration)
        except KeyboardInterrupt:
            pass
        ps = pipeline.status()
        findings = store.list_findings(limit=100)
        print(f"[CLPM] collector={ps['collector']['message']} "
              f"samples={ps['collector']['count']} "
              f"engine={ps['engine']['message']} "
              f"cycles={ps['engine']['cycles']} findings={len(findings)}", flush=True)
        for f in findings[:10]:
            print(f"  - {f['tag']:9} {f['kind']:12} {f['severity']:7} {f['status']}",
                  flush=True)
        pipeline.stop()
        return

    app = create_app(settings, loops, store, pipeline)
    try:
        app.run(host=args.host, port=args.port, debug=False)
    finally:
        pipeline.stop()


if __name__ == "__main__":
    main()
