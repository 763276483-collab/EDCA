"""Regression & accuracy parity tests for P0/P1/P2 speed optimizations."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE_ROOT = ROOT.parent
for p in (ROOT, RELEASE_ROOT / "edca_v08_m1_3", RELEASE_ROOT / "edca_v08_m1_2", RELEASE_ROOT / "edca_v08"):
    if p.exists() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

import numpy as np

from core.db import DesktopDB
from core.hook_bridge import _scan_transcript_tail
from core.ipc_client import LocalDaemonClient
from core.memory_index import MemoryIndexManager
from core.retrieval_service import (
    AsyncEnrichmentWorker,
    RetrievalAndMemoryService,
    SharedBGEHolder,
    SharedUIEHolder,
)
from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter


class TestSpeedOptimizations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="edca_speed_test_")
        self.db_path = Path(self._tmp) / "edca_test.sqlite3"

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _make_mock_bge_holder(self) -> SharedBGEHolder:
        holder = SharedBGEHolder()
        holder.adapter = MockBGEAdapter(dim=64)
        holder.status = "ready"
        holder.model_dir = "dryrun_mock_bge"
        return holder

    def test_01_incremental_memory_index_exact_parity(self) -> None:
        db = DesktopDB(self.db_path)
        try:
            bge = self._make_mock_bge_holder()
            idx_inc = MemoryIndexManager()
            svc_inc = RetrievalAndMemoryService(db, bge_holder=bge, memory_index=idx_inc)

            db.create_space("项目A", kind="project", space_id="proj_a")
            db.upsert_connection("conn_1", "claude_code", "Claude", "1.0", "connected", True, ["personal", "proj_a"])

            # Seed 25 memories with vectors
            mids = []
            for i in range(25):
                sp = "personal" if i % 2 == 0 else "proj_a"
                txt = f"第{i}条决定：项目名称为星澜{i}号，核心目标为加速 SQLite 与检索索引并保持零精度损失。"
                vecs, _ = bge.adapter.encode_memories([txt])
                m = db.create_memory(
                    space_id=sp,
                    kind="decision",
                    modality="actual",
                    summary=txt,
                    verbatim_quote=txt,
                    source_agent="claude_code",
                    keywords=[f"星澜{i}", "SQLite", "索引优化"],
                    entities=[f"星澜{i}号"],
                    category="项目决策",
                    vector=vecs[0],
                    vector_model=bge.adapter.model_path,
                )
                mids.append(m["memory_id"])

            # Warm initial snapshot
            snap0 = idx_inc.get_snapshot(db, "personal")
            self.assertIsNotNone(snap0)
            self.assertEqual(len(snap0.entries), 13)

            # Mutate: create, update metadata, revise, soft-delete
            extra_txt = "我们决定在 2026 年底统一使用增量快照补丁来消除 366ms 全表重建。"
            evec, _ = bge.adapter.encode_memories([extra_txt])
            m_new = db.create_memory(
                space_id="personal",
                kind="decision",
                modality="actual",
                summary=extra_txt,
                verbatim_quote=extra_txt,
                source_agent="claude_code",
                keywords=["增量快照", "全表重建"],
                entities=["EDCA"],
                category="项目决策",
                vector=evec[0],
                vector_model=bge.adapter.model_path,
            )
            db.update_memory_metadata(mids[0], keywords=["星澜0", "已修订标签"], category="项目约定")
            db.revise_memory(mids[2], "星澜2号改为优先优化星图与增量索引。", "星澜2号改为优先优化星图与增量索引。")
            db.delete_memory(mids[4])

            # Patch incrementally and compare bit-for-bit against fresh cold index
            snap_inc = idx_inc.get_snapshot(db, "personal")
            idx_cold = MemoryIndexManager()
            snap_cold = idx_cold.get_snapshot(db, "personal")
            self.assertIsNotNone(snap_inc)
            self.assertIsNotNone(snap_cold)

            self.assertEqual([e.memory_id for e in snap_inc.entries], [e.memory_id for e in snap_cold.entries])
            self.assertEqual([e.version_sig for e in snap_inc.entries], [e.version_sig for e in snap_cold.entries])
            self.assertEqual([e.d_terms for e in snap_inc.entries], [e.d_terms for e in snap_cold.entries])
            self.assertEqual(len(snap_inc.vector_groups), len(snap_cold.vector_groups))
            for g1, g2 in zip(snap_inc.vector_groups, snap_cold.vector_groups):
                self.assertEqual(g1.model_key, g2.model_key)
                self.assertTrue(np.array_equal(g1.entry_indices, g2.entry_indices))
                self.assertTrue(np.allclose(g1.matrix, g2.matrix, atol=0.0))

            # Compare retrieval results & scores across queries
            svc_cold = RetrievalAndMemoryService(db, bge_holder=bge, memory_index=idx_cold)
            fixed_qt = "2026-12-26T19:00:00+08:00"
            for q in (
                "增量快照补丁消除全表重建",
                "星澜2号优先优化什么",
                "星澜0号已修订标签",
                "SQLite 索引优化零精度损失",
            ):
                r_inc = svc_inc.retrieve_k2_pack(q, ["personal", "proj_a"], query_time=fixed_qt, explicit_search=True, record_delivery=False)
                r_cold = svc_cold.retrieve_k2_pack(q, ["personal", "proj_a"], query_time=fixed_qt, explicit_search=True, record_delivery=False)
                self.assertEqual(r_inc["status"], r_cold["status"])
                self.assertEqual(
                    [it["memory_id"] for it in r_inc["items"]],
                    [it["memory_id"] for it in r_cold["items"]],
                )
                self.assertEqual(r_inc["records_text"], r_cold["records_text"])
                for a, b in zip(r_inc["items"], r_cold["items"]):
                    sa = float(a.get("raw_score", a.get("score", 0.0)) or 0.0)
                    sb = float(b.get("raw_score", b.get("score", 0.0)) or 0.0)
                    self.assertAlmostEqual(sa, sb, places=7)
        finally:
            db.close()

    def test_02_async_enrichment_and_privacy_guards(self) -> None:
        db = DesktopDB(self.db_path)
        bge = self._make_mock_bge_holder()
        uie = SharedUIEHolder()
        worker = AsyncEnrichmentWorker(bge_holder=bge, uie_holder=uie)
        try:
            db.upsert_connection("conn_hook", "claude_code", "Claude", "1.0", "connected", True, ["personal"])
            svc = RetrievalAndMemoryService(db, bge_holder=bge, uie_holder=uie, enrichment_worker=worker)

            # 1) Normal deferred ingest: Phase A commits synchronously, Phase B attaches vector
            res = svc.ingest_turn_event(
                "conn_hook", "claude_code", "sess_1", "personal", "turn_1", "user",
                "我们决定把项目命名为星海观测台，核心目标是零延迟记忆同步。",
                defer_enrichment=True,
            )
            mid = res["memory_created"]
            self.assertIsNotNone(mid)
            # Immediate synchronous visibility
            self.assertTrue(any(m["memory_id"] == mid for m in db.list_memories(space_id="personal", include_vectors=False)))

            deadline = time.time() + 5.0
            m_after = None
            while time.time() < deadline:
                m_after = db.get_memory(mid)
                if m_after and m_after.get("has_vector"):
                    break
                time.sleep(0.02)
            self.assertIsNotNone(m_after)
            self.assertTrue(m_after["has_vector"])
            self.assertEqual(len(m_after["_vector"]), 64)

            # 2) Privacy/delete guard: deleted memory must NEVER be resurrected or enriched
            res2 = svc.ingest_turn_event(
                "conn_hook", "claude_code", "sess_1", "personal", "turn_2", "user",
                "我们决定下周把内部配置迁移到备用目录。",
                defer_enrichment=True,
            )
            mid2 = res2["memory_created"]
            self.assertIsNotNone(mid2)
            db.delete_memory(mid2)
            time.sleep(0.25)
            self.assertIsNone(db.get_memory(mid2))

            # 3) User-confirmed metadata must NOT be overwritten by async enrichment
            m3 = db.create_memory(
                space_id="personal",
                kind="decision",
                modality="actual",
                summary="我们决定坚持使用纯 FP32 精度。",
                verbatim_quote="我们决定坚持使用纯 FP32 精度。",
                source_agent="claude_code",
                keywords=["FP32", "用户确认标签"],
                entities=["BGE"],
                curation_status="user_confirmed",
            )
            ok = db.enrich_memory_async_safe(
                memory_id=m3["memory_id"],
                space_id="personal",
                connection_id="conn_hook",
                session_id="sess_1",
                role="user",
                expected_quote=m3["verbatim_quote"],
                expected_permission_epoch=db.get_permission_epoch(),
                keywords=["覆盖标签"],
                entities=["覆盖实体"],
                vector=[0.1] * 64,
                vector_model="dryrun_mock_bge",
            )
            self.assertTrue(ok)
            m3_after = db.get_memory(m3["memory_id"])
            self.assertTrue(m3_after["has_vector"])
            self.assertEqual(m3_after["keywords"], ["FP32", "用户确认标签"])
            self.assertEqual(m3_after["curation_status"], "user_confirmed")
        finally:
            worker.stop()
            db.close()

    def test_03_settings_cache_invalidation(self) -> None:
        db = DesktopDB(self.db_path)
        try:
            st1 = db.get_settings()
            st2 = db.get_settings()
            self.assertEqual(st1["theme"], st2["theme"])
            db.update_settings({"theme": "light"})
            st3 = db.get_settings()
            self.assertEqual(st3["theme"], "light")

            # Simulate external connection writing to settings (PRAGMA data_version bump)
            ext = sqlite3.connect(str(self.db_path))
            try:
                ext.execute("UPDATE settings SET value_json = '\"dark\"' WHERE key = 'theme'")
                ext.commit()
            finally:
                ext.close()
            st4 = db.get_settings()
            self.assertEqual(st4["theme"], "dark")
        finally:
            db.close()

    def test_04_batched_hydrate_preserves_deliveries_and_previous_version(self) -> None:
        db = DesktopDB(self.db_path)
        try:
            db.upsert_connection("conn_1", "claude_code", "Claude", "1.0", "connected", True, ["personal"])
            m1 = db.create_memory(
                space_id="personal",
                kind="plan",
                modality="planned",
                summary="旧计划：先做单栏布局。",
                verbatim_quote="旧计划：先做单栏布局。",
                source_agent="claude_code",
                vector=[0.25] * 64,
                vector_model="dryrun_mock_bge",
            )
            m2 = db.revise_memory(m1["memory_id"], "新计划：改为双栏星图布局。", "新计划：改为双栏星图布局。")
            self.assertIsNotNone(m2)
            db.record_delivery(m2["memory_id"], "conn_1", "claude_code", "personal", "sess_1", "布局怎么定的", "新计划：改为双栏星图布局。", ["布局"])

            listed = db.list_memories(space_id="personal", include_vectors=False, include_deliveries=True)
            item = next(x for x in listed if x["memory_id"] == m2["memory_id"])
            single = db.get_memory(m2["memory_id"], include_vectors=True)
            self.assertIsNone(item["_vector"])
            self.assertEqual(len(item["deliveries"]), len(single["deliveries"]))
            self.assertEqual(item["previous_version"]["memory_id"], m1["memory_id"])
        finally:
            db.close()

    def test_05_http11_keepalive_and_gzip(self) -> None:
        from core.daemon import run_daemon_server

        old_autoload = os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD")
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        app = None
        srv = None
        try:
            data_dir = Path(self._tmp) / "daemon_data"
            srv, app, port = run_daemon_server("127.0.0.1", 0, str(data_dir))
            # Seed enough memories so /api/memories/graph exceeds 2 KB gzip threshold
            for i in range(12):
                app.main_db.create_memory(
                    space_id="personal",
                    kind="fact",
                    modality="actual",
                    summary=f"测试压缩与持久连接记忆条目 #{i}，包含足够长度的中文说明文本用于触发 gzip 压缩阈值。",
                    verbatim_quote=f"测试压缩与持久连接记忆条目 #{i}，包含足够长度的中文说明文本用于触发 gzip 压缩阈值。",
                    source_agent="user",
                    keywords=["HTTP1.1", "Keep-Alive", "gzip", f"条目{i}"],
                )
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()

            # 1) Verify LocalDaemonClient reuses HTTP/1.1 Keep-Alive connection across calls
            client = LocalDaemonClient(data_dir=data_dir)
            try:
                h1 = client.call("GET", "/api/health")
                self.assertTrue(h1.get("ok"), h1)
                sock_id_1 = id(client._conn.sock) if client._conn and client._conn.sock else None
                h2 = client.call("GET", "/api/health")
                self.assertTrue(h2.get("ok"), h2)
                sock_id_2 = id(client._conn.sock) if client._conn and client._conn.sock else None
                self.assertIsNotNone(sock_id_1)
                self.assertEqual(sock_id_1, sock_id_2)
            finally:
                client.close()

            # 2) Verify gzip compression on large JSON payload (>= 2 KB)
            hc = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            hc.request(
                "GET",
                "/api/memories/graph?space=all",
                headers={"X-EDCA-Token": app.master_secret, "Accept-Encoding": "gzip"},
            )
            resp = hc.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
            decoded = json.loads(gzip.decompress(raw).decode("utf-8"))
            self.assertEqual(len(decoded["nodes"]), 12)
            hc.close()
        finally:
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            if app is not None:
                app.close()
            if old_autoload is None:
                os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
            else:
                os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = old_autoload

    def test_06_hook_single_pass_transcript_scan(self) -> None:
        tf = Path(self._tmp) / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>第一句测试提问</USER_REQUEST>"}, ensure_ascii=False),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "中间工具调用", "tool_calls": [{"name": "x"}]}, ensure_ascii=False),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "第一句公开回复"}, ensure_ascii=False),
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>第二句重要决定</USER_REQUEST>"}, ensure_ascii=False),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "已记录第二句决定"}, ensure_ascii=False),
        ]
        tf.write_text("\n".join(lines) + "\n", encoding="utf-8")
        scan = _scan_transcript_tail(str(tf))
        self.assertIsNotNone(scan)
        self.assertEqual(scan["last_ag_public_reply"], "已记录第二句决定")
        self.assertEqual(len(scan["events"]), 4)
        self.assertEqual(scan["events"][-2][1], "第二句重要决定")

    def test_07_direct_hf_bge_fp32_parity_and_lru_cache(self) -> None:
        bge_dir = ROOT / "models" / "bge-small-zh-v1.5"
        if not (bge_dir / "config.json").is_file():
            self.skipTest("local bge-small-zh-v1.5 model directory not present")
        ad = FrozenBGEAdapter(model_path=str(bge_dir), device="cpu", local_files_only=True)
        self.assertTrue(ad.available, f"FrozenBGEAdapter unavailable: {ad.unavailable_reason}")
        self.assertTrue(ad._use_direct_hf)
        self.assertTrue(ad._hf_do_lower_case)

        from sentence_transformers import SentenceTransformer

        st = SentenceTransformer(str(bge_dir), device="cpu", local_files_only=True)
        samples = [
            "上次怎么定的 EDCA 项目路径和端口策略？",
            "Rust Tauri IPC 冷启动轮询优化",
            "SQLite WAL PRAGMA synchronous=NORMAL",
        ]
        for q in samples:
            calls_before = ad.query_encode_calls
            v1, _ = ad.encode_queries([q])
            v2, _ = ad.encode_queries([q])
            self.assertEqual(ad.query_encode_calls, calls_before + 2)
            v_ref = st.encode([ad.query_prefix + q], normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False)[0]
            a1 = np.asarray(v1[0], dtype=np.float32)
            a2 = np.asarray(v2[0], dtype=np.float32)
            self.assertGreater(float(np.dot(a1, v_ref)), 0.99999)
            self.assertLess(float(np.max(np.abs(a1 - v_ref))), 1e-5)
            self.assertEqual(float(np.max(np.abs(a1 - a2))), 0.0)


if __name__ == "__main__":
    unittest.main()
