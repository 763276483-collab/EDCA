"""Open-mic policy tests. No real microphone, app launch, desktop or provider."""
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_listening import local_answer, recover_spoken_command, split_wake
from core.desktop_assistant.skydive_router import parse_voice_command
from core.desktop_assistant.skydive_session import SkydiveSessionService


class HandsFreeTests(unittest.TestCase):
    def setUp(self):
        self.exe = Mock(running=True)
        self.exe.start.return_value = {"ok": True}
        self.commands = []
        self.focus = {"hwnd": 42, "pid": 5, "app_name": "notepad.exe", "stop_gen": 1,
                      "window_rect": {"left": 0, "top": 0, "right": 800, "bottom": 600},
                      "controls": []}

        def command(sid, cmd, **kwargs):
            self.commands.append(cmd)
            return {"ok": True, "data": self.focus if cmd["type"] == "observe_uia" else {"verified": True}}

        self.exe.send_command.side_effect = command
        self.voice = Mock()
        self.voice.status.return_value = {"asr": {"available": True}}
        self.voice.set_continuous.return_value = {"ok": True}
        self.voice.is_current.return_value = True
        self.model = Mock()
        self.model.config.provider = "codex"
        self.model.config.display_label.return_value = "test"
        self.model.complete_prompt.return_value = {"ok": True, "text": "测试", "provider": "test"}
        self.s = SkydiveSessionService(client=self.exe, model_client=self.model, voice=self.voice)
        self.addCleanup(self.s.close)
        self.assertTrue(self.s.start_session(start_mic=True, continuous_voice=True, external_vision_enabled=True,
                                             allowed_apps=["notepad.exe", "msedge.exe"])["ok"])
        self.commands.clear()
        self.say = self.s.execute_voice_command

    def test_asr_aliases_require_a_complete_command_and_keep_original_wake_policy(self):
        for text in ("蓉蓉", "蓉容", "隆龙查看助手状态", "蓉蓉现在几点", "隆隆的雷声", "住手状态",
                     "这也讲了什么", "帮我解释一下我数标指的地方"):
            self.assertFalse(split_wake(text, "龙龙")[0])
            self.assertEqual(self.say(text).get("status"), "ignored_background", text)
        self.assertEqual(self.commands, [])
        self.model.complete_prompt.assert_not_called()
        for text in ("输入向下滚一夜", "输入：查看住手状态", "别向下滚一夜", "向下滚一夜然后复制",
                     "向下滚一夜吗", "我昨天听到住手状态", "住手", "确认", "住手状态如何",
                     "解释一下我鼠标指向的内容", "点击发送", "向下滚两夜"):
            self.assertIsNone(recover_spoken_command(text, explicit=True), text)
        self.assertEqual(parse_voice_command("住手").kind, "stop")
        self.assertEqual(parse_voice_command("输入向下滚一夜").literal_text, "向下滚一夜")
        self.assertTrue(split_wake("嘿，龙龙", "龙龙")[0])

    def test_asr_scroll_homophone_uses_normal_policy_and_never_applies_to_typed_text(self):
        for text, delta in (("向下滚一夜", -120), ("往上滚动一夜。", 120)):
            self.commands.clear()
            ans = self.say(text)
            self.assertTrue(ans.get("ok"), ans)
            actions = [cmd for cmd in self.commands if cmd["type"] == "scroll_steps"]
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["delta_per_step"], delta)
            self.assertEqual(actions[0]["steps"], 6)
        self.model.complete_prompt.assert_not_called()
        self.commands.clear()
        self.s._continuous_watch = True
        blocked = self.say("向下滚一夜")
        self.assertFalse(blocked["ok"], blocked)
        self.assertNotIn("scroll_steps", [cmd["type"] for cmd in self.commands])
        self.s._continuous_watch = False
        with patch("core.desktop_assistant.skydive_session.recover_spoken_command", side_effect=AssertionError):
            self.say("住手状态", source="keyboard")
            self.say("住手状态", source="api")
        self.assertNotEqual(parse_voice_command("向下滚一夜").kind, "scroll")

    def test_asr_local_status_and_rephrase_never_request_screen_or_send_to_model(self):
        self.s._screen_on_request = True
        with patch.object(self.s, "_observe", side_effect=AssertionError), \
                patch.object(self.s, "_ensure_screen_context", side_effect=AssertionError):
            for text, reply in (
                ("龙龙住手状态", "麦克风"), ("龙龙查看住手状态", "自动看屏"),
                ("龙龙这也讲了什么", "总结当前页面"),
                ("龙龙帮我解释一下我数标指的地方", "解释一下我鼠标指向的内容"),
                ("龙龙看看我数标指的是什么", "解释一下我鼠标指向的内容"),
                ("龙龙帮我解释一下我属标指的地方", "解释一下我鼠标指向的内容"),
                ("龙龙帮我解释一下我鼠标值的地方", "解释一下我鼠标指向的内容"),
            ):
                ans = self.say(text)
                self.assertIn(reply, ans.get("reply", ""), ans)
                self.assertFalse(ans["model_replied"])
                self.assertTrue(ans["no_input"])
            self.assertEqual(self.say("嘿，龙龙").get("status"), "wake_only")
            self.assertIn("麦克风", self.say("住手状态")["reply"])
            self.assertIn("总结当前页面", self.say("这也讲了什么", ptt=True)["reply"])
        self.model.complete_prompt.assert_not_called()
        self.assertFalse(any(cmd["type"] in ("observe_uia", "capture_region", "scroll_steps", "click_at", "move_cursor")
                             for cmd in self.commands))

    def test_multi_turn_bounded_history_and_background(self):
        self.model.complete_prompt.return_value["text"] = "植物把光能转为化学能。"
        self.say("龙龙讲讲光合作用")
        self.assertEqual(self.s.get_status()["followup_remaining"], 4)
        self.assertEqual(self.commands[-1]["state"], "followup")
        for n, phrase in enumerate(["举个例子", "那它有什么用", "再详细点", "为什么"]):
            for unrelated in ["我们今晚吃什么", "在吗", "我手机在哪", "这页讲了什么", "帮我打开设置然后复制", "嗯嗯"]:
                self.assertTrue(self.say(unrelated)["status"].startswith("ignored"))
            self.assertTrue(self.say(phrase)["ok"])
            prompt = self.model.complete_prompt.call_args.args[0]
            self.assertIn("光合作用", prompt)
            self.assertIn("植物把光能", prompt)
            self.assertNotIn("手机", prompt)
            self.assertTrue(prompt.endswith(phrase))
            self.assertEqual(self.s.get_status()["followup_remaining"], 3 - n)
        self.assertEqual(self.say("给我举个例子")["status"], "ignored_background")
        self.assertEqual(self.model.complete_prompt.call_count, 5)
        self.assertNotIn("observe_uia", [c["type"] for c in self.commands])
        self.assertNotIn("capture_region", [c["type"] for c in self.commands])

    @patch("core.desktop_assistant.skydive_session.subprocess.Popen")
    @patch("core.desktop_assistant.skydive_session.resolve_browser")
    def test_browser_repair_and_search_without_model(self, resolve, launch):
        from urllib.parse import unquote
        resolve.return_value = Path("Browsers/msedge.exe"), "Edge"
        self.assertEqual(self.say("B站")["status"], "ignored_background")
        self.say("帮我打开浏览器")
        self.assertEqual(self.say("打开某某站")["status"], "awaiting_site")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.say("我们晚上吃什么")["status"], "ignored_background")
        self.assertTrue(self.say("我说的是B站")["launch_requested"])
        self.assertTrue(self.say("然后搜索猫咪")["has_query"])
        self.assertTrue(self.say("再搜一下游戏攻略")["has_query"])
        self.assertEqual(self.say("结束对话")["status"], "dialogue_ended")
        self.assertEqual(self.say("再搜一下猫咪")["status"], "ignored_background")
        self.assertEqual([unquote(call.args[0][1]) for call in launch.call_args_list], [
            "about:blank", "https://www.bilibili.com/", "https://search.bilibili.com/all?keyword=猫咪",
            "https://search.bilibili.com/all?keyword=游戏攻略"])
        self.model.complete_prompt.assert_not_called()
        self.assertEqual(self.s.get_status()["voice_filter"]["model_requests"], 0)

    def test_correction_expiry_and_no_private_words(self):
        import dataclasses
        self.say("龙龙帮我讲一下黄山")
        self.say("不对，我说的是华山")
        prompt = self.model.complete_prompt.call_args.args[0]
        self.assertIn("黄山", prompt)
        self.assertTrue(prompt.endswith("我说的是华山"))
        self.s._dialogue = dataclasses.replace(self.s._dialogue, until=time.perf_counter() - 1)
        self.assertEqual(self.say("为什么")["status"], "ignored_background")
        self.say("龙龙继续")
        self.assertEqual(self.model.complete_prompt.call_args.args[0], "继续")
        self.say("龙龙测试密码内容")
        self.assertEqual(self.s.get_status()["followup_remaining"], 0)
        self.assertEqual(self.say("举个例子")["status"], "ignored_background")

    def test_history_does_not_cross_source_session_model_or_screen(self):
        self.say("龙龙一加一等于几")
        self.say("为什么")
        self.assertIn("1 + 1 = 2", self.model.complete_prompt.call_args.args[0])
        self.say("新话题", source="keyboard")
        self.assertEqual(self.model.complete_prompt.call_args.args[0], "新话题")
        self.assertEqual(self.s.get_status()["followup_remaining"], 0)
        self.say("龙龙讲讲树叶")
        self.model.config.provider = "different"
        self.s.set_model_client(self.model)
        self.assertEqual(self.say("为什么")["status"], "ignored_background")
        self.focus["page_summary"] = ["私有页面标记"]
        self.model.supports_vision.return_value = False
        self.model.complete_prompt.return_value["text"] = "私有回答标记"
        self.say("龙龙这页讲了什么")
        self.assertIn("私有页面标记", self.model.complete_prompt.call_args.args[0])
        self.assertEqual(self.say("举个例子")["status"], "ignored_background")
        self.say("龙龙给我举个例子")
        self.assertEqual(self.model.complete_prompt.call_args.args[0], "给我举个例子")
        self.s.stop_session("user_stop")
        self.assertEqual(self.s.get_status()["followup_remaining"], 0)

    def test_interrupt_previous_request_with_correction(self):
        import threading
        start, finish = threading.Event(), threading.Event()
        def delayed(prompt, **kwargs):
            if prompt == "讲讲黄山":
                start.set()
                finish.wait(3)
                return {"ok": True, "text": "过期答案"}
            return {"ok": True, "text": "华山答案"}
        self.model.complete_prompt.side_effect = delayed
        self.model.interrupt_active_turn.side_effect = finish.set
        worker = threading.Thread(target=self.say, args=("龙龙讲讲黄山",))
        worker.start()
        try:
            self.assertTrue(start.wait(2))
            self.assertTrue(self.say("我问的是华山")["ok"])
            self.assertIn("黄山", self.model.complete_prompt.call_args.args[0])
            self.say("举个例子")
            prompt = self.model.complete_prompt.call_args.args[0]
            self.assertIn("华山答案", prompt)
            self.assertNotIn("过期答案", prompt)
        finally:
            finish.set()
            worker.join(3)

    def test_followup_can_be_turned_off(self):
        self.say("龙龙讲讲苹果")
        self.s.set_followup(False)
        self.assertEqual(self.say("举个例子")["status"], "ignored_background")
        self.say("龙龙举个例子")
        self.assertEqual(self.model.complete_prompt.call_args.args[0], "举个例子")
        self.assertEqual(self.say("举个例子")["status"], "ignored_background")
        self.assertEqual(self.s.get_status()["followup_remaining"], 0)

    def test_room_speech_never_leaves_machine(self):
        for phrase in ("嗯", "好的好的", "麻烦你等一下", "我们晚上吃什么", "我们等一下再去",
                       "这页讲了什么", "有人叫龙龙", "我想打开浏览器", "一加一等于几", "帮我打开设置然后复制"):
            self.s._on_voice_partial(phrase)
            self.assertTrue(self.say(phrase)["status"].startswith("ignored"))
        self.assertEqual(self.commands, [])
        self.assertEqual(self.s.get_status()["voice_filter"], {"ignored": 10, "local": 0, "model_requests": 0})
        self.model.complete_prompt.assert_not_called()

    def test_unsolved_target_cannot_fall_back_to_vision(self):
        self.say("点击搜索框")
        self.assertNotIn("capture_region", [c["type"] for c in self.commands])
        self.model.locate_vision_target.assert_not_called()
        self.model.complete_prompt.assert_not_called()

    def test_wake_once_and_payload(self):
        self.assertEqual(self.say("龙龙")["status"], "wake_only")
        self.assertTrue(self.s.get_status()["wake_pending"])
        self.assertTrue(self.say("讲一下光合作用")["ok"])
        self.assertFalse(self.s.get_status()["wake_pending"])
        self.assertEqual(self.say("讲一下光合作用")["status"], "ignored_background")
        self.say("龙龙，给我举个例子")
        first, second = [c.args[0] for c in self.model.complete_prompt.call_args_list]
        self.assertEqual(first, "讲一下光合作用")
        self.assertIn(first, second)
        self.assertIn("测试", second)
        self.assertTrue(second.endswith("给我举个例子"))
        self.assertNotIn("observe_uia", [c["type"] for c in self.commands])
        self.assertEqual(self.s.get_status()["voice_filter"]["model_requests"], 2)

    def test_wake_timeout_stop_and_change(self):
        self.say("龙龙")
        self.s._wake_until = time.perf_counter() - 1
        self.assertEqual(self.say("现在天气如何")["status"], "ignored_background")
        self.say("龙龙")
        self.s.stop_session("test_stop")
        self.assertFalse(self.s.get_status()["wake_pending"])
        self.s.set_wake_word("小风铃")
        self.assertEqual(self.say("龙龙讲个故事")["status"], "ignored_background")
        self.assertTrue(self.say("小风铃讲个故事")["ok"])
        self.model.complete_prompt.assert_called_once()
        self.assertEqual(split_wake("输入小风铃你好", "小风铃"), (False, "输入小风铃你好"))

    def test_explicit_ptt_under_continuous_and_text(self):
        self.s._on_voice_final("什么是电子", {"generation": 5, "ptt": True})
        self.s._on_voice_final("什么是电子", {"generation": 6, "ptt": False})
        self.say("什么是电子", source="keyboard")
        self.assertEqual(self.model.complete_prompt.call_count, 2)

    def test_mute_rejects_inflight_continuous_results_before_generation_reset(self):
        def switching_off(enabled):
            self.assertFalse(enabled)
            for utterance in ("讲个故事", "龙龙讲个故事", "往下滚一页"):
                self.s._on_voice_final(utterance, {"generation": 5, "ptt": False})
            return {"ok": True, "continuous_enabled": False}

        self.voice.set_continuous.side_effect = switching_off
        self.s._change_continuous_voice(False)
        self.assertFalse(self.s.get_status()["continuous_voice"])
        self.assertEqual(self.s.get_status()["voice_filter"]["model_requests"], 0)
        self.model.complete_prompt.assert_not_called()
        self.assertNotIn("scroll_steps", [cmd["type"] for cmd in self.commands])
        self.s._on_voice_final("讲个故事", {"generation": 6, "ptt": True})
        self.model.complete_prompt.assert_called_once()

    def test_reserved_prefix_cannot_reverse_a_refusal_or_strip_dictation(self):
        for word in ("不要", "别再", "请勿", "禁止", "取消操作", "输入"):
            text = word + "往下滚一页"
            self.assertEqual(split_wake(text, word), (False, text))
        self.s.set_wake_word("不要")
        self.assertEqual(self.s.get_status()["wake_word"], "龙龙")
        self.assertEqual(self.say("不要往下滚一页")["status"], "ignored_background")
        for text in ("龙龙不要往下滚一页", "龙龙，别操作", "龙龙不要点"):
            self.assertEqual(self.say(text)["kind"], "refuse")
        self.assertNotIn("scroll_steps", [cmd["type"] for cmd in self.commands])
        self.model.complete_prompt.assert_not_called()

    def test_ascii_wake_word_boundary(self):
        self.s.set_wake_word("Sky")
        for text in ("skydive是什么", "sky2讲个故事", "嘿，SKYLINE"):
            self.assertEqual(self.say(text)["status"], "ignored_background")
        self.model.complete_prompt.assert_not_called()
        for text in ("sky讲个故事", "SKY，讲个故事", "S K Y 讲个故事"):
            self.assertEqual(split_wake(text, "Sky"), (True, "讲个故事"))

    def test_pin_survives_stream_final_and_preserves_actions(self):
        self.s._screen_on_request = True
        def reply(prompt, on_delta, **kwargs):
            on_delta("半句")
            cid = self.s._active_card["card_id"]
            self.s._handle_executor_event({"event": "card_action", "action": "pin", "card_id": cid})
            return {"ok": True, "text": "完整回答", "provider": "test", "service_tier": "fast"}
        self.model.complete_prompt.side_effect = reply
        self.assertTrue(self.say("龙龙讲个故事")["ok"])
        cards = [c for c in self.commands if c["type"] == "overlay_reply_card"]
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["card_id"], cards[1]["card_id"])
        self.assertTrue(cards[-1]["pinned"])
        self.assertEqual(cards[-1]["status_badge"], "fast")
        self.assertIn("screen_retry:", cards[-1]["action_btn_id"])
        cid = cards[-1]["card_id"]
        self.s._handle_executor_event({"event": "card_action", "action": "pin", "card_id": cid})
        self.assertFalse(self.s._active_card["pinned"])
        self.s._handle_executor_event({"event": "card_action", "action": "close", "card_id": cid})
        self.assertIsNone(self.s._screen_retry)

    def test_dismiss_mid_stream_revokes_only_its_turn_and_rejects_late_content(self):
        first, finish = threading.Event(), threading.Event()
        def reply(prompt, on_delta, **kwargs):
            on_delta("半句")
            first.set()
            finish.wait(4)
            on_delta("旧片段")
            return {"ok": True, "text": "过期完整回答", "provider": "test"}
        self.model.complete_prompt.side_effect = reply
        result = {}
        worker = threading.Thread(target=lambda: result.update(self.say("龙龙讲个故事")), daemon=True)
        worker.start()
        try:
            self.assertTrue(first.wait(3))
            cid = self.s._active_card["card_id"]
            self.s._handle_executor_event({"event": "card_action", "action": "close", "card_id": cid})
            self.model.interrupt_active_turn.assert_called_once()
            self.assertIsNone(self.s._active_card)
            self.assertFalse(self.s.live_status()["busy"])
            self.assertTrue(self.s.live_status()["continuous_voice"])
            self.assertTrue(self.say("现在几点", source="keyboard")["ok"])
            current = self.s._active_card.copy()
            self.s._handle_executor_event({"event": "card_action", "action": "close", "card_id": cid})
        finally:
            finish.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertFalse(result["ok"])
        self.assertEqual(self.s._active_card, current)
        self.assertEqual(sum(c["type"] == "overlay_reply_card" and c["card_id"] == cid
                             for c in self.commands), 1)

    def test_model_trace_uses_a_single_clock(self):
        def reply(prompt, on_delta, **kwargs):
            on_delta("你好")
            return {"ok": True, "text": "你好", "provider": "test"}
        self.model.complete_prompt.side_effect = reply
        # Simulate perf_counter being process-relative under Windows Python 3.9.
        real_clock = time.perf_counter
        start = real_clock()
        with patch("core.desktop_assistant.skydive_session.time.perf_counter",
                   side_effect=lambda: 1.0 + real_clock() - start):
            self.assertTrue(self.say("龙龙讲个故事")["ok"])
        timings = self.s.get_status()["recent_traces"][-1]["stage_timings_ms"]
        self.assertGreaterEqual(timings["model_start_ms"], 0.0)
        self.assertGreaterEqual(timings["first_delta_ms"], timings["model_start_ms"])
        self.assertGreaterEqual(timings["total_ms"], timings["first_delta_ms"])

    def test_local_arithmetic_and_clock(self):
        for question, answer in (("一加一等于几", "1 + 1 = 2"), ("五减二", "5 − 2 = 3"),
                                 ("十二乘以九", "12 × 9 = 108"), ("3除以2", "3 ÷ 2 = 3/2")):
            self.assertEqual(self.say("龙龙" + question)["reply"], answer)
        self.assertIsNone(local_answer("一加一为什么等于二"))
        self.assertIn("现在是", self.say("龙龙现在几点")["reply"])
        self.model.complete_prompt.assert_not_called()

    def test_local_shortcuts_scope_and_protected_control(self):
        self.say("往下滚一页")
        self.say("复制")
        self.focus["blocked_reason"] = "password_field_forbidden"
        self.assertFalse(self.say("粘贴")["ok"])
        self.assertEqual([c["max_controls"] for c in self.commands if c["type"] == "observe_uia"], [0, 1, 1])
        self.assertEqual(sum(c["type"] == "press_shortcut" for c in self.commands), 1)
        self.model.complete_prompt.assert_not_called()

    @patch("core.desktop_assistant.skydive_session.subprocess.Popen")
    @patch("core.desktop_assistant.skydive_session.resolve_browser")
    def test_direct_browser_is_fixed_and_scoped(self, resolve, launch):
        app = Path("Browsers") / "msedge.exe"
        resolve.return_value = app, "Edge"
        self.assertTrue(self.say("帮我打开浏览器")["launch_requested"])
        self.assertEqual(launch.call_args.args[0], [str(app), "about:blank"])
        self.assertFalse(launch.call_args.kwargs["shell"])
        self.assertNotIn("observe_uia", [c["type"] for c in self.commands])
        self.assertNotIn("press_shortcut", [c["type"] for c in self.commands])
        for bad in ("不要打开浏览器", "可以打开浏览器吗", "打开浏览器并下载", "打开浏览器 http://example.invalid"):
            self.assertNotEqual(parse_voice_command(bad).kind, "open_browser")
            self.say(bad)
        self.s._allowed_apps = []
        self.assertEqual(self.say("打开浏览器")["error"], "browser_not_allowed")
        self.s._continuous_watch = True
        self.assertFalse(self.say("打开浏览器")["ok"])
        launch.assert_called_once()
        self.model.complete_prompt.assert_not_called()
