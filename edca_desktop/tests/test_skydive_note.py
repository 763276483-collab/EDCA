"""Offline UI protocol checks for local, non-activating screen notes."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_note import parse_screen_note, screen_note_prefix, show_screen_note
from core.desktop_assistant.skydive_paper import PaperView
from core.desktop_assistant.skydive_router import parse_voice_command


class NoteParserTests(unittest.TestCase):
    def test_places_and_literal_text(self):
        for command, place, text in (
            ("在屏幕右上角写上方块电阻", "右上角", "方块电阻"),
            ("帮我在左下角标注：你好", "左下角", "你好"),
            ("在屏幕中间打字 这行字", "中间", "这行字"),
            ("请在桌面的左上方写上“R = ρ / t”", "左上角", "R = ρ / t"),
            ("在屏幕的右上角，给我打字：Hello world", "右上角", "Hello world"),
            ("在屏幕正中央显示：为什么？", "中间", "为什么？"),
            ("在右下角标上：点击然后停止", "右下角", "点击然后停止"),
        ):
            with self.subTest(command=command):
                self.assertEqual(parse_screen_note(command), {"place": place, "text": text})
                parsed = parse_voice_command(command)
                self.assertEqual(parsed.kind, "screen_note")
                self.assertTrue(parsed.no_input)
                self.assertEqual(parsed.meta, {"place": place, "text": text})

    def test_real_editor_target_and_dictation_stay_separate(self):
        for text in ("在输入框输入你好", "在右上角输入框输入蓝色风铃", "在屏幕右边的搜索框输入蓝色风铃",
                     "在屏幕右上角的输入框中输入你好", "在输入框输入在右上角写上你好"):
            with self.subTest(text=text):
                self.assertIsNone(parse_screen_note(text))
                self.assertFalse(screen_note_prefix(text))
                self.assertEqual(parse_voice_command(text).kind, "click_and_type")
        self.assertEqual(parse_voice_command("输入在右上角写上你好").kind, "type_text")

    def test_ambiguous_location_never_becomes_a_real_input(self):
        for text in ("在右上角写上什么", "在屏幕右上角打字", "在屏幕上写上文字", "在左上角打字：",
                     "在屏幕右上角写上a\x00b", "在屏幕右上角写上" + "文" * 513):
            with self.subTest(text=text[:30]):
                self.assertIsNone(parse_screen_note(text))
                self.assertTrue(screen_note_prefix(text))
                self.assertEqual(parse_voice_command(text).kind, "screen_note")
                self.assertEqual(parse_voice_command(text).meta, {})
        for text in ("不要在左下角标注你好", "怎么在屏幕右上角写上方块电阻", "解释一下这行字", "点击输入框"):
            self.assertIsNone(parse_screen_note(text))
            self.assertFalse(screen_note_prefix(text))


class NoteCardTests(unittest.TestCase):
    def setUp(self):
        self.obs = {
            "hwnd": 21, "pid": 28, "app_name": "reader.exe", "dpi": 96, "stop_gen": 1,
            "window_rect": {"left": -1600, "right": -400, "top": 0, "bottom": 700},
            "monitor_work_rect": {"left": -1920, "right": 0, "top": -120, "bottom": 920},
        }
        self.trace = SimpleNamespace(stage_timings_ms={})
        self.s = SimpleNamespace(
            _active=True, _session_id="test", _lock=threading.RLock(), _active_card=None, _paper=None,
            _client=Mock(running=True), _check_turn=Mock(), _observe=Mock(return_value=(self.obs, "ok")),
            _send_command=Mock(return_value={"ok": True, "data": {}}), _update_ball=Mock(), policy=Mock(),
        )
        from core.desktop_assistant.skydive_policy import SkydivePolicyGate
        self.s.policy = SkydivePolicyGate()
        watcher = patch.object(PaperView, "watch")
        self.watch = watcher.start()
        self.addCleanup(watcher.stop)

    def show(self, text="在屏幕右上角写上方块电阻", target=0):
        return show_screen_note(self.s, parse_voice_command(text), target, self.trace, time.perf_counter())

    def test_one_non_activating_card_and_clear_on_negative_monitor(self):
        result = self.show()
        self.assertTrue(result["ok"] and result["no_input"])
        self.assertTrue(self.s._paper.note_only)
        self.watch.assert_called_once()
        self.assertTrue(all(c.kwargs == {"limit": 0} for c in self.s._observe.call_args_list))
        self.s._send_command.assert_called_once()
        call = self.s._send_command.call_args
        card = call.args[1]
        self.assertEqual(card["type"], "overlay_reply_card")
        self.assertTrue(card["card_id"].startswith("note_"))
        self.assertEqual(card["position"], {"x": -494, "y": -106})
        self.assertEqual(card["body"], "方块电阻")
        self.assertFalse(card.get("focus"))
        self.assertFalse(call.kwargs.get("window_hwnd"))
        self.assertEqual(self.s._active_card["position"], card["position"])
        self.assertNotIn(card["body"], str(result))
        self.s._paper.dismiss()
        self.assertIsNone(self.s._active_card)
        self.assertIsNone(self.s._paper)
        self.assertEqual(self.s._client.send_command.call_args.args[1]["type"], "overlay_clear")

    def test_center_on_scaled_window_fallback(self):
        self.obs.pop("monitor_work_rect")
        self.obs["dpi"] = 144
        self.assertTrue(self.show("在屏幕中间打字 这行字")["ok"])
        self.assertEqual(self.s._active_card["position"], {"x": -1360, "y": 254})

    def test_card_on_tiny_monitor_does_not_cross_an_edge(self):
        work = dict(left=1, top=2, right=99, bottom=85)
        self.obs.update(monitor_work_rect=work, dpi=192)
        result = self.show("帮我在左下角标注：你好")
        self.assertEqual(result["card_rect"], work)

    def test_invalid_secret_or_unsafe_front_window_never_displays(self):
        self.assertEqual(self.show("在右上角写上什么")["error"], "screen_note_invalid")
        self.assertFalse(self.show("在右上角写上密码=abcdefg")["ok"])
        self.s._observe.assert_not_called()
        self.assertEqual(self.show(target=22)["error"], "foreground_window_changed")
        for flag in ("is_elevated", "is_sensitive_window"):
            self.obs[flag] = True
            self.assertFalse(self.show()["ok"])
            self.obs.pop(flag)
        self.obs["monitor_work_rect"]["right"] = -2000
        self.assertFalse(self.show()["ok"])
        self.s._send_command.assert_not_called()

    def test_window_changed_after_show_removes_stale_card(self):
        self.s._observe.side_effect = [
            (self.obs, "ok"), (self.obs, "ok"), ({**self.obs, "hwnd": 22}, "ok"),
        ]
        self.assertEqual(self.show()["error"], "reading_frame_changed")
        self.assertIsNone(self.s._paper)
        self.assertIsNone(self.s._active_card)
        self.assertEqual(self.s._client.send_command.call_args.args[1]["type"], "overlay_clear")
        self.watch.assert_not_called()

    def test_failed_card_does_not_leave_view_registered(self):
        self.s._send_command.return_value = {"ok": False, "error_code": "reply_card_failed"}
        self.assertEqual(self.show()["error"], "reply_card_failed")
        self.assertIsNone(self.s._paper)
        self.assertIsNone(self.s._active_card)
        self.watch.assert_not_called()
