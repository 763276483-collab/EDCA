"""Hands-free routing and UIA matching with synthetic controls only."""
import unittest

from core.desktop_assistant.skydive_listening import direct_local_command
from core.desktop_assistant.skydive_router import match_controls, parse_voice_command


def admitted(text):
    return direct_local_command(parse_voice_command(text, has_candidates=True), candidates=False, pending=False)


def button(name, x=750, y=100, **changes):
    return {"name": name, "role": "button", "is_enabled": True, "risk_level": "safe",
            "rect": {"left": x, "top": y, "right": x + 80, "bottom": y + 40}, **changes}


def match(text, *controls):
    cmd = parse_voice_command(text)
    return match_controls(list(controls), target_hint=cmd.target_hint, direction=cmd.direction,
                          role_hint=cmd.role_hint, window_rect=dict(left=0, right=1000, top=0, bottom=800))


class DirectSpeechTests(unittest.TestCase):
    def test_natural_single_commands(self):
        for text, target, direction in (
            ("帮我点一下右上角那个登录按钮", "右上角那个登录按钮", "top_right"),
            ("点击中间那个蓝色的按钮", "中间那个蓝色的按钮", "center"),
            ("按一下左下角的开始按钮", "左下角的开始按钮", "bottom_left"),
            ("点开设置", "设置", ""), ("你帮我点一下那个设置", "那个设置", ""),
            ("帮我点击B站", "B站", ""), ("帮我点击浏览器上面搜索框", "浏览器上面搜索框", "top"),
            ("点右上角", "右上角", "top_right"),
        ):
            with self.subTest(text=text):
                cmd = parse_voice_command(text)
                self.assertEqual((cmd.kind, cmd.target_hint, cmd.direction), ("click", target, direction))
                self.assertTrue(admitted(text))
        for text in ("往下滚一点", "你帮我往下滚一点", "往 下 滚 一 点"):
            self.assertTrue(admitted(text))
            self.assertEqual(parse_voice_command(text).steps, 1)

    def test_short_labels_require_verbatim_matches(self):
        for text, label in (("点一下历史记录", "历史记录"), ("点视频", "视频"), ("点击音乐", "音乐"),
                            ("点击播放", "播放"), ("点开评论", "评论"),
                            ("点左边推荐", "推荐"), ("点击收藏", "收藏"), ("点开我的文档", "我的文档")):
            with self.subTest(text=text):
                self.assertTrue(admitted(text))
                self.assertTrue(parse_voice_command(text).meta["exact_only"])
                target = button(label, 100)
                self.assertEqual(match(text, button("其他" + label, 100), target)["matched"], target)
                self.assertTrue(match(text, button("其他" + label, 100))["needs_visual"])
        self.assertTrue(match("点左边推荐", button("推荐", 800))["needs_visual"])

    def test_known_asr_substitution_only_for_a_search_field_click(self):
        cmd = parse_voice_command("帮我点一下右干的搜索框")
        self.assertEqual((cmd.kind, cmd.target_hint, cmd.direction), ("click", "右边的搜索框", "right"))
        self.assertEqual(cmd.raw_text, "帮我点一下右干的搜索框")
        self.assertEqual(parse_voice_command("输入右干的搜索框").literal_text, "右干的搜索框")
        self.assertEqual(parse_voice_command("点击右干的按钮").target_hint, "右干的按钮")

    def test_label_direction_and_actual_colors(self):
        target = button("登录")
        result = match("帮我点一下右上角那个登录按钮", button("登录", 40), button("取消"), target)
        self.assertEqual(result["matched"], target)
        self.assertEqual(match("按一下左下角的开始按钮", button("开始", 10, 680))["matched"]["name"], "开始")
        self.assertEqual(match("点开设置", button("设置", role="menuitem"))["matched"]["name"], "设置")
        self.assertEqual(match("点击B站", button("哔哩哔哩", role="link"))["matched"]["name"], "哔哩哔哩")
        self.assertEqual(match("点击浏览器上面搜索框", button("搜索", role="edit"))["matched"]["role"], "edit")
        blue = "点击中间那个蓝色的按钮"
        self.assertTrue(match(blue, button("开始", 450, 350))["needs_visual"])
        self.assertEqual(match(blue, button("蓝色按钮", 450, 350))["matched"]["name"], "蓝色按钮")

    def test_missing_targets_do_not_create_unrelated_candidates(self):
        result = match("点开设置", *[button(name) for name in ("重置", "主页", "取消", "退出", "按钮", "消息")])
        self.assertEqual(result, dict(matched=None, ambiguous=False, candidates=[], needs_visual=True))
        self.assertTrue(match("点开设置", button("重置设置"))["needs_visual"])
        result = match("点击登录按钮", button("登录"), button("登录"), button("退出登录"), button("关闭"))
        self.assertIsNone(result["matched"])
        self.assertTrue(result["ambiguous"])
        self.assertEqual(len(result["candidates"]), 2)

    def test_bare_corner_never_auto_clicks_a_window_control(self):
        self.assertTrue(parse_voice_command("点右上角").meta["position_only"])
        for name in ("关闭", "X", "删除", "退出登录", "设置"):
            self.assertIsNone(match("点右上角", button(name))["matched"])
        self.assertFalse(match("点右上角", button("关闭"))["candidates"])

    def test_speech_without_explicit_intent_cannot_operate(self):
        for text in ("点心很好吃", "点子不错", "点一份奶茶", "点外卖", "点一下奶茶", "点点头", "点这里",
                     "点一下那个", "点击登录按钮是这句话的意思", "点击设置按钮的时候", "点开历史记录就行",
                     "他说点击登录按钮", "我刚才说点开设置", "复述一下点击音乐", "点一下设置好吗",
                     "点击登录按钮？", "你帮我点一下那个设置可以吗", "请别点右上角", "不要点开设置",
                     "点击确定", "点击关闭", "点右上角关闭按钮", "点一下提交", "点击确认付款", "点删除按钮",
                     "你帮我点击登录按钮然后输入密码", "点击设置再按回车", "点击设置按钮然后滚一屏"):
            with self.subTest(text=text):
                self.assertFalse(admitted(text))

    def test_explicit_pointer_click_is_not_a_screen_question(self):
        for text in ("点我鼠标指的地方", "点击鼠标所在的位置"):
            self.assertTrue(admitted(text))
            self.assertTrue(parse_voice_command(text).meta["pointed_click"])
        for text in ("帮我解释一下我鼠标指的公式", "我鼠标指的这个公式是什么意思", "我现在电脑屏幕上这个公式是什么意思"):
            self.assertFalse(admitted(text))
            self.assertEqual(parse_voice_command(text).kind, "paper_read")
        self.assertFalse(admitted("帮我看看这页讲了什么"))
        self.assertEqual(parse_voice_command("输入点我鼠标指的地方").literal_text, "点我鼠标指的地方")
        self.assertTrue(admitted("在搜索框中输入蓝色风铃"))
