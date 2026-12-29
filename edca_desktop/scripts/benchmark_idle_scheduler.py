"""Measure the idle recovery loop against an empty, temporary SQLite database.

Run `python scripts/benchmark_idle_scheduler.py --seconds 300` in edca_desktop.
To compare revisions, copy the same script into each revision's scripts folder.
Process CPU time can be coarse on Windows. Queue SQL counts include the initial
scan and may differ by one at a timeout boundary. No daemon or models are started.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.retrieval_service import RetrievalAndMemoryService, SharedBGEHolder, SharedUIEHolder


def benchmark(seconds: float) -> dict:
    with tempfile.TemporaryDirectory(prefix="edca-idle-") as directory, closing(
        DesktopDB(Path(directory) / "idle.db")
    ) as db:
        # Bypass production startup, device pairing, network listeners and preload.
        app = EDCACoreApp.__new__(EDCACoreApp)
        app.main_db = db
        app._recovery_stop = threading.Event()
        app._recovery_wake = threading.Event()
        app._recovery_thread = None
        app.bge_holder, app.uie_holder = SharedBGEHolder(), SharedUIEHolder()
        app.mobile_chat = SimpleNamespace(cleanup=lambda: None)
        app.service = lambda db_override: RetrievalAndMemoryService(
            db_override, app.bge_holder, app.uie_holder
        )

        total = queue = 0

        def trace(sql: str) -> None:
            nonlocal total, queue
            total += 1
            sql = sql.lower()
            if "from enrichment_tasks" in sql or "from extraction_tasks" in sql:
                queue += 1

        db.conn.set_trace_callback(trace)
        started = time.monotonic()
        cpu = time.process_time()
        app._start_recovery_scheduler()
        try:
            time.sleep(seconds)
            if not app._recovery_thread.is_alive():
                raise RuntimeError("Recovery loop stopped before measurement completed")
        finally:
            app._stop_recovery_scheduler()
        elapsed = time.monotonic() - started
        return {
            "elapsed_seconds": round(elapsed, 4),
            "process_cpu_seconds": round(time.process_time() - cpu, 6),
            "sql_statements": total,
            "queue_sql_statements": queue,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=300.0, help="Wall time (default 300)")
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error("--seconds must be a positive finite number")
    print(json.dumps(benchmark(args.seconds), indent=2))
