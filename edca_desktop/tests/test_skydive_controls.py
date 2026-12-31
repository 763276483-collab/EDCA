"""Local controls and resource lifecycle. All microphone and desktop I/O replaced."""
import json
import tempfile
import unittest
import threading
from pathlib import Path
from unittest.mock import Mock, patch

from core.desktop_assistant.service import DesktopAssistantService
from core.desktop_assistant.skydive_model import SkydiveModelClient, SkydiveModelConfig
from core.desktop_assistant.skydive_session import SkydiveSessionService
from core.desktop_assistant.skydive_voice import LocalParaformerTranscriber, SkydiveVoiceController


class ControlTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.saved = {"desktop_assistant_" + k: v for k, v in dict(
            enabled=True, engine="skydive_voice", model_provider="codex",
            wake_word="小飞", continuous_voice=True, foreground_control=True,
            external_vision=True, screen_on_request=True, screen_context=True,
        ).items()}
        self.da = DesktopAssistantService(data_dir=Path(directory.name),
            get_settings=self.saved.copy, update_settings=self.saved.update)
        self.addCleanup(self.da.close)
        self.voice, self.exe = Mock(), Mock(running=True)
        self.exe.start.return_value = {"ok": True}
        self.exe.send_command.return_value = {"ok": True, "data": {}}
        self.voice.status.return_value = {"asr": {"available": True, "model_dir": "private/path"}}
        self.voice.set_continuous.return_value = {"ok": True}
        self.sky = self.da._skydive = SkydiveSessionService(client=self.exe, voice=self.voice,
            model_client=self.da._skydive_model_client)
        patcher = patch("core.desktop_assistant.skydive_session.ScreenContext")
        self.live = patcher.start()
        self.addCleanup(patcher.stop)
        self.live.return_value.stats.return_value = {}
        self.live.return_value.state = "tracking"

    def test_temporary_modes_preserve_saved_settings_and_survive_rebinding(self):
        for mode in ("text", "ptt"):
            with self.subTest(mode=mode):
                self.voice.reset_mock()
                self.live.reset_mock()
                saved = self.saved.copy()
                res = self.da.quick_start_skydive(mode)
                self.assertTrue(res["ok"])
                st = res["status"]
                self.assertEqual(st["session_mode"], mode)
                self.assertEqual(st["mic_enabled"], mode == "ptt")
                self.assertFalse(st["continuous_voice"])
                self.assertFalse(st["screen_context"])
                self.assertTrue(st["screen_on_request"])
                if mode == "text":
                    self.assertTrue(st["bar_visible"])
                    self.voice.warm_asr_async.assert_not_called()
                    self.sky._handle_executor_event({"event": "talk_state", "active": True})
                    self.voice.on_ptt_press.assert_not_called()
                else:
                    self.voice.warm_asr_async.assert_called_once()
                self.voice.set_continuous.assert_not_called()
                self.assertEqual(self.saved, saved)
                self.assertEqual(self.da.quick_start_skydive(mode)["error"], "session_already_active")
                again = self.da.toggle_skydive(True)
                self.assertTrue(again["reused"])
                self.assertEqual(again["status"]["session_mode"], mode)
                self.assertEqual(again["status"]["session_id"], st["session_id"])
                self.assertFalse(again["status"]["screen_context"])
                self.assertFalse(again["status"]["continuous_voice"])
                self.da.update_config({"desktop_assistant_ptt_hotkey": "F9"})
                self.assertEqual(self.sky.get_status()["session_mode"], mode)
                self.assertFalse(self.sky.get_status()["screen_context"])
                self.sky.execute_voice_command("现在几点", source="keyboard")
                self.live.assert_not_called()
                self.da.toggle_skydive(False)
        st = self.da.toggle_skydive(True)["status"]
        self.assertTrue(st["screen_context"])
        self.assertTrue(st["continuous_voice"])
        self.live.assert_called_once()

    def test_manual_screen_pause_survives_new_orders_and_rebind_until_explicit_resume(self):
        start = self.da.toggle_skydive(True)
        sid = start["session_id"]
        self.live.return_value.stats.return_value = {"sent": 3, "reused": 2}
        self.assertFalse(self.da.set_skydive_screen_pause("false", sid)["ok"])
        self.assertFalse(self.da.set_skydive_screen_pause(True, "absent")["ok"])
        self.live.return_value.stop.assert_not_called()
        self.assertTrue(self.da.set_skydive_screen_pause(True, sid)["paused"])
        self.live.return_value.stop.assert_called_once()
        self.assertIsNone(self.sky._live)
        saved = self.saved.copy()
        self.sky.execute_voice_command("现在几点", source="keyboard")
        self.sky.stop_session()
        self.sky.execute_voice_command("今天星期几", source="keyboard")
        self.assertTrue(self.sky.live_status()["manual_screen_pause"])
        self.assertEqual(self.sky.live_status()["sent"], 3)
        self.live.assert_called_once()
        self.assertEqual(saved, self.saved)
        self.assertTrue(self.da.update_config({"desktop_assistant_ptt_hotkey": "F9"})["ok"])
        self.live.assert_called_once()
        self.assertFalse(self.da.set_skydive_screen_pause(False, sid)["ok"])
        new = self.da.get_skydive_live()
        self.assertTrue(new["manual_screen_pause"])
        self.assertNotEqual(new["session_id"], sid)
        self.sky._allow_screen_context = lambda: False
        self.assertFalse(self.da.set_skydive_screen_pause(False, new["session_id"])["ok"])
        self.assertTrue(self.da.panel_status()["skydive"]["manual_screen_pause"])
        self.sky._allow_screen_context = lambda: True
        self.assertFalse(self.da.set_skydive_screen_pause(False, new["session_id"])["paused"])
        self.assertEqual(self.live.call_count, 2)
        self.assertTrue(self.sky.live_status()["screen_context"])
        self.assertFalse(self.sky.live_status()["manual_screen_pause"])
        self.da.toggle_skydive(False)
        self.assertFalse(self.da.set_skydive_screen_pause(False, new["session_id"])["ok"])

    def test_pause_cannot_enable_observer_in_temporary_mode_or_bypass_emergency_stop(self):
        for mode in ("text", "ptt"):
            sid = self.da.quick_start_skydive(mode)["session_id"]
            self.assertFalse(self.da.set_skydive_screen_pause(False, sid)["ok"])
            self.assertFalse(self.da.set_skydive_screen_pause(True, sid)["ok"])
            self.da.toggle_skydive(False)
        self.live.assert_not_called()
        sid = self.da.toggle_skydive(True)["session_id"]
        self.da.set_skydive_screen_pause(True, sid)
        self.sky.stop_session()
        self.assertTrue(self.da.set_skydive_screen_pause(False, sid)["waiting"])
        self.assertTrue(self.sky._stop_event.is_set())
        self.assertIsNone(self.sky._live)
        self.live.assert_called_once()

    def test_bar_visibility_matches_native_close_and_ignores_late_open_ack(self):
        self.assertTrue(self.da.quick_start_skydive("text")["ok"])
        self.assertTrue(self.da.get_skydive_live()["bar_visible"])
        def changed(value):
            self.sky._handle_executor_event({"event": "bar_visibility", "visible": value})
        changed(False)
        self.assertFalse(self.da.panel_status()["skydive"]["bar_visible"])
        changed("true")
        self.assertFalse(self.da.get_skydive_live()["bar_visible"])
        def delayed(sid, command, **kwargs):
            if command["type"] == "overlay_input_bar":
                changed(True)
                changed(False)
            return {"ok": True, "data": {}}
        self.exe.send_command.side_effect = delayed
        self.assertTrue(self.sky.open_input_bar()["ok"])
        self.assertFalse(self.da.get_skydive_live()["bar_visible"])
        self.exe.send_command.side_effect = None
        changed(True)
        self.exe.send_command.return_value = {"ok": False}
        self.assertFalse(self.sky.hide_input_bar()["ok"])
        self.assertTrue(self.da.get_skydive_live()["bar_visible"])
        self.exe.send_command.return_value = {"ok": True}
        self.assertTrue(self.sky.hide_input_bar()["ok"])
        self.assertFalse(self.da.get_skydive_live()["bar_visible"])

    def test_panel_omits_private_details_and_skips_unneeded_metrics(self):
        self.assertTrue(self.da.quick_start_skydive("text")["ok"])
        self.sky._partial_preview_text = "private words"
        self.sky._active_card = {"body": "private answer", "card_id": "private id"}
        self.sky._last_action_label = "private label"
        with patch.object(self.sky.policy.latency, "summary", side_effect=AssertionError), \
                patch.object(self.sky.policy, "get_pending_cards", side_effect=AssertionError):
            self.assertNotIn("private", json.dumps(self.da.panel_status()))
        self.assertEqual(self.sky.get_status()["active_card"]["body"], "private answer")

    def test_failed_bar_open_closes_temporary_session(self):
        def respond(_, cmd, **kwargs):
            return {"ok": cmd["type"] != "overlay_input_bar", "data": {}}
        self.exe.send_command.side_effect = respond
        self.assertFalse(self.da.quick_start_skydive("text")["ok"])
        self.assertFalse(self.sky.get_status()["active"])
        self.live.assert_not_called()
        self.voice.warm_asr_async.assert_not_called()

    def test_quick_start_invalid_never_enables_anything(self):
        self.saved["desktop_assistant_enabled"] = False
        for mode in ("", "default", "continuous", {}, None):
            self.assertFalse(self.da.quick_start_skydive(mode)["ok"])
        self.assertFalse(self.saved["desktop_assistant_enabled"])
        self.exe.start.assert_not_called()

    def test_simultaneous_starts_cannot_open_a_second_session(self):
        ready = threading.Barrier(2)
        results = []
        def launch():
            ready.wait(2)
            results.append(self.da.quick_start_skydive("text")["ok"])
        threads = [threading.Thread(target=launch) for _ in range(2)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=3)
        self.assertEqual(sorted(results), [False, True])
        self.exe.start.assert_called_once()

    def test_preview_uses_local_rules_without_disclosing_text_or_affecting_session(self):
        self.saved["desktop_assistant_enabled"] = False
        before = self.saved.copy()
        for text, kind, wake in (
            ("向下滚一页", "scroll", False),
            ("小飞，给我解释一下这页", "question", False),
            ("现在几点", "local_answer", True),
            ("你能做什么", "help", True),
            ("Skydive 状态", "status", True),
            ("AI 助手状态", "status", True),
            ("AI助手帮助", "help", True),
            ("输入：删除 private content", "type_text", False),
            ("把回答框移到右下角", "move_card", False),
            ("把字体改成黄色", "overlay_style", False),
            ("小飞", "wake", False),
            ("停止", "stop", False),
            ("点击发送", "risky_action", True),
        ):
            with self.subTest(text=text):
                r = self.da.preview_command(text)
                self.assertTrue(r["ok"] and r["preview_only"])
                self.assertEqual(r["kind"], kind)
                self.assertEqual(r["needs_wake"], wake)
                self.assertNotIn("private", json.dumps(r))
        for text in (" ", 54, None, [], "a"*321):
            self.assertFalse(self.da.preview_command(text)["ok"])
        self.assertEqual(before, self.saved)
        self.exe.start.assert_not_called()
        self.exe.send_command.assert_not_called()
        self.assertFalse(self.voice.mock_calls)
        self.live.assert_not_called()

    def test_preview_preserves_pending_and_busy_state(self):
        self.da.quick_start_skydive("text")
        self.exe.reset_mock()
        self.sky._active_card = {"card_id": "active", "body": "hidden"}
        old = self.sky._stop_gen
        with patch.object(self.sky._model_client, "complete_prompt", side_effect=AssertionError), \
                patch.object(self.sky.policy, "cancel_all_pending", side_effect=AssertionError):
            for text in ("停止", "小飞，点击发送", "小飞，解释公式二", "小飞，打开浏览器", "清除标注"):
                self.assertTrue(self.da.preview_command(text)["preview_only"])
        self.assertEqual(old, self.sky._stop_gen)
        self.assertEqual(self.sky._active_card["card_id"], "active")
        self.exe.send_command.assert_not_called()

    def test_live_read_and_stop_skip_model_discovery_and_private_fields(self):
        self.assertTrue(self.da.quick_start_skydive("text")["ok"])
        self.sky._partial_preview_text = "private words"
        self.sky._active_card = {"body": "private answer", "card_id": "private id"}
        self.sky._last_action_label = "private label"
        self.sky._last_diagnosis = {"error_code": "private diagnostic"}
        self.sky._stopped_reason = "private reason"
        with patch.object(self.da._skydive_model_client, "public_summary", side_effect=AssertionError):
            with patch.object(self.da, "get_config", side_effect=AssertionError):
                status = self.da.get_skydive_live()
                self.assertTrue(status["active"])
                self.assertNotIn("private", json.dumps(status))
            self.da.stop_session("test_stop")
            self.assertEqual(self.sky._stopped_reason, "test_stop")

    def test_local_help_and_status_do_not_observe_or_use_models(self):
        self.da.quick_start_skydive("text")
        with patch.object(self.sky._model_client, "complete_prompt", side_effect=AssertionError):
            for text in ("口令帮助", "小飞，你能做什么", "Skydive 状态"):
                self.exe.reset_mock()
                res = self.sky.execute_voice_command(text, source="keyboard")
                self.assertTrue(res["no_input"])
                self.assertFalse(res["model_replied"])
                self.assertIn("Ctrl+Alt+Esc", res["reply"])
                self.assertNotIn("observe_uia", [c.args[1]["type"] for c in self.exe.send_command.call_args_list])


