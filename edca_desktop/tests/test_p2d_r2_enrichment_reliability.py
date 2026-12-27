"""Comprehensive isolated regression tests for EDCA 2D Batch 2:
Persistent enrichment tasks, bounded scheduling & retry, leases, stop/restart recovery,
partial UIE/BGE success, model-not-ready/db-busy deferral, content-free stats,
pre-model & commit auth re-verification, fail-closed corrupt permissions, cross-DB guard,
and bounded terminal cleanup.

Strictly uses synthetic data, temporary databases under sandbox/, and mock models.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
RELEASE_ROOT = ROOT.parent
for _p in (ROOT, RELEASE_ROOT / "edca_v08_m1_3", RELEASE_ROOT / "edca_v08_m1_2", RELEASE_ROOT / "edca_v08"):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from core.daemon import run_daemon_server
from core.db import DesktopDB, TZ8
from core.retrieval_service import (
    AsyncEnrichmentWorker,
    RetrievalAndMemoryService,
    SharedBGEHolder,
    SharedUIEHolder,
)
from edca_m12.models_adapter import MockBGEAdapter


def _sandbox_root() -> Path:
    env_dir = os.environ.get("EDCA_DATA_DIR")
    p = Path(env_dir) if env_dir else (ROOT / "sandbox")
    p.mkdir(parents=True, exist_ok=True)
    return p


class _ControllableBGE(MockBGEAdapter):
    def __init__(self, dim: int = 64, *, fail_times: int = 0, always_fail: bool = False) -> None:
        super().__init__(dim=dim)
        self._lock = threading.Lock()
        self.fail_times = fail_times
        self.always_fail = always_fail
        self.calls: List[str] = []
        self.gate_started: Optional[threading.Event] = None
        self.gate_release: Optional[threading.Event] = None
        self.gate_once = True
        self._gate_tripped = False
        self.vector_scale = 1.0

    def set_gate(self, *, once: bool = True) -> Tuple[threading.Event, threading.Event]:
        st, rel = threading.Event(), threading.Event()
        with self._lock:
            self.gate_started = st
            self.gate_release = rel
            self.gate_once = once
            self._gate_tripped = False
        return st, rel

    def release_gate(self) -> None:
        with self._lock:
            if self.gate_release is not None:
                self.gate_release.set()

    def encode_memories(self, texts: List[str]):
        joined = " ".join(texts)
        should_wait = False
        with self._lock:
            self.calls.append(joined)
            call_no = len(self.calls)
            if self.gate_started is not None and self.gate_release is not None:
                if (not self.gate_once) or (not self._gate_tripped):
                    self._gate_tripped = True
                    should_wait = True
            st = self.gate_started
            rel = self.gate_release
            fail_now = self.always_fail or (call_no <= self.fail_times)
            scale = self.vector_scale
        if should_wait and st is not None and rel is not None:
            st.set()
            if not rel.wait(10.0):
                raise TimeoutError("ControllableBGE timed out waiting for release")
        if fail_now:
            raise ValueError("synthetic_bge_failure")
        vecs, meta = super().encode_memories(texts)
        if scale != 1.0:
            vecs = [[float(x) * scale for x in v] for v in vecs]
        return vecs, meta


class _ControllableUIE(SharedUIEHolder):
    def __init__(self, *, fail_times: int = 0, always_fail: bool = False, tag: str = "星海观测台") -> None:
        super().__init__()
        self.status = "ready"
        self.model_dir = "synthetic_mock_uie"
        self._lock2 = threading.Lock()
        self.fail_times = fail_times
        self.always_fail = always_fail
        self.tag = tag
        self.calls: List[str] = []

    def extract_write_entities(self, text: str) -> List[Dict[str, Any]]:
        with self._lock2:
            self.calls.append(text)
            call_no = len(self.calls)
            fail_now = self.always_fail or (call_no <= self.fail_times)
            self.write_calls += 1
        if fail_now:
            raise RuntimeError("synthetic_uie_failure")
        return [{"type": "地点", "text": self.tag, "start": 0, "end": len(self.tag)}]


class TestP2DR2EnrichmentReliability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="p2d_r2_rel_", dir=str(_sandbox_root()))
        self.db_path = Path(self._tmp) / "test.sqlite3"

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _make_holders(
        self,
        *,
        bge_model: Optional[_ControllableBGE] = None,
        uie_holder: Optional[SharedUIEHolder] = None,
        bge_status: str = "ready",
    ) -> Tuple[SharedBGEHolder, SharedUIEHolder]:
        bge = SharedBGEHolder()
        bge.adapter = bge_model if bge_model is not None else _ControllableBGE(dim=64)
        bge.status = bge_status
        bge.model_dir = "dryrun_mock_bge"
        uie = uie_holder if uie_holder is not None else SharedUIEHolder()
        return bge, uie

    def test_01_queue_full_260_recovers_to_260_and_stores_no_text(self) -> None:
        # 1a: In-process queue overflow (maxsize=256, 260 items) + live overflow drain -> 260/260
        db = DesktopDB(self.db_path)
        bge_m = _ControllableBGE(dim=64)
        st, rel = bge_m.set_gate(once=True)
        bge, uie = self._make_holders(bge_model=bge_m)
        worker = AsyncEnrichmentWorker(bge, uie, maxsize=256)
        try:
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)
            mids: List[str] = []
            for i in range(260):
                res = svc.ingest_turn_event(
                    "c1", "claude_code", f"s{i}", "personal", f"tk_{i}", "user",
                    f"我们决定把星海观测台第{i}号节点纳入持久化异步补全测试。",
                    defer_enrichment=True,
                )
                self.assertTrue(res["accepted"] and res["memory_created"], res)
                mids.append(res["memory_created"])
                if i == 0:
                    self.assertTrue(st.wait(3.0))

            # Verify lightweight schema has NO text/summary/vector/keywords columns
            cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(enrichment_tasks)").fetchall()}
            for forbidden in ("text", "verbatim_quote", "summary", "vector_json", "keywords_json", "entities_json"):
                self.assertNotIn(forbidden, cols)

            # Verify overflow recorded without burning retries
            w_stats_mid = worker.stats()
            self.assertGreaterEqual(w_stats_mid["queue_full_fallbacks"], 3, w_stats_mid)
            overflow_attempts = db.conn.execute(
                "SELECT MAX(attempt_count) FROM enrichment_tasks WHERE status = 'pending'"
            ).fetchone()[0]
            self.assertEqual(overflow_attempts, 0)

            rel.set()
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                done_cnt = db.conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL"
                ).fetchone()[0]
                if done_cnt >= 260:
                    break
                time.sleep(0.02)
            worker.stop(timeout=3.0)

            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 260)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0], 260)
            tstats = db.get_enrichment_task_stats()
            self.assertEqual(tstats["by_status"].get("completed", 0), 260)
            self.assertEqual(tstats["by_status"].get("failed", 0), 0)
            self.assertEqual(worker.stats()["succeeded"], 260)
        finally:
            rel.set()
            worker.stop(timeout=2.0)
            db.close()

        # 1b: Queue full (260 items) + stop immediately after burst + reopen DB + recovery -> 260/260
        db2_path = Path(self._tmp) / "full_restart.sqlite3"
        db2 = DesktopDB(db2_path)
        bge_m2 = _ControllableBGE(dim=64)
        st2, rel2 = bge_m2.set_gate(once=True)
        bge2, uie2 = self._make_holders(bge_model=bge_m2)
        worker2 = AsyncEnrichmentWorker(bge2, uie2, maxsize=256)
        try:
            db2.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            svc2 = RetrievalAndMemoryService(db2, bge_holder=bge2, uie_holder=uie2, enrichment_worker=worker2)
            for i in range(260):
                res = svc2.ingest_turn_event(
                    "c1", "claude_code", f"sr{i}", "personal", f"tkr_{i}", "user",
                    f"我们决定把重启恢复队列满样本第{i}号写入星海观测台。",
                    defer_enrichment=True,
                )
                self.assertTrue(res["accepted"] and res["memory_created"])
                if i == 0:
                    self.assertTrue(st2.wait(3.0))
            self.assertGreaterEqual(worker2.stats()["queue_full_fallbacks"], 3)
            th = worker2._thread
            worker2.stop(timeout=0.02)
            rel2.set()
            if th is not None:
                th.join(timeout=3.0)
                self.assertFalse(th.is_alive())
        finally:
            rel2.set()
            worker2.stop(timeout=2.0)
            db2.close()

        # Reopen fresh DB and recover all remaining tasks to 260/260
        db2_re = DesktopDB(db2_path)
        try:
            bge_r, uie_r = self._make_holders()
            svc_r = RetrievalAndMemoryService(db2_re, bge_holder=bge_r, uie_holder=uie_r)
            rec = svc_r.recover_pending_enrichment_tasks(limit=32, max_batches=20)
            self.assertEqual(db2_re.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 260)
            self.assertEqual(db2_re.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0], 260)
            self.assertEqual(db2_re.get_enrichment_task_stats()["by_status"].get("completed", 0), 260)
            self.assertEqual(rec["failed"], 0)
            pack = svc_r.retrieve_k2_pack("重启恢复队列满样本第259号", ["personal"], explicit_search=True, record_delivery=False)
            self.assertTrue(pack["items"])
        finally:
            db2_re.close()

    def test_02_stop_mid_flight_no_post_close_write_and_restart_recovers_8_of_8(self) -> None:
        db = DesktopDB(self.db_path)
        bge_m = _ControllableBGE(dim=64)
        st, rel = bge_m.set_gate(once=True)
        bge, uie = self._make_holders(bge_model=bge_m)
        worker = AsyncEnrichmentWorker(bge, uie)
        try:
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)
            for i in range(8):
                res = svc.ingest_turn_event(
                    "c1", "claude_code", f"s{i}", "personal", f"tk_{i}", "user",
                    f"我们决定把停机恢复节点{i}号保存在星海观测台。",
                    defer_enrichment=True,
                )
                self.assertTrue(res["accepted"] and res["memory_created"])
                if i == 0:
                    self.assertTrue(st.wait(3.0))

            th = worker._thread
            worker.stop(timeout=0.02)
            # Close DB BEFORE releasing old stuck model thread!
            db.close()
            rel.set()
            if th is not None:
                th.join(timeout=3.0)
                self.assertFalse(th.is_alive())
            # Old thread must not have recorded any post-stop write
            self.assertEqual(worker.stats()["succeeded"], 0)
        finally:
            rel.set()
            worker.stop(timeout=1.0)
            if not db.is_closed():
                db.close()

        # Reopen fresh DB and recover immediately -> 8/8 vectors, 8/8 messages
        db_re = DesktopDB(self.db_path)
        try:
            bge_r, uie_r = self._make_holders()
            svc_r = RetrievalAndMemoryService(db_re, bge_holder=bge_r, uie_holder=uie_r)
            rec = svc_r.recover_pending_enrichment_tasks(limit=16, max_batches=10)
            self.assertEqual(rec["succeeded"], 8)
            self.assertEqual(rec["failed"], 0)
            self.assertEqual(db_re.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 8)
            self.assertEqual(db_re.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0], 8)
            self.assertEqual(db_re.get_enrichment_task_stats()["by_status"].get("completed", 0), 8)
            # Verify clean stop did not burn attempts
            max_att = db_re.conn.execute("SELECT MAX(attempt_count) FROM enrichment_tasks").fetchone()[0]
            self.assertEqual(max_att, 1)
            pack = svc_r.retrieve_k2_pack("停机恢复节点7号", ["personal"], explicit_search=True, record_delivery=False)
            self.assertTrue(pack["items"])
        finally:
            db_re.close()

    def test_03_transient_model_error_recovers_with_bounded_backoff(self) -> None:
        db = DesktopDB(self.db_path)
        bge_m = _ControllableBGE(dim=64, fail_times=2)
        bge, uie = self._make_holders(bge_model=bge_m)
        worker = AsyncEnrichmentWorker(bge, uie, backoff_base_seconds=0.01)
        try:
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)
            txt = "我们决定在短暂模型异常后通过有限退避自动恢复向量。"
            res = svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt, defer_enrichment=True)
            mid = res["memory_created"]
            deadline = time.monotonic() + 3.0
            while worker.completed < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            worker.stop(timeout=2.0)

            # After attempt 1 failure: retry_wait, 0 succeeded, no vector
            t1 = db.get_enrichment_task(mid)
            self.assertEqual(t1["status"], "retry_wait")
            self.assertEqual(t1["attempt_count"], 1)
            self.assertEqual(t1["last_reason_code"], "bge_ValueError")
            self.assertFalse(db.get_memory(mid)["has_vector"])
            self.assertEqual(worker.stats()["succeeded"], 0)
            self.assertEqual(worker.stats()["retried"], 1)

            # Attempt 2 via recovery -> still fails, retry_wait attempt_count=2
            time.sleep(0.05)
            r2 = svc.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01)
            self.assertEqual(r2["retried"], 1)
            self.assertEqual(r2["succeeded"], 0)
            self.assertEqual(db.get_enrichment_task(mid)["attempt_count"], 2)
            self.assertFalse(db.get_memory(mid)["has_vector"])

            # Attempt 3 via recovery -> succeeds!
            time.sleep(0.05)
            r3 = svc.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01)
            self.assertEqual(r3["succeeded"], 1)
            self.assertEqual(r3["failed"], 0)
            self.assertTrue(db.get_memory(mid)["has_vector"])
            self.assertEqual(db.get_enrichment_task(mid)["status"], "completed")
            self.assertEqual(db.get_enrichment_task(mid)["attempt_count"], 3)
            self.assertEqual(db.conn.execute("SELECT text FROM messages WHERE message_id = ?", (res["message_id"],)).fetchone()[0], txt)
        finally:
            worker.stop(timeout=2.0)
            db.close()

    def test_04_persistent_failure_3_items_terminal_failed_and_content_free_stats(self) -> None:
        db = DesktopDB(self.db_path)
        bge_m = _ControllableBGE(dim=64, always_fail=True)
        bge, uie = self._make_holders(bge_model=bge_m)
        worker = AsyncEnrichmentWorker(bge, uie, backoff_base_seconds=0.01)
        secret_marker = "机密项目星海绝不进日志998877"
        try:
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)
            for i in range(3):
                res = svc.ingest_turn_event(
                    "c1", "claude_code", f"s{i}", "personal", f"tk_{i}", "user",
                    f"我们决定把{secret_marker}的第{i}号参数写入模型故障用例。",
                    defer_enrichment=True,
                )
                self.assertTrue(res["accepted"] and res["memory_created"])
            deadline = time.monotonic() + 3.0
            while worker.completed < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            worker.stop(timeout=2.0)

            # Drive remaining retries (attempt 2 and attempt 3)
            total_failed = 0
            total_succeeded = 0
            for _ in range(5):
                time.sleep(0.06)
                rec = svc.recover_pending_enrichment_tasks(limit=10, max_batches=5, backoff_base_seconds=0.01)
                total_failed += rec["failed"]
                total_succeeded += rec["succeeded"]
                if db.get_enrichment_task_stats()["by_status"].get("failed", 0) == 3:
                    break

            self.assertEqual(total_succeeded, 0)
            self.assertEqual(worker.stats()["succeeded"], 0)
            self.assertEqual(total_failed, 3)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 3)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0], 0)
            tstats = db.get_enrichment_task_stats()
            self.assertEqual(tstats["by_status"].get("failed", 0), 3)
            self.assertEqual(tstats["by_status"].get("completed", 0), 0)
            self.assertEqual(tstats["reason_counts"].get("bge_ValueError", 0), 3)

            # Bounded termination: another recovery pass scans 0 rows
            rec_after = svc.recover_pending_enrichment_tasks(limit=10, max_batches=5)
            self.assertEqual(rec_after["scanned"], 0)

            # Strict content-free verification
            blob = json.dumps({"worker": worker.stats(), "db": tstats}, ensure_ascii=False)
            self.assertNotIn(secret_marker, blob)
            self.assertNotIn("我们决定", blob)
        finally:
            worker.stop(timeout=2.0)
            db.close()

    def test_05_model_not_ready_no_retry_burn_no_busy_poll_and_recovers_when_ready(self) -> None:
        db = DesktopDB(self.db_path)
        bge = SharedBGEHolder()
        bge.status = "loading"
        bge.adapter = None
        uie = SharedUIEHolder()
        worker = AsyncEnrichmentWorker(bge, uie)
        try:
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)
            res = svc.ingest_turn_event(
                "c1", "claude_code", "s1", "personal", "t_load", "user",
                "我们决定在模型加载期间先落库记忆并登记持久化补全任务。",
                defer_enrichment=True,
            )
            mid = res["memory_created"]
            self.assertIsNotNone(mid)
            worker.stop(timeout=1.0)

            # Multiple recovery sweeps while BGE is still loading: 0 attempts burned, no busy poll!
            for _ in range(4):
                rec = svc.recover_pending_enrichment_tasks(limit=10, max_batches=2)
                self.assertEqual(rec["failed"], 0)
                self.assertEqual(rec["succeeded"], 0)
                self.assertGreaterEqual(rec["deferred_not_ready"], 1)
            t = db.get_enrichment_task(mid)
            self.assertEqual(t["status"], "pending")
            self.assertEqual(t["attempt_count"], 0)
            wake_sec = db.next_enrichment_wake_seconds(default_idle=1.5, max_sleep=5.0, bge_ready=False, uie_ready=False)
            self.assertGreaterEqual(wake_sec, 1.5)

            # Now BGE becomes ready -> immediate recovery succeeds with attempt_count=1
            bge.adapter = _ControllableBGE(dim=64)
            bge.status = "ready"
            wake_ready = db.next_enrichment_wake_seconds(default_idle=1.5, max_sleep=5.0, bge_ready=True, uie_ready=False)
            self.assertLessEqual(wake_ready, 0.1)
            rec_ok = svc.recover_pending_enrichment_tasks(limit=10, max_batches=2)
            self.assertEqual(rec_ok["succeeded"], 1)
            self.assertTrue(db.get_memory(mid)["has_vector"])
            self.assertEqual(db.get_enrichment_task(mid)["status"], "completed")
            self.assertEqual(db.get_enrichment_task(mid)["attempt_count"], 1)
        finally:
            worker.stop(timeout=1.0)
            db.close()

    def test_06_db_busy_does_not_exhaust_model_retries(self) -> None:
        db1 = DesktopDB(self.db_path)
        db2 = DesktopDB(self.db_path)
        bge, uie = self._make_holders()
        worker = AsyncEnrichmentWorker(bge, uie)
        try:
            db1.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            # Register task cleanly with worker stopped so recovery drives it
            worker.stop(timeout=1.0)
            svc1 = RetrievalAndMemoryService(db1, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)
            res = svc1.ingest_turn_event(
                "c1", "claude_code", "s1", "personal", "t_busy", "user",
                "我们决定在数据库忙时不消耗模型重试次数。",
                defer_enrichment=True,
            )
            mid = res["memory_created"]
            self.assertIsNotNone(mid)

            # Hold write lock on db2 while setting short busy_timeout on db1 -> claim hits db_busy 5 times (> max_attempts=3)
            db1.conn.execute("PRAGMA busy_timeout = 15")
            db2.conn.execute("BEGIN IMMEDIATE")
            db2.conn.execute("UPDATE settings SET updated_at = updated_at WHERE key = 'theme'")
            try:
                for _ in range(5):
                    rec_b = svc1.recover_pending_enrichment_tasks(limit=10, max_batches=1)
                    self.assertGreaterEqual(rec_b["deferred_db_busy"], 1)
                    self.assertEqual(rec_b["failed"], 0)
            finally:
                db2.conn.rollback()
                db1.conn.execute("PRAGMA busy_timeout = 5000")

            t_after_busy = db1.get_enrichment_task(mid)
            self.assertEqual(t_after_busy["status"], "pending")
            self.assertEqual(t_after_busy["attempt_count"], 0)

            # Also test db_busy during commit phase!
            # Release db2's write lock right after commit returns deferred_db_busy so
            # defer_enrichment_lease_db_busy restores attempt_count=0 without burning retries.
            bge_gate = _ControllableBGE(dim=64)
            st, rel = bge_gate.set_gate(once=True)
            bge.adapter = bge_gate
            commit_saw_busy = threading.Event()
            lock_released = threading.Event()
            orig_enrich = db1.enrich_memory_async_safe

            def _wrapped_commit(*args: Any, **kwargs: Any) -> bool:
                res_bool = orig_enrich(*args, **kwargs)
                ro = kwargs.get("result_out")
                if isinstance(ro, dict) and ro.get("outcome") == "deferred_db_busy":
                    commit_saw_busy.set()
                    lock_released.wait(timeout=3.0)
                return res_bool

            db1.enrich_memory_async_safe = _wrapped_commit  # type: ignore[method-assign]
            rec_res: Dict[str, Any] = {}

            def _run_rec() -> None:
                rec_res.update(svc1.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01))

            try:
                th = threading.Thread(target=_run_rec, daemon=True)
                th.start()
                self.assertTrue(st.wait(3.0))
                db1.conn.execute("PRAGMA busy_timeout = 20")
                db2.conn.execute("BEGIN IMMEDIATE")
                db2.conn.execute("UPDATE settings SET updated_at = updated_at WHERE key = 'theme'")
                rel.set()
                self.assertTrue(commit_saw_busy.wait(3.0))
                db2.conn.rollback()
                db1.conn.execute("PRAGMA busy_timeout = 5000")
                lock_released.set()
                th.join(timeout=3.0)
                self.assertFalse(th.is_alive())
            finally:
                db1.enrich_memory_async_safe = orig_enrich  # type: ignore[method-assign]
                lock_released.set()
                if db2.conn.in_transaction:
                    db2.conn.rollback()
                db1.conn.execute("PRAGMA busy_timeout = 5000")

            self.assertGreaterEqual(rec_res.get("deferred_db_busy", 0), 1)
            self.assertEqual(rec_res.get("failed", 0), 0)
            t_after_commit_busy = db1.get_enrichment_task(mid)
            self.assertEqual(t_after_commit_busy["status"], "retry_wait")
            self.assertEqual(t_after_commit_busy["attempt_count"], 0, "commit db_busy must not consume model retry attempts")
            self.assertEqual(t_after_commit_busy["last_reason_code"], "db_busy")

            # Reclaim cleanly once lock released -> succeeds on attempt 1!
            bge.adapter = _ControllableBGE(dim=64)
            time.sleep(0.05)
            rec_ok = svc1.recover_pending_enrichment_tasks(limit=10, max_batches=2, backoff_base_seconds=0.01)
            self.assertEqual(rec_ok["succeeded"], 1)
            self.assertTrue(db1.get_memory(mid)["has_vector"])
            self.assertEqual(db1.get_enrichment_task(mid)["status"], "completed")
            self.assertEqual(db1.get_enrichment_task(mid)["attempt_count"], 1)
        finally:
            if db2.conn.in_transaction:
                db2.conn.rollback()
            db2.close()
            db1.close()

    def test_07_partial_success_uie_bge_and_preserve_user_confirmed_and_noop(self) -> None:
        db = DesktopDB(self.db_path)
        try:
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])

            # 7a: UIE succeeds on attempt 1, BGE fails attempt 1; user confirms tags before attempt 2; BGE succeeds attempt 2
            bge_m1 = _ControllableBGE(dim=64, fail_times=1)
            uie_1 = _ControllableUIE(fail_times=0, tag="星海观测台")
            bge1, _ = self._make_holders(bge_model=bge_m1, uie_holder=uie_1)
            w1 = AsyncEnrichmentWorker(bge1, uie_1, backoff_base_seconds=0.01)
            w1.stop(timeout=1.0)
            svc1 = RetrievalAndMemoryService(db, bge_holder=bge1, uie_holder=uie_1, enrichment_worker=w1)

            r1 = svc1.ingest_turn_event(
                "c1", "claude_code", "s1", "personal", "t_p1", "user",
                "我们决定把星海观测台作为部分成功测试样本一。",
                defer_enrichment=True,
            )
            mid1 = r1["memory_created"]
            rec1 = svc1.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01)
            self.assertEqual(rec1["partial_succeeded"], 1)
            self.assertEqual(rec1["retried"], 1)
            m1_mid = db.get_memory(mid1)
            self.assertFalse(m1_mid["has_vector"])
            self.assertIn("星海观测台", m1_mid["entities"])
            self.assertEqual(m1_mid["curation_status"], "local_auto")
            t1_mid = db.get_enrichment_task(mid1)
            self.assertEqual(t1_mid["uie_done"], 1)
            self.assertEqual(t1_mid["bge_done"], 0)
            self.assertEqual(t1_mid["status"], "retry_wait")

            # User confirms tags before BGE retry
            db.update_memory_metadata(mid1, keywords=["人工确认标签"], entities=["人工确认实体"], curation_status="user_confirmed")
            uie_calls_before = len(uie_1.calls)
            time.sleep(0.05)
            rec2 = svc1.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01)
            self.assertEqual(rec2["succeeded"], 1)
            self.assertEqual(len(uie_1.calls), uie_calls_before, "UIE must not re-run after uie_done=1")
            m1_fin = db.get_memory(mid1)
            self.assertTrue(m1_fin["has_vector"])
            self.assertEqual(m1_fin["keywords"], ["人工确认标签"])
            self.assertEqual(m1_fin["entities"], ["人工确认实体"])
            self.assertEqual(m1_fin["curation_status"], "user_confirmed")
            self.assertEqual(db.get_enrichment_task(mid1)["status"], "completed")

            # 7b: BGE succeeds on attempt 1, UIE fails attempt 1; UIE succeeds attempt 2 without re-running BGE
            bge_m2 = _ControllableBGE(dim=64, fail_times=0)
            uie_2 = _ControllableUIE(fail_times=1, tag="极光实验室")
            bge2, _ = self._make_holders(bge_model=bge_m2, uie_holder=uie_2)
            w2 = AsyncEnrichmentWorker(bge2, uie_2, backoff_base_seconds=0.01)
            w2.stop(timeout=1.0)
            svc2 = RetrievalAndMemoryService(db, bge_holder=bge2, uie_holder=uie_2, enrichment_worker=w2)
            r2 = svc2.ingest_turn_event(
                "c1", "claude_code", "s2", "personal", "t_p2", "user",
                "我们决定把极光实验室作为部分成功测试样本二。",
                defer_enrichment=True,
            )
            mid2 = r2["memory_created"]
            rec_b1 = svc2.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01)
            self.assertEqual(rec_b1["partial_succeeded"], 1)
            self.assertTrue(db.get_memory(mid2)["has_vector"])
            self.assertEqual(db.get_enrichment_task(mid2)["bge_done"], 1)
            self.assertEqual(db.get_enrichment_task(mid2)["uie_done"], 0)
            self.assertEqual(db.get_enrichment_task(mid2)["last_reason_code"], "uie_RuntimeError")

            bge_calls_before = len(bge_m2.calls)
            time.sleep(0.05)
            rec_b2 = svc2.recover_pending_enrichment_tasks(limit=10, max_batches=1, backoff_base_seconds=0.01)
            self.assertEqual(rec_b2["succeeded"], 1)
            self.assertEqual(len(bge_m2.calls), bge_calls_before, "BGE must not re-run after bge_done=1")
            m2_fin = db.get_memory(mid2)
            self.assertTrue(m2_fin["has_vector"])
            self.assertIn("极光实验室", m2_fin["entities"])
            self.assertEqual(m2_fin["curation_status"], "local_auto")
            self.assertEqual(db.get_enrichment_task(mid2)["status"], "completed")

            # 7c: No-op when memory already has vector & user_confirmed before recovery runs
            r3 = svc2.ingest_turn_event(
                "c1", "claude_code", "s3", "personal", "t_p3", "user",
                "我们决定验证无需写入场景不误计为成功。",
                defer_enrichment=True,
            )
            mid3 = r3["memory_created"]
            db.update_memory_metadata(mid3, keywords=["已确认"], entities=["已确认"], curation_status="user_confirmed", vector=[0.5] * 64, vector_model="manual")
            rec_noop = svc2.recover_pending_enrichment_tasks(limit=10, max_batches=1)
            self.assertEqual(rec_noop["skipped_noop"], 1)
            self.assertEqual(rec_noop["succeeded"], 0)
            self.assertEqual(db.get_enrichment_task(mid3)["status"], "completed")
            self.assertEqual(db.get_enrichment_task(mid3)["last_reason_code"], "noop_already_satisfied")
        finally:
            db.close()

    def test_08_dual_recoverers_mutual_exclusion_and_stale_lease_rejection(self) -> None:
        db_a = DesktopDB(self.db_path)
        db_b = DesktopDB(self.db_path)
        try:
            db_a.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            bge_seed, uie_seed = self._make_holders()
            w_stopped = AsyncEnrichmentWorker(bge_seed, uie_seed)
            w_stopped.stop(timeout=1.0)
            svc_seed = RetrievalAndMemoryService(db_a, bge_holder=bge_seed, uie_holder=uie_seed, enrichment_worker=w_stopped)

            # 8a: 20 pending tasks raced concurrently by two independent DB connections / recoverers
            for i in range(20):
                res = svc_seed.ingest_turn_event(
                    "c1", "claude_code", f"sd{i}", "personal", f"tkd_{i}", "user",
                    f"我们决定把双恢复者互斥样本第{i}号提交给并发恢复测试。",
                    defer_enrichment=True,
                )
                self.assertTrue(res["accepted"] and res["memory_created"])

            bge_a_m, bge_b_m = _ControllableBGE(dim=64), _ControllableBGE(dim=64)
            bge_a, uie_a = self._make_holders(bge_model=bge_a_m)
            bge_b, uie_b = self._make_holders(bge_model=bge_b_m)
            svc_a = RetrievalAndMemoryService(db_a, bge_holder=bge_a, uie_holder=uie_a)
            svc_b = RetrievalAndMemoryService(db_b, bge_holder=bge_b, uie_holder=uie_b)
            out_a: Dict[str, int] = {}
            out_b: Dict[str, int] = {}
            barrier = threading.Barrier(2)

            def _worker(svc: RetrievalAndMemoryService, out: Dict[str, int]) -> None:
                barrier.wait(timeout=3.0)
                out.update(svc.recover_pending_enrichment_tasks(limit=8, max_batches=10))

            ta = threading.Thread(target=_worker, args=(svc_a, out_a), daemon=True)
            tb = threading.Thread(target=_worker, args=(svc_b, out_b), daemon=True)
            ta.start()
            tb.start()
            ta.join(timeout=10.0)
            tb.join(timeout=10.0)

            self.assertEqual(out_a.get("succeeded", 0) + out_b.get("succeeded", 0), 20)
            self.assertEqual(len(bge_a_m.calls) + len(bge_b_m.calls), 20, "each task must run model exactly once")
            self.assertEqual(db_a.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0], 20)

            # 8b: Stale expired lease MUST NOT overwrite new lease's result (nor commit while expired!)
            r_exp = svc_seed.ingest_turn_event(
                "c1", "claude_code", "s_exp", "personal", "tk_exp", "user",
                "我们决定验证失效旧租约绝不能覆盖新租约的结果。",
                defer_enrichment=True,
            )
            mid_exp = r_exp["memory_created"]
            status_old, _, job_old = db_a.claim_enrichment_task(
                mid_exp, "lease_old_1", bge_ready=True, uie_ready=False, lease_seconds=0.15
            )
            self.assertEqual(status_old, "claimed")
            self.assertIsNotNone(job_old)

            # Wait for old lease to expire
            time.sleep(0.25)

            # Expired lease trying to commit even BEFORE reclaim MUST be rejected as lease_lost!
            res_expired: Dict[str, Any] = {}
            ok_exp = db_a.enrich_memory_async_safe(
                memory_id=mid_exp,
                space_id="personal",
                connection_id="c1",
                session_id="s_exp",
                role="user",
                expected_quote=job_old["expected_quote"],
                expected_permission_epoch=job_old["permission_epoch"],
                expected_scope_epochs=job_old["scope_epochs"],
                expected_source_message_id=job_old["source_message_id"],
                expected_msg_version=job_old["msg_version"],
                expected_source_agent=job_old["source_agent"],
                expected_source_channel=job_old["source_channel"],
                expected_turn_key=job_old["turn_key"],
                expected_quote_hash=job_old["expected_quote_hash"],
                expected_summary_hash=job_old["expected_summary_hash"],
                require_auto_extract=job_old["require_auto_extract"],
                vector=[0.11] * 64,
                vector_model="stale_old_model",
                expected_lease_owner="lease_old_1",
                bge_attempted_ok=True,
                result_out=res_expired,
            )
            self.assertFalse(ok_exp)
            self.assertEqual(res_expired.get("outcome"), "lease_lost")
            self.assertEqual(res_expired.get("reason_code"), "task_lease_expired")
            self.assertFalse(db_a.get_memory(mid_exp)["has_vector"])

            # Now db_b reclaims expired lease and commits vector_new!
            status_new, _, job_new = db_b.claim_enrichment_task(
                mid_exp, "lease_new_2", bge_ready=True, uie_ready=False, lease_seconds=30.0
            )
            self.assertEqual(status_new, "claimed")
            res_new: Dict[str, Any] = {}
            ok_new = db_b.enrich_memory_async_safe(
                memory_id=mid_exp,
                space_id="personal",
                connection_id="c1",
                session_id="s_exp",
                role="user",
                expected_quote=job_new["expected_quote"],
                expected_permission_epoch=job_new["permission_epoch"],
                expected_scope_epochs=job_new["scope_epochs"],
                expected_source_message_id=job_new["source_message_id"],
                expected_msg_version=job_new["msg_version"],
                expected_source_agent=job_new["source_agent"],
                expected_source_channel=job_new["source_channel"],
                expected_turn_key=job_new["turn_key"],
                expected_quote_hash=job_new["expected_quote_hash"],
                expected_summary_hash=job_new["expected_summary_hash"],
                require_auto_extract=job_new["require_auto_extract"],
                vector=[0.88] * 64,
                vector_model="fresh_new_model",
                expected_lease_owner="lease_new_2",
                bge_attempted_ok=True,
                result_out=res_new,
            )
            self.assertTrue(ok_new)
            self.assertEqual(res_new.get("outcome"), "succeeded")

            # Old lease attempts commit AFTER new lease completed -> rejected, new vector preserved!
            res_late: Dict[str, Any] = {}
            ok_late = db_a.enrich_memory_async_safe(
                memory_id=mid_exp,
                space_id="personal",
                connection_id="c1",
                session_id="s_exp",
                role="user",
                expected_quote=job_old["expected_quote"],
                expected_permission_epoch=job_old["permission_epoch"],
                expected_scope_epochs=job_old["scope_epochs"],
                expected_source_message_id=job_old["source_message_id"],
                expected_msg_version=job_old["msg_version"],
                expected_source_agent=job_old["source_agent"],
                expected_source_channel=job_old["source_channel"],
                expected_turn_key=job_old["turn_key"],
                expected_quote_hash=job_old["expected_quote_hash"],
                expected_summary_hash=job_old["expected_summary_hash"],
                require_auto_extract=job_old["require_auto_extract"],
                vector=[0.11] * 64,
                vector_model="stale_old_model",
                expected_lease_owner="lease_old_1",
                bge_attempted_ok=True,
                result_out=res_late,
            )
            self.assertFalse(ok_late)
            self.assertEqual(res_late.get("outcome"), "lease_lost")
            m_fin = db_b.get_memory(mid_exp, include_vectors=True)
            self.assertEqual(m_fin["vector_model"], "fresh_new_model")
            self.assertAlmostEqual(m_fin["_vector"][0], 0.88, places=5)

            # 8c: Exhausted expired lease (attempt_count == max_attempts, lease_until <= now) -> finalized to failed
            r_exh = svc_seed.ingest_turn_event(
                "c1", "claude_code", "s_exh", "personal", "tk_exh", "user",
                "我们决定验证耗尽次数的过期租约必须终态收敛。",
                defer_enrichment=True,
            )
            mid_exh = r_exh["memory_created"]
            past_ms = (datetime.now(TZ8) - timedelta(seconds=5)).isoformat(timespec="milliseconds")
            db_a.conn.execute(
                "UPDATE enrichment_tasks SET status = 'leased', lease_owner = 'crashed_worker', "
                "lease_until = ?, attempt_count = max_attempts WHERE memory_id = ?",
                (past_ms, mid_exh),
            )
            db_a.conn.commit()
            rec_exh = svc_b.recover_pending_enrichment_tasks(limit=10, max_batches=2)
            self.assertGreaterEqual(rec_exh["finalized_expired"], 1)
            self.assertEqual(rec_exh["failed"], 1)
            t_exh = db_b.get_enrichment_task(mid_exh)
            self.assertEqual(t_exh["status"], "failed")
            self.assertEqual(t_exh["last_reason_code"], "lease_expired_max_attempts")
            self.assertFalse(db_b.get_memory(mid_exh)["has_vector"])
        finally:
            db_b.close()
            db_a.close()

    def test_09_recovery_auth_revoke_regrant_delete_corrupt_json_cross_db_and_no_backfill(self) -> None:
        db = DesktopDB(self.db_path)
        db_other = DesktopDB(Path(self._tmp) / "other.sqlite3")
        try:
            db.create_space("lab2", space_id="lab2")
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])

            # Pre-existing legacy memory without vector and without enrichment_tasks row -> NEVER backfilled!
            legacy_mem = db.create_memory(
                space_id="personal",
                kind="decision",
                modality="actual",
                summary="历史旧记忆不应被后台回填扫描。",
                verbatim_quote="历史旧记忆不应被后台回填扫描。",
                source_agent="claude_code",
            )

            bge_m = _ControllableBGE(dim=64)
            bge, uie = self._make_holders(bge_model=bge_m)
            w_stopped = AsyncEnrichmentWorker(bge, uie)
            w_stopped.stop(timeout=1.0)
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=w_stopped)

            # Create 5 pending tasks to test revoke+regrant, delete, revise, corrupt perms_json, corrupt scope_epochs
            r_rev = svc.ingest_turn_event("c1", "claude_code", "s_rev", "personal", "t_rev", "user", "我们决定验证恢复前撤权再授权拦截。", defer_enrichment=True)
            r_del = svc.ingest_turn_event("c1", "claude_code", "s_del", "lab2", "t_del", "user", "我们决定验证恢复前删除记忆拦截。", defer_enrichment=True)
            r_sup = svc.ingest_turn_event("c1", "claude_code", "s_sup", "lab2", "t_sup", "user", "我们决定验证恢复前改版拦截。", defer_enrichment=True)
            r_cor = svc.ingest_turn_event("c1", "claude_code", "s_cor", "lab2", "t_cor", "user", "我们决定验证权限记录损坏时拒绝。", defer_enrichment=True)
            mid_rev, mid_del, mid_sup, mid_cor = (
                r_rev["memory_created"], r_del["memory_created"], r_sup["memory_created"], r_cor["memory_created"]
            )

            # 1) Revoke personal then regrant personal (must NOT reactivate mid_rev!)
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
            # Force mid_rev back to pending in DB to prove recovery pre-check ALSO blocks via original scope_epochs!
            db.conn.execute("UPDATE enrichment_tasks SET status = 'pending', last_reason_code = NULL WHERE memory_id = ?", (mid_rev,))
            db.conn.commit()

            # 2) Delete mid_del and revise mid_sup (also reset to pending to test recovery pre-check directly!)
            db.delete_memory(mid_del, mode="memory_and_source")
            db.revise_memory(mid_sup, "我们决定把改版后的内容定为新版本。")
            db.conn.execute("UPDATE enrichment_tasks SET status = 'pending', last_reason_code = NULL WHERE memory_id IN (?, ?)", (mid_del, mid_sup))
            db.conn.commit()

            # 3) Corrupt scope_epochs_json on mid_cor -> MUST fail closed!
            db.conn.execute("UPDATE enrichment_tasks SET scope_epochs_json = '{corrupt' WHERE memory_id = ?", (mid_cor,))
            db.conn.commit()

            rec = svc.recover_pending_enrichment_tasks(limit=20, max_batches=2)
            # NONE of those 4 should invoke BGE model!
            self.assertEqual(len(bge_m.calls), 0, f"model must not run on revoked/deleted/superseded/corrupt tasks: {bge_m.calls}")
            self.assertEqual(rec["succeeded"], 0)
            self.assertEqual(rec["rejected"], 4)
            for mid_x in (mid_rev, mid_del, mid_sup, mid_cor):
                self.assertEqual(db.get_enrichment_task(mid_x)["status"], "cancelled")
            self.assertFalse(db.get_memory(mid_rev)["has_vector"])
            self.assertIsNone(db.get_memory(mid_del))
            self.assertFalse(db.get_memory(mid_sup)["has_vector"])
            self.assertFalse(db.get_memory(mid_cor)["has_vector"])
            # Legacy pre-existing memory NEVER backfilled!
            self.assertFalse(db.get_memory(legacy_mem["memory_id"])["has_vector"])
            self.assertIsNone(db.get_enrichment_task(legacy_mem["memory_id"]))

            # 4) Corrupt connections.perms_json -> fail closed!
            r_cp = svc.ingest_turn_event("c1", "claude_code", "s_cp", "personal", "t_cp", "user", "我们决定验证损坏连接权限配置时拒绝。", defer_enrichment=True)
            mid_cp = r_cp["memory_created"]
            db.conn.execute("UPDATE connections SET perms_json = '{bad_json' WHERE connection_id = 'c1'")
            db.conn.commit()
            rec_cp = svc.recover_pending_enrichment_tasks(limit=10, max_batches=1)
            self.assertEqual(len(bge_m.calls), 0)
            self.assertEqual(rec_cp["rejected"], 1)
            self.assertEqual(db.get_enrichment_task(mid_cp)["status"], "cancelled")
            self.assertFalse(db.get_memory(mid_cp)["has_vector"])

            # Restore valid connection and test clear allowed_spaces=[] cancels queued task BEFORE model!
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
            bge_clr_m = _ControllableBGE(dim=64)
            st_c, rel_c = bge_clr_m.set_gate(once=True)
            bge_clr, uie_clr = self._make_holders(bge_model=bge_clr_m)
            w_clr = AsyncEnrichmentWorker(bge_clr, uie_clr)
            try:
                svc_clr = RetrievalAndMemoryService(db, bge_holder=bge_clr, uie_holder=uie_clr, enrichment_worker=w_clr)
                rp = svc_clr.ingest_turn_event("c1", "claude_code", "sc1", "personal", "tk_cp1", "user", "我们决定在清空权限时验证在途任务一被拦截。", defer_enrichment=True)
                rl = svc_clr.ingest_turn_event("c1", "claude_code", "sc2", "lab2", "tk_cl2", "user", "我们决定在清空权限时验证排队任务二在模型前取消。", defer_enrichment=True)
                self.assertTrue(st_c.wait(3.0))
                db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=[])
                db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
                rel_c.set()
                deadline = time.monotonic() + 3.0
                while w_clr.completed < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                # Task 2 was queued when allowed_spaces=[] ran, so model must NOT have been called for task 2!
                self.assertEqual(len(bge_clr_m.calls), 1, f"revoked queued task must not invoke model: {bge_clr_m.calls}")
                self.assertFalse(db.get_memory(rp["memory_created"])["has_vector"])
                self.assertFalse(db.get_memory(rl["memory_created"])["has_vector"])
                self.assertEqual(db.get_enrichment_task(rp["memory_created"])["status"], "cancelled")
                self.assertEqual(db.get_enrichment_task(rl["memory_created"])["status"], "cancelled")
                # New post-regrant task succeeds cleanly
                rn = svc_clr.ingest_turn_event("c1", "claude_code", "sc1", "personal", "tk_cn3", "user", "我们决定在恢复个人空间授权后验证新任务正常补全。", defer_enrichment=True)
                deadline = time.monotonic() + 3.0
                while w_clr.completed < 3 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(db.get_memory(rn["memory_created"])["has_vector"])
                self.assertEqual(db.get_enrichment_task(rn["memory_created"])["status"], "completed")
            finally:
                rel_c.set()
                w_clr.stop(timeout=2.0)

            # Test cross-DB isolation!
            db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
            db_other.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
            r_x = svc.ingest_turn_event("c1", "claude_code", "s_x", "personal", "t_x", "user", "我们决定验证严禁跨库补全防护。", defer_enrichment=True)
            mid_x = r_x["memory_created"]
            w_live = AsyncEnrichmentWorker(bge, uie)
            try:
                # Deliberately pass db_other with db's instance_id -> rejected by cross-DB guard!
                w_live.enqueue({"db": db_other, "db_instance_id": db._db_instance_id, "memory_id": mid_x})
                deadline = time.monotonic() + 2.0
                while w_live.completed < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(w_live.stats()["rejected"], 1)
                self.assertEqual(w_live.stats()["succeeded"], 0)
                self.assertEqual(len(bge_m.calls), 0)
                self.assertFalse(db.get_memory(mid_x)["has_vector"])
            finally:
                w_live.stop(timeout=2.0)
        finally:
            db_other.close()
            db.close()

    def test_10_daemon_scheduler_health_stats_and_bounded_cleanup(self) -> None:
        old_autoload = os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD")
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        srv = None
        app = None
        try:
            data_dir = Path(self._tmp) / "daemon_r2"
            srv, app, _ = run_daemon_server("127.0.0.1", 0, str(data_dir))
            bge_m = _ControllableBGE(dim=64)
            app.bge_holder.adapter = bge_m
            app.bge_holder.status = "ready"
            app.bge_holder.model_dir = "dryrun_mock_bge"
            app.main_db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])

            # Stop live worker so tasks sit in DB and get picked up by daemon's existing recovery scheduler!
            app.enrichment_worker.stop(timeout=1.0)
            secret_tok = "守护进程健康接口绝不暴露正文445566"
            for i in range(4):
                code, res = app.handle_request("POST", "/api/agent/ingest", {}, {
                    "connection_id": "c1",
                    "agent_type": "claude_code",
                    "session_id": f"sd_{i}",
                    "space_id": "personal",
                    "turn_key": f"tkd_{i}",
                    "role": "user",
                    "text": f"我们决定把{secret_tok}的第{i}条交给调度器恢复。",
                    "defer_enrichment": True,
                })
                self.assertEqual(code, 200)
                self.assertTrue(res["accepted"] and res["memory_created"])

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cnt = app.main_db.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0]
                if cnt >= 4:
                    break
                time.sleep(0.05)
            self.assertEqual(app.main_db.conn.execute("SELECT COUNT(*) FROM memories WHERE vector_json IS NOT NULL").fetchone()[0], 4)

            # Check /api/health returns content-free enrichment stats & queue counts
            h_code, health = app.handle_request("GET", "/api/health", {}, {})
            self.assertEqual(h_code, 200)
            self.assertIn("enrichment_stats", health)
            self.assertIn("enrichment_queue", health)
            self.assertEqual(health["enrichment_queue"]["by_status"].get("completed", 0), 4)
            h_blob = json.dumps(health, ensure_ascii=False)
            self.assertNotIn(secret_tok, h_blob)

            # Test bounded terminal cleanup never deletes pending rows
            old_ts = (datetime.now(TZ8) - timedelta(days=10)).isoformat(timespec="seconds")
            app.main_db.conn.execute("UPDATE enrichment_tasks SET updated_at = ? WHERE status = 'completed'", (old_ts,))
            # Insert a pending task (keep one active)
            app.main_db.conn.execute(
                "INSERT INTO enrichment_tasks (memory_id, space_id, connection_id, session_id, role, expected_quote_hash, expected_summary_hash, status, created_at, updated_at) "
                "VALUES ('mem_active_keep', 'personal', 'c1', 's_keep', 'user', 'h1', 'h2', 'pending', ?, ?)",
                (old_ts, old_ts),
            )
            app.main_db.conn.commit()
            pruned_1 = app.main_db.prune_terminal_enrichment_tasks(max_age_days=7, max_terminal_rows=100, batch_limit=2)
            self.assertEqual(pruned_1, 2, "must respect batch_limit=2")
            pruned_2 = app.main_db.prune_terminal_enrichment_tasks(max_age_days=7, max_terminal_rows=100, batch_limit=10)
            self.assertEqual(pruned_2, 2)
            # Pending row MUST survive cleanup!
            self.assertIsNotNone(app.main_db.get_enrichment_task("mem_active_keep"))
        finally:
            if srv is not None:
                srv.server_close()
            if app is not None:
                app.close()
            if old_autoload is None:
                os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
            else:
                os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = old_autoload


if __name__ == "__main__":
    unittest.main()
