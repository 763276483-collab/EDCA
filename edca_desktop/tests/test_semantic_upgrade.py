"""Automated integration & unit tests for EDCA Desktop v0.9 Semantic Memory System Upgrade.

Covers:
1. Upgraded MCP `edca_save_memory` structured fields (text, keywords, category, importance, confidence, entities, space_id, turn_key)
2. Strict parameter validation, pure-question rejection, secret redaction, and negation preservation
3. Backward compatibility with legacy `edca_save_memory({"text": ...})` (zero Bigram noise fragments)
4. Hook <-> MCP same-turn coordination in both arrival orders (no duplicates, in-place upgrade)
5. Assistant suggestion NOT promoted to user fact
6. Automatic SQLite pre-migration backup (`*.bak.<timestamp>`) on legacy schema databases
7. Manual metadata/tag editing (`PATCH /api/memories/<id>/metadata`) with vector preservation when summary unchanged
8. Historical memory batched re-curation: create -> auth gate -> pause/resume -> preview diff/conflict -> confirm apply -> rollback
9. Lexical & semantic search still works over upgraded semantic keywords/entities/category + space/private-mode boundaries intact
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import run_daemon_server
from core.db import DesktopDB
from core.mcp_server import LocalDaemonClient

BRIDGE_CLI = str((APP_ROOT / "core" / "bridge_cli.py").resolve())

NOISE_BIGRAMS = {"不是", "你来", "值不", "不值", "算了", "先用", "这个", "一段", "在是", "已经", "我们"}


class TestSemanticMemoryUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "isolated_data"
        self.cwd = Path(self._tmp.name) / "cwd"
        self.cwd.mkdir(parents=True, exist_ok=True)
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=5.0)
        self.client.call("POST", "/api/spaces", {"space_id": "proj_alpha", "name": "Alpha 项目"})
        self.client.call(
            "POST",
            "/api/connections",
            {
                "connection_id": "conn_codex",
                "agent_type": "codex",
                "display_name": "Codex",
                "allowed_spaces": ["personal"],
                "authorized": True,
                "status": "connected",
            },
        )

    def tearDown(self) -> None:
        os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
        try:
            self.srv.shutdown()
            self.srv.server_close()
            self.app.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def _run_mcp(self, requests: list[dict]) -> list[dict]:
        raw = b"\n".join(json.dumps(r, ensure_ascii=False).encode("utf-8") for r in requests) + b"\n"
        proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                BRIDGE_CLI,
                "mcp",
                "--connection-id",
                "conn_codex",
                "--agent-type",
                "codex",
                "--data-dir",
                str(self.data_dir),
            ],
            input=raw,
            cwd=str(self.cwd),
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"MCP stderr: {proc.stderr.decode('utf-8', errors='replace')}")
        return [json.loads(ln.decode("utf-8")) for ln in proc.stdout.splitlines() if ln.strip()]

    def test_01_structured_mcp_save_validation_and_search(self) -> None:
        resps = self._run_mcp(
            [
                # 1. Valid full structured memory (Gemini Decision 2 postponement example)
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_save_memory",
                        "arguments": {
                            "text": "用户决定继续测试 EDCA v0.9，暂缓引入 Gemini Decision 2。",
                            "keywords": ["EDCA", "版本测试", "暂缓升级", "Gemini Decision 2"],
                            "category": "项目决策",
                            "importance": 0.85,
                            "confidence": 0.98,
                            "entities": ["EDCA v0.9", "Gemini Decision 2"],
                            "space_id": "personal",
                            "turn_key": "turn-decision-001",
                        },
                    },
                },
                # 2. Invalid importance > 1 -> -32602
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_save_memory",
                        "arguments": {"text": "测试超范围重要度。", "importance": 1.5},
                    },
                },
                # 3. Invalid keywords > 8 -> -32602
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_save_memory",
                        "arguments": {
                            "text": "测试过多关键词。",
                            "keywords": ["k1", "k2", "k3", "k4", "k5", "k6", "k7", "k8", "k9"],
                        },
                    },
                },
                # 4. Pure interrogative question rejected -> -32602
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_save_memory",
                        "arguments": {"text": "EDCA 要不要升级到 Gemini Decision 2？"},
                    },
                },
                # 5. Unknown key rejected -> -32602
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_save_memory",
                        "arguments": {"text": "合法摘要。", "unexpected_field": 123},
                    },
                },
                # 6. Search by curated semantic keyword
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_search_memory",
                        "arguments": {"query": "暂缓升级"},
                    },
                },
            ]
        )

        # Verify structured save succeeded with clean metadata
        self.assertFalse(resps[0]["result"]["isError"])
        save1 = json.loads(resps[0]["result"]["content"][0]["text"])
        mid = save1["memory_created"]
        self.assertTrue(mid)
        self.assertEqual(save1["curation_status"], "llm_curated")

        # Verify stored memory fields & zero Bigram noise
        mems = self.client.call("GET", "/api/memories?space=personal")["memories"]
        mem = next(m for m in mems if m["memory_id"] == mid)
        self.assertEqual(mem["keywords"], ["EDCA", "版本测试", "暂缓升级", "Gemini Decision 2"])
        self.assertEqual(mem["entities"], ["EDCA v0.9", "Gemini Decision 2"])
        self.assertEqual(mem["category"], "项目决策")
        self.assertAlmostEqual(mem["importance"], 0.85, places=2)
        self.assertAlmostEqual(mem["confidence"], 0.98, places=2)
        self.assertEqual(mem["curation_status"], "llm_curated")
        self.assertEqual(mem["curation_status_label"], "已由大模型整理")
        self.assertTrue(NOISE_BIGRAMS.isdisjoint(set(mem["keywords"])))

        # Verify all 4 validation errors returned JSON-RPC -32602
        for idx in (1, 2, 3, 4):
            self.assertIn("error", resps[idx], f"Expected error for resp index {idx}: {resps[idx]}")
            self.assertEqual(resps[idx]["error"]["code"], -32602)

        # Verify search retrieved the memory via semantic keyword
        self.assertFalse(resps[5]["result"]["isError"])
        search_payload = json.loads(resps[5]["result"]["content"][0]["text"])
        self.assertIn("暂缓引入 Gemini Decision 2", search_payload["text"])

    def test_02_legacy_mcp_compat_and_zero_bigram_pollution(self) -> None:
        resps = self._run_mcp(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "edca_save_memory",
                        "arguments": {
                            "text": "算了吧，我不是要立刻替换，先用 EDCA v0.9 这个版本测试一段时间吧，API Key sk-secret-1234567890abcdef1234。"
                        },
                    },
                }
            ]
        )
        self.assertFalse(resps[0]["result"]["isError"])
        saved = json.loads(resps[0]["result"]["content"][0]["text"])
        mid = saved["memory_created"]
        self.assertTrue(mid)

        mem = next(
            m for m in self.client.call("GET", "/api/memories?space=personal")["memories"] if m["memory_id"] == mid
        )
        # Must NOT contain Bigram fragments
        self.assertTrue(
            NOISE_BIGRAMS.isdisjoint(set(mem["keywords"])),
            f"Bigram noise leaked into keywords: {mem['keywords']}",
        )
        # Must redact secret
        self.assertNotIn("sk-secret-1234567890abcdef1234", mem["summary"])
        self.assertIn("已脱敏", mem["summary"])
        # Without LLM keywords, status is local_auto or pending_semantic (not llm_curated)
        self.assertIn(mem["curation_status"], ("pending_semantic", "local_auto"))

    def test_03_hook_and_mcp_same_turn_coordination_both_orders(self) -> None:
        # Order A: Hook arrives FIRST -> creates local_auto/pending_semantic memory -> MCP arrives with same turn_key -> upgrades in-place!
        hook_res = self.client.call(
            "POST",
            "/api/agent/ingest",
            {
                "connection_id": "conn_codex",
                "agent_type": "codex",
                "session_id": "sess-coord-a",
                "role": "user",
                "text": "我们决定把离线测试端口统一固定在 3000。",
                "space_id": "personal",
                "turn_key": "turn-coord-a",
                "source_channel": "hook",
            },
        )
        hook_mid = hook_res["memory_created"]
        self.assertTrue(hook_mid)

        mcp_res = self.client.call(
            "POST",
            "/api/agent/ingest",
            {
                "connection_id": "conn_codex",
                "agent_type": "codex",
                "session_id": "sess-coord-a",
                "role": "user",
                "text": "项目约定：离线测试端口统一固定为 3000。",
                "keywords": ["离线测试", "端口3000", "项目约定"],
                "category": "项目约定",
                "importance": 0.9,
                "confidence": 0.96,
                "entities": ["端口3000"],
                "space_id": "personal",
                "turn_key": "turn-coord-a",
                "source_channel": "mcp",
                "explicit_save": True,
            },
        )
        self.assertTrue(mcp_res.get("merged_from_hook"))
        self.assertEqual(mcp_res.get("memory_updated"), hook_mid)
        self.assertIsNone(mcp_res.get("memory_created"))

        mems_a = [
            m
            for m in self.client.call("GET", "/api/memories?space=personal")["memories"]
            if "3000" in m["summary"] or "3000" in m["verbatim_quote"]
        ]
        self.assertEqual(len(mems_a), 1, f"Expected single upgraded memory, got {len(mems_a)}")
        self.assertEqual(mems_a[0]["memory_id"], hook_mid)
        self.assertEqual(mems_a[0]["curation_status"], "llm_curated")
        self.assertEqual(mems_a[0]["category"], "项目约定")
        self.assertEqual(mems_a[0]["keywords"], ["离线测试", "端口3000", "项目约定"])

        # Order B: MCP arrives FIRST -> creates llm_curated memory -> Hook arrives with same turn_key -> skips duplicate memory!
        mcp_b = self.client.call(
            "POST",
            "/api/agent/ingest",
            {
                "connection_id": "conn_codex",
                "agent_type": "codex",
                "session_id": "sess-coord-b",
                "role": "user",
                "text": "用户不再使用外置远程日志服务，全部改为本地写入。",
                "keywords": ["本地日志", "停用远程日志", "架构偏好"],
                "category": "长期偏好",
                "importance": 0.8,
                "confidence": 0.95,
                "space_id": "personal",
                "turn_key": "turn-coord-b",
                "source_channel": "mcp",
                "explicit_save": True,
            },
        )
        mcp_b_mid = mcp_b["memory_created"]
        self.assertTrue(mcp_b_mid)

        hook_b = self.client.call(
            "POST",
            "/api/agent/ingest",
            {
                "connection_id": "conn_codex",
                "agent_type": "codex",
                "session_id": "sess-coord-b",
                "role": "user",
                "text": "用户不再使用外置远程日志服务，全部改为本地写入。",
                "space_id": "personal",
                "turn_key": "turn-coord-b",
                "source_channel": "hook",
            },
        )
        self.assertTrue(hook_b.get("skipped_duplicate_hook"))
        self.assertEqual(hook_b.get("existing_memory_id"), mcp_b_mid)
        self.assertIsNone(hook_b.get("memory_created"))

        # "外置远程" and "远程" can cover different systems. A shared turn
        # key can prove that two messages belong to one turn, not that the
        # omitted restriction is unimportant. The broader claim must survive.
        broader = self.client.call(
            "POST", "/api/agent/ingest",
            {"connection_id": "conn_codex", "agent_type": "codex", "session_id": "sess-coord-b",
             "role": "user", "text": "我决定不再用远程日志服务了，全部本地写。",
             "space_id": "personal", "turn_key": "turn-coord-b", "source_channel": "hook"},
        )
        self.assertFalse(broader.get("skipped_duplicate_hook"))
        self.assertTrue(broader.get("memory_created"))
        self.assertNotEqual(broader["memory_created"], mcp_b_mid)

        # Assistant suggestion MUST NOT be automatically saved as user memory
        asst_res = self.client.call(
            "POST",
            "/api/agent/ingest",
            {
                "connection_id": "conn_codex",
                "agent_type": "codex",
                "session_id": "sess-coord-b",
                "role": "assistant",
                "text": "我建议我们以后决定改用 Redis 集群作为缓存。",
                "space_id": "personal",
                "turn_key": "turn-asst-001",
                "source_channel": "hook",
            },
        )
        self.assertIsNone(asst_res.get("memory_created"))

    def test_04_automatic_backup_before_legacy_schema_migration(self) -> None:
        legacy_path = Path(self._tmp.name) / "legacy_v08.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE spaces (
                space_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'custom',
                description TEXT NOT NULL DEFAULT '',
                excluded INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE memories (
                memory_id TEXT PRIMARY KEY,
                space_id TEXT NOT NULL,
                source_message_id TEXT,
                source_agent TEXT NOT NULL,
                speaker TEXT NOT NULL DEFAULT 'user',
                kind TEXT NOT NULL,
                modality TEXT NOT NULL DEFAULT 'committed',
                summary TEXT NOT NULL,
                verbatim_quote TEXT NOT NULL,
                keywords_json TEXT NOT NULL DEFAULT '[]',
                vector_json TEXT,
                recorded_at TEXT NOT NULL,
                effective_at TEXT NOT NULL,
                valid_to TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                pinned INTEGER NOT NULL DEFAULT 0,
                supersedes_id TEXT
            );
            INSERT INTO spaces(space_id, name, kind, description, excluded, created_at)
            VALUES ('personal', '个人生活', 'default', '', 0, '2026-01-01T00:00:00Z');
            INSERT INTO memories(memory_id, space_id, source_agent, kind, summary, verbatim_quote, keywords_json, recorded_at, effective_at)
            VALUES ('mem_legacy_1', 'personal', 'codex', 'decision', '保留旧版配置', '先保留旧版配置吧', '["不是","先保","保留"]', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        db = DesktopDB(legacy_path)
        try:
            self.assertIsNotNone(db.last_migration_backup_path)
            backup_file = Path(db.last_migration_backup_path)
            self.assertTrue(backup_file.exists(), "Expected pre-migration backup file to exist")
            self.assertIn(".bak.", backup_file.name)

            # Verify migrated record preserved intact
            mems = db.list_memories(space_id="personal")
            self.assertEqual(len(mems), 1)
            self.assertEqual(mems[0]["memory_id"], "mem_legacy_1")
            self.assertEqual(mems[0]["curation_status"], "pending_semantic")
        finally:
            db.close()

    def test_05_manual_tag_edit_and_historical_recuration_lifecycle_with_rollback(self) -> None:
        # Seed a legacy noisy memory directly with a known vector so we can verify vector preservation
        db = self.app.active_db
        seeded_vec = [0.25, -0.5, 0.75, 0.1]
        mem1 = db.create_memory(
            space_id="personal",
            source_agent="codex",
            kind="decision",
            summary="用户决定先用 EDCA v0.9 进行实际测试",
            verbatim_quote="算了吧，我先用这个版本测试一段时间吧。",
            keywords=["算了", "先用", "这个", "版本"],
            vector=seeded_vec,
            curation_status="pending_semantic",
        )
        mem2 = db.create_memory(
            space_id="personal",
            source_agent="claude_code",
            kind="preference",
            summary="偏好深色低眩光星海界面，不接受杂乱标签",
            verbatim_quote="以后界面保持深色低眩光，不要满屏彩色标签。",
            keywords=["不要", "满屏", "彩色"],
            vector=[0.1, 0.2, 0.3, 0.4],
            curation_status="local_auto",
        )
        mid1 = mem1["memory_id"]
        mid2 = mem2["memory_id"]
        orig_recorded_at = mem1["recorded_at"]

        # 1. Manual tag editing via PATCH /api/memories/<id>/metadata preserves existing vector!
        patch_res = self.client.call(
            "PATCH",
            f"/api/memories/{mid2}/metadata",
            {
                "keywords": ["深色界面", "低眩光", "视觉偏好"],
                "category": "长期偏好",
                "importance": 0.82,
                "entities": ["星海图谱"],
            },
        )
        self.assertEqual(patch_res["memory"]["keywords"], ["深色界面", "低眩光", "视觉偏好"])
        self.assertEqual(patch_res["memory"]["curation_status"], "user_confirmed")
        # Vector must remain identical because summary did not change
        row2 = db.conn.execute("SELECT vector_json FROM memories WHERE memory_id=?", (mid2,)).fetchone()
        self.assertEqual(json.loads(row2["vector_json"]), [0.1, 0.2, 0.3, 0.4])

        # 2. Historical Re-Curation job: create -> auth gate -> pause/resume -> preview -> confirm apply -> rollback
        job_res = self.client.call(
            "POST",
            "/api/recuration/jobs",
            {"space_id": "personal", "filter_status": "low_quality", "batch_size": 10, "authorized_external": False},
        )
        job_id = job_res["job"]["job_id"]
        self.assertGreaterEqual(job_res["job"]["total_candidates"], 1)

        # Without external authorization, export_prompt MUST be None (privacy guardrail)
        batch_no_auth = self.client.call("POST", f"/api/recuration/jobs/{job_id}/next-batch", {})
        self.assertIsNone(batch_no_auth["export_prompt"])
        self.assertTrue(batch_no_auth["authorization_required"])

        # Pause job -> next-batch must be blocked
        self.client.call("POST", f"/api/recuration/jobs/{job_id}/pause", {})
        paused_resp = self.client.call(
            "POST", f"/api/recuration/jobs/{job_id}/next-batch", {"authorized_external": True}
        )
        self.assertFalse(paused_resp.get("ok", True))
        self.assertIn("暂停", str(paused_resp.get("error", "")))

        # Resume job -> authorized next-batch returns redacted export_prompt
        self.client.call("POST", f"/api/recuration/jobs/{job_id}/resume", {})
        batch_auth = self.client.call(
            "POST", f"/api/recuration/jobs/{job_id}/next-batch", {"authorized_external": True}
        )
        self.assertIsNotNone(batch_auth["export_prompt"])
        self.assertFalse(batch_auth["authorization_required"])
        batch_ids = [it["memory_id"] for it in batch_auth["items"]]
        self.assertIn(mid1, batch_ids)

        # Preview with unchanged summary -> vector_action MUST be preserve_existing
        proposal = [
            {
                "memory_id": mid1,
                "summary": mem1["summary"],
                "keywords": ["EDCA", "版本测试", "暂缓升级"],
                "entities": ["EDCA v0.9"],
                "category": "项目决策",
                "importance": 0.88,
                "confidence": 0.97,
                "curation_status": "llm_curated",
            }
        ]
        preview = self.client.call("POST", f"/api/recuration/jobs/{job_id}/preview", {"proposals": proposal})
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["previews"][0]["vector_action"], "preserve_existing")
        self.assertFalse(preview["previews"][0]["summary_changed"])

        # Apply without confirmed=True MUST fail
        unconfirmed_resp = self.client.call(
            "POST", f"/api/recuration/jobs/{job_id}/apply", {"proposals": proposal, "confirmed": False}
        )
        self.assertFalse(unconfirmed_resp.get("ok", True))
        self.assertTrue(bool(unconfirmed_resp.get("error")))

        # Apply with confirmed=True succeeds, preserves memory_id, recorded_at, source_agent, and vector!
        applied = self.client.call(
            "POST", f"/api/recuration/jobs/{job_id}/apply", {"proposals": proposal, "confirmed": True}
        )
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["applied_count"], 1)
        self.assertEqual(applied["vectors_preserved"], 1)
        self.assertEqual(applied["vectors_recomputed"], 0)

        after_mem = db.get_memory(mid1)
        self.assertEqual(after_mem["recorded_at"], orig_recorded_at)
        self.assertEqual(after_mem["source_agent"], "codex")
        self.assertEqual(after_mem["keywords"], ["EDCA", "版本测试", "暂缓升级"])
        self.assertEqual(after_mem["category"], "项目决策")
        self.assertEqual(after_mem["curation_status"], "llm_curated")
        row1_after = db.conn.execute("SELECT vector_json FROM memories WHERE memory_id=?", (mid1,)).fetchone()
        self.assertEqual(json.loads(row1_after["vector_json"]), seeded_vec)

        # Rollback restores exact pre-apply state
        rb = self.client.call("POST", f"/api/recuration/jobs/{job_id}/rollback", {})
        self.assertTrue(rb["ok"])
        self.assertEqual(rb["restored_count"], 1)
        restored = db.get_memory(mid1)
        self.assertEqual(restored["keywords"], ["算了", "先用", "这个", "版本"])
        self.assertEqual(restored["curation_status"], "pending_semantic")
        row1_rb = db.conn.execute("SELECT vector_json FROM memories WHERE memory_id=?", (mid1,)).fetchone()
        self.assertEqual(json.loads(row1_rb["vector_json"]), seeded_vec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
