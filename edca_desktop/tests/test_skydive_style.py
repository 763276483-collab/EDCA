"""Offline grammar, with a few transcriptions from the synthetic ASR fixtures."""
import unittest

from core.desktop_assistant.skydive_router import card_motion
from core.desktop_assistant.skydive_style import parse_card_style, style_intent


class StyleTests(unittest.TestCase):
    def check(self, text, expected, *, followup=False):
        self.assertEqual(parse_card_style(text, followup=followup), expected, text)
        self.assertTrue(style_intent(text, followup=followup), text)

    def test_composable_values_in_different_orders(self):
        self.check("字体调成蓝色，大一号，把回答框移到右下角", {
            "text_color": "#0000FF", "font_delta": 2, "motion": {"direction": "bottom_right", "pixels": 0},
        })
        self.check("把回答框移到右下角，再改成蓝色，字号大一档，加粗", {
            "motion": {"direction": "bottom_right", "pixels": 0},
            "text_color": "#0000FF", "font_delta": 2, "bold": True,
        })
        self.check("请把回复框里的文字调成二十四号，然后把颜色换成黄色，再往左挪五十像素", {
            "font_size": 24, "text_color": "#FFFF00", "motion": {"direction": "left", "pixels": 50},
        })
        self.check("帮我把这个文本框字改成24号黄色", {"font_size": 24, "text_color": "#FFFF00"})
        self.check("把悬浮输入条的文字改成黄色，加粗", {
            "target": "input_bar", "text_color": "#FFFF00", "bold": True,
        })
        self.check("把批注框的字换成常规", {"bold": False})
        self.check("恢复默认样式", {"reset": True})

    def test_relative_size_and_complaint(self):
        for text in ("文字太小了，帮我调大一点", "把字调大", "字太小了", "字体放大一点", "把字号增加两个像素"):
            self.check(text, {"font_delta": 2})
        self.check("字号调小两号", {"font_delta": -4})
        self.check("回答框的字体太大了", {"font_delta": -2})
        self.check("字体调大两个字号", {"font_delta": 4})
        self.check("把字改成黄色", {"text_color": "#FFFF00"})

    def test_numeric_limits_and_unsafe_combinations(self):
        for text, wanted in (("字号设为１２", 12), ("字号设为三十六号", 36),
                             ("把字改成二四号", 24), ("字号调成十八磅", 18)):
            self.check(text, {"font_size": wanted})
        for text in ("字体调整到11号", "字体改成三十七号", "字体调成999号", "字号改成十二十三号",
                     "字体加大十三号", "字体换成黄色、蓝色", "回答框的字调成20号再大一点",
                     "把回答框移到右下角，再把悬浮输入条字号改为24", "字体调大然后", "字体调大后关机",
                     "回答框向左移两千一百个像素"):
            self.assertEqual(parse_card_style(text), {}, text)

    def test_preserve_old_motion_and_short_followups(self):
        for text, context in (("把回答框移到右下角", False), ("再往左挪50像素", True)):
            self.assertTrue(card_motion(text, followup=context))
            self.assertEqual(parse_card_style(text, followup=context), {})
            self.assertFalse(style_intent(text, followup=context))
        for text in ("再大点", "再往左挪五十像素", "改成蓝色"):
            self.assertEqual(parse_card_style(text), {})
            self.assertFalse(style_intent(text))
        self.check("再大点", {"font_delta": 2}, followup=True)
        self.check("再往左挪五十像素", {"motion": {"direction": "left", "pixels": 50}}, followup=True)
        self.check("再往上挪一百二十个像素", {"motion": {"direction": "up", "pixels": 120}}, followup=True)
        self.check("别让这个框挡着公式", {"motion": {"direction": "avoid", "pixels": 0}})

    def test_semantic_requests_without_local_guesses(self):
        for text in ("让回答卡读起来更省眼睛一点", "把解释卡收拾得像夜间阅读那样",
                     "把解释卡收拾的像夜间阅读那样", "把这个回复框的字换成薰衣草色"):
            self.assertEqual(parse_card_style(text), {}, text)
            self.assertTrue(style_intent(text), text)

    def test_narrow_homophones(self):
        self.check("蚊子太小了帮我调大一点", {"font_delta": 2})
        for word in ("带", "盖"):
            self.check(f"字体调成蓝色{word}一号把回答框移到右下角", {
                "text_color": "#0000FF", "font_delta": 2, "motion": {"direction": "bottom_right", "pixels": 0},
            })
        self.check("在大点", {"font_delta": 2}, followup=True)
        self.check("把悬浮输入调文字改成黄色", {"target": "input_bar", "text_color": "#FFFF00"})
        self.check("四号调小两号", {"font_delta": -4})
        self.check("把回答框的自加粗", {"bold": True})
        self.check("别让这个矿挡着公式", {"motion": {"direction": "avoid", "pixels": 0}})

    def test_both_paths_reject_non_commands(self):
        for text in ("", "24", "二十四", "蚊子太小了", "感觉天气变大了", "这个框没有挡着公式", "不要把字体调大",
                     "先把字改成黄色，算了", "别让这个框变大", "字体调大可以吗", "怎么把字体改成蓝色",
                     "把字调大？", "解释一下字体太小了怎么办", "我说的是把字调大", "如果把字调大",
                     "在输入框里输入把字调大", "输入别让这个框挡着公式", "打字改成大号",
                     "帮我把 Word 里的文字调大", "把浏览器中这个文字框改成黄色", "调整这个网页的字体", "调整QQ里的字体",
                     "请把记事本的字体换成蓝色", "把当前文档字号改成24", "把系统的字调大",
                     "把文字改成蓝色然后打开微信", "字体调大并提交", "这段代码怎么调大字体",
                     'print("把文字改成黄色")', "输入框字号改成24", "把文件里的字改成红色",
                     "文字改成蓝色，密码123456", "让回答卡读起来更省眼睛吗"):
            for context in (False, True):
                self.assertEqual(parse_card_style(text, followup=context), {}, text)
                self.assertFalse(style_intent(text, followup=context), text)
