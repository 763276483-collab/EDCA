"""Taskbar reading uses a verified screen or a local explanation, never a click."""
import time
from unittest import TestCase

from core.desktop_assistant.skydive_dialogue import Dialogue
from core.desktop_assistant.skydive_router import parse_voice_command, taskbar_question
from tests import test_skydive_paper as paper


class TaskbarRoutingTests(TestCase):
    def test_present_screen_and_spoken_corrections(self):
        for text in (
            "我说的是打开 Gymany，它已经在底部任务栏里开启了。",
            "不对，我说的是底部任务栏里的那个", "那它在任务栏里吗",
            "看看屏幕下边", "请帮我看看屏幕底部的图标", "看看下面那一排图标",
            "你能看到任务栏里的 Gemini 吗", "任务栏上有哪些程序", "看看底部任务栏",
            "桌面最下方那个图标是什么", "屏幕最底下的图标是什么", "你 能 不 能 看 一 下 任 务 栏",
            "帮我看下系统托盘", "任务栏里那个是不是浏览器",
        ):
            with self.subTest(text=text):
                self.assertTrue(taskbar_question(text))
                parsed = parse_voice_command(text)
                self.assertEqual(parsed.kind, "paper_read")
                self.assertTrue(parsed.no_input)
                self.assertFalse(parsed.meta.get("pointed"))
        for text in ("看看图标", "看一下桌面上的图标", "看看屏幕上这几个图标"):
            self.assertEqual(parse_voice_command(text).kind, "paper_read", text)

    def test_ordinary_chat_and_commands_do_not_grant_screen_access(self):
        for text in (
            "Windows任务栏是什么", "如何在任务栏固定程序", "任务栏怎么设置", "系统托盘有什么用",
            "任务栏在哪里设置", "Windows任务栏有什么作用", "你知道什么是任务栏吗", "任务栏有哪些快捷键",
            "你看过任务栏这篇文章吗", "我喜欢任务栏上有几个图标", "看看任务栏然后打开 Gemini",
            "我昨天看到了任务栏上的图标", "我在任务栏里打开了它", "如果我说看看任务栏",
            "他说看看任务栏", "不要截图，看看任务栏", "别看屏幕底部", "输入看看任务栏",
            "移动鼠标到任务栏", "点击任务栏里的 Gemini", "打开任务栏里的 Gemini",
            "把底部任务栏里的程序打开", "打开 Gemini", "解释一下什么是图标", "那它有多大",
        ):
            with self.subTest(text=text):
                self.assertFalse(taskbar_question(text))
                self.assertNotIn(parse_voice_command(text).kind, ("paper_read", "question"))
        self.assertEqual(parse_voice_command("点击任务栏里的 Gemini").kind, "click")
        self.assertEqual(parse_voice_command("输入看看任务栏").literal_text, "看看任务栏")


class TaskbarScreenTests(TestCase):
    def setUp(self):
        # Reuse the existing mock executor, mock microphone and single-pixel image.
        self.fx = paper.PaperTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()

    def test_reuses_only_a_current_screen_for_an_authorized_followup(self):
        live = self.fx._auto()
        live.tick(1)
        live.tick(3)
        self.assertTrue(live.key)
        self.fx.commands.clear()
        self.fx.model.complete_prompt.reset_mock()
        question = "那它在任务栏里吗"
        self.assertEqual(self.fx.ask(question)["status"], "ignored_background")
        self.fx.s._dialogue = Dialogue(until=time.perf_counter() + 10, history=(("刚才那个软件", "看到了"),))
        self.fx.s._allow_screen_context = lambda: False
        self.assertEqual(self.fx.ask(question)["status"], "ignored_background")
        self.assertFalse(self.fx.commands)
        self.fx.s._allow_screen_context = lambda: True
        result = self.fx.ask(question)
        self.assertTrue(result["ok"] and result["no_input"], result)
        self.assertEqual(self.fx.ops().count("capture_region"), 1)
        self.assertFalse(set(self.fx.ops()) - paper.SAFE)
        self.fx.model.complete_prompt.assert_called_once()
        call = self.fx.model.complete_prompt.call_args
        self.assertTrue(call.kwargs["reuse_screen"])
        self.assertEqual(call.kwargs["screen_key"], live.key)
        self.assertIn("任务栏", call.args[0])
        self.assertNotIn("刚才那个软件", call.args[0])

    def test_restricted_window_fallback_never_sends_an_unrelated_image(self):
        self.fx._cross_app()
        self.fx.win["monitor_rect"] = paper.WINDOW
        original = self.fx.exe.send_command.side_effect

        def window_only(sid, command, **kwargs):
            reply = original(sid, command, **kwargs)
            if command["type"] == "capture_region":
                reply["data"]["reading_window_only"] = True
            return reply

        self.fx.exe.send_command.side_effect = window_only
        result = self.fx.ask("龙龙，看看屏幕底部的任务栏")
        self.assertTrue(result["ok"] and result["no_input"], result)
        self.assertIn("只截到了前台窗口", result["reply"])
        self.assertEqual(self.fx.ops().count("capture_region"), 1)
        self.assertFalse(set(self.fx.ops()) - paper.SAFE)
        self.fx.model.prepare_vision_transport.assert_not_called()
        self.fx.model.complete_prompt.assert_not_called()

    def test_no_screen_permission_never_captures_the_window_instead(self):
        result = self.fx.ask("看看任务栏", ptt=True)
        self.assertTrue(result["ok"] and result["no_input"], result)
        self.assertIn("只允许查看应用窗口", result["reply"])
        self.assertNotIn("capture_region", self.fx.ops())
        self.fx.model.complete_prompt.assert_not_called()
