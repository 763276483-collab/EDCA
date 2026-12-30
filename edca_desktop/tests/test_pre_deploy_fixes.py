"""Deterministic reproduction & regression tests for pre-deployment supplemental fixes.

Covers:
  1. Deleted (or unauthorized/invisible) previous_version must never leak in items[].previous_version.
  2. SQLite external write lock waits must obey the request's remaining time budget (no 5s stall,
     no late delivery after timeout, no pretending lock contention is 'empty', no resetting budget on retry).
  3. Canonical JSON comparison in memory_version_sig so compact/escaped JSON works on legacy fallback
     and read-only transaction fallback while still detecting real edits.

Runs strictly in isolated temporary directories. NEVER writes to D:\\EDCA_Desktop_Data.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import EDCACoreApp, run_daemon_server
from core.db import DesktopDB, memory_version_sig, now_iso
from core.mcp_server import LocalDaemonClient
from core.retrieval_service import SharedBGEHolder

_RELEASE_ROOT = APP_ROOT.parent
for _sub in ("edca_v08_m1_3", "edca_v08_m1_2", "edca_v08"):
    _p = _RELEASE_ROOT / _sub
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from edca_m12.models_adapter import MockBGEAdapter


class _HookMockBGE(MockBGEAdapter):
    def __init__(self, dim: int = 8, on_encode: Optional[Callable[[], None]] = None) -> None:
        super().__init__(dim=dim)
        self.on_encode = on_encode

    def encode_queries(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        if self.on_encode is not None:
            self.on_encode()
        return super().encode_queries(texts)


def _holder(adapter: Any) -> SharedBGEHolder:
    h = SharedBGEHolder()
    h.adapter = adapter
    h.status = "ready"
    h.model_dir = adapter.model_path
    h.error = None
    return h


class TestPreDeploy1DeletedPreviousVersion(unittest.TestCase):
    def _run_prev_deleted_case(
        self,
        *,
        use_index: bool,
        record_delivery: bool,
        cross_conn: bool,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "d"
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1" if use_index else "0"
            os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
            app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
            try:
                db = app.main_db
                db.upsert_connection("conn_pv", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                old_secret = "已删旧版独有暗号七七九"
                old_mem = db.create_memory("personal", f"旧版摘要：{old_secret}", f"旧版原文：{old_secret}。")
                assert old_mem is not None
                old_id = old_mem["memory_id"]
                new_mem = db.revise_memory(old_id, "新版摘要：方案改为极简蓝", "新版原文：方案改为极简蓝。")
                assert new_mem is not None

                # Normal revision history must still be visible BEFORE deletion.
                normal = app.service().retrieve_k2_pack("方案改为极简蓝", ["personal"], connection_id="conn_pv", explicit_search=True)
                self.assertEqual(normal["status"], "ok")
                self.assertIsNotNone(normal["items"][0]["previous_version"])
                self.assertIn(old_secret, normal["items"][0]["previous_version"]["verbatim_quote"])

                def _delete_prev() -> None:
                    if cross_conn:
                        ext = sqlite3.connect(str(app.paths.main_db_path))
                        ext.execute(
                            "UPDATE memories SET deleted_at = ?, status = 'deleted', summary = '', verbatim_quote = '', keywords_json = '[]', vector_json = NULL, curation_json = NULL WHERE memory_id = ?",
                            (now_iso(), old_id),
                        )
                        ext.execute("DELETE FROM memory_deliveries WHERE memory_id = ?", (old_id,))
                        ext.commit()
                        ext.close()
                    else:
                        db.delete_memory(old_id, mode="memory_only")

                fired = {"done": False}
                if use_index:
                    orig_prev_fn = db.get_previous_version_brief

                    def _wrapped_prev(supersedes_id: Optional[str], *, deadline=None) -> Optional[dict]:
                        res = orig_prev_fn(supersedes_id, deadline=deadline)
                        if not fired["done"] and supersedes_id == old_id:
                            fired["done"] = True
                            _delete_prev()
                        return res

                    db.get_previous_version_brief = _wrapped_prev  # type: ignore[method-assign]
                else:
                    def _on_enc() -> None:
                        if not fired["done"]:
                            fired["done"] = True
                            _delete_prev()
                    app.bge_holder = _holder(_HookMockBGE(dim=8, on_encode=_on_enc))

                res = app.service().retrieve_k2_pack(
                    "方案改为极简蓝", ["personal"],
                    connection_id="conn_pv",
                    record_delivery=record_delivery,
                    explicit_search=True,
                )
                self.assertTrue(fired["done"], "Sync point did not trigger")
                serialized = json.dumps(res, ensure_ascii=False)
                self.assertNotIn(
                    old_secret,
                    serialized,
                    f"Deleted previous_version leaked! use_index={use_index} record_delivery={record_delivery} cross_conn={cross_conn} res={res}",
                )
                if res["items"]:
                    self.assertIsNone(res["items"][0]["previous_version"])
                bad_dlv = db.conn.execute(
                    "SELECT COUNT(*) FROM memory_deliveries WHERE delivered_snippet LIKE ?", (f"%{old_secret}%",)
                ).fetchone()[0]
                self.assertEqual(bad_dlv, 0)

                # UI normal path still sees the active revised memory cleanly with previous_version=None.
                ui_mem = db.get_memory(new_mem["memory_id"])
                assert ui_mem is not None
                self.assertIsNone(ui_mem["previous_version"])
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                app.close()

    def test_01_deleted_previous_version_never_leaks(self) -> None:
        for use_index in (True, False):
            for record_delivery in (True, False):
                for cross_conn in (False, True):
                    with self.subTest(use_index=use_index, record_delivery=record_delivery, cross_conn=cross_conn):
                        self._run_prev_deleted_case(
                            use_index=use_index,
                            record_delivery=record_delivery,
                            cross_conn=cross_conn,
                        )

    def test_01_normal_revision_history_still_returned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            app = EDCACoreApp(data_dir=str(Path(td) / "d"), auto_load_models=False)
            try:
                app.main_db.upsert_connection("conn_n", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                m1 = app.main_db.create_memory("personal", "初版计划", "初版计划做横屏双页。")
                assert m1 is not None
                m2 = app.main_db.revise_memory(m1["memory_id"], "二版计划改为朗读", "二版计划改为朗读。")
                assert m2 is not None
                r = app.service().retrieve_k2_pack("二版计划", ["personal"], connection_id="conn_n", record_delivery=True, explicit_search=True)
                self.assertEqual(r["status"], "ok")
                self.assertIsNotNone(r["items"][0]["previous_version"])
                self.assertIn("横屏双页", r["items"][0]["previous_version"]["verbatim_quote"])
                self.assertIn("当前有效", r["records_text"])
                ui_m2 = app.main_db.get_memory(m2["memory_id"])
                assert ui_m2 is not None and ui_m2["previous_version"] is not None
            finally:
                os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
                app.close()

    def test_01_unauthorized_previous_version_space_never_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            app = EDCACoreApp(data_dir=str(Path(td) / "d"), auto_load_models=False)
            try:
                db = app.main_db
                db.create_space("秘密空间", kind="project", space_id="sp_secret")
                db.upsert_connection("conn_u", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                priv_secret = "跨空间旧版机密八八六"
                old_priv = db.create_memory("sp_secret", f"旧密：{priv_secret}", f"旧密原文：{priv_secret}。")
                assert old_priv is not None
                with self.assertRaisesRegex(ValueError, "out_of_scope_predecessor"):
                    db.create_memory(
                        "personal", "新公开摘要：晨星部署", "新公开原文：晨星部署已完成。",
                        supersedes_id=old_priv["memory_id"], status="active",
                    )
                self.assertEqual(db.get_memory(old_priv["memory_id"])["status"], "active")
                # Also simulate pre-upgrade / malformed imported data. The
                # read barrier remains required even with the write check.
                new = db.create_memory("personal", "新公开摘要：晨星部署", "新公开原文：晨星部署已完成。")
                with db.conn:
                    db.conn.execute("UPDATE memories SET supersedes_id=? WHERE memory_id=?",
                                    (old_priv["memory_id"], new["memory_id"]))
                self.assertIsNone(db.get_memory(new["memory_id"])["previous_version"])
                for use_index in (True, False):
                    os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1" if use_index else "0"
                    res = app.service().retrieve_k2_pack("晨星部署", ["personal"], connection_id="conn_u", record_delivery=True, explicit_search=True)
                    self.assertIn(new["memory_id"], res["memory_sigs"])
                    self.assertNotIn(priv_secret, json.dumps(res, ensure_ascii=False), f"Cross-space previous_version leaked! use_index={use_index}")
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX"):
                    os.environ.pop(k, None)
                app.close()


class TestPreDeploy2LockBudget(unittest.TestCase):
    def _hold_external_lock(self, db_path: Path, hold_s: float) -> Tuple[threading.Event, threading.Event, threading.Thread]:
        locked = threading.Event()
        release = threading.Event()

        def _holder_fn() -> None:
            ext = sqlite3.connect(str(db_path), timeout=5.0)
            ext.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(timeout=max(hold_s + 2.0, 5.0))
            ext.rollback()
            ext.close()

        th = threading.Thread(target=_holder_fn, daemon=True)
        th.start()
        if not locked.wait(timeout=3.0):
            raise RuntimeError("external lock thread failed to acquire BEGIN IMMEDIATE")
        if hold_s > 0:
            timer = threading.Timer(hold_s, release.set)
            timer.daemon = True
            timer.start()
        return (locked, release, th)

    def test_02_lock_wait_short_over_budget_and_over_1500ms_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "d"
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
            os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
            srv, app, _port = run_daemon_server("127.0.0.1", 0, str(data_dir))
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                db = app.main_db
                db.upsert_connection("conn_lk", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                m = db.create_memory("personal", "锁测记忆", "外部写锁测试内容：琥珀灯塔。")
                assert m is not None
                mid = m["memory_id"]
                # Warm index.
                app.service().retrieve_k2_pack("琥珀灯塔", ["personal"], connection_id="conn_lk", explicit_search=True)

                # Case A: Short lock (0.12s < 0.8s budget) -> succeeds after lock releases & restores busy_timeout=5000.
                _, rel_a, th_a = self._hold_external_lock(app.paths.main_db_path, 0.12)
                t0 = time.perf_counter()
                res_a = app.service().retrieve_k2_pack("琥珀灯塔", ["personal"], connection_id="conn_lk", record_delivery=True, explicit_search=True)
                dt_a = (time.perf_counter() - t0) * 1000.0
                rel_a.set()
                th_a.join(timeout=3.0)
                self.assertEqual(res_a["status"], "ok", f"Short lock failed: {res_a}")
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memory_deliveries WHERE memory_id = ?", (mid,)).fetchone()[0], 1)
                self.assertEqual(db.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)

                # Clear delivery before Cases B/C.
                db.conn.execute("DELETE FROM memory_deliveries")
                db.conn.commit()
                db._expected_total_changes = db.conn.total_changes

                # Case B: Lock held 1.15s (> 0.8s hot budget) -> exits <= 1.05s with timeout_busy, 0 deliveries even after release.
                _, rel_b, th_b = self._hold_external_lock(app.paths.main_db_path, 1.15)
                t0 = time.perf_counter()
                res_b = app.service().retrieve_k2_pack("琥珀灯塔", ["personal"], connection_id="conn_lk", record_delivery=True, explicit_search=True)
                dt_b = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(res_b["status"], "timeout_busy", f"Expected timeout_busy under 1.15s lock, got {res_b} ({dt_b:.1f}ms)")
                self.assertFalse(res_b.get("delivery_recorded", True))
                self.assertEqual(res_b["sent_count"], 0)
                self.assertLess(dt_b, 1050.0, f"Exceeded 0.8s budget significantly: {dt_b:.1f}ms")
                rel_b.wait(timeout=3.0)
                th_b.join(timeout=3.0)
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memory_deliveries WHERE memory_id = ?", (mid,)).fetchone()[0], 0)
                self.assertEqual(db.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)

                # Case C: Lock held 1.75s (> 1.5s Hook HTTP timeout) via real HTTP with original LocalDaemonClient(timeout_sec=1.5).
                hook_client = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=1.5)
                _, rel_c, th_c = self._hold_external_lock(app.paths.main_db_path, 1.75)
                t0 = time.perf_counter()
                res_c = hook_client.call("POST", "/api/agent/retrieve", {
                    "connection_id": "conn_lk",
                    "agent_type": "antigravity",
                    "session_id": "sess_hook_lk",
                    "spaces": ["personal"],
                    "query": "琥珀灯塔",
                    "explicit_search": True,
                })
                dt_c = (time.perf_counter() - t0) * 1000.0
                self.assertIsNone(res_c.get("error"), f"Hook client timed out or errored: {res_c} ({dt_c:.1f}ms)")
                self.assertEqual(res_c.get("status"), "timeout_busy", f"Expected timeout_busy, got {res_c} ({dt_c:.1f}ms)")
                self.assertLess(dt_c, 1300.0, f"Client waited too close to 1500ms Hook limit: {dt_c:.1f}ms")
                rel_c.wait(timeout=4.0)
                th_c.join(timeout=3.0)
                # Confirm NO late delivery row was written after the 1.75s lock released!
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memory_deliveries WHERE memory_id = ?", (mid,)).fetchone()[0], 0)
                self.assertEqual(db.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
                print(f"\n[LOCK BUDGET] short={dt_a:.1f}ms(ok) | over_800={dt_b:.1f}ms({res_b['status']}) | hook_1750ms={dt_c:.1f}ms({res_c.get('status')}, srv={res_c.get('elapsed_ms')}ms)")

                # Case D: Verify db._lock is NOT held while waiting on external write lock.
                _, rel_d, th_d = self._hold_external_lock(app.paths.main_db_path, 0.5)
                lock_wait_ms: List[float] = []
                def _probe_db_lock() -> None:
                    time.sleep(0.08)
                    tp0 = time.perf_counter()
                    got = db._lock.acquire(timeout=0.2)
                    if got:
                        lock_wait_ms.append((time.perf_counter() - tp0) * 1000.0)
                        db._lock.release()
                tp = threading.Thread(target=_probe_db_lock, daemon=True)
                tp.start()
                res_d = app.service().retrieve_k2_pack("琥珀灯塔", ["personal"], connection_id="conn_lk", record_delivery=True, explicit_search=True)
                tp.join(timeout=1.0)
                rel_d.set()
                th_d.join(timeout=3.0)
                self.assertEqual(res_d["status"], "ok")
                self.assertTrue(lock_wait_ms, "Could not acquire db._lock while retrieval waited on external SQLite write lock!")
                self.assertLess(lock_wait_ms[0], 80.0, f"db._lock appeared held during external wait: {lock_wait_ms[0]:.1f}ms")

                # Case E: Retry must NOT reset the request's remaining deadline budget.
                db.conn.execute("DELETE FROM memory_deliveries")
                db.conn.commit()
                db._expected_total_changes = db.conn.total_changes
                orig_ver = db.verify_and_record_deliveries
                retry_fired = {"done": False}
                lock_state: Dict[str, Any] = {}
                def _ver_retry_once(*args: Any, **kwargs: Any) -> dict:
                    if not retry_fired["done"]:
                        retry_fired["done"] = True
                        time.sleep(0.45)
                        _, rel_e, th_e = self._hold_external_lock(app.paths.main_db_path, 0.65)
                        lock_state["rel"] = rel_e
                        lock_state["th"] = th_e
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    return orig_ver(*args, **kwargs)
                db.verify_and_record_deliveries = _ver_retry_once  # type: ignore[method-assign]
                try:
                    t0 = time.perf_counter()
                    res_e = app.service().retrieve_k2_pack("琥珀灯塔", ["personal"], connection_id="conn_lk", record_delivery=True, explicit_search=True)
                    dt_e = (time.perf_counter() - t0) * 1000.0
                finally:
                    db.verify_and_record_deliveries = orig_ver  # type: ignore[method-assign]
                    if "rel" in lock_state:
                        lock_state["rel"].set()
                        lock_state["th"].join(timeout=3.0)
                self.assertEqual(res_e["status"], "timeout_busy", f"Retry reset budget or ignored lock: {res_e} ({dt_e:.1f}ms)")
                self.assertLess(dt_e, 1000.0, f"Retry reset budget (expected ~800ms total, got {dt_e:.1f}ms)")
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memory_deliveries WHERE memory_id = ?", (mid,)).fetchone()[0], 0)
                self.assertEqual(db.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
                print(f"[LOCK BUDGET EXTRA] db_lock_probe={lock_wait_ms[0]:.2f}ms | retry_no_reset={dt_e:.1f}ms({res_e['status']})")
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                srv.shutdown()
                srv.server_close()
                app.close()

    def test_02b_over_budget_build_still_caches_snapshot_no_livelock(self) -> None:
        """If pure-CPU snapshot build exceeds hot_retrieval_timeout_ms, call 1 returns timeout_busy
        while still caching the verified snapshot so call 2 hits warm fast path (no livelock)."""
        import core.memory_index as mi

        with tempfile.TemporaryDirectory() as td:
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
            os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
            app = EDCACoreApp(data_dir=str(Path(td) / "d"), auto_load_models=False)
            try:
                db = app.main_db
                db.upsert_connection("conn_ob", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                db.update_settings({"hot_retrieval_timeout_ms": 120})
                db.create_memory("personal", "冷建记忆", "冷建超时缓存防活锁标记：银霜罗盘。")
                orig_build = mi._build_snapshot_from_rows
                calls = {"n": 0}
                started, release = threading.Event(), threading.Event()
                def _slow_build(*args: Any, **kwargs: Any) -> Any:
                    calls["n"] += 1
                    started.set()
                    if not release.wait(2):
                        raise AssertionError("caller waited for the full build")
                    return orig_build(*args, **kwargs)
                mi._build_snapshot_from_rows = _slow_build  # type: ignore[assignment]
                try:
                    t0 = time.perf_counter()
                    r1 = app.service().retrieve_k2_pack("银霜罗盘", ["personal"], connection_id="conn_ob", explicit_search=True)
                    self.assertLess(time.perf_counter() - t0, 0.8)
                    self.assertEqual(r1["status"], "timeout_busy")
                    self.assertTrue(started.wait(1))
                    self.assertEqual(calls["n"], 1)
                    self.assertEqual(app.memory_index.stats()["builds"], 0)
                    self.assertEqual(r1["items"], [])
                    self.assertFalse(r1["delivery_recorded"])
                    release.set()
                    r2 = app.service().retrieve_k2_pack("银霜罗盘", ["personal"], connection_id="conn_ob", explicit_search=True)
                    self.assertEqual(r2["status"], "ok")
                    self.assertEqual(r2["sent_count"], 1)
                    self.assertEqual(calls["n"], 1, "Second query rebuilt instead of hitting cached snapshot!")
                    self.assertEqual(app.memory_index.stats()["builds"], 1)
                    self.assertEqual(app.memory_index.stats()["hits"], 1)
                finally:
                    release.set()
                    mi._build_snapshot_from_rows = orig_build  # type: ignore[assignment]
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                app.close()


class TestPreDeploy3CanonicalJSONSig(unittest.TestCase):
    def test_03_compact_and_escaped_json_legacy_and_readonly_tx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "d"
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
            try:
                db = app.main_db
                db.upsert_connection("conn_j", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                ts = now_iso()
                # Insert compact keywords_json + ASCII-escaped Chinese entities_json + reordered curation_json
                cur_raw = '{"use_when":"排查时","topic":"规范","status":"有效","effective_at":"' + ts + '"}'
                db.conn.execute(
                    "INSERT INTO memories (memory_id, owner_id, space_id, summary, verbatim_quote, keywords_json, entities_json, category, recorded_at, effective_at, status, pinned, curation_json, curation_status) "
                    "VALUES ('mem_compact','local_user','personal','紧凑JSON摘要','唯一标记：翡翠星图九六三','[\"alpha\",\"beta\"]','[\"\\u4e2d\\u6587\",\"EN\"]','项目约定',?,?,'active',0,?,'llm_curated')",
                    (ts, ts, cur_raw),
                )
                db.conn.commit()
                db.mark_memories_dirty()

                # 1. Indexed path returns 1 item.
                os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
                r_idx = app.service().retrieve_k2_pack("翡翠星图九六三", ["personal"], connection_id="conn_j", explicit_search=True)
                self.assertEqual(r_idx["status"], "ok")
                self.assertEqual(r_idx["sent_count"], 1)

                # 2. Legacy fallback path MUST also return 1 item (not 0!).
                os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
                r_leg = app.service().retrieve_k2_pack("翡翠星图九六三", ["personal"], connection_id="conn_j", explicit_search=True)
                self.assertEqual(r_leg["status"], "ok", f"Legacy path failed on compact/escaped JSON: {r_leg}")
                self.assertEqual(r_leg["sent_count"], 1)

                # 3. Read-only transaction fallback MUST also return 1 item.
                os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
                db.conn.execute("UPDATE settings SET value_json = 'false' WHERE key = 'private_mode'")
                self.assertTrue(db.conn.in_transaction)
                r_ro = app.service().retrieve_k2_pack("翡翠星图九六三", ["personal"], connection_id="conn_j", explicit_search=True, record_delivery=True)
                self.assertEqual(r_ro["status"], "ok")
                self.assertEqual(r_ro["sent_count"], 1)
                self.assertTrue(db.conn.in_transaction)
                db.conn.rollback()

                # 4. Canonical sig equivalence vs real edit detection.
                s1 = memory_version_sig(
                    space_id="p", status="active", modality="actual", summary="S", verbatim_quote="Q",
                    keywords_json='["alpha","beta"]', entities_json='["\\u4e2d\\u6587","EN"]',
                    category="C", recorded_at=ts, effective_at=ts, supersedes_id=None, curation_json='{"b":2,"a":1}',
                )
                s2 = memory_version_sig(
                    space_id="p", status="active", modality="actual", summary="S", verbatim_quote="Q",
                    keywords_json=["alpha", "beta"], entities_json=["中文", "EN"],
                    category="C", recorded_at=ts, effective_at=ts, supersedes_id=None, curation_json={"a": 1, "b": 2},
                )
                s_edit = memory_version_sig(
                    space_id="p", status="active", modality="actual", summary="S", verbatim_quote="Q",
                    keywords_json='["alpha","gamma"]', entities_json='["中文","EN"]',
                    category="C", recorded_at=ts, effective_at=ts, supersedes_id=None, curation_json={"a": 1, "b": 2},
                )
                self.assertEqual(s1, s2)
                self.assertNotEqual(s1, s_edit)

                # 5. Live content edit after index warm-up on compact JSON row must be detected & returned.
                os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
                db.conn.execute("UPDATE memories SET keywords_json = '[\"alpha\",\"gamma\"]', summary = '编辑后紧凑摘要' WHERE memory_id = 'mem_compact'")
                db.conn.commit()
                db.mark_memories_dirty()
                r_after = app.service().retrieve_k2_pack("翡翠星图九六三", ["personal"], connection_id="conn_j", explicit_search=True)
                self.assertEqual(r_after["status"], "ok")
                self.assertEqual(r_after["items"][0]["summary"], "编辑后紧凑摘要")
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                app.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
