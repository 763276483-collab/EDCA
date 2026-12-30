"""Synthetic cold reads, bounded waiters, invalidation and verified catch-up."""
import threading
import time
import unittest
from unittest.mock import patch

from core import memory_index
from core.db import DesktopDB, LockBudgetExceeded
from core.retrieval_service import RetrievalAndMemoryService


class TestMemoryIndexDeadlines(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_memory("personal", "样本", "本地测试标记银霜罗盘")
        self.manager = memory_index.MemoryIndexManager()

    def test_release_raw_vectors_as_the_snapshot_is_built(self):
        import gc
        import weakref

        self.db.create_memory("personal", "第二条", "测试另一个来源")
        fetch = self.db.list_memories_for_index_rows
        parse = memory_index._parse_and_normalize_vector
        released = []
        refs = []

        class RawJSON(str):
            pass

        def load(*args, **kwargs):
            raw = []
            for r in fetch(*args, **kwargs):
                payload = RawJSON("[0.6,0.8]")
                refs.append(weakref.ref(payload))
                raw.append(r[:15] + (payload, "unit") + r[17:])
            return raw

        def inspect(payload):
            if payload is refs[-1]():
                gc.collect()
                released.append(refs[0]() is None)
            return parse(payload)

        with patch.object(self.db, "list_memories_for_index_rows", new=load), \
             patch.object(memory_index, "_parse_and_normalize_vector", new=inspect):
            snap = self.manager.get_snapshot(self.db, "personal")
        self.assertEqual(len(snap.entries), 2)
        self.assertEqual(released, [True])
        # Consumers supplying shared fixtures retain ownership of their rows.
        shared = fetch(space_id="personal")
        original = tuple(shared)
        with patch.object(self.db, "list_memories_for_index_rows", return_value=shared):
            other = memory_index.MemoryIndexManager().get_snapshot(self.db, "personal")
        self.assertEqual(len(other.entries), 2)
        self.assertEqual(tuple(shared), original)

    def test_sql_can_finish_behind_timed_out_readers_and_never_yield_partial_results(self):
        self.db.create_space("测试区", space_id="second")
        self.db.create_memory("second", "样本二", "银霜罗盘第二条")
        self.manager.get_snapshot(self.db, "personal")
        service = RetrievalAndMemoryService(self.db, memory_index=self.manager)
        started, release = threading.Event(), threading.Event()
        read = self.db.list_memories_for_index_rows

        def wait_then_read(*args, **kwargs):
            started.set()
            if not release.wait(2):
                raise RuntimeError("caller waited on all rows")
            return read(*args, **kwargs)

        with patch.object(self.db, "list_memories_for_index_rows", side_effect=wait_then_read) as spy:
            try:
                for _ in range(2):
                    tick = time.perf_counter()
                    r = service.retrieve_k2_pack("银霜罗盘", ["personal", "second"],
                                                explicit_search=True, remaining_budget_ms=90)
                    self.assertLess(time.perf_counter() - tick, .55)
                    self.assertEqual(r["status"], "timeout_busy")
                    self.assertEqual((r["items"], r["records_text"], r["sent_count"]), ([], "", 0))
                    self.assertTrue(started.wait(1))
            finally:
                release.set()
            done = self.manager.get_snapshot(self.db, "second", deadline=time.perf_counter() + 2)
            self.assertEqual(done.total_count, 1)
            self.assertEqual(spy.call_count, 1)

    def test_one_exact_dirty_set_can_finish_cold_build_without_full_restart(self):
        build = memory_index._build_snapshot_from_rows
        added = []

        def insert_once(**kw):
            if not added:
                added.append(self.db.create_memory("personal", "新样本", "新增任务")["memory_id"])
            return build(**kw)

        with patch.object(memory_index, "_build_snapshot_from_rows", side_effect=insert_once) as spy:
            snap = self.manager.get_snapshot(self.db, "personal", deadline=time.perf_counter() + 2)
            self.assertEqual(snap.total_count, 2)
            self.assertIn(added[0], snap.entry_index_by_id)
            self.assertEqual(spy.call_count, 1)

    def test_invalidated_job_cannot_repopulate_snapshot(self):
        build = memory_index._build_snapshot_from_rows

        def invalidate(**kw):
            self.manager.invalidate_space(self.db, "personal")
            return build(**kw)

        with patch.object(memory_index, "_build_snapshot_from_rows", side_effect=invalidate):
            with self.assertRaises(LockBudgetExceeded):
                self.manager.get_snapshot(self.db, "personal", deadline=time.perf_counter() + 2)
        self.assertEqual(self.manager.stats()["snapshot_count"], 0)
        self.assertEqual(self.manager.get_snapshot(self.db, "personal").total_count, 1)

    def test_open_transaction_or_untracked_sql_is_not_an_incremental_base(self):
        build = memory_index._build_snapshot_from_rows
        attempts = []

        def update_once(**kw):
            if not attempts:
                with self.db.conn:
                    self.db.conn.execute("UPDATE memories SET summary='新正文'")
            attempts.append(1)
            return build(**kw)

        with patch.object(memory_index, "_build_snapshot_from_rows", side_effect=update_once):
            snap = self.manager.get_snapshot(self.db, "personal", deadline=time.perf_counter() + 2)
            self.assertEqual(snap.entries[0].summary, "新正文")
            self.assertEqual(len(attempts), 2)
        self.db.conn.execute("UPDATE memories SET summary='未提交'")
        self.assertIsNone(self.manager.get_snapshot(self.db, "personal"))
        self.db.conn.rollback()
        self.assertEqual(self.manager.get_snapshot(self.db, "personal").entries[0].summary, "新正文")
