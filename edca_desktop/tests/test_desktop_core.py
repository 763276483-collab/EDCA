"""Real End-to-End Functional, Cross-Agent, Privacy, Config-Patch & Performance Tests
for EDCA Desktop v0.9 (live 127.0.0.1 daemon + real SQLite WAL DB)."""

from __future__ import annotations

import json
import statistics
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.adapters.config_patcher import apply_config_patch, preview_config_patch, rollback_config_patch
from core.adapters.registry import generate_minimal_mcp_snippet
from core.daemon import run_daemon_server
from core.hook_bridge import process_hook_event
from core.mcp_server import LocalDaemonClient, handle_jsonrpc_message


class TestEDCADesktopE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "edca_data"
        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=2.0)

    def tearDown(self) -> None:
        try:
            self.srv.shutdown()
            self.srv.server_close()
            self.app.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_01_section1_yesheng_cross_agent_revision_and_dual_delete(self) -> None:
        self.client.call("POST", "/api/spaces", {"space_id": "proj_yesheng", "name": "页声阅读器"})
        self.client.call("POST", "/api/spaces", {"space_id": "proj_secret", "name": "未授权私有项目"})
        self.client.call("POST", "/api/connections", {"connection_id": "conn_gemini", "agent_type": "gemini_cli", "allowed_spaces": ["proj_yesheng", "proj_secret"], "authorized": True})
        self.client.call("POST", "/api/connections", {"connection_id": "conn_claude", "agent_type": "claude_code", "allowed_spaces": ["proj_yesheng"], "authorized": True})

        # Agent A (Gemini CLI) writes naturally -> first turn does not answer itself
        out_a = process_hook_event("gemini_cli", "BeforeAgent", "conn_gemini", {"session_id": "g_s1", "turn_id": "t1", "prompt": "咱们把阅读器项目叫作页声，第一版先做好横屏双页。"}, self.client, space_id="proj_yesheng")
        self.assertEqual(out_a, {})
        process_hook_event("gemini_cli", "BeforeAgent", "conn_gemini", {"session_id": "g_s2", "turn_id": "t2", "prompt": "秘密项目代号叫星云，预算五百万。"}, self.client, space_id="proj_secret")

        # Duplicate replay -> strictly idempotent
        process_hook_event("gemini_cli", "BeforeAgent", "conn_gemini", {"session_id": "g_s1", "turn_id": "t1", "prompt": "咱们把阅读器项目叫作页声，第一版先做好横屏双页。"}, self.client, space_id="proj_yesheng")
        mems = self.client.call("GET", "/api/memories?space=proj_yesheng")["memories"]
        self.assertEqual(len(mems), 1)
        yesheng_id = mems[0]["memory_id"]

        # Brand-new Agent B (Claude Code) retrieves 页声 & 横屏双页 automatically
        out_b = process_hook_event("claude_code", "UserPromptSubmit", "conn_claude", {"session_id": "c_new", "turn_id": "ct1", "prompt": "阅读器最后起了什么名字？第一版先做什么？"}, self.client, space_id="proj_yesheng")
        inj = out_b.get("hookSpecificOutput", {}).get("additionalContext", "")
        self.assertIn("页声", inj)
        self.assertIn("横屏双页", inj)

        # Agent B question itself MUST NOT be extracted as a memory!
        self.assertEqual(len(self.client.call("GET", "/api/memories?space=proj_yesheng")["memories"]), 1)

        # MCP on Agent B works AND strictly blocks unauthorized space proj_secret!
        mcp_ok = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "edca_search_memory", "arguments": {"query": "阅读器起什么名字"}}}, "conn_claude", "claude_code", self.client)
        self.assertIn("页声", json.loads(mcp_ok["result"]["content"][0]["text"])["text"])
        mcp_deny = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "edca_search_memory", "arguments": {"query": "星云 预算", "space_id": "proj_secret"}}}, "conn_claude", "claude_code", self.client)
        deny_txt = json.loads(mcp_deny["result"]["content"][0]["text"])["text"]
        self.assertNotIn("星云", deny_txt)
        self.assertNotIn("五百万", deny_txt)

        # Honest delivery status == 'provided_to_agent'
        m_det = self.client.call("GET", "/api/memories?space=proj_yesheng")["memories"][0]
        self.assertGreaterEqual(len(m_det["deliveries"]), 1)
        self.assertEqual(m_det["deliveries"][0]["delivery_status"], "provided_to_agent")

        # Revision: "第一版改为先做朗读" -> distinguishes current vs prior plan!
        rev = self.client.call("POST", f"/api/memories/{yesheng_id}/revise", {"summary": "页声阅读器第一版改为先做朗读。", "verbatim_quote": "页声阅读器第一版改为先做朗读。"})
        new_id = rev["memory"]["memory_id"]
        self.assertIsNotNone(rev["memory"]["previous_version"])

        ret_now = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_claude", "agent_type": "claude_code", "spaces": ["proj_yesheng"], "query": "页声阅读器第一版现在先做什么？"})
        self.assertIn("朗读", ret_now["records_text"])
        self.assertIn("当前有效", ret_now["records_text"])

        ret_prior = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_claude", "agent_type": "claude_code", "spaces": ["proj_yesheng"], "query": "页声阅读器第一版此前原来的计划是什么？"})
        self.assertIn("旧计划", ret_prior["records_text"])
        self.assertIn("横屏双页", ret_prior["records_text"])

        # Delete both versions -> retrieval returns 0 results!
        self.client.call("DELETE", f"/api/memories/{new_id}?mode=memory_and_source", {"mode": "memory_and_source"})
        self.client.call("DELETE", f"/api/memories/{yesheng_id}?mode=memory_and_source", {"mode": "memory_and_source"})
        ret_after = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_claude", "agent_type": "claude_code", "spaces": ["proj_yesheng"], "query": "页声阅读器第一版先做什么？"})
        self.assertEqual(ret_after["sent_count"], 0)
        self.assertNotIn("页声", ret_after["records_text"])

    def test_02_privacy_auth_redaction_pause_private_and_shutdown(self) -> None:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/health", headers={"X-EDCA-Token": "wrong_token"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=1.0)
        self.assertEqual(ctx.exception.code, 401)

        self.client.call("POST", "/api/connections", {"connection_id": "conn_codex", "agent_type": "codex_cli", "allowed_spaces": ["personal"], "authorized": True})
        ing = self.client.call("POST", "/api/agent/ingest", {"connection_id": "conn_codex", "agent_type": "codex_cli", "session_id": "s_sec", "space_id": "personal", "turn_key": "tk_sec", "role": "user", "text": "我决定保存这个配置：sk-test1234567890abcdef1234，验证码是 849201，以及 Bearer eyJhbGciOiJIUzI1NiJ9.abcdef12345.sig12345。"})
        self.assertTrue(ing["accepted"])
        self.assertGreaterEqual(len(ing["redacted_types"]), 2)
        saved_txt = json.dumps(self.client.call("GET", "/api/memories?space=personal")["memories"], ensure_ascii=False)
        self.assertNotIn("sk-test1234567890abcdef1234", saved_txt)
        self.assertNotIn("849201", saved_txt)
        self.assertIn("[已脱敏:", saved_txt)

        self.client.call("POST", "/api/pause", {"mode": "15m"})
        self.assertFalse(self.client.call("POST", "/api/agent/ingest", {"connection_id": "conn_codex", "agent_type": "codex_cli", "session_id": "s_p", "space_id": "personal", "turn_key": "tk_p", "role": "user", "text": "暂停期间决定买新显示器。"})["accepted"])

        self.client.call("POST", "/api/pause", {"mode": "private"})
        ret_priv = self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_codex", "agent_type": "codex_cli", "spaces": ["personal"], "query": "配置"})
        self.assertEqual(ret_priv["status"], "blocked_private_mode")

        self.client.call("POST", "/api/pause", {"mode": "resume"})
        self.client.call("POST", "/api/system/shutdown", {})
        time.sleep(0.2)
        if self.app.paths.runtime_port_file.exists():
            self.app.paths.runtime_port_file.unlink()
        self.assertEqual(process_hook_event("codex_cli", "UserPromptSubmit", "conn_codex", {"prompt": "退出后发消息"}, self.client), {})

    def test_03_host_quirks_config_patcher_and_isolated_demo(self) -> None:
        self.client.call("POST", "/api/connections", {"connection_id": "conn_ag", "agent_type": "antigravity", "allowed_spaces": ["personal"], "authorized": True})
        self.client.call("POST", "/api/connections", {"connection_id": "conn_cc", "agent_type": "claude_code", "allowed_spaces": ["personal"], "authorized": True})

        for _ in range(2):
            self.assertEqual(process_hook_event("antigravity", "PreInvocation", "conn_ag", {"session_id": "ag1", "user_turn_id": "ut1", "lastUserInput": "我决定把构建工具切换为 pnpm。"}, self.client, inject_mode="on_demand"), {})
        self.assertEqual(len(self.client.call("GET", "/api/sessions/ag1/messages")["messages"]), 1)

        self.assertEqual(process_hook_event("claude_code", "Stop", "conn_cc", {"session_id": "cc1", "is_subagent": True, "final_response": "内部子代理草稿"}, self.client), {})
        self.assertEqual(process_hook_event("claude_code", "Stop", "conn_cc", {"session_id": "cc1", "final_response": ""}, self.client), {})
        self.assertEqual(len(self.client.call("GET", "/api/sessions/cc1/messages")["messages"]), 0)

        cfg_file = self.data_dir / "mock_claude_settings.json"
        cfg_file.write_text(json.dumps({"mcpServers": {"user-git": {"command": "git-mcp"}}, "theme": "dark"}, indent=2), encoding="utf-8")
        snip = generate_minimal_mcp_snippet("claude_code", "C:\\Program Files\\EDCA\\edca-bridge.exe", "conn_cc")
        self.assertTrue(preview_config_patch(cfg_file, snip)["changed"])
        apply_res = apply_config_patch(cfg_file, snip, self.data_dir / "backups")
        self.assertTrue(Path(apply_res["backup_path"]).exists())
        apply_config_patch(cfg_file, snip, self.data_dir / "backups")
        patched = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(len(patched["hooks"]["UserPromptSubmit"]), 1)
        patched["mcpServers"]["user-postgres"] = {"command": "pg-mcp"}
        cfg_file.write_text(json.dumps(patched, indent=2), encoding="utf-8")
        rollback_config_patch(cfg_file)
        after_rb = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertNotIn("edca-memory", after_rb["mcpServers"])
        self.assertIn("user-git", after_rb["mcpServers"])
        self.assertIn("user-postgres", after_rb["mcpServers"])

        pr = self.client.call("POST", "/api/connections/pairing-prompt", {"agent_type": "gemini_cli", "allowed_spaces": ["personal"]})
        self.assertIn("edca_pair_", pr["pairing_code"])
        self.assertNotIn(self.app.master_secret, pr["copy_prompt"])

        self.client.call("POST", "/api/demo/enter", {})
        demo_mems = self.client.call("GET", "/api/memories?space=all")["memories"]
        self.assertGreaterEqual(len(demo_mems), 2)
        self.client.call("POST", "/api/demo/clear", {})
        main_mems = self.client.call("GET", "/api/memories?space=all")["memories"]
        self.assertFalse(any("埃塞豆" in m["verbatim_quote"] for m in main_mems))

    def test_04_hot_retrieval_1000_items_latency(self) -> None:
        self.client.call("POST", "/api/connections", {"connection_id": "conn_perf", "agent_type": "gemini_cli", "allowed_spaces": ["personal"], "authorized": True})
        self.app.main_db.create_memory("personal", "页声阅读器第一版目标", "咱们把阅读器项目叫作页声，第一版先做好横屏双页。")
        for i in range(999):
            self.app.main_db.create_memory("personal", f"项目日志条目 {i}", f"第 {i} 次日常工作记录，整理了文档模块与界面排版细节，耗时 {10 + (i % 50)} 分钟。")
        latencies = [
            self.client.call("POST", "/api/agent/retrieve", {"connection_id": "conn_perf", "agent_type": "gemini_cli", "spaces": ["personal"], "query": q})["elapsed_ms"]
            for q in ["阅读器起什么名字？第一版先做什么？", "第 420 次日常工作记录耗时多少？", "界面排版细节记录", "页声阅读器横屏双页", "项目日志条目 888"] * 4
        ]
        latencies.sort()
        p50, p95 = latencies[len(latencies) // 2], latencies[int(len(latencies) * 0.95)]
        self.assertLess(p95, 800.0)
        print(f"\n[PERF 1,000 memories lexical hot-retrieval] n={len(latencies)} | avg={statistics.mean(latencies):.2f}ms | P50={p50:.2f}ms | P95={p95:.2f}ms")

    def test_05_local_bge_and_uie_integration_and_ui_serving(self) -> None:
        # Wait up to 90s for background BGE & UIE-nano loaders if bundled models & packages exist
        deadline = time.time() + 90.0
        health = self.client.call("GET", "/api/health")
        while time.time() < deadline and (
            health["bge"]["status"] in ("unloaded", "loading")
            or health["uie"]["status"] in ("unloaded", "loading")
        ):
            time.sleep(0.5)
            health = self.client.call("GET", "/api/health")

        if health["bge"]["status"] != "ready" or health["uie"]["status"] != "ready":
            self.skipTest(f"Bundled BGE/UIE runtime not ready in current Python env: bge={health['bge']['status']}, uie={health['uie']['status']}")

        self.client.call("POST", "/api/connections", {
            "connection_id": "conn_m1_dual",
            "agent_type": "gemini_cli",
            "allowed_spaces": ["personal"],
            "authorized": True,
        })
        ing = self.client.call("POST", "/api/agent/ingest", {
            "connection_id": "conn_m1_dual",
            "agent_type": "gemini_cli",
            "session_id": "s_dual",
            "space_id": "personal",
            "turn_key": "turn_dual_01",
            "role": "user",
            "text": "五月六日在码头餐厅和小许吃金枪鱼，实付八十元。",
        })
        self.assertTrue(ing["accepted"])
        self.assertIsNotNone(ing["memory_created"])
        self.assertGreater(len(ing.get("uie_entities", [])), 0)

        ret = self.client.call("POST", "/api/agent/retrieve", {
            "connection_id": "conn_m1_dual",
            "agent_type": "gemini_cli",
            "spaces": ["personal"],
            "query": "码头吃鱼那次花了多少钱？",
        })
        self.assertEqual(ret["retrieval_mode"], "hybrid_bge_lexical")
        self.assertGreaterEqual(ret["sent_count"], 1)
        self.assertIn("八十元", ret["records_text"])

        # Strict M1.1 rule: UIE runs ONLY at write time (0 query-time calls)
        health_after = self.client.call("GET", "/api/health")
        self.assertGreaterEqual(health_after["uie"]["write_calls"], 1)
        self.assertEqual(health_after["uie"]["query_calls"], 0)

    def test_06_agent_history_scan_and_idempotent_import(self) -> None:
        hist_dir = Path(self._tmp.name) / "mock_agent_history"
        hist_dir.mkdir(parents=True, exist_ok=True)
        # 1. Codex/Claude JSONL with a durable decision + secret redaction + pure question (must be skipped)
        (hist_dir / "session_01.jsonl").write_text(
            "\n".join([
                json.dumps({"role": "user", "content": "我们决定把后端缓存方案改为本地 SQLite WAL 模式，测试密钥 sk-proj-99887766554433221100abcd。", "timestamp": "2026-05-01T10:00:00+08:00"}, ensure_ascii=False),
                json.dumps({"role": "user", "content": "今天天气怎么样？"}, ensure_ascii=False),
                json.dumps({"role": "assistant", "content": "好的，已记录。"}, ensure_ascii=False),
            ]),
            encoding="utf-8",
        )
        # 2. Explicit memory file (GEMINI.md)
        (hist_dir / "GEMINI.md").write_text(
            "# User Preferences\n- 以后所有的测试和模型下载都统一放在 D 盘目录。\n",
            encoding="utf-8",
        )
        # 3. ChatGPT export JSON
        (hist_dir / "conversations.json").write_text(
            json.dumps([{
                "id": "conv_1",
                "title": "Coffee",
                "mapping": {
                    "n1": {"message": {"author": {"role": "user"}, "create_time": 1746000000, "content": {"parts": ["周六手冲埃塞豆我习惯把水温拉到九十三度。"]}}},
                },
            }], ensure_ascii=False),
            encoding="utf-8",
        )

        # Scan preview
        scan = self.client.call("POST", "/api/connections/history/scan", {"agent_type": "codex_cli", "custom_path": str(hist_dir)})
        self.assertEqual(scan["file_count"], 3)
        self.assertGreaterEqual(scan["extractable_memories_estimate"], 3)
        self.assertIn("edca_save", scan["sync_prompt"])

        # Connect and import
        self.client.call("POST", "/api/connections", {"connection_id": "conn_codex_hist", "agent_type": "codex_cli", "allowed_spaces": ["personal"], "authorized": True, "status": "connected"})
        imp1 = self.client.call("POST", "/api/connections/history/import", {"agent_type": "codex_cli", "connection_id": "conn_codex_hist", "space_id": "personal", "custom_path": str(hist_dir)})
        self.assertTrue(imp1["ok"])
        self.assertEqual(imp1["created_memories"], 3)
        self.assertEqual(imp1["skipped_existing"], 0)

        # Verify secret was redacted in stored memories and question was excluded
        mems = self.client.call("GET", "/api/memories?space=personal")["memories"]
        joined = "\n".join(m["verbatim_quote"] for m in mems)
        self.assertIn("SQLite WAL", joined)
        self.assertIn("D 盘目录", joined)
        self.assertIn("九十三度", joined)
        self.assertNotIn("sk-proj-99887766554433221100abcd", joined)
        self.assertNotIn("今天天气怎么样", joined)

        # Strict idempotency on second import
        imp2 = self.client.call("POST", "/api/connections/history/import", {"agent_type": "codex_cli", "connection_id": "conn_codex_hist", "space_id": "personal", "custom_path": str(hist_dir)})
        self.assertEqual(imp2["imported_turns"], 0)
        self.assertEqual(imp2["created_memories"], 0)
        self.assertEqual(imp2["skipped_existing"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
