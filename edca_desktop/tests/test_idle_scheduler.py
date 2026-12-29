"""Isolated scheduler checks with real SQLite queues and no model downloads."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB, TZ8
from core.retrieval_service import RetrievalAndMemoryService, SharedBGEHolder, SharedUIEHolder
from edca_m12.models_adapter import MockBGEAdapter


class ProbeEvent(threading.Event):
    def __init__(self):
        super().__init__()
        self.idle = threading.Event()
        self.scheduled = threading.Event()

    def wait(self, timeout=None):
        if timeout and timeout >= 30:
            self.idle.set()
        elif timeout and timeout > 0.1:
            self.scheduled.set()
        return super().wait(timeout)


class TestIdleScheduler(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        app = self.app = EDCACoreApp.__new__(EDCACoreApp)
        db = self.db = app.main_db = DesktopDB(Path(self.temp.name) / "main.db")
        self.addCleanup(db.close)
        app._recovery_stop = threading.Event()
        app._recovery_wake = self.wake = ProbeEvent()
        app._recovery_thread = None
        app.mobile_chat = SimpleNamespace(cleanup=Mock())
        app.bge_holder, app.uie_holder = SharedBGEHolder(), SharedUIEHolder()
        app.bge_holder.add_ready_listener(self.wake.set)
        app.uie_holder.add_ready_listener(self.wake.set)
        # Drop the fast-path enrichment job to exercise durable recovery.
        self.service = RetrievalAndMemoryService(
            db, app.bge_holder, app.uie_holder,
            enrichment_worker=SimpleNamespace(enqueue=lambda job: False),
        )
        app.service = Mock(return_value=self.service)
        db.upsert_connection("c", "claude_code", "test", allowed_spaces=["personal"])
        self.addCleanup(app._stop_recovery_scheduler)

    def start(self):
        self.app._start_recovery_scheduler()
        self.assertTrue(self.wake.idle.wait(2), "scheduler never reached idle")

    def queue_extraction(self, key="t"):
        row, created, _ = self.db.insert_message_idempotent(
            "c", "claude_code", "s", "personal", key, "user",
            "我们决定把待恢复的项目名称设为青松。", task_spec={"extract_required": True})
        self.assertTrue(created)
        return row["message_id"]

    def queue_enrichment(self):
        self.app.bge_holder.status = "loading"
        result = self.service.ingest_turn_event(
            "c", "claude_code", "s", "personal", "turn", "user",
            "我们决定把待补全的项目名称设为青松。", defer_enrichment=True)
        self.assertTrue(result.get("memory_created"), result)
        return result["memory_created"]

    def make_ready(self):
        self.app.bge_holder.adapter = MockBGEAdapter(dim=32)
        self.app.bge_holder.status = "ready"
        self.app.bge_holder._notify_ready()

    def wait_status(self, getter, key, expected, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if getter(key)["status"] == expected:
                return
            time.sleep(.01)
        self.assertEqual(getter(key)["status"], expected)

    def test_five_idle_minutes_one_deadline_statement_per_minute_no_recovery(self):
        # Advance the event's timeout clock deterministically. Real SQL, no wall-clock sleep.
        clock = [0.0]
        queries = []
        self.db.conn.set_trace_callback(queries.append)

        def advance(timeout):
            clock[0] += timeout
            if clock[0] >= 300 or len(queries) > 10:
                self.app._recovery_stop.set()
            return False

        with patch.object(self.wake, "wait", side_effect=advance), patch(
                "core.daemon.time", SimpleNamespace(monotonic=lambda: clock[0])):
            self.app._start_recovery_scheduler()
            thread = self.app._recovery_thread
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(clock[0], 300)
        self.assertEqual(len(queries), 5)
        self.assertEqual(self.app.mobile_chat.cleanup.call_count, 5)
        self.app.service.assert_not_called()

    def test_insert_wakes_idle_worker_and_no_early_commit_in_outer_transaction(self):
        self.start()
        with self.db._lock:
            self.db.conn.execute("BEGIN IMMEDIATE")
            mid = self.queue_extraction()
        self.assertTrue(self.wake.scheduled.wait(1))
        with self.db._lock:
            self.assertTrue(self.db.conn.in_transaction)
            self.assertEqual(self.db.get_extraction_task(mid)["status"], "pending")
            self.db.conn.commit()
        self.wait_status(self.db.get_extraction_task, mid, "completed")
        self.assertEqual(self.db.get_extraction_task(mid)["attempt_count"], 1)

    def test_retry_scheduled_during_snapshot_cannot_lose_wake(self):
        snapshot = threading.Event()
        resume = threading.Event()
        original = self.db.next_recovery_delays

        def delayed(**kwargs):
            result = original(**kwargs)
            if not snapshot.is_set():
                snapshot.set()
                resume.wait(2)
            return result

        with patch.object(self.db, "next_recovery_delays", side_effect=delayed):
            self.app._start_recovery_scheduler()
            self.assertTrue(snapshot.wait(2))
            mid = self.queue_extraction()
            self.assertTrue(self.db.claim_extraction_task(mid, "caller", lease_seconds=30))
            self.assertEqual(self.db.mark_extraction_task_retry(mid, "caller", "busy", backoff_seconds=1.4), "retry_wait")
            deadline = datetime.fromisoformat(self.db.get_extraction_task(mid)["next_retry_at"])
            resume.set()
            self.assertTrue(self.wake.scheduled.wait(2))
            self.wait_status(self.db.get_extraction_task, mid, "completed", 3)
            self.assertGreaterEqual(datetime.now(TZ8), deadline)
            self.assertEqual(self.db.get_extraction_task(mid)["attempt_count"], 2)

    def test_model_ready_wakes_dormant_enrichment(self):
        mid = self.queue_enrichment()
        self.start()
        self.assertEqual(self.db.get_enrichment_task(mid)["attempt_count"], 0)
        self.app.service.assert_not_called()
        self.make_ready()
        self.wait_status(self.db.get_enrichment_task, mid, "completed")
        self.assertTrue(self.db.get_memory(mid)["has_vector"])

    def test_earlier_retry_interrupts_existing_lease_deadline(self):
        mid = self.queue_enrichment()
        self.make_ready()
        claim = self.db.claim_enrichment_task(
            mid, "worker", bge_ready=True, uie_ready=False, lease_seconds=45)
        self.assertEqual(claim[0], "claimed")
        self.start()
        self.assertTrue(self.db.defer_enrichment_lease_db_busy(mid, "worker", backoff_seconds=.3))
        expiry = datetime.fromisoformat(self.db.get_enrichment_task(mid)["next_retry_at"])
        self.assertTrue(self.wake.scheduled.wait(2))
        self.wait_status(self.db.get_enrichment_task, mid, "completed")
        self.assertGreaterEqual(datetime.now(TZ8), expiry)
        self.assertEqual(self.db.get_enrichment_task(mid)["attempt_count"], 1)

    def test_unavailable_model_does_not_hide_runnable_work_after_first_batch(self):
        self.app.uie_holder.status = "loading"
        blocked = []
        for index in range(17):
            result = self.service.ingest_turn_event(
                "c", "claude_code", "s", "personal", f"turn_{index}", "user",
                f"我们决定选用第 {index} 种测试材料。", defer_enrichment=True)
            self.assertTrue(result["memory_created"])
            blocked.append(result["memory_created"])
        self.app.uie_holder.status = "unloaded"
        runnable = self.queue_enrichment()
        self.start()
        self.make_ready()
        self.wait_status(self.db.get_enrichment_task, runnable, "completed")
        for key in blocked:
            self.assertEqual(self.db.get_enrichment_task(key)["attempt_count"], 0)
        self.assertEqual(self.db.next_recovery_delays(bge_ready=True, uie_ready=False), (None, None))

    def test_expired_final_lease_cleanup_even_without_models(self):
        mid = self.queue_enrichment()
        expired = (datetime.now(TZ8) - timedelta(seconds=2)).isoformat(timespec="milliseconds")
        self.db.conn.execute("UPDATE enrichment_tasks SET status='leased', attempt_count=max_attempts, "
                             "lease_owner='worker', lease_until=? WHERE memory_id=?", (expired, mid))
        self.db.conn.commit()
        self.app._start_recovery_scheduler()
        self.wait_status(self.db.get_enrichment_task, mid, "failed")

    def test_stopping_interrupts_sleep_and_detaches_db_events(self):
        self.start()
        thread = self.app._recovery_thread
        self.app._stop_recovery_scheduler()
        self.assertFalse(thread.is_alive())
        self.wake.clear()
        self.queue_extraction()
        self.assertFalse(self.wake.is_set())


if __name__ == "__main__":
    unittest.main()
