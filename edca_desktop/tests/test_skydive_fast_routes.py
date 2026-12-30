"""Offline command-routing regressions. No desktop, microphone or model calls."""
import unittest

from core.desktop_assistant.skydive_router import match_controls, parse_voice_command


class TestFastRoutes(unittest.TestCase):
    def test_small_scroll_and_page_scroll_have_distinct_distances(self):
        for text, direction, steps in (
            ("往下滑一点", "down", 1),
            ("给我向上滚动一点点。", "up", 1),
            ("向下滚动一页", "down", 6),
            ("帮我往下翻一页", "down", 6),
            ("往下滚动一下", "down", 1),
            ("请帮我往上翻半屏", "up", 3),
            ("向下滚两屏，停", "down", 12),
        ):
            with self.subTest(text=text):
                cmd = parse_voice_command(text)
                self.assertEqual((cmd.kind, cmd.direction, cmd.steps), ("scroll", direction, steps))
                self.assertEqual(cmd.stop_after, text.endswith("停"))

    def test_direct_pointer_operations_have_a_clean_target(self):
        for text, kind, target in (
            ("帮我把鼠标移动到搜索框", "move_cursor", "搜索框"),
            ("鼠标移到右边的搜索框", "move_cursor", "右边的搜索框"),
            ("帮我点击一下搜索框", "click", "搜索框"),
            ("给我点开设置按钮", "click", "设置按钮"),
            ("打开这个链接", "click", "这个链接"),
            ("点击输入框", "click", "输入框"),
            ("点一下输入框", "click", "输入框"),
        ):
            with self.subTest(text=text):
                cmd = parse_voice_command(text)
                self.assertEqual((cmd.kind, cmd.target_hint, cmd.literal_text), (kind, target, ""))
        self.assertNotEqual(parse_voice_command("打开记事本").kind, "click")
        self.assertNotEqual(parse_voice_command("鼠标移到").kind, "move_cursor")

    def test_named_button_never_falls_back_to_an_unrelated_control(self):
        cmd = parse_voice_command("打开设置按钮")
        def match(*labels):
            controls = [{"role": "button", "name": label, "control_id": str(i)} for i, label in enumerate(labels)]
            return match_controls(controls, target_hint=cmd.target_hint, role_hint=cmd.role_hint)
        self.assertIsNone(match("重置")["matched"])
        self.assertTrue(match("设置", "设置")["ambiguous"])
        self.assertEqual(match("重置", "设置")["matched"]["name"], "设置")

    def test_editing_shortcuts(self):
        for text, key in (
            ("帮我选中全部文字", "ctrl+a"),
            ("请把全部文本选中", "ctrl+a"),
            ("帮我复制一下", "ctrl+c"),
            ("给我粘贴一下", "ctrl+v"),
            ("请你帮我撤销一下", "ctrl+z"),
        ):
            with self.subTest(text=text):
                cmd = parse_voice_command(text)
                self.assertEqual((cmd.kind, cmd.shortcut), ("shortcut", key))

    def test_dictation_protects_the_body_and_skips_input_field_nouns(self):
        for text, target, body in (
            ("在右边的输入框输入蓝色风铃", "右边的输入框", "蓝色风铃"),
            ("在搜索框中输入蓝色风铃，先别搜索", "搜索框", "蓝色风铃"),
            ("点击输入框，输入明天三点", "输入框", "明天三点"),
            ("点击输入框再输入“确认付款”", "输入框", "确认付款"),
            ("点一下，输入不要点这个按钮", "", "不要点这个按钮"),
        ):
            with self.subTest(text=text):
                cmd = parse_voice_command(text)
                self.assertEqual((cmd.kind, cmd.target_hint, cmd.literal_text), ("click_and_type", target, body))
                self.assertTrue(cmd.no_enter)
        for body in ("请帮我删除并发送", "今天几点？", "不要点", "我说，停"):
            cmd = parse_voice_command("输入" + body)
            self.assertEqual((cmd.kind, cmd.literal_text), ("type_text", body))
        self.assertEqual(parse_voice_command("输入：什么是光").literal_text, "什么是光")

    def test_no_partial_execution_of_multistep_or_risky_requests(self):
        for text in (
            "打开设置按钮然后往下滚一页", "点击搜索框再按回车", "往上滚一屏，点击搜索框",
            "点击设置然后复制", "把鼠标移到搜索框并点击", "在当前窗口帮我找到导出摘要按钮并点开",
            "帮我先定位到右边的搜索区域并完成预设检查",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_voice_command(text).kind, "nl_action")
        for text in ("打开付款按钮", "点开提交按钮", "帮我点击发送邮件", "往下滚一下然后删除"):
            cmd = parse_voice_command(text)
            self.assertEqual(cmd.kind, "risky_action")
            self.assertTrue(cmd.requires_local_confirm)
        self.assertTrue(parse_voice_command("点击删除按钮，输入测试").no_input)

    def test_conversation_and_questions_do_not_authorize_observation(self):
        for text in (
            "现在几点", "请讲一点历史", "点心很好吃", "我有个点子", "你叫什么名字？",
            "点击搜索框吗", "怎么打开设置按钮", "请问如何复制？", "往下滑一点？",
            "为什么不能删除", "不点击能打开链接吗", "什么是支付", "介绍一下记事本",
            "输入什么？", "在搜索框输入什么", "我有一把伞", "复制一下可以吗？",
        ):
            with self.subTest(text=text):
                cmd = parse_voice_command(text, has_candidates=True)
                self.assertEqual(cmd.kind, "chat")
                self.assertTrue(cmd.no_input)
                self.assertNotIn("scope", cmd.meta)
        for text in ("这页讲了什么", "你能看到我的屏幕吗", "总结一下当前页面内容", "看看我的屏幕", "当前窗口是什么？"):
            cmd = parse_voice_command(text)
            self.assertEqual((cmd.kind, cmd.meta.get("scope")), ("question", "current_page"))
            self.assertTrue(cmd.no_input)
        self.assertEqual(parse_voice_command("这个按钮是干什么的，只讲别点").kind, "explain_only")

    def test_cancel_and_stop_remain_local(self):
        for text in ("不要点", "别操作", "请别打开设置按钮", "先不要提交", "取消这次操作", "请勿点击链接"):
            with self.subTest(text=text):
                cmd = parse_voice_command(text)
                self.assertEqual(cmd.kind, "refuse")
                self.assertTrue(cmd.no_input)
        for text in ("停", "取消", "停止操作", "点击按钮，停", "点击搜索框，然后复制，停"):
            self.assertEqual(parse_voice_command(text).kind, "stop")
        self.assertEqual(parse_voice_command("选2", has_candidates=True).kind, "select_candidate")