class ControlAPITests(unittest.TestCase):
    def test_controls_are_local_and_preview_is_inert_even_while_disabled(self):
        from core.daemon import EDCACoreApp
        with tempfile.TemporaryDirectory() as tmp:
            app = EDCACoreApp(data_dir=tmp, auto_load_models=False)
            try:
                base = "/api/desktop-assistant/skydive/"
                request = app.handle_request
                for route, method in (("live", "GET"), ("preview-command", "POST"),
                                      ("screen-pause", "POST"), ("quick-start", "POST")):
                    status, _ = request(method, base + route, {}, {}, mobile_peer="mobile")
                    self.assertEqual(status, 403)
                self.assertEqual(request("GET", base + "live", {}, {}), (200, {"active": False}))
                settings = app.main_db.get_settings().copy()
                code, result = request("POST", base + "preview-command", {}, {"text": "输入：独有测试内容甲乙"})
                self.assertEqual(code, 200)
                self.assertTrue(result["preview_only"])
                self.assertNotIn("独有测试内容甲乙", json.dumps(result, ensure_ascii=False))
                self.assertEqual(request("POST", base + "preview-command", {}, {"text": []})[0], 400)
                self.assertEqual(request("POST", base + "screen-pause", {}, {"paused": False})[0], 409)
                for sub in ("preview-effect", "input-bar"):
                    reply = request("POST", base + sub, {}, {"require_active": True})[1]
                    self.assertEqual(reply["error"], "skydive_session_not_active")
                self.assertEqual(app.main_db.get_settings(), settings)
                self.assertIsNone(app._ensure_desktop_assistant()._skydive)
            finally:
                app.close()


