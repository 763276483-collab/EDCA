"""Deterministic reproduction & regression tests for Phase 1 independent review findings.

Covers all 5 findings:
  1. Another space's normal write masking an untracked raw-SQL mutation on the same connection.
  2. Stale result + delivery write-back when memory/auth/privacy/space changes during encode_queries.
  3. Retrieval fallback committing caller's uncommitted transaction via record_delivery.
  4. Handshake automatically resuming a paused/disconnected connection.
  5. Disabling EDCA_ENABLE_EARLY_TRIGGER skipping the original common trigger gate on the indexed path.

All tests run strictly in isolated temporary directories.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import EDCACoreApp, run_daemon_server
from core.db import DesktopDB, now_iso
from core.mcp_server import LocalDaemonClient
from core.retrieval_service import SharedBGEHolder

_RELEASE_ROOT = APP_ROOT.parent
for _sub in ("edca_v08_m1_3", "edca_v08_m1_2", "edca_v08"):
    _p = _RELEASE_ROOT / _sub
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from edca_m12.models_adapter import MockBGEAdapter


class _BarrierMockBGE(MockBGEAdapter):
    """MockBGEAdapter that pauses inside encode_queries using deterministic threading.Events."""

    def __init__(
        self,
        dim: int = 8,
        entered: Optional[threading.Event] = None,
        release: Optional[threading.Event] = None,
        on_query_hook: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(dim=dim)
        self.entered = entered
        self.release = release
        self.on_query_hook = on_query_hook

    def encode_queries(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            if not self.release.wait(timeout=5.0):
                raise RuntimeError("barrier_timeout_waiting_for_release")
        if self.on_query_hook is not None:
            self.on_query_hook()
        return super().encode_queries(texts)


def _holder_for(adapter: Any) -> SharedBGEHolder:
    h = SharedBGEHolder()
    h.adapter = adapter
    h.status = "ready"
    h.model_dir = adapter.model_path
    h.error = None
    return h


class TestIssue1MaskedUntrackedMutation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "d"
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
        os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
        self.app = EDCACoreApp(data_dir=str(self.data_dir), auto_load_models=False)
        self.db = self.app.main_db
        self.db.create_space("空间A", space_id="sp_a")
        self.db.create_space("空间B", space_id="sp_b")
        self.db.create_space("空间C", space_id="sp_c")
        self.db.upsert_connection("conn_1", "gemini_cli", "G", "1.0", "connected", True, ["sp_a", "sp_b", "sp_c"])

    def tearDown(self) -> None:
        for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
            os.environ.pop(k, None)
        self.app.close()
        self._tmp.cleanup()

    def test_01a_normal_write_in_space_b_must_not_mask_raw_delete_in_space_a(self) -> None:
        m_a = self.db.create_memory("sp_a", "空间A独有摘要", "空间A唯一标记：独角兽密钥九九八。")
        assert m_a is not None
        mid_a = m_a["memory_id"]

        # Warm index for A.
        r0 = self.app.service().retrieve_k2_pack("独角兽密钥", ["sp_a"], connection_id="conn_1", explicit_search=True)
        self.assertEqual(r0["sent_count"], 1)

        # Untracked raw SQL soft-delete + blank summary/quote on the same connection.
        self.db.conn.execute(
            "UPDATE memories SET deleted_at = ?, status = 'deleted', summary = '', verbatim_quote = '' WHERE memory_id = ?",
            (now_iso(), mid_a),
        )
        self.db.conn.commit()

        # Without reading A first, perform a normal write in B!
        self.db.create_memory("sp_b", "空间B正常记忆", "空间B记录：松鼠计划。")

        # Now query A: deleted row MUST NOT be returned by indexed retrieval!
        r_idx = self.app.service().retrieve_k2_pack("独角兽密钥", ["sp_a"], connection_id="conn_1", explicit_search=True)
        self.assertEqual(r_idx["sent_count"], 0, f"Stale deleted memory leaked from A: {r_idx}")
        self.assertNotIn("独角兽密钥", r_idx["records_text"])

        # Legacy retrieval must agree.
        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
        r_leg = self.app.service().retrieve_k2_pack("独角兽密钥", ["sp_a"], connection_id="conn_1", explicit_search=True)
        self.assertEqual(r_leg["sent_count"], 0)

    def test_01b_raw_update_multi_space_writes_rollback_and_non_memory_stability(self) -> None:
        m_a = self.db.create_memory("sp_a", "旧摘要", "空间A标记：青铜齿轮旧版。")
        assert m_a is not None
        mid_a = m_a["memory_id"]
        self.app.service().retrieve_k2_pack("青铜齿轮", ["sp_a"], connection_id="conn_1", explicit_search=True)

        # Untracked raw SQL UPDATE on A, followed by normal writes on B and C.
        self.db.conn.execute(
            "UPDATE memories SET summary = '新摘要', verbatim_quote = '空间A标记：白银弹簧新版。' WHERE memory_id = ?",
            (mid_a,),
        )
        self.db.conn.commit()
        self.db.create_memory("sp_b", "B记忆", "B内容")
        self.db.create_memory("sp_c", "C记忆", "C内容")

        r_new = self.app.service().retrieve_k2_pack("白银弹簧", ["sp_a"], connection_id="conn_1", explicit_search=True)
        self.assertEqual(r_new["sent_count"], 1, "Raw SQL update on A was masked by writes to B/C")
        self.assertIn("白银弹簧", r_new["records_text"])
        r_old = self.app.service().retrieve_k2_pack("青铜齿轮", ["sp_a"], connection_id="conn_1", explicit_search=True)
        self.assertEqual(r_old["sent_count"], 0)

        # Rolled-back raw write followed by normal write in B must leave A accurate and consistent.
        self.db.conn.execute("UPDATE memories SET verbatim_quote = '回滚脏词条火星萝卜' WHERE memory_id = ?", (mid_a,))
        self.db.conn.rollback()
        self.db.create_memory("sp_b", "B记忆2", "B内容2")
        self.assertEqual(
            self.app.service().retrieve_k2_pack("火星萝卜", ["sp_a"], connection_id="conn_1", explicit_search=True)["sent_count"],
            0,
        )
        self.assertEqual(
            self.app.service().retrieve_k2_pack("白银弹簧", ["sp_a"], connection_id="conn_1", explicit_search=True)["sent_count"],
            1,
        )

        # Pure handshake, normal delivery, and message archival must NOT cause repeated rebuilds.
        self.app.memory_index.reset_stats()
        self.app.service().retrieve_k2_pack("白银弹簧", ["sp_a"], connection_id="conn_1", record_delivery=True, explicit_search=True)
        self.db.mark_connection_handshake("conn_1")
        self.db.insert_message_idempotent("conn_1", "gemini_cli", "sess_x", "sp_a", "tk_x", "user", "普通归档测试消息")
        self.app.service().retrieve_k2_pack("白银弹簧", ["sp_a"], connection_id="conn_1", record_delivery=True, explicit_search=True)
        st = self.app.memory_index.stats()
        self.assertEqual(st["builds"], 0, f"Non-memory writes triggered unnecessary rebuild: {st}")
        self.assertGreaterEqual(st["hits"], 2)


class TestIssue2MidRetrievalMutationRace(unittest.TestCase):
    def _run_race_case(
        self,
        *,
        use_index: bool,
        record_delivery: bool,
        mutate_fn: Callable[[EDCACoreApp, str], None],
        expect_blocked_statuses: Tuple[str, ...],
        marker: str = "曜石蓝图暗号",
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "d"
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1" if use_index else "0"
            os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
            app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
            try:
                base_mock = MockBGEAdapter(dim=8)
                vec, _ = base_mock.encode_memories([marker])
                app.main_db.create_space("空间R", space_id="sp_r")
                app.main_db.upsert_connection("conn_r", "gemini_cli", "G", "1.0", "connected", True, ["sp_r"])
                mem = app.main_db.create_memory(
                    "sp_r", "竞态测试记忆", f"这是受保护内容：{marker}。",
                    vector=vec[0], vector_model=base_mock.model_path,
                )
                assert mem is not None
                mid = mem["memory_id"]

                entered = threading.Event()
                release = threading.Event()
                app.bge_holder = _holder_for(_BarrierMockBGE(dim=8, entered=entered, release=release))

                result_box: List[Any] = []
                err_box: List[BaseException] = []

                def _worker() -> None:
                    try:
                        res = app.service().retrieve_k2_pack(
                            f"{marker}是什么？",
                            ["sp_r"],
                            connection_id="conn_r",
                            agent_type="gemini_cli",
                            session_id="sess_race",
                            record_delivery=record_delivery,
                            explicit_search=True,
                        )
                        result_box.append(res)
                    except BaseException as exc:
                        err_box.append(exc)

                th = threading.Thread(target=_worker)
                th.start()
                self.assertTrue(entered.wait(timeout=5.0), "Query did not reach encode_queries")

                # Perform mutation while retrieval is paused inside encode_queries.
                mutate_fn(app, mid)
                release.set()
                th.join(timeout=5.0)
                self.assertFalse(th.is_alive(), "Retrieval thread hung / deadlocked")
                self.assertEqual(err_box, [], f"Retrieval raised: {err_box}")
                res = result_box[0]

                self.assertIn(res["status"], expect_blocked_statuses, f"Unexpected status={res['status']} text={res['records_text']}")
                self.assertNotIn(marker, res["records_text"])
                self.assertEqual(res["sent_count"], 0)
                deliv_cnt = app.main_db.conn.execute(
                    "SELECT COUNT(*) FROM memory_deliveries WHERE memory_id = ?", (mid,)
                ).fetchone()[0]
                self.assertEqual(deliv_cnt, 0, f"Stale delivery row was written for {mid} (use_index={use_index})")
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                app.close()

    def _run_both_paths(self, name: str, mutate_fn: Callable[[EDCACoreApp, str], None], expect_statuses: Tuple[str, ...], record_delivery: bool = True) -> None:
        for use_index in (True, False):
            with self.subTest(case=name, use_index=use_index, record_delivery=record_delivery):
                self._run_race_case(
                    use_index=use_index,
                    record_delivery=record_delivery,
                    mutate_fn=mutate_fn,
                    expect_blocked_statuses=expect_statuses,
                )

    def test_02_delete_memory_mid_encode(self) -> None:
        self._run_both_paths(
            "delete_record_true",
            lambda app, mid: app.main_db.delete_memory(mid, mode="memory_only"),
            ("empty", "skipped_by_trigger"),
            record_delivery=True,
        )
        self._run_both_paths(
            "delete_record_false",
            lambda app, mid: app.main_db.delete_memory(mid, mode="memory_only"),
            ("empty", "skipped_by_trigger"),
            record_delivery=False,
        )

    def test_02_revoke_auth_pause_allow_read_private_space_mid_encode(self) -> None:
        self._run_both_paths(
            "revoke_auth",
            lambda app, _mid: app.main_db.set_connection_status("conn_r", "connected", authorized=False),
            ("unauthorized_or_paused",),
        )
        self._run_both_paths(
            "pause_conn",
            lambda app, _mid: app.main_db.set_connection_status("conn_r", "paused"),
            ("unauthorized_or_paused",),
        )
        self._run_both_paths(
            "revoke_allow_read",
            lambda app, _mid: app.main_db.upsert_connection(
                "conn_r", "gemini_cli", "G", "1.0", "connected", True, ["sp_r"],
                perms={"allow_read": False, "save_user": True, "save_assistant": True, "auto_extract": True},
            ),
            ("unauthorized_or_paused",),
        )
        self._run_both_paths(
            "private_mode",
            lambda app, _mid: app.main_db.set_pause("private"),
            ("blocked_private_mode",),
        )
        self._run_both_paths(
            "exclude_space",
            lambda app, _mid: app.main_db.set_space_excluded("sp_r", True),
            ("space_not_authorized_or_unavailable",),
        )

    def test_02_cross_connection_delete_mid_encode(self) -> None:
        def _ext_delete(app: EDCACoreApp, mid: str) -> None:
            ext = sqlite3.connect(str(app.paths.main_db_path))
            ext.execute(
                "UPDATE memories SET deleted_at = ?, status = 'deleted', summary = '', verbatim_quote = '' WHERE memory_id = ?",
                (now_iso(), mid),
            )
            ext.execute("DELETE FROM memory_deliveries WHERE memory_id = ?", (mid,))
            ext.commit()
            ext.close()

        self._run_both_paths("cross_conn_delete", _ext_delete, ("empty", "skipped_by_trigger"))

    def test_02_edit_memory_mid_encode_retries_with_fresh_content(self) -> None:
        for use_index in (True, False):
            with self.subTest(use_index=use_index):
                with tempfile.TemporaryDirectory() as td:
                    data_dir = Path(td) / "d"
                    os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
                    os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1" if use_index else "0"
                    os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
                    app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
                    try:
                        base_mock = MockBGEAdapter(dim=8)
                        vec, _ = base_mock.encode_memories(["曜石蓝图暗号"])
                        app.main_db.create_space("空间E", space_id="sp_e")
                        app.main_db.upsert_connection("conn_e", "gemini_cli", "G", "1.0", "connected", True, ["sp_e"])
                        mem = app.main_db.create_memory(
                            "sp_e", "旧版摘要", "这是受保护内容：曜石蓝图暗号。",
                            vector=vec[0], vector_model=base_mock.model_path,
                        )
                        assert mem is not None
                        mid = mem["memory_id"]
                        entered = threading.Event()
                        release = threading.Event()
                        app.bge_holder = _holder_for(_BarrierMockBGE(dim=8, entered=entered, release=release))
                        box: List[Any] = []

                        def _w() -> None:
                            box.append(app.service().retrieve_k2_pack(
                                "曜石蓝图暗号是什么？", ["sp_e"], connection_id="conn_e",
                                record_delivery=True, explicit_search=True,
                            ))

                        th = threading.Thread(target=_w)
                        th.start()
                        self.assertTrue(entered.wait(timeout=5.0))
                        # Update summary mid-encode; retry should pick up fresh summary, never stale delivery.
                        app.main_db.update_memory_metadata(mid, summary="新版摘要V2", keywords=["曜石蓝图", "V2"])
                        release.set()
                        th.join(timeout=5.0)
                        res = box[0]
                        self.assertEqual(res["status"], "ok")
                        self.assertEqual(res["items"][0]["summary"], "新版摘要V2")
                        deliv_cnt = app.main_db.conn.execute(
                            "SELECT COUNT(*) FROM memory_deliveries WHERE memory_id = ?", (mid,)
                        ).fetchone()[0]
                        self.assertEqual(deliv_cnt, 1)
                    finally:
                        for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                            os.environ.pop(k, None)
                        app.close()


class TestIssue3UncommittedTransactionIsolation(unittest.TestCase):
    def _verify_isolation(self, use_index: bool) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "d"
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1" if use_index else "0"
            os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
            app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
            try:
                db = app.main_db
                db.upsert_connection("conn_tx", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                m = db.create_memory("personal", "已提交原版", "正式提交内容：翡翠灯塔。")
                assert m is not None
                mid = m["memory_id"]

                # Warm index.
                warm = app.service().retrieve_k2_pack("翡翠灯塔", ["personal"], connection_id="conn_tx", explicit_search=True)
                self.assertIn("翡翠灯塔", warm["records_text"])

                # Caller opens an uncommitted UPDATE keeping the query token!
                db.conn.execute(
                    "UPDATE memories SET summary = '未提交草稿', verbatim_quote = '未提交机密内容：翡翠灯塔草稿XYZ。' WHERE memory_id = ?",
                    (mid,),
                )
                self.assertTrue(db.conn.in_transaction)

                res = app.service().retrieve_k2_pack(
                    "翡翠灯塔", ["personal"],
                    connection_id="conn_tx",
                    explicit_search=True,
                    record_delivery=True,
                )

                # Must NOT return uncommitted text, and MUST NOT commit caller's transaction!
                self.assertNotIn("草稿XYZ", res["records_text"], f"Uncommitted draft leaked (use_index={use_index}): {res}")
                self.assertTrue(db.conn.in_transaction, f"retrieve_k2_pack committed caller transaction (use_index={use_index})!")

                # Caller rolls back.
                db.conn.rollback()
                self.assertFalse(db.conn.in_transaction)

                # Independent SQLite connection confirms original text intact and no delivery of uncommitted draft.
                ver = sqlite3.connect(str(app.paths.main_db_path))
                row = ver.execute("SELECT summary, verbatim_quote FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                self.assertEqual(row[0], "已提交原版")
                self.assertEqual(row[1], "正式提交内容：翡翠灯塔。")
                bad_deliv = ver.execute("SELECT COUNT(*) FROM memory_deliveries WHERE delivered_snippet LIKE '%草稿XYZ%'").fetchone()[0]
                ver.close()
                self.assertEqual(bad_deliv, 0)
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                app.close()

    def test_03_indexed_and_legacy_never_commit_or_leak_uncommitted_tx(self) -> None:
        with self.subTest(use_index=True):
            self._verify_isolation(use_index=True)
        with self.subTest(use_index=False):
            self._verify_isolation(use_index=False)

    def test_03_commit_after_isolated_read_becomes_visible_and_in_memory_busy(self) -> None:
        # 1. File-backed DB: commit after isolated read makes update visible on next query.
        with tempfile.TemporaryDirectory() as td:
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
            app = EDCACoreApp(data_dir=str(Path(td) / "d"), auto_load_models=False)
            try:
                db = app.main_db
                db.upsert_connection("conn_c", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                m = db.create_memory("personal", "初版", "初版内容：琥珀钟表。")
                assert m is not None
                db.conn.execute(
                    "UPDATE memories SET summary = '二版', verbatim_quote = '二版内容：琥珀钟表升级。' WHERE memory_id = ?",
                    (m["memory_id"],),
                )
                r_mid = app.service().retrieve_k2_pack("琥珀钟表", ["personal"], connection_id="conn_c", explicit_search=True, record_delivery=True)
                self.assertNotIn("升级", r_mid["records_text"])
                self.assertTrue(db.conn.in_transaction)
                db.conn.commit()
                r_post = app.service().retrieve_k2_pack("琥珀钟表", ["personal"], connection_id="conn_c", explicit_search=True, record_delivery=True)
                self.assertIn("升级", r_post["records_text"])
            finally:
                os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
                os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
                app.close()

        # 2. :memory: DB with open transaction returns busy_transaction without committing or leaking.
        from core.memory_index import MemoryIndexManager
        from core.retrieval_service import RetrievalAndMemoryService

        mem_db = DesktopDB(":memory:")
        try:
            mem_db.upsert_connection("conn_m", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
            m = mem_db.create_memory("personal", "内存原版", "内存正式内容：青玉印章。")
            assert m is not None
            idx = MemoryIndexManager()
            svc = RetrievalAndMemoryService(mem_db, SharedBGEHolder(), memory_index=idx)
            mem_db.conn.execute(
                "UPDATE memories SET verbatim_quote = '内存未提交草稿：青玉印章泄漏。' WHERE memory_id = ?",
                (m["memory_id"],),
            )
            res = svc.retrieve_k2_pack("青玉印章", ["personal"], connection_id="conn_m", explicit_search=True, record_delivery=True)
            self.assertEqual(res["status"], "busy_transaction")
            self.assertEqual(res["sent_count"], 0)
            self.assertTrue(mem_db.conn.in_transaction)
            mem_db.conn.rollback()
            self.assertEqual(
                mem_db.conn.execute("SELECT verbatim_quote FROM memories WHERE memory_id = ?", (m["memory_id"],)).fetchone()[0],
                "内存正式内容：青玉印章。",
            )
        finally:
            mem_db.close()

    def test_03_mid_encode_in_transaction_transition_never_commits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
            app = EDCACoreApp(data_dir=str(Path(td) / "d"), auto_load_models=False)
            try:
                base_mock = MockBGEAdapter(dim=8)
                vec, _ = base_mock.encode_memories(["黑曜石钥匙"])
                app.main_db.upsert_connection("conn_mt", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                m = app.main_db.create_memory("personal", "原版", "原版：黑曜石钥匙。", vector=vec[0], vector_model=base_mock.model_path)
                assert m is not None
                entered = threading.Event()
                release = threading.Event()
                app.bge_holder = _holder_for(_BarrierMockBGE(dim=8, entered=entered, release=release))
                box: List[Any] = []

                def _w() -> None:
                    box.append(app.service().retrieve_k2_pack(
                        "黑曜石钥匙是什么？", ["personal"], connection_id="conn_mt",
                        explicit_search=True, record_delivery=True,
                    ))

                th = threading.Thread(target=_w)
                th.start()
                self.assertTrue(entered.wait(timeout=5.0))
                with app.main_db._lock:
                    app.main_db.conn.execute(
                        "UPDATE memories SET verbatim_quote = '未提交：黑曜石钥匙草稿999。' WHERE memory_id = ?",
                        (m["memory_id"],),
                    )
                release.set()
                th.join(timeout=5.0)
                res = box[0]
                self.assertNotIn("草稿999", res["records_text"])
                self.assertFalse(res.get("delivery_recorded", True))
                self.assertTrue(app.main_db.conn.in_transaction)
                app.main_db.conn.rollback()
                ver = sqlite3.connect(str(app.paths.main_db_path))
                self.assertEqual(
                    ver.execute("SELECT verbatim_quote FROM memories WHERE memory_id = ?", (m["memory_id"],)).fetchone()[0],
                    "原版：黑曜石钥匙。",
                )
                self.assertEqual(ver.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0], 0)
                ver.close()
            finally:
                os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
                os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
                app.close()


class TestIssue4HandshakeDoesNotResumePaused(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "d"
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=3.0)
        self.client.call("POST", "/api/connections", {
            "connection_id": "conn_p",
            "agent_type": "gemini_cli",
            "allowed_spaces": ["personal"],
            "authorized": True,
            "status": "connected",
        })
        self.app.main_db.create_memory("personal", "测试记忆", "连接暂停测试内容：银色罗盘。")

    def tearDown(self) -> None:
        os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
        self.srv.shutdown()
        self.srv.server_close()
        self.app.close()
        self._tmp.cleanup()

    def test_04_paused_and_disconnected_stay_blocked_across_handshake_and_retries(self) -> None:
        # Pause connection.
        self.app.main_db.set_connection_status("conn_p", "paused", authorized=True)
        ret1 = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_p", "spaces": ["personal"], "query": "银色罗盘", "explicit_search": True})
        self.assertEqual(ret1["status"], "unauthorized_or_paused")

        # Handshake + retry must NOT resume paused connection.
        for _ in range(2):
            hs = self.client.call("POST", "/api/agent/handshake", {"connection_id": "conn_p"})
            self.assertFalse(hs.get("ok"), f"Handshake wrongly succeeded for paused connection: {hs}")
            self.assertEqual(self.app.main_db.get_connection("conn_p")["status"], "paused")

        ret2 = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_p", "spaces": ["personal"], "query": "银色罗盘", "explicit_search": True})
        self.assertEqual(ret2["status"], "unauthorized_or_paused")
        ing = self.client.call("POST", "/api/agent/ingest", {
            "connection_id": "conn_p", "agent_type": "gemini_cli", "session_id": "s1",
            "space_id": "personal", "turn_key": "tk_p1", "role": "user", "text": "暂停期间不应写入的决定。",
        })
        self.assertFalse(ing["accepted"])

        # Disconnected connection must NOT auto-reconnect on handshake.
        self.app.main_db.set_connection_status("conn_p", "disconnected", authorized=True)
        hs_disc = self.client.call("POST", "/api/agent/handshake", {"connection_id": "conn_p"})
        self.assertFalse(hs_disc.get("ok"))
        self.assertEqual(self.app.main_db.get_connection("conn_p")["status"], "disconnected")

        # Revoked connection stays unauthorized.
        self.app.main_db.set_connection_status("conn_p", "disconnected", authorized=False)
        hs_rev = self.client.call("POST", "/api/agent/handshake", {"connection_id": "conn_p"})
        self.assertFalse(hs_rev.get("ok"))
        self.assertFalse(self.app.main_db.get_connection("conn_p")["authorized"])

        # Explicit user reconnect resumes properly.
        self.client.call("POST", "/api/connections", {
            "connection_id": "conn_p", "agent_type": "gemini_cli",
            "allowed_spaces": ["personal"], "authorized": True, "status": "connected",
        })
        hs_ok = self.client.call("POST", "/api/agent/handshake", {"connection_id": "conn_p"})
        self.assertTrue(hs_ok.get("ok"))
        ret_ok = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_p", "spaces": ["personal"], "query": "银色罗盘", "explicit_search": True})
        self.assertEqual(ret_ok["status"], "ok")
        self.assertIn("银色罗盘", ret_ok["records_text"])

        # Distinguish global record-only pause vs private mode.
        self.client.call("POST", "/api/pause", {"mode": "manual"})
        ing_gp = self.client.call("POST", "/api/agent/ingest", {
            "connection_id": "conn_p", "agent_type": "gemini_cli", "session_id": "s2",
            "space_id": "personal", "turn_key": "tk_gp", "role": "user", "text": "全局暂停记录期间不应写入。",
        })
        self.assertFalse(ing_gp["accepted"])
        self.assertEqual(ing_gp["reason"], "paused_or_private_mode")
        # Record-only pause does NOT flip connection status and does NOT become private_mode block.
        self.assertEqual(self.app.main_db.get_connection("conn_p")["status"], "connected")
        ret_gp = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_p", "spaces": ["personal"], "query": "银色罗盘", "explicit_search": True})
        self.assertEqual(ret_gp["status"], "ok")

        # Private mode blocks both retrieve and ingest.
        self.client.call("POST", "/api/pause", {"mode": "private"})
        ret_priv = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_p", "spaces": ["personal"], "query": "银色罗盘", "explicit_search": True})
        self.assertEqual(ret_priv["status"], "blocked_private_mode")


class TestIssue5EarlyTriggerOffStillRunsTrigger(unittest.TestCase):
    def test_05_all_four_flag_combinations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "d"
            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
            try:
                app.main_db.upsert_connection("conn_t", "gemini_cli", "G", "1.0", "connected", True, ["personal"])
                app.main_db.create_memory("personal", "打招呼记忆", "上次见面用户说了你好。")

                for idx_flag in ("0", "1"):
                    for early_flag in ("0", "1"):
                        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = idx_flag
                        os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = early_flag
                        with self.subTest(index=idx_flag, early=early_flag):
                            r = app.service().retrieve_k2_pack("你好", ["personal"], connection_id="conn_t", explicit_search=False)
                            self.assertEqual(r["status"], "skipped_by_trigger", f"flag=({idx_flag},{early_flag}) got {r}")
                            self.assertEqual(r["close_reason"], "common_trigger_greeting")
                            self.assertEqual(r["sent_count"], 0)
                            self.assertEqual(r["records_text"], "")

                            rexp = app.service().retrieve_k2_pack("你好", ["personal"], connection_id="conn_t", explicit_search=True)
                            self.assertEqual(rexp["status"], "ok")
                            self.assertEqual(rexp["sent_count"], 1)
                            self.assertIn("你好", rexp["records_text"])
            finally:
                for k in ("EDCA_DISABLE_MODEL_AUTOLOAD", "EDCA_ENABLE_MEMORY_INDEX", "EDCA_ENABLE_EARLY_TRIGGER"):
                    os.environ.pop(k, None)
                app.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
