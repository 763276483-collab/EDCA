"""Offline session tests. No native executor, real desktop, microphone or model."""
import copy
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_session import SkydiveSessionService


def control(name="搜索框", role="search", risk="safe", index=1):
    return dict(control_id=f"ctrl_{index}", hwnd=100 + index, is_enabled=True,
                has_focus=False, name=name, role=role, risk_level=risk,
                rect=dict(left=100 * index, top=40, right=100 * index + 90, bottom=90))


class Executor:
    running = False

    def __init__(self):
        self.events = []
        self.bindings = []
        self.snapshot = dict(hwnd=9, pid=8, app_name="notepad.exe", stop_gen=11,
                             window_rect=dict(left=0, top=0, right=600, bottom=500),
                             controls=[control()])
        self.hook = lambda action: None

    def start(self):
        self.running = True
        return {"ok": True}

    def close(self):
        self.running = False

    def send_command(self, session, command, **kwargs):
        op = command["type"]
        self.events.append((op, kwargs.get("expected_stop_gen")))
        if op == "click_at":
            for ctrl in self.snapshot["controls"]:
                ctrl["has_focus"] = ctrl["rect"]["left"] <= command["x"] < ctrl["rect"]["right"]
        self.hook(op)
        data = {"verified": True}
        if op == "session_bind":
            self.bindings.append(command)
            # Native to_hold("") means disabled; it also sets the conflict flag.
            data["hotkey_conflict"] = not command["ptt_hotkey"]
        elif op == "observe_uia":
            data = copy.deepcopy(self.snapshot)
        elif op == "ping":
            data = dict(cursor=[140, 50], stop_gen=self.snapshot["stop_gen"])
        return dict(ok=True, data=data)

    @property
    def actions(self):
        return [op for op, _ in self.events]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.exe = Executor()
        self.voice = Mock()
        self.voice.status.return_value = {"asr": {"available": True}}
        self.voice.cancel_pending.return_value = False
        self.model = Mock()
        self.model.supports_active_llm.return_value = False
        self.model.supports_vision.return_value = False
        self.model.config.provider = "local_rules"
        self.s = SkydiveSessionService(client=self.exe, voice=self.voice, model_client=self.model)
        self.addCleanup(self.s.close)
        self.assertTrue(self.s.start_session(start_mic=False, allowed_apps=["notepad.exe"])["ok"])
        self.exe.events.clear()

    def event(self, event, **kwargs):
        self.s._handle_executor_event(dict(event=event, **kwargs))

    def test_silent_idle_mic_off(self):
        for touch in ("key", "button", "wheel"):
            self.event("user_takeover", touch=touch)
        self.event("talk_state", active=True)
        self.event("ball_action", action="toggle_mic")
        self.voice.on_ptt_press.assert_not_called()
        self.voice.set_continuous.assert_not_called()
        self.assertEqual(self.exe.events, [])
        self.assertEqual(self.s.get_status()["recent_traces"], [])
        self.model.complete_prompt.assert_not_called()

    def test_explicit_mic_events_and_preview(self):
        self.voice.set_continuous.return_value = {"ok": True}
        self.s.start_session(start_mic=True)
        self.event("ball_action", action="continuous_on")
        self.assertTrue(self.s.get_status()["continuous_voice"])
        self.s.execute_voice_command("龙龙一加一等于几")
        self.assertEqual(self.s.get_status()["followup_remaining"], 4)
        self.event("ball_action", action="continuous_off")
        self.event("ball_action", action="continuous_off")
        self.assertFalse(self.s.get_status()["continuous_voice"])
        self.assertEqual(self.s.get_status()["followup_remaining"], 0)
        self.exe.events.clear()
        self.s._on_voice_partial("龙龙点搜索框")
        self.assertEqual(self.exe.events, [])
        self.assertTrue(self.s.preview_screen_typing()["ok"])
        self.assertNotIn("overlay_ball", self.exe.actions)

    def test_interrupted_scroll_and_failed_preview_do_not_report_success(self):
        original = self.exe.send_command
        def blocked(sid, cmd, **kw):
            if cmd["type"] == "overlay_reply_card":
                return {"ok": False, "error_code": "overlay_failed"}
            if cmd["type"] == "scroll_steps":
                return {"ok": True, "data": {"stopped": True, "stop_reason": "foreground_window_changed"}}
            return original(sid, cmd, **kw)
        self.exe.send_command = blocked
        self.assertFalse(self.s.preview_screen_typing()["ok"])
        self.assertFalse(self.s.get_status()["active_card"])
        result = self.s.execute_voice_command("向下滚一页")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "foreground_window_changed")

    def test_no_ptt_when_mic_disabled_or_model_absent_across_rebinds(self):
        for start_mic, available in ((False, True), (True, False)):
            self.voice.status.return_value = {"asr": {"available": available}}
            result = self.s.start_session(ptt_hotkey="right_ctrl", start_mic=start_mic, continuous_voice=True)
            self.assertTrue(result["ok"])
            self.assertFalse(result["hotkey_conflict"])
            self.assertFalse(result["status"]["continuous_voice"])
            self.assertFalse(result["status"]["mic_enabled"])
            self.assertTrue(self.s.authorize_app("notepad.exe")["ok"])
            for binding in self.exe.bindings[-2:]:
                self.assertEqual(binding["ptt_hotkey"], "")
                self.assertEqual(binding["stop_hotkey"], "Ctrl+Alt+Esc")
            self.event("ball_action", action="toggle_mic")
            self.event("talk_state", active=True)
            self.event("emergency_stop", reason="emergency_hotkey")
            self.assertEqual(self.s.get_status()["stopped_reason"], "emergency_hotkey")
        self.voice.on_ptt_press.assert_not_called()
        self.voice.set_continuous.assert_not_called()
        self.voice.status.return_value = {"asr": {"available": True}}
        self.s.start_session(ptt_hotkey="F9", start_mic=True)
        self.assertEqual(self.exe.bindings[-1]["ptt_hotkey"], "F9")
        self.event("talk_state", active=True)
        self.voice.on_ptt_press.assert_called_once()

    def test_ball_mic_is_session_only_and_resets_when_closed(self):
        self.s._on_config_patch = Mock()
        self.voice.set_continuous.side_effect = lambda enabled: {"ok": True, "continuous_enabled": enabled}
        self.s.start_session(start_mic=True)
        for expected in (True, False, True):
            self.event("ball_action", action="toggle_mic")
            self.voice.set_continuous.assert_called_with(expected)
            self.assertEqual(self.s.get_status()["continuous_voice"], expected)
        self.s.close()
        self.assertFalse(self.s.get_status()["continuous_voice"])
        self.assertFalse(self.s.start_session(start_mic=True)["status"]["continuous_voice"])
        self.assertEqual(self.voice.set_continuous.call_count, 3)
        self.s._on_config_patch.assert_not_called()

    def test_failed_continuous_change_stops_partial_stream_and_does_not_save(self):
        self.s._on_config_patch = Mock()
        self.voice.set_continuous.side_effect = [
            RuntimeError("unavailable"), {"ok": True, "continuous_enabled": True}, {"ok": False}
        ]
        self.s.start_session(start_mic=True, continuous_voice=True)
        self.assertFalse(self.s.get_status()["continuous_voice"])
        self.event("ball_action", action="toggle_mic")
        self.assertTrue(self.s.get_status()["continuous_voice"])
        self.voice.stop_stream.reset_mock()
        self.event("ball_action", action="toggle_mic")
        self.voice.stop_stream.assert_called_once()
        self.assertFalse(self.s.get_status()["continuous_voice"])
        self.s._on_config_patch.assert_not_called()

    def test_ptt_cancellation_without_real_audio(self):
        self.s.start_session(start_mic=True)
        self.voice.warm_asr_async.assert_called_once()
        self.voice.start_stream.assert_not_called()
        self.event("talk_state", active=True)
        self.voice.on_ptt_press.assert_called_once()
        self.voice.cancel_pending.return_value = True
        self.event("talk_cancelled")
        self.assertEqual(self.exe.actions[-1], "overlay_ball")
        self.assertFalse(self.s.get_status()["stopped_reason"])
        self.voice.is_current.return_value = False
        self.s._on_voice_final("输入失效", {"generation": 9, "released_at": time.perf_counter()})
        self.assertNotIn("type_unicode", self.exe.actions)

    def test_preview_cannot_overwrite_takeover_or_pending_confirmation(self):
        text = "把鼠标移到搜索框"
        self.assertTrue(self.s.handle_partial_transcript(text)["prepositioned"])
        self.exe.events.clear()
        def on_observe(op):
            if op == "observe_uia":
                self.event("user_takeover", touch="button")
        self.exe.hook = on_observe
        self.assertFalse(self.s.handle_partial_transcript(text)["prepositioned"])
        self.assertNotIn("overlay_annotate", self.exe.actions)
        self.exe.hook = lambda op: None
        cid = self.payment()
        self.exe.events.clear()
        self.s._on_voice_state("processing", "处理中…")
        self.s._on_voice_partial(text)
        self.assertEqual(self.exe.events, [])
        self.assertTrue(self.s.reject_local_action(cid)["ok"])

    def test_stale_queued_input_does_not_change_feedback(self):
        scheduled = []
        with patch("core.desktop_assistant.skydive_session.threading.Thread") as worker:
            self.event("user_command", text="输入过期", source="keyboard")
            scheduled.append(worker.call_args.kwargs)
        self.event("emergency_stop", reason="test_stop")
        item = scheduled[0]
        r = item["target"](*item["args"], **item["kwargs"])
        self.assertTrue(r["discarded_stale"])
        self.assertEqual(self.exe.actions, ["stop_all"])
        self.assertEqual(self.s.get_status()["stopped_reason"], "test_stop")

    def test_takeover_during_annotation_blocks_click(self):
        def hook(op):
            if op == "overlay_annotate":
                self.event("user_takeover", touch="button")
        self.exe.hook = hook
        r = self.s.execute_voice_command("在搜索框里输入蓝色风铃")
        self.assertTrue(r["discarded_stale"])
        self.assertNotIn("click_at", self.exe.actions)
        self.assertNotIn("type_unicode", self.exe.actions)
        self.assertEqual(self.exe.actions[-1], "stop_all")
        self.event("user_takeover", touch="wheel")
        self.assertEqual(self.exe.actions.count("stop_all"), 1)

    def test_changed_control_after_click_blocks_typing(self):
        def hook(op):
            if op == "click_at":
                self.exe.snapshot["controls"][0]["is_password"] = True
        self.exe.hook = hook
        r = self.s.execute_voice_command("在搜索框里输入蓝色风铃")
        self.assertEqual(r["error"], "password_field_forbidden")
        self.assertNotIn("type_unicode", self.exe.actions)

    def test_offline_pins_native_generation(self):
        r = self.s.execute_voice_command("在搜索框里输入蓝色风铃")
        self.assertTrue(r["verified"])
        self.assertIn(("type_unicode", 11), self.exe.events)
        self.assertIn(("click_at", 11), self.exe.events)
        self.model.complete_prompt.assert_not_called()
        self.assertNotIn("capture_region", self.exe.actions)

    def test_cancelled_choice_never_becomes_a_click(self):
        self.exe.snapshot["controls"].append(control(index=2))
        r = self.s.execute_voice_command("在搜索框里输入蓝色风铃")
        self.assertTrue(r["needs_disambiguation"])
        self.event("user_takeover", touch="wheel")
        self.assertFalse(self.s.execute_voice_command("点2")["ok"])
        self.assertNotIn("click_at", self.exe.actions)
        self.model.complete_prompt.assert_not_called()

    def payment(self):
        self.exe.snapshot["controls"] = [control("确认付款", "button", "confirm_required")]
        return self.s.execute_voice_command("点击确认付款")["confirm_id"]

    def test_confirm_only_once_fresh_matching_target(self):
        cid = self.payment()
        self.assertTrue(self.s.execute_voice_command("确认")["requires_local_confirm"])
        self.model.complete_prompt.assert_not_called()
        self.assertTrue(self.s.confirm_local_action(cid)["executed"])
        self.assertFalse(self.s.confirm_local_action(cid)["ok"])
        self.assertEqual(self.exe.actions.count("click_at"), 1)

    def test_approval_cannot_survive_switch_sensitive_or_missing_target(self):
        for changed in ("hwnd", "sensitive", "gone", "stop_gen", "cancel", "superseded"):
            cid = self.payment()
            if changed in ("hwnd", "stop_gen"):
                self.exe.snapshot[changed] += 1
            if changed == "sensitive":
                self.exe.snapshot["controls"][0]["is_sensitive"] = True
            if changed == "gone":
                self.exe.snapshot["controls"] = []
            if changed == "cancel":
                self.event("emergency_stop")
            if changed == "superseded":
                self.s.execute_voice_command("好了")
            self.assertFalse(self.s.confirm_local_action(cid)["ok"], changed)
        self.assertNotIn("click_at", self.exe.actions)

    def test_delayed_model_callback_after_stop_or_completion(self):
        self.model.supports_active_llm.return_value = True
        callbacks = []
        def model(prompt, **kwargs):
            callbacks.append(kwargs["on_delta"])
            if len(callbacks) == 1:
                self.event("emergency_stop")
            return {"ok": True, "text": "test response"}
        self.model.complete_prompt.side_effect = model
        self.assertTrue(self.s.execute_voice_command("你好")["discarded_stale"])
        self.assertTrue(self.s.execute_voice_command("早上好")["ok"])
        before = list(self.exe.actions)
        for callback in callbacks:
            worker = threading.Thread(target=callback, args=("delayed",))
            worker.start()
            worker.join(1)
            self.assertFalse(worker.is_alive())
        self.assertEqual(before, self.exe.actions)

    def test_executor_exit_releases_capture_and_allows_restart(self):
        cid = self.payment()
        self.exe.running = False
        self.event("executor_disconnected")
        self.voice.stop_stream.assert_called()
        self.assertFalse(self.s.get_status()["active"])
        self.assertTrue(self.s.start_session(start_mic=False)["ok"])
        self.assertFalse(self.s.confirm_local_action(cid)["ok"])
        self.assertNotIn("click_at", self.exe.actions)