class ResourceTests(unittest.TestCase):
    def test_resolved_controls_release_private_payloads_and_remain_one_shot(self):
        from core.desktop_assistant.skydive_policy import SkydivePolicyGate
        gate = SkydivePolicyGate()
        def issue():
            return gate.create_confirmation(session_id="s", action_type="click", risk_type="send",
                                            target_label="test", content_preview="message", payload={"a": "private"})
        confirmed = issue()
        self.assertTrue(gate.has_pending())
        self.assertEqual(gate.consume_confirmation(confirmed.confirm_id, "s")[0].payload["a"], "private")
        self.assertEqual(gate.consume_confirmation(confirmed.confirm_id, "s"), (None, "confirm_already_resolved"))
        self.assertTrue(gate.reject_confirmation(issue().confirm_id))
        wrong = issue()
        self.assertEqual(gate.consume_confirmation(wrong.confirm_id, "other")[1], "session_changed")
        due = issue()
        due.expires_at_mono = 0
        self.assertFalse(gate.has_pending())
        self.assertEqual(due.status, "expired")
        self.assertFalse(gate.get_pending_cards())
        for _ in range(300):
            issue()
            self.assertEqual(gate.cancel_all_pending(), 1)
        self.assertFalse(gate._pending)
        self.assertLessEqual(len(gate._resolved), 128)
        self.assertNotIn("private", repr(gate._resolved))
        self.assertIsNone(gate.consume_confirmation(confirmed.confirm_id, "s")[0])

    def test_codex_ui_discovery_cached_but_launch_checks_fresh(self):
        client = SkydiveModelClient(SkydiveModelConfig(provider="codex"))
        with patch.object(client._codex_bridge, "_resolve_codex_cmd", return_value=["test"]) as resolve:
            for _ in range(10):
                self.assertTrue(client.public_summary()["supports_vision"])
            self.assertEqual(resolve.call_count, 1)
            resolve.return_value = []
            self.assertFalse(client.supports_vision())
            self.assertFalse(client._codex_bridge._build_argv())
            with patch("core.desktop_assistant.skydive_model.time.monotonic", return_value=10**15):
                self.assertFalse(client.public_summary()["supports_vision"])

    def test_activity_avoids_asr_discovery_and_close_releases_owned_recognizer(self):
        voice = SkydiveVoiceController()
        with patch("core.desktop_assistant.skydive_voice.discover_local_asr_model",
                   return_value={"available": True}) as discover:
            for _ in range(20):
                self.assertFalse(voice.activity()["stream_active"])
            discover.assert_not_called()
            first = voice.status()
            first["asr"]["available"] = False
            self.assertTrue(voice.status()["asr"]["available"])
            discover.assert_called_once()
            voice._transcriber._recognizer = object()
            self.assertTrue(voice.status()["asr"]["loaded"])
            voice.close()
            self.assertFalse(voice.status()["asr"]["loaded"])
        borrowed = LocalParaformerTranscriber()
        borrowed._recognizer = object()
        controller = SkydiveVoiceController(transcriber=borrowed)
        controller.close()
        self.assertIsNotNone(borrowed._recognizer)
