"""Regression test for a host denial during local mirror delivery."""
import threading
import unittest
from unittest.mock import patch

from core.db import DesktopDB
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService


class TestMemoryGuardDelivery(unittest.TestCase):
    def test_known_host_denial_prevents_commit_and_does_not_poison_next_request(self):
        for indexed in (True, False):
            for phase in ("verify", "write"):
                with self.subTest(indexed=indexed, phase=phase):
                    self._run_case(indexed, phase)

    def _run_case(self, indexed, phase):
        db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        db.upsert_connection("mock", "codex", "local", "1", "connected", True, ["personal"])
        db.create_memory("personal", "演示", "演示项目代号银霜罗盘")
        manager = MemoryIndexManager() if indexed else None
        service = RetrievalAndMemoryService(db, memory_index=manager)
        denied = threading.Event()
        db.failover_blocked = denied.is_set
        verify = db.verify_and_record_deliveries

        def run():
            return service.retrieve_k2_pack("银霜罗盘", ["personal"], connection_id="mock",
                                            explicit_search=True, record_delivery=True)

        def guarded(**kwargs):
            if phase == "verify":
                denied.set()
            return verify(**kwargs)

        def trace(sql):
            if phase == "write" and sql.lstrip().upper().startswith("INSERT INTO MEMORY_DELIVERIES"):
                denied.set()

        with patch.object(db, "verify_and_record_deliveries", side_effect=guarded):
            db.conn.set_trace_callback(trace)
            try:
                result = run()
            finally:
                db.conn.set_trace_callback(None)

        self.assertTrue(denied.is_set())
        self.assertEqual(result["status"], "offline_memory_unavailable")
        self.assertFalse(result["items"])
        self.assertFalse(result["delivery_recorded"])
        self.assertFalse(db.conn.in_transaction)
        self.assertIsNone(db.conn.execute("SELECT 1 FROM memory_deliveries LIMIT 1").fetchone())
        denied.clear()
        self.assertTrue(run()["delivery_recorded"])
        self.assertEqual(db.conn.execute("SELECT count(*) FROM memory_deliveries").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
