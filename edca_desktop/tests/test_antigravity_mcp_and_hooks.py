"""Isolated End-to-End Tests for Antigravity UTF-8 MCP Server & Hook Bridge."""

from __future__ import annotations

import json
import os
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
from core.mcp_server import LocalDaemonClient

BRIDGE_CLI = str((APP_ROOT / "core" / "bridge_cli.py").resolve())


class TestAntigravityMCPAndHooks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "isolated_data"
        self.unrelated_cwd = Path(self._tmp.name) / "unrelated_cwd"
        self.unrelated_cwd.mkdir(parents=True, exist_ok=True)
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=5.0)
        self.client.call("POST", "/api/spaces", {"space_id": "proj_secret", "name": "机密项目"})
        self.client.call("POST", "/api/connections", {
            "connection_id": "conn_antigravity",
            "agent_type": "antigravity",
            "display_name": "Google Antigravity",
            "allowed_spaces": ["personal"],
            "authorized": True,
            "status": "connected",
        })

    def tearDown(self) -> None:
        os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
        try:
            self.srv.shutdown()
            self.srv.server_close()
            self.app.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def _run_mcp_batch(self, requests: list[bytes]) -> list[dict]:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", BRIDGE_CLI, "mcp", "--connection-id", "conn_antigravity", "--agent-type", "antigravity", "--data-dir", str(self.data_dir)],
            input=b"\n".join(requests) + b"\n",
            cwd=str(self.unrelated_cwd),
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"MCP stderr: {proc.stderr.decode('utf-8', errors='replace')}")
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        return [json.loads(ln.decode("utf-8")) for ln in lines]

    def _run_hook(self, event: str, payload: dict, inject_mode: str = "on_demand", flag: str = "--agent") -> dict:
        cmd = [
            sys.executable, "-X", "utf8", BRIDGE_CLI, "hook",
            flag, "antigravity", "--connection-id", "conn_antigravity",
            "--data-dir", str(self.data_dir), "--event", event,
        ]
        if event == "PreInvocation":
            cmd.extend(["--inject-mode", inject_mode])
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            cwd=str(self.unrelated_cwd),
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Hook stderr: {proc.stderr.decode('utf-8', errors='replace')}")
        return json.loads(proc.stdout.decode("utf-8").strip())

    def test_01_mcp_utf8_save_duplicate_search_fragment_and_errors(self) -> None:
        # Seed an unauthorized secret memory to verify space boundary
        self.client.call("POST", "/api/memories", {"space_id": "proj_secret", "text": "机密项目代号为深海鲸。"})
        secret_mems = self.client.call("GET", "/api/memories?space=proj_secret")["memories"]
        secret_mid = secret_mems[0]["memory_id"]

        reqs = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode("utf-8"),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8"),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "edca_connection_self_test", "arguments": {}}}).encode("utf-8"),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "edca_save_memory", "arguments": {"text": "我们决定把阅读器项目叫作页声，测试密钥 sk-proj-11223344556677889900abcd。"}}}).encode("utf-8"),
            # Duplicate retry must succeed with existing_memory_id and isError=False
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "edca_save_memory", "arguments": {"text": "我们决定把阅读器项目叫作页声，测试密钥 sk-proj-11223344556677889900abcd。"}}}).encode("utf-8"),
            # Short Chinese explicit search must NOT be skipped by trigger
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "edca_search_memory", "arguments": {"query": "页声"}}}).encode("utf-8"),
            # Unauthorized fragment must fail with isError=True
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "edca_read_fragment", "arguments": {"memory_id": secret_mid}}}).encode("utf-8"),
            # Invalid JSON must return JSON-RPC -32700 instead of hanging
            b"{bad json",
            # Unknown tool must return JSON-RPC -32602
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "nonexistent_tool", "arguments": {}}}).encode("utf-8"),
        ]
        resps = self._run_mcp_batch(reqs)
        self.assertEqual(len(resps), 9)

        # Tools list matches exact 4 tools
        tool_names = [t["name"] for t in resps[1]["result"]["tools"]]
        self.assertEqual(tool_names, ["edca_search_memory", "edca_read_fragment", "edca_save_memory", "edca_connection_self_test"])

        # Self-test ok
        st_payload = json.loads(resps[2]["result"]["content"][0]["text"])
        self.assertTrue(st_payload["ok"])

        # First save created memory & redacted API key
        self.assertFalse(resps[3]["result"]["isError"])
        save1 = json.loads(resps[3]["result"]["content"][0]["text"])
        mid = save1["memory_created"]
        self.assertTrue(mid)

        # Duplicate save confirmed via existing_memory_id (isError=False)
        self.assertFalse(resps[4]["result"]["isError"])
        save2 = json.loads(resps[4]["result"]["content"][0]["text"])
        self.assertTrue(save2["duplicate"])
        self.assertEqual(save2["existing_memory_id"], mid)

        # Explicit Chinese search found the saved memory and redacted secret
        self.assertFalse(resps[5]["result"]["isError"])
        search_res = json.loads(resps[5]["result"]["content"][0]["text"])
        self.assertIn("页声", search_res["text"])
        self.assertNotIn("sk-proj-11223344556677889900abcd", search_res["text"])
        self.assertEqual(search_res["meta"]["references"][0]["memory_id"], mid)

        # Unauthorized fragment blocked
        self.assertTrue(resps[6]["result"]["isError"])

        # Invalid JSON returned -32700, unknown tool returned -32602
        self.assertEqual(resps[7]["error"]["code"], -32700)
        self.assertEqual(resps[8]["error"]["code"], -32602)

        # Authorized read_fragment works
        frag_resp = self._run_mcp_batch([
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "edca_read_fragment", "arguments": {"memory_id": mid}}}).encode("utf-8")
        ])[0]
        self.assertFalse(frag_resp["result"]["isError"])
        frag_payload = json.loads(frag_resp["result"]["content"][0]["text"])
        self.assertTrue(frag_payload["ok"])
        self.assertIn("页声", frag_payload["memory"]["verbatim_quote"])
        self.assertNotIn("sk-proj-11223344556677889900abcd", frag_payload["memory"]["verbatim_quote"])

    def test_02_antigravity_hooks_camelcase_dedup_and_no_thinking_leak(self) -> None:
        transcript = Path(self._tmp.name) / "transcript.jsonl"
        # 1. PreInvocation with camelCase fields & --agent-type backward compat + transcriptPath
        out1 = self._run_hook(
            "PreInvocation",
            {
                "conversationId": "conv-agy-001",
                "invocationNum": 1,
                "transcriptPath": str(transcript),
                "lastUserInput": "<USER_REQUEST>\n我们决定把离线下载目录统一放到 D 盘。\n</USER_REQUEST>",
            },
            inject_mode="on_demand",
            flag="--agent-type",
        )
        self.assertEqual(out1, {})

        # Repeated PreInvocation in same turn (invocationNum=2) must deduplicate
        out2 = self._run_hook(
            "PreInvocation",
            {
                "conversationId": "conv-agy-001",
                "invocationNum": 2,
                "lastUserInput": "<USER_REQUEST>\n我们决定把离线下载目录统一放到 D 盘。\n</USER_REQUEST>",
            },
            inject_mode="auto",
            flag="--agent",
        )
        self.assertEqual(out2, {})

        # 2. Stop hook reading transcriptPath: MUST save only final public content, NEVER thinking!
        transcript.write_text(
            "\n".join([
                json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\n我们决定把离线下载目录统一放到 D 盘。\n</USER_REQUEST>"}, ensure_ascii=False),
                json.dumps({"type": "PLANNER_RESPONSE", "thinking": "绝密内部思考SECRET_THINKING_DO_NOT_SAVE", "tool_calls": [{"name": "run_command"}], "content": "中间步骤文本"}, ensure_ascii=False),
                json.dumps({"type": "PLANNER_RESPONSE", "thinking": "第二段内部思考SECRET_THINKING_2", "content": "好的，已经把所有下载目录统一改到 D 盘。"}, ensure_ascii=False),
            ]),
            encoding="utf-8",
        )
        stop_out = self._run_hook(
            "Stop",
            {
                "conversationId": "conv-agy-001",
                "terminationReason": "NO_TOOL_CALL",
                "transcriptPath": str(transcript),
            },
        )
        self.assertEqual(stop_out, {})

        # Cancelled Stop must be ignored
        self._run_hook(
            "Stop",
            {
                "conversationId": "conv-agy-001",
                "terminationReason": "USER_CANCELED",
                "final_response": "这段取消的回复绝对不能保存",
            },
        )

        msgs = self.client.call("GET", "/api/sessions/conv-agy-001/messages")["messages"]
        self.assertEqual(len(msgs), 2)
        all_text = "\n".join(m["text"] for m in msgs)
        self.assertIn("统一放到 D 盘", all_text)
        self.assertIn("已经把所有下载目录统一改到 D 盘", all_text)
        self.assertNotIn("SECRET_THINKING", all_text)
        self.assertNotIn("这段取消的回复绝对不能保存", all_text)

        # Verify source_file_path and session_context are returned via edca_read_fragment for local client
        mems = self.client.call("GET", "/api/memories?space=personal")["memories"]
        target_mem = next(m for m in mems if "统一放到 D 盘" in m["verbatim_quote"])
        frag_resp = self._run_mcp_batch([
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "edca_read_fragment", "arguments": {"memory_id": target_mem["memory_id"]}}}).encode("utf-8")
        ])[0]
        frag_data = json.loads(frag_resp["result"]["content"][0]["text"])["memory"]
        self.assertEqual(frag_data["source_file_path"], str(transcript))
        self.assertGreaterEqual(len(frag_data["session_context"]), 2)

        # 3. Private mode blocks both MCP search and hook recording
        self.client.call("POST", "/api/pause", {"mode": "private"})
        priv_resp = self._run_mcp_batch([
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "edca_search_memory", "arguments": {"query": "D 盘"}}}).encode("utf-8")
        ])[0]
        self.assertTrue(priv_resp["result"]["isError"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
