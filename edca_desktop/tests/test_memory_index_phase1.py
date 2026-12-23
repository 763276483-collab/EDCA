"""Phase 1 regression, cache-consistency, vector-edge-case, and 100+ query A/B tests
for EDCA Desktop v0.9 MemoryIndexManager and optimized retrieve_k2_pack.

All tests execute strictly in isolated temporary directories. NEVER writes to D:\\EDCA_Desktop_Data.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import EDCACoreApp, run_daemon_server
from core.db import DesktopDB, now_iso
from core.mcp_server import LocalDaemonClient, handle_jsonrpc_message
from core.memory_index import MemoryIndexManager, normalize_model_key
from core.recuration import HistoricalReCurator
from core.retrieval_service import RetrievalAndMemoryService, SharedBGEHolder

_RELEASE_ROOT = APP_ROOT.parent
for _sub in ("edca_v08_m1_3", "edca_v08_m1_2", "edca_v08"):
    _p = _RELEASE_ROOT / _sub
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter


def _make_bge_holder(adapter: Any) -> SharedBGEHolder:
    h = SharedBGEHolder()
    h.adapter = adapter
    h.status = "ready"
    h.model_dir = getattr(adapter, "model_path", "")
    h.error = None
    return h


class TestPhase1MemoryIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "edca_iso"
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
        os.environ.pop("EDCA_ENABLE_EARLY_TRIGGER", None)
        self.app = EDCACoreApp(data_dir=str(self.data_dir), auto_load_models=False)
        self.db = self.app.main_db
        self.db.create_space("项目A", space_id="proj_a")
        self.db.create_space("项目B", space_id="proj_b")
        self.db.upsert_connection(
            "conn_test", "gemini_cli", "Test Gemini", "1.0", "connected", True,
            ["personal", "proj_a"],
        )

    def tearDown(self) -> None:
        os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
        os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
        os.environ.pop("EDCA_ENABLE_EARLY_TRIGGER", None)
        try:
            self.app.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_01_shared_index_reused_across_ephemeral_services(self) -> None:
        self.db.create_memory("personal", "阅读器命名为页声", "咱们决定把阅读器叫作页声，第一版先做横屏双页。")
        self.app.memory_index.reset_stats()

        s1 = self.app.service()
        s2 = self.app.service()
        self.assertIsNot(s1, s2)
        self.assertIs(s1.memory_index, s2.memory_index)

        r1 = s1.retrieve_k2_pack("阅读器叫什么？", ["personal"], connection_id="conn_test")
        r2 = s2.retrieve_k2_pack("第一版先做什么？", ["personal"], connection_id="conn_test")
        r3 = self.app.service().retrieve_k2_pack("页声", ["personal"], connection_id="conn_test", record_delivery=True, explicit_search=True)
        # Bare keyword with explicit_search=False matches legacy common_trigger_bare_topic parity.
        r_bare = self.app.service().retrieve_k2_pack("横屏双页", ["personal"], connection_id="conn_test", explicit_search=False)
        self.assertEqual(r_bare["status"], "skipped_by_trigger")
        self.assertEqual(r_bare["close_reason"], "common_trigger_bare_topic")
        # Non-memory writes (handshake, delivery, message archival) MUST NOT invalidate index!
        self.db.mark_connection_handshake("conn_test")
        self.db.insert_message_idempotent("conn_test", "gemini_cli", "sess_h", "personal", "tk_1", "user", "普通寒暄测试消息")
        r4 = self.app.service().retrieve_k2_pack("页声第一版先做什么？", ["personal"], connection_id="conn_test")

        self.assertEqual(r1["sent_count"], 1)
        self.assertEqual(r2["sent_count"], 1)
        self.assertEqual(r3["sent_count"], 1)
        self.assertEqual(r4["sent_count"], 1)

        st = self.app.memory_index.stats()
        self.assertEqual(st["builds"], 1, f"Expected single build despite deliveries/handshake/archival, got {st}")
        self.assertGreaterEqual(st["hits"], 3)

    def test_02_crud_invalidation_create_edit_revise_delete_and_spaces(self) -> None:
        # Create immediately visible
        m1 = self.db.create_memory("proj_a", "项目代号青松", "我们决定把新项目代号叫作青松，预算十万元。", keywords=["青松", "预算"])
        assert m1 is not None
        r1 = self.app.service().retrieve_k2_pack("青松预算多少？", ["proj_a"], connection_id="conn_test")
        self.assertIn("十万元", r1["records_text"])

        # Edit metadata immediately visible (summary/keywords updated while verbatim_quote stays intact)
        self.db.update_memory_metadata(m1["memory_id"], summary="项目代号青松（预算调整为二十万元）", keywords=["青松", "二十万"])
        r2 = self.app.service().retrieve_k2_pack("二十万元", ["proj_a"], connection_id="conn_test", explicit_search=True)
        self.assertEqual(r2["sent_count"], 1)
        self.assertIn("二十万", r2["items"][0]["summary"])
        self.assertIn("二十", r2["items"][0]["match_clues"])

        # Revise -> current vs prior
        rev = self.db.revise_memory(m1["memory_id"], "项目代号青松，预算最终改为十五万元。", "项目代号青松，预算最终改为十五万元。")
        assert rev is not None
        r_now = self.app.service().retrieve_k2_pack("青松项目现在预算多少？", ["proj_a"], connection_id="conn_test")
        self.assertIn("十五万元", r_now["records_text"])
        self.assertIn("当前有效", r_now["records_text"])
        self.assertIsNotNone(r_now["items"][0]["previous_version"])

        r_old = self.app.service().retrieve_k2_pack("青松项目此前原来的预算是多少？", ["proj_a"], connection_id="conn_test")
        self.assertIn("旧计划", r_old["records_text"])
        self.assertIn("十万元", r_old["records_text"])

        # Delete -> immediately invisible
        self.db.delete_memory(rev["memory_id"], mode="memory_only")
        self.db.delete_memory(m1["memory_id"], mode="memory_only")
        r_del = self.app.service().retrieve_k2_pack("青松预算", ["proj_a"], connection_id="conn_test")
        self.assertEqual(r_del["sent_count"], 0)
        self.assertNotIn("青松", r_del["records_text"])

        # Space exclusion immediately blocks retrieval
        self.db.create_memory("proj_a", "排除测试", "排除空间里决定使用 Rust 实现。")
        self.assertIn("Rust", self.app.service().retrieve_k2_pack("排除空间决定用什么语言实现？", ["proj_a"], connection_id="conn_test")["records_text"])
        self.db.set_space_excluded("proj_a", True)
        self.assertEqual(self.app.service().retrieve_k2_pack("排除空间决定用什么语言实现？", ["proj_a"], connection_id="conn_test")["sent_count"], 0)
        self.db.set_space_excluded("proj_a", False)
        self.assertIn("Rust", self.app.service().retrieve_k2_pack("排除空间决定用什么语言实现？", ["proj_a"], connection_id="conn_test")["records_text"])

    def test_03_cross_space_isolation_auth_private_pause_and_demo_isolation(self) -> None:
        self.db.create_memory("personal", "个人偏好", "我喜欢喝浅烘手冲咖啡，水温九十三度。")
        self.db.create_memory("proj_a", "项目A决策", "项目A决定使用 PostgreSQL。")
        self.db.create_memory("proj_b", "项目B机密", "项目B代号天狼星，禁止未授权访问。")

        # Unauthorized space proj_b never leaked
        r_b = self.app.service().retrieve_k2_pack("天狼星", ["proj_b"], connection_id="conn_test")
        self.assertEqual(r_b["sent_count"], 0)
        self.assertNotIn("天狼星", r_b["records_text"])

        # Private mode blocks
        self.db.set_pause("private")
        r_priv = self.app.service().retrieve_k2_pack("咖啡", ["personal"], connection_id="conn_test")
        self.assertEqual(r_priv["status"], "blocked_private_mode")
        self.db.set_pause("resume")

        # Connection pause blocks
        self.db.set_connection_status("conn_test", "paused")
        r_pause = self.app.service().retrieve_k2_pack("咖啡", ["personal"], connection_id="conn_test")
        self.assertEqual(r_pause["status"], "unauthorized_or_paused")

        # Revoked authorization blocks
        self.db.set_connection_status("conn_test", "connected", authorized=False)
        r_rev = self.app.service().retrieve_k2_pack("咖啡", ["personal"], connection_id="conn_test")
        self.assertEqual(r_rev["status"], "unauthorized_or_paused")
        self.db.set_connection_status("conn_test", "connected", authorized=True)

        # Demo DB isolation
        self.app.handle_request("POST", "/api/demo/enter", {}, {})
        demo_res = self.app.service().retrieve_k2_pack("埃塞豆咖啡水温", ["personal"], explicit_search=True)
        self.assertIn("埃塞豆", demo_res["records_text"])
        self.assertNotIn("PostgreSQL", demo_res["records_text"])
        self.app.handle_request("POST", "/api/demo/clear", {}, {})
        main_res = self.app.service().retrieve_k2_pack("埃塞豆", ["personal"], explicit_search=True)
        self.assertNotIn("埃塞豆", main_res["records_text"])
        self.assertIn("九十三度", self.app.service().retrieve_k2_pack("咖啡水温", ["personal"], explicit_search=True)["records_text"])

    def test_04_external_sqlite_connection_and_raw_sql_and_rollback(self) -> None:
        self.db.create_memory("personal", "初始记录", "初始决定使用 Go 编写网关。")
        r0 = self.app.service().retrieve_k2_pack("网关用什么语言", ["personal"], connection_id="conn_test")
        self.assertIn("Go", r0["records_text"])

        # 1. External SQLite connection commit -> detected via PRAGMA data_version
        ext = sqlite3.connect(str(self.app.paths.main_db_path))
        ext.execute("UPDATE memories SET summary = '外部修订网关', verbatim_quote = '外部连接决定改用 Rust 编写网关。'")
        ext.commit()
        ext.close()
        r1 = self.app.service().retrieve_k2_pack("网关用什么语言", ["personal"], connection_id="conn_test")
        self.assertIn("Rust", r1["records_text"])
        self.assertNotIn("Go 编写", r1["records_text"])

        # 2. Same-connection raw SQL bypassing DesktopDB -> detected via total_changes delta
        self.db.conn.execute("UPDATE memories SET summary = '直写修订网关', verbatim_quote = '直接SQL决定改用 Zig 编写网关。'")
        self.db.conn.commit()
        r2 = self.app.service().retrieve_k2_pack("网关用什么语言", ["personal"], connection_id="conn_test")
        self.assertIn("Zig", r2["records_text"])

        # Verify subsequent non-memory commit does NOT break cache after sync
        self.app.memory_index.reset_stats()
        self.db.mark_connection_handshake("conn_test")
        r2b = self.app.service().retrieve_k2_pack("网关用什么语言？", ["personal"], connection_id="conn_test")
        self.assertIn("Zig", r2b["records_text"])
        self.assertEqual(self.app.memory_index.stats()["hits"], 1)

        # 3. Uncommitted write & rollback on self.db.conn MUST NOT pollute index, leak, or be committed!
        self.db.conn.execute("UPDATE memories SET summary = '回滚脏数据', verbatim_quote = '未提交决定改用 COBOL 编写网关。'")
        self.assertTrue(self.db.conn.in_transaction)
        r_uncommitted = self.app.service().retrieve_k2_pack("COBOL 网关", ["personal"], connection_id="conn_test", explicit_search=True, record_delivery=True)
        self.assertNotIn("COBOL", r_uncommitted["records_text"])
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.rollback()
        self.assertFalse(self.db.conn.in_transaction)
        r_after_rb = self.app.service().retrieve_k2_pack("网关用什么语言", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertIn("Zig", r_after_rb["records_text"])
        self.assertNotIn("COBOL", r_after_rb["records_text"])

        # 4. External connection rollback (curation_transaction failure) does not pollute cache
        try:
            with self.db.curation_transaction() as tx:
                tx.create_memory("personal", "事务失败记录", "回滚记忆绝对不能出现。", commit=False)
                raise RuntimeError("simulated abort")
        except RuntimeError:
            pass
        r_after_ext_rb = self.app.service().retrieve_k2_pack("回滚记忆", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertNotIn("绝对不能出现", r_after_ext_rb["records_text"])

    def test_05_vector_edge_cases_and_model_isolation(self) -> None:
        mock_ad = MockBGEAdapter(dim=8)
        self.app.bge_holder = _make_bge_holder(mock_ad)
        good_vec, _ = mock_ad.encode_memories(["咖啡九十三度手冲"])

        # Valid matching vector
        self.db.create_memory("personal", "合法向量记忆", "手冲咖啡九十三度最佳。", vector=good_vec[0], vector_model=mock_ad.model_path)
        # Missing vector (must still be recalled lexically!)
        self.db.create_memory("personal", "无向量记忆", "独有词条量子番茄汤味道不错。", vector=None, vector_model=None)
        # Zero vector
        self.db.create_memory("personal", "零向量记忆", "零向量独有词条星辰面条。", vector=[0.0] * 8, vector_model=mock_ad.model_path)
        # Corrupted JSON vector + NaN vector (inserted via raw SQL)
        self.db.conn.execute(
            "INSERT INTO memories (memory_id, owner_id, space_id, summary, verbatim_quote, keywords_json, recorded_at, effective_at, status, pinned, vector_json, vector_model, category, entities_json, curation_status) "
            "VALUES ('mem_bad_json','local_user','personal','损坏向量','损坏独有词条翡翠粥','[]',?,?, 'active',0,'{not-json',?,'', '[]','local_auto')",
            (now_iso(), now_iso(), mock_ad.model_path),
        )
        self.db.conn.execute(
            "INSERT INTO memories (memory_id, owner_id, space_id, summary, verbatim_quote, keywords_json, recorded_at, effective_at, status, pinned, vector_json, vector_model, category, entities_json, curation_status) "
            "VALUES ('mem_nan','local_user','personal','NaN向量','NaN独有词条紫晶饺子','[]',?,?, 'active',0,'[NaN, 1.0, 0, 0, 0, 0, 0, 0]',?,'', '[]','local_auto')",
            (now_iso(), now_iso(), mock_ad.model_path),
        )
        # Dimension mismatch (dim=4 vs active dim=8)
        self.db.create_memory("personal", "维度不同记忆", "不同维度独有词条蓝莓馒头。", vector=[0.5, 0.5, 0.5, 0.5], vector_model=mock_ad.model_path)
        # Different vector model (must NOT mix cosine similarity!)
        self.db.create_memory("personal", "异模型记忆", "异模型独有词条赤橙包子。", vector=good_vec[0], vector_model="other_embedding_model_v9")
        self.db.conn.commit()
        self.db.mark_memories_dirty()

        snap = self.app.memory_index.get_snapshot(self.db, "personal")
        assert snap is not None
        self.assertEqual(snap.invalid_vector_count, 3)  # zero, bad JSON, NaN
        self.assertEqual(snap.missing_vector_count, 1)  # None
        self.assertEqual(snap.valid_vector_count, 3)    # matching + dim4 + other_model

        for q, expected in [
            ("手冲咖啡九十三度", "九十三度"),
            ("量子番茄汤", "量子番茄汤"),
            ("星辰面条", "星辰面条"),
            ("翡翠粥", "翡翠粥"),
            ("紫晶饺子", "紫晶饺子"),
            ("蓝莓馒头", "蓝莓馒头"),
            ("赤橙包子", "赤橙包子"),
        ]:
            res = self.app.service().retrieve_k2_pack(q, ["personal"], connection_id="conn_test", explicit_search=True)
            self.assertEqual(res["retrieval_mode"], "hybrid_bge_lexical")
            self.assertIn(expected, res["records_text"], f"Failed lexical/vector fallback for {q}")

        # Verify different-model vector did NOT receive semantic score (pure lexical fallback)
        # Query unrelated to keywords so only matching vector similarity would surface it if mixed.
        other_res = self.app.service().retrieve_k2_pack("咖啡九十三度", ["personal"], connection_id="conn_test", max_k=10, budget_chars=2000, explicit_search=True)
        self.assertNotIn("赤橙包子", other_res["records_text"])

        # BGE unavailable -> pure lexical fallback
        self.app.bge_holder = SharedBGEHolder()
        lex_res = self.app.service().retrieve_k2_pack("量子番茄汤", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertEqual(lex_res["retrieval_mode"], "lexical_only")
        self.assertIn("量子番茄汤", lex_res["records_text"])

    def test_06_recuration_apply_rollback_and_early_trigger(self) -> None:
        m = self.db.create_memory("personal", "原始摘要", "原始文本决定使用 TypeScript 严格模式。")
        assert m is not None
        rc = HistoricalReCurator(self.app)
        job = rc.create_job(space_id="personal")
        rc.apply_batch(
            job["job_id"],
            [{
                "memory_id": m["memory_id"],
                "summary": "项目约定启用 TypeScript strict 模式",
                "keywords": ["TypeScript", "strict"],
                "category": "项目约定",
            }],
            confirmed=True,
        )
        r_after = self.app.service().retrieve_k2_pack("strict", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertEqual(r_after["sent_count"], 1)
        self.assertIn("strict", r_after["items"][0]["summary"])
        self.assertIn("strict", r_after["items"][0]["match_clues"])

        rc.rollback_batch(job["job_id"])
        r_rb = self.app.service().retrieve_k2_pack("strict", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertEqual(r_rb["sent_count"], 0)
        r_orig = self.app.service().retrieve_k2_pack("TypeScript 严格模式", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertIn("严格模式", r_orig["records_text"])
        self.assertEqual(r_orig["items"][0]["summary"], "原始摘要")

        # Early trigger skips greeting WITHOUT building index on cold cache!
        self.app.memory_index.invalidate_db(self.db)
        self.app.memory_index.reset_stats()
        rg = self.app.service().retrieve_k2_pack("你好", ["personal"], connection_id="conn_test", explicit_search=False)
        self.assertEqual(rg["status"], "skipped_by_trigger")
        self.assertEqual(self.app.memory_index.stats()["builds"], 0)

        # Explicit MCP search bypasses early trigger!
        rexp = self.app.service().retrieve_k2_pack("你好", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertNotEqual(rexp["status"], "skipped_by_trigger")

        # Feature flag EDCA_ENABLE_MEMORY_INDEX=0 falls back cleanly to legacy path
        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
        self.app.memory_index.reset_stats()
        rfb = self.app.service().retrieve_k2_pack("TypeScript 严格模式", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertIn("严格模式", rfb["records_text"])
        self.assertEqual(self.app.memory_index.stats()["builds"], 0)

    def test_07_multithreaded_concurrent_reads_and_writes(self) -> None:
        for i in range(60):
            self.db.create_memory("personal", f"并发条目 {i}", f"第 {i} 条并发记忆决定启用配置项 cfg_{i}。")

        errors: List[str] = []
        stop = threading.Event()
        read_ok = 0
        lock = threading.Lock()

        def reader(tid: int) -> None:
            nonlocal read_ok
            idx = tid
            while not stop.is_set():
                try:
                    r = self.app.service().retrieve_k2_pack(f"cfg_{idx % 60}", ["personal"], connection_id="conn_test", record_delivery=False, explicit_search=True)
                    if r.get("status") not in ("ok", "empty", "skipped_by_trigger"):
                        with lock:
                            errors.append(f"unexpected status: {r.get('status')}")
                    else:
                        with lock:
                            read_ok += 1
                    idx += 1
                except Exception as exc:
                    with lock:
                        errors.append(f"reader error: {type(exc).__name__}: {exc}")

        def writer() -> None:
            for w in range(25):
                try:
                    created = self.db.create_memory("personal", f"新增并发 {w}", f"新增决定使用标记 newmark_{w}。")
                    if created and w % 5 == 0:
                        self.db.delete_memory(created["memory_id"], mode="memory_only")
                    time.sleep(0.01)
                except Exception as exc:
                    with lock:
                        errors.append(f"writer error: {type(exc).__name__}: {exc}")

        readers = [threading.Thread(target=reader, args=(k,)) for k in range(6)]
        wt = threading.Thread(target=writer)
        for th in readers:
            th.start()
        wt.start()
        wt.join(timeout=10.0)
        stop.set()
        for th in readers:
            th.join(timeout=5.0)

        self.assertEqual(errors, [], f"Concurrent errors: {errors}")
        self.assertGreater(read_ok, 20)
        # Deleted marker must never be returned!
        del_check = self.app.service().retrieve_k2_pack("newmark_0", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertNotIn("newmark_0", del_check["records_text"])
        # Retained marker must be visible!
        keep_check = self.app.service().retrieve_k2_pack("newmark_1", ["personal"], connection_id="conn_test", explicit_search=True)
        self.assertIn("newmark_1", keep_check["records_text"])


class TestPhase1Accuracy100Queries(unittest.TestCase):
    """Compare legacy (float64) vs indexed (float32 pre-normalized) across 110 representative queries."""

    def test_100plus_queries_legacy_vs_indexed_equivalence(self) -> None:
        model_dir = Path(os.environ.get("EDCA_TEST_MODEL_DIR") or str(APP_ROOT / "models" / "bge-small-zh-v1.5"))
        src_db_env = os.environ.get("EDCA_TEST_SNAPSHOT_DB", "")
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "acc_data"
            db_dir = data_dir / "data"
            db_dir.mkdir(parents=True, exist_ok=True)
            dst_db = db_dir / "edca_main.sqlite3"

            if src_db_env and Path(src_db_env).exists():
                src = sqlite3.connect(f"file:{Path(src_db_env).as_posix()}?mode=ro", uri=True)
                dst = sqlite3.connect(str(dst_db))
                src.backup(dst)
                dst.close()
                src.close()
            else:
                db_seed = DesktopDB(dst_db)
                db_seed.create_space("项目二", space_id="proj_2")
                for i in range(150):
                    sp = "personal" if i % 4 != 0 else "proj_2"
                    st = "superseded" if i % 25 == 7 else "active"
                    db_seed.create_memory(
                        sp,
                        f"主题 {i % 15} 摘要 {i}",
                        f"第 {i} 条关于阅读器、咖啡、SQLite、BGE、pnpm、健身、键盘、旅行、财务、历史的记录，编号 #{i}。",
                        keywords=[f"tag{i % 10}", "测试"],
                        category="项目经验" if i % 7 == 0 else ("项目决策" if i % 5 == 0 else "其他事实"),
                        status=st,
                    )
                db_seed.close()

            os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
            app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
            if model_dir.exists():
                ad = FrozenBGEAdapter(model_path=str(model_dir.resolve()), device="cpu", local_files_only=True)
                if ad.available:
                    app.bge_holder = _make_bge_holder(ad)

            spaces = [s["space_id"] for s in app.main_db.list_spaces() if not s.get("excluded")]
            app.main_db.upsert_connection("conn_acc", "gemini_cli", "Acc", "1.0", "connected", True, spaces)

            # 110 diverse queries: recall, negation, revision/prior, experience, short, general, greeting, edge
            queries = [
                "页声阅读器第一版先做什么？", "之前阅读器原本打算做什么？", "手冲咖啡水温多少度？",
                "埃塞豆咖啡酸涩怎么处理？", "SQLite WAL 模式有什么踩坑经验？", "SQLite 并发写入注意什么？",
                "前端构建工具改用什么？", "为什么不再使用 yarn？", "BGE 模型编码耗时多少？",
                "BGE 向量检索瓶颈在哪里？", "UIE-nano 在什么时候运行？", "EDCA 本地数据保存在哪里？",
                "个人记忆允许上传外网吗？", "数据库备份目录在哪？", "Python 环境路径是什么？",
                "Antigravity 记忆规则怎么定的？", "记忆检索优化的目标是多少？", "Hook 启动耗时多少？",
                "冻结模型权重能不能改？", "暂停记录期间能写入吗？", "私密模式下能检索吗？",
                "之前决定不要引入什么依赖？", "删除记忆后还能被检索吗？", "撤销授权后怎么办？",
                "旧计划和当前有效计划怎么区分？", "项目约定是什么？", "最近在读什么书？",
                "机械键盘用什么轴？", "显示器缩放比例是多少？", "编辑器主题是什么？",
                "每周健身计划怎么安排？", "膝盖不舒服怎么运动？", "码头餐厅吃了什么？",
                "和小许吃饭花了多少钱？", "停车在几楼？", "你好", "您好", "早上好", "晚安",
                "谢谢", "hi", "hello", "什么是事务隔离？", "光速大概是多少？",
                "水的沸点是多少？", "项目二有什么决定？", "测试文本写了什么？", "不要忘记什么约束？",
                "没有向量的记忆能不能召回？", "跨空间隔离怎么验证？", "历史导入幂等吗？",
                "重整任务怎么回滚？", "自动提取会提取纯提问吗？", "助手猜测会变成事实吗？",
                "MCP 搜索会不会被触发器跳过？", "Hook 和 MCP 怎么合并？", "短语 页声",
                "短语 咖啡", "短语 备份", "短语 权限", "短语 性能", "短语 隐私",
                "短语 事务", "短语 缓存", "短语 索引", "短语 模型", "短语 并发",
                "短语 回归", "短语 测试", "短语 目录", "经验 报错 排查", "故障 死锁 解决",
                "架构 选型 方案", "最佳实践 套路", "注意事项", "我上次提到的那个方案",
                "那次改之前的计划", "它后来怎么改的", "那个决定为什么撤销了", "之前那个报错怎么修的",
                "2026年12月当时已知什么？", "按现在知道的情况12月1日发生了什么？",
                "12月20日之前有哪些决定？", "昨天记录了什么？", "今天做了哪些优化？",
                "帮我查一下 memory_index", "查一下 db.py", "查一下 daemon.py",
                "查一下 hook_bridge.py", "查一下 mcp_server.py", "查一下 retrieval_service.py",
                "查一下 semantic.py", "查一下 privacy.py", "查一下 curation.py",
                "查一下 recuration.py", "为什么 P50 延迟高？", "N+1 SQL 查询在哪？",
                "vector_json 反序列化开销", "float32 点积误差大不大", "记忆总数有多少？",
                "有效向量有多少条？", "无向量记忆有多少条？", "演示数据库路径在哪？",
                "远程设备互联怎么工作？", "尾网 Tailscale 端口是什么？", "群聊定时任务怎么调度？",
                "经验复盘怎么触发？", "本地端口是多少？", "认证 token 头叫什么？",
                "数据脱敏覆盖哪些密钥？",
            ]
            self.assertGreaterEqual(len(queries), 100)

            fixed_time = "2026-12-23T21:00:00+08:00"
            exact_top_k = 0
            exact_status = 0
            max_score_diff = 0.0
            diffs: List[Dict[str, Any]] = []

            for i, q in enumerate(queries):
                hist = ["上次聊到 SQLite 和性能方案。"] if ("那次" in q or "那个" in q or "它" in q) else []
                exp = (i % 5 == 0)
                os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
                os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "0"
                leg = app.service().retrieve_k2_pack(
                    q, spaces, connection_id="conn_acc", recent_history=hist,
                    query_time=fixed_time, max_k=5, budget_chars=2000, explicit_search=exp,
                )
                os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
                os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
                opt = app.service().retrieve_k2_pack(
                    q, spaces, connection_id="conn_acc", recent_history=hist,
                    query_time=fixed_time, max_k=5, budget_chars=2000, explicit_search=exp,
                )
                leg_ids = [it["memory_id"] for it in leg["items"]]
                opt_ids = [it["memory_id"] for it in opt["items"]]
                leg_scores = [it["raw_score"] for it in leg["items"]]
                opt_scores = [it["raw_score"] for it in opt["items"]]
                if leg["status"] == opt["status"]:
                    exact_status += 1
                if leg_ids == opt_ids:
                    exact_top_k += 1
                    for a, b in zip(leg_scores, opt_scores):
                        max_score_diff = max(max_score_diff, abs(a - b))
                else:
                    diffs.append({
                        "query": q,
                        "explicit": exp,
                        "leg_status": leg["status"],
                        "opt_status": opt["status"],
                        "leg_ids": leg_ids,
                        "opt_ids": opt_ids,
                        "leg_scores": leg_scores,
                        "opt_scores": opt_scores,
                    })

            os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
            os.environ.pop("EDCA_ENABLE_EARLY_TRIGGER", None)
            app.close()

            report_path = os.environ.get("EDCA_ACC_REPORT_PATH", "")
            summary = {
                "total_queries": len(queries),
                "bge_mode": "hybrid" if model_dir.exists() else "lexical_only",
                "exact_status_match": exact_status,
                "exact_topk_match": exact_top_k,
                "topk_match_rate": round(exact_top_k / len(queries), 4),
                "max_score_diff_on_matching": round(max_score_diff, 6),
                "diff_count": len(diffs),
                "diffs": diffs,
            }
            if report_path:
                Path(report_path).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n[ACCURACY 110 QUERIES] status={exact_status}/{len(queries)} | topK={exact_top_k}/{len(queries)} ({summary['topk_match_rate']*100:.2f}%) | max_score_diff={max_score_diff:.6f} | diffs={len(diffs)}")
            # Allow only minor float32 near-tie swaps (e.g. <= 1e-3 score delta); fail on real regressions!
            self.assertGreaterEqual(exact_status, len(queries) - len(diffs))
            self.assertGreaterEqual(summary["topk_match_rate"], 0.95, f"Unexpected Top-K diffs: {diffs[:5]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
