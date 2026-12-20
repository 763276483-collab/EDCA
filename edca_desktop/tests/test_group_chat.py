"""End-to-end tests for EDCA Multi-Agent Group Chat & Lead/Sub-Agent Collaboration."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.daemon import EDCACoreApp
from core.group_chat import build_group_agent_argv, parse_lead_dispatch


class TestGroupChatFeature(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.work_dir = Path(self._tmp.name) / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        self.app = EDCACoreApp(data_dir=self.data_dir, auto_load_models=False)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def test_01_argv_builders_read_write_and_session_resume(self) -> None:
        fake_exe = str(self.work_dir / "fake_cli.exe")
        Path(fake_exe).write_text("stub", encoding="utf-8")
        info = {"path": fake_exe}

        # Codex workspace-write + resume specific session + model@effort
        argv, stdin_b, err = build_group_agent_argv(
            "codex", info, "hello", str(self.work_dir),
            access_mode="workspace_write",
            session_id="019b8a12-1111-2222-3333-444455556666",
            model_override="gpt-6.3-astra@low",
        )
        self.assertEqual(err, "")
        self.assertIn("workspace-write", argv)
        self.assertIn("--model", argv)
        self.assertIn("gpt-6.3-astra", argv)
        self.assertIn("model_reasoning_effort=low", argv)
        self.assertIn("resume", argv)
        self.assertIn("019b8a12-1111-2222-3333-444455556666", argv)
        self.assertEqual(stdin_b, b"hello")

        # Antigravity workspace-write (no --sandbox) + --conversation
        argv_agy, _, err_agy = build_group_agent_argv(
            "antigravity", info, "build UI", str(self.work_dir),
            access_mode="workspace_write",
            session_id="conv-abc-123",
        )
        self.assertEqual(err_agy, "")
        self.assertNotIn("--sandbox", argv_agy)
        self.assertIn("--conversation", argv_agy)
        self.assertIn("conv-abc-123", argv_agy)
        self.assertEqual(argv_agy[-2:], ["-p", "build UI"])

        # Antigravity read-only includes --sandbox
        argv_ro, _, _ = build_group_agent_argv(
            "antigravity", info, "review", str(self.work_dir),
            access_mode="read_only",
        )
        self.assertIn("--sandbox", argv_ro)

        # DeepSeek Harness with --session-id
        argv_dsh, stdin_dsh, err_dsh = build_group_agent_argv(
            "dsh", info, "analyze", str(self.work_dir),
            access_mode="workspace_write",
            session_id="dsh-sess-99",
        )
        self.assertEqual(err_dsh, "")
        self.assertIn("--session-id", argv_dsh)
        self.assertIn("dsh-sess-99", argv_dsh)
        self.assertEqual(stdin_dsh, b"analyze")

    def test_02_parse_lead_dispatch_block(self) -> None:
        raw = (
            "我来统筹这个功能，拆分成前端和后端两块并行推进。\n\n"
            "```edca_dispatch\n"
            '{"parallel": true, "tasks": ['
            '{"assignee": "Antigravity 前端", "title": "实现群聊界面", "instruction": "修改 GroupChatPage.tsx"},'
            '{"assignee": "DSH 调研", "title": "补充测试用例", "instruction": "编写单元测试"}'
            "]}\n"
            "```"
        )
        clean, tasks, parallel = parse_lead_dispatch(raw)
        self.assertTrue(parallel)
        self.assertEqual(len(tasks), 2)
        self.assertNotIn("edca_dispatch", clean)
        self.assertEqual(tasks[0]["assignee"], "Antigravity 前端")
        self.assertEqual(tasks[1]["title"], "补充测试用例")

    def test_03_full_lead_to_subagents_orchestration_and_direct_mention(self) -> None:
        calls = []

        def fake_executor(group, member, prompt, run):
            calls.append((member["display_name"], member["agent_type"], member["session_id"]))
            if member["role"] == "lead":
                # Round 1: dispatch tasks to both sub-agents
                if "第 1/" in prompt:
                    return {
                        "ok": True,
                        "session_id": member["session_id"] or "codex-new-sid-001",
                        "text": (
                            "收到！我把任务拆给 Antigravity 和 DeepSeek Harness 并行处理。\n"
                            "```edca_dispatch\n"
                            '{"parallel": true, "tasks": ['
                            '{"assignee": "Antigravity 前端", "title": "修改前端组件", "instruction": "更新按钮样式"},'
                            '{"assignee": "DSH 测试", "title": "跑通测试", "instruction": "补充并运行单测"}'
                            "]}\n"
                            "```"
                        ),
                    }
                # Round 2: review and deliver final summary
                return {
                    "ok": True,
                    "session_id": member["session_id"] or "codex-new-sid-001",
                    "text": "两个子 Agent 的代码与测试都已验收通过，本次协作完成！",
                }
            if member["agent_type"] == "antigravity":
                return {"ok": True, "session_id": "agy-conv-777", "text": "已完成前端组件修改。"}
            return {"ok": True, "session_id": "dsh-auto-bound-888", "text": "已补充并跑通所有单元测试。"}

        self.app.group_chat._custom_executor = fake_executor

        # 1. Create group via HTTP API handler
        code, created = self.app.handle_request("POST", "/api/groups", {}, {
            "name": "全栈协作群",
            "workspace_dir": str(self.work_dir),
            "access_mode": "workspace_write",
            "max_rounds": 3,
        })
        self.assertEqual(code, 200)
        gid = created["group"]["group_id"]

        # 2. Add Lead (Codex with specific session_id) + 2 Workers (Antigravity with specific conv_id, DSH new session)
        c1, r1 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "codex",
            "display_name": "Codex 主架构",
            "role": "lead",
            "specialty": "统筹与代码验收",
            "session_id": "019b8a12-aaaa-bbbb-cccc-dddddddddddd",
            "session_title": "后端主线会话",
        })
        self.assertEqual(c1, 200)
        self.assertEqual(r1["member"]["role"], "lead")

        c2, r2 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "antigravity",
            "display_name": "Antigravity 前端",
            "role": "worker",
            "specialty": "React UI",
            "session_id": "agy-conv-777",
            "session_title": "UI 改版聊天",
        })
        self.assertEqual(c2, 200)

        c3, r3 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "dsh",
            "display_name": "DSH 测试",
            "role": "worker",
            "specialty": "测试与文档",
        })
        self.assertEqual(c3, 200)
        dsh_mid = r3["member"]["member_id"]

        # 3. Send user message to trigger Lead -> Parallel Workers -> Lead Review
        code, send_res = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "请一起完成群聊按钮改造并补齐单测",
        })
        self.assertEqual(code, 200)

        # Wait for background orchestration thread to complete
        deadline = time.monotonic() + 8.0
        detail = None
        while time.monotonic() < deadline:
            _, detail = self.app.handle_request("GET", f"/api/groups/{gid}", {}, {})
            if detail and detail["group"]["status"] == "idle" and detail["active_run"] is None:
                break
            time.sleep(0.05)

        self.assertIsNotNone(detail)
        self.assertEqual(detail["group"]["status"], "idle")
        # User msg + Lead round 1 + 2 Worker replies + Lead round 2 = 5 messages
        self.assertEqual(len(detail["messages"]), 5)
        self.assertEqual(len(detail["tasks"]), 2)
        self.assertTrue(all(t["status"] == "done" for t in detail["tasks"]))
        # Verify DSH automatically persisted its newly returned session_id
        dsh_member = next(m for m in detail["members"] if m["member_id"] == dsh_mid)
        self.assertEqual(dsh_member["session_id"], "dsh-auto-bound-888")

        # 4. Save Lead final message to EDCA long-term memory
        final_msg_id = detail["messages"][-1]["message_id"]
        c_mem, r_mem = self.app.handle_request("POST", f"/api/groups/{gid}/messages/{final_msg_id}/save-memory", {}, {})
        self.assertEqual(c_mem, 200)
        self.assertTrue(r_mem["ok"])

        # 5. Direct @mention only invokes targeted member
        calls.clear()
        c_dir, _ = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "再帮我检查一下边界用例",
            "target_member_id": dsh_mid,
        })
        self.assertEqual(c_dir, 200)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _, detail = self.app.handle_request("GET", f"/api/groups/{gid}", {}, {})
            if detail and detail["group"]["status"] == "idle":
                break
            time.sleep(0.05)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "DSH 测试")
        self.assertEqual(calls[0][2], "dsh-auto-bound-888")

    def test_04_codex_model_discovery_from_config_and_cache(self) -> None:
        from core.group_chat import _discover_codex_models

        fake_home = Path(self._tmp.name) / "fake_home"
        codex_dir = fake_home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        (codex_dir / "config.toml").write_text(
            'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "low"\n',
            encoding="utf-8",
        )
        (codex_dir / "models_cache.json").write_text(
            json.dumps({
                "models": [
                    {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3 Astra", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
                    {"slug": "gpt-6-luna", "display_name": "GPT-6 Luna"},
                ]
            }),
            encoding="utf-8",
        )
        res = _discover_codex_models(home_override=fake_home)
        self.assertEqual(res["default_model"], "gpt-6.3-astra")
        self.assertEqual(res["default_effort"], "low")
        self.assertTrue(res["supports_reasoning_effort"])
        ids = [m["id"] for m in res["models"]]
        self.assertIn("gpt-6.3-astra", ids)
        self.assertIn("gpt-6-luna", ids)

    def test_05_antigravity_stream_json_parsing(self) -> None:
        from core.group_chat import GroupChatService
        from core.voice.agent_runner import extract_session_and_text_from_jsonl

        raw_ok = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-agy-1", "init": {"model": "gemini-helium-medium"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-agy-1", "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "你"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-agy-1", "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "好\n"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "conv-agy-1", "status": "SUCCESS", "response": "你好\n"}}),
        ])
        sid, text = extract_session_and_text_from_jsonl("antigravity", raw_ok)
        self.assertEqual(sid, "conv-agy-1")
        self.assertEqual(text, "你好")
        self.assertEqual(GroupChatService._extract_json_error(raw_ok, text), "")

        # Delta fallback if no final result event is emitted
        raw_delta_only = "\n".join([
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-agy-2", "step_type": "agent_response", "text_delta": "OK"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-agy-2", "step_type": "agent_response", "text_delta": "!"}}),
        ])
        sid2, text2 = extract_session_and_text_from_jsonl("antigravity", raw_delta_only)
        self.assertEqual(sid2, "conv-agy-2")
        self.assertEqual(text2, "OK!")

        # Error status nested inside result dict
        raw_err = json.dumps({"event": "result", "result": {"conversation_id": "conv-agy-3", "status": "ERROR", "error": "quota exceeded"}})
        self.assertEqual(GroupChatService._extract_json_error(raw_err, ""), "quota exceeded")


    def test_06_antigravity_models_parser_handles_bullets_and_ansi(self) -> None:
        from core.group_chat import _parse_agy_models_output

        sample = (
            "Available models:\n"
            "\x1b[32m- gemini-2.5-pro\x1b[0m  (Recommended)\n"
            "- helium-mini-preview\n"
            "  claude-sonnet-4-5   Anthropic\n"
        )
        parsed = _parse_agy_models_output(sample)
        ids = [m["id"] for m in parsed]
        self.assertEqual(ids, ["gemini-2.5-pro", "helium-mini-preview", "claude-sonnet-4-5"])

    def test_07_dsh_desktop_patch_discovery_and_overlay(self) -> None:
        from core.group_chat import _create_dsh_headless_patch, _discover_dsh_models

        fake_home = Path(self._tmp.name) / "fake_dsh_home"
        prof_dir = fake_home / ".dsh" / "profiles" / "desktop"
        prof_dir.mkdir(parents=True, exist_ok=True)
        (fake_home / ".dsh" / ".credentials.yaml").write_text(
            "records:\n  deepseek-account-platform/default:\n    kind: token\n",
            encoding="utf-8",
        )
        (prof_dir / "cordis.patch.yml").write_text(
            "- id: agent-default-model\n"
            "  name: '@deepseek-ai/dsh-agent-default-model'\n"
            "  config:\n"
            "    provider: deepseek-account\n"
            "    model: deepseek-flash\n"
            "    reasoningEffort: high\n"
            "- id: llm-pi-ai\n"
            "  name: '@deepseek-ai/dsh-llm-pi-ai'\n"
            "  config:\n"
            "    providers:\n"
            "      minimax-cn:\n"
            "        baseURL: https://api.minimaxi.com/anthropic\n"
            "        models:\n"
            "          - id: MiniMax-M4\n"
            "            name: MiniMax-M4\n"
            "      deepseek:\n"
            "        apiKey: ref:DEEPSEEK_API_KEY\n",
            encoding="utf-8",
        )
        res = _discover_dsh_models({}, home_override=fake_home)
        self.assertEqual(res["default_model"], "deepseek-account/deepseek-flash")
        ids = [m["id"] for m in res["models"]]
        self.assertIn("deepseek-account/deepseek-flash", ids)
        self.assertIn("minimax-cn/MiniMax-M4", ids)
        self.assertIn("deepseek/deepseek-chat", ids)

        patch_path = _create_dsh_headless_patch("minimax-cn/MiniMax-M4", home_override=fake_home)
        self.assertIsNotNone(patch_path)
        try:
            txt = Path(patch_path).read_text(encoding="utf-8")
            self.assertIn("id: credentials", txt)
            self.assertIn("id: authorization", txt)
            self.assertIn("id: deepseek-account", txt)
            self.assertIn("id: llm-pi-ai", txt)
            self.assertIn("provider: minimax-cn", txt)
            self.assertIn("model: MiniMax-M4", txt)
        finally:
            if patch_path and os.path.exists(patch_path):
                os.remove(patch_path)

    def test_07_dsh_session_id_and_codex_cmd_bypass(self) -> None:
        from core.group_chat import _resolve_codex_command
        from core.voice.agent_runner import extract_session_and_text_from_jsonl

        raw_dsh = "\n".join([
            json.dumps({"type": "session", "sessionId": "session-dsh-123", "cwd": "D:/work"}),
            json.dumps({"type": "text", "text": "在线"}),
            json.dumps({"type": "final", "text": "在线"}),
        ])
        sid, text = extract_session_and_text_from_jsonl("dsh", raw_dsh)
        self.assertEqual(sid, "session-dsh-123")
        self.assertEqual(text, "在线")

        if os.name == "nt":
            fake_node_dir = self.work_dir / "node"
            codex_js = fake_node_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            codex_js.parent.mkdir(parents=True, exist_ok=True)
            codex_js.write_text("console.log('ok')", encoding="utf-8")
            node_exe = fake_node_dir / "node.exe"
            node_exe.write_text("stub", encoding="utf-8")
            codex_cmd = fake_node_dir / "codex.cmd"
            codex_cmd.write_text("@echo off", encoding="utf-8")
            resolved = _resolve_codex_command({"path": str(codex_cmd)})
            self.assertEqual(resolved, [str(node_exe), str(codex_js)])


if __name__ == "__main__":
    unittest.main()
