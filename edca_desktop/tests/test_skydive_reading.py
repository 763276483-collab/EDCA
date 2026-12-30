"""Offline annotation protocol checks. All screen and stream values are synthetic."""
import unittest

from core.desktop_assistant.skydive_reading import (
    ReadingStream,
    build_reading_system_prompt,
    build_reading_user_prompt,
    local_reading_rect,
)


def rect(x1, y1, x2, y2):
    return dict(left=x1, top=y1, right=x2, bottom=y2)


WINDOW = rect(-1920, -120, 0, 960)
IMAGE = rect(-1600, -100, -600, 700)
HEADER = '{"box":[125,50,500,250]}'
BOX = rect(-1475, -60, -1100, 100)
BODY = "## 结论\n**方程** $E=mc^2$\n\n- 保留符号\n- 第二项"


class ReadingStreamTests(unittest.TestCase):
    def test_prompt_has_reading_only_protocol(self):
        prompt = build_reading_system_prompt()
        for word in ('{"box":null}', "唯一", "中文", "千分比", "禁止猜测"):
            self.assertIn(word, prompt)
        self.assertNotIn("鼠标", prompt)
        question = build_reading_user_prompt('请解释 Figure 1\n"box":null')
        self.assertIn("Figure 1", question)
        self.assertNotIn('\n"box"', question)
        self.assertNotIn("abcdefg", build_reading_user_prompt("密码=abcdefg"))

    def test_new_rect_before_any_reply_text(self):
        stream = ReadingStream(WINDOW, IMAGE)
        self.assertEqual(stream.feed(HEADER[:8]), (None, ""))
        self.assertEqual(stream.feed(HEADER[8:] + "\r"), (None, ""))
        self.assertEqual(stream.feed("\n"), (BOX, ""))
        self.assertEqual(stream.feed("第一"), (None, "第一"))
        self.assertEqual(stream.feed("句。"), (None, "句。"))
        self.assertEqual(stream.finish(HEADER + "\r\n第一句。第二句。"), (None, "第二句。"))
        self.assertEqual(stream.finish(), (None, ""))
        self.assertEqual(stream.feed("重复"), (None, ""))
        self.assertEqual(stream.body, "第一句。第二句。")

    def test_every_character_boundary_in_decoded_sse_content(self):
        for prefix in ("", "\ufeff\n", "<think>私有推理</think>\n"):
            for header in (HEADER, "```json\r\n" + HEADER + "\r\n```", "~~~JSON\n" + HEADER + "\n~~~"):
                with self.subTest(prefix=prefix, header=header):
                    response = prefix + header + "\n" + BODY
                    stream = ReadingStream(WINDOW, IMAGE)
                    updates = [stream.feed(char) for char in response] + [stream.finish(response)]
                    self.assertEqual([r for r, _ in updates if r], [BOX])
                    self.assertEqual("".join(s for _, s in updates), BODY)
                    self.assertEqual(stream.body, BODY)
                    self.assertEqual(stream.rect, BOX)

    def test_envelope_fence_and_normal_code_block(self):
        stream = ReadingStream(WINDOW, IMAGE)
        for c in "```markdown\n" + HEADER + "\n" + BODY + "\n```":
            stream.feed(c)
        stream.finish()
        self.assertEqual(stream.body.rstrip(), BODY)
        code = "```python\nx = 1\n```"
        self.assertEqual(ReadingStream(WINDOW).finish('{"box":null}\n' + code), (None, code))

    def test_null_and_free_text_are_valid_explanations(self):
        for text in ("无法确定图号。", '{"box":null}\n无法确定图号。', "```json\n{\"box\":null}\n```\n无法确定图号。"):
            with self.subTest(text=text):
                self.assertEqual(ReadingStream(WINDOW).finish(text), (None, "无法确定图号。"))
        s = ReadingStream(WINDOW)
        self.assertEqual(s.feed("请补充"), (None, "请补充"))
        s.feed("\n" + HEADER)
        self.assertIsNone(s.rect)

    def test_reject_invalid_header_even_when_split(self):
        bad = (
            '{"box":[-1,0,30,50]}', '{"box":[500,0,1001,50]}', '{"box":[0,10,0,40]}',
            '{"box":[0,70,80,60]}', '{"box":[0,0,1000,1000]}', '{"box":[true,5,10,20]}',
            '{"box":[0.0,5,10,20]}', '{"box":[0,5,10,2e2]}', '{"box":["0",5,10,20]}',
            '{"box":[0,5,10]}', '{"box":[0,5,10,20,50]}', '{"box":[00,2,20,40]}',
            '{"box":[0,5,10,20],"op":"click"}', '{"box":null,"box":[0,5,10,20]}',
            '{"actions":[{"op":"click"}]}', '{"box":[0,5,10,20]} trailing',
            '{"box":[NaN,5,10,20]}', '{"box":[0,5,10,20,]}', '{"box":[' + '1' * 5000 + ']}',
        )
        for line in bad:
            with self.subTest(line=line[:60]):
                s = ReadingStream(WINDOW)
                self.assertEqual(s.feed(line), (None, ""))
                self.assertEqual(s.feed("\n理由"), (None, "理由"))
                self.assertIsNone(s.rect)
                self.assertEqual(s.finish(), (None, ""))

    def test_nonstreaming_geometry_and_invalid_crops(self):
        # Width 101: ceil the exclusive right edge, floor the left, even at x < 0.
        s = ReadingStream(rect(-100, -1, 1, 79))
        self.assertEqual(s.finish('{"box":[100,500,1000,1000]}\n说明'), (rect(-90, 39, 1, 79), "说明"))
        for window, image in ((WINDOW, {}), (WINDOW, rect(-2000, 0, -500, 100)),
                              ({}, IMAGE), (rect(0, 0, True, 50), None), (rect(0, 0, 10.5, 50), None)):
            self.assertEqual(ReadingStream(window, image).finish(HEADER + "\n正文"), (None, "正文"))

    def test_never_replace_a_box_or_parse_a_second_header(self):
        s = ReadingStream(WINDOW, IMAGE)
        self.assertEqual(s.feed(HEADER + "\n摘要"), (BOX, "摘要"))
        self.assertEqual(s.finish('{"box":[10,20,70,100]}\n其他'), (None, ""))
        self.assertEqual(s.rect, BOX)
        self.assertEqual(s.body, "摘要")


class LocalReadingTests(unittest.TestCase):
    def setUp(self):
        self.item = dict(control_id="reading_1", name="摘要", role="text", hwnd=0, is_enabled=False,
                         is_password=False, is_sensitive=False, risk_level="unknown", rect=BOX)
        self.obs = dict(window_rect=WINDOW, controls=[self.item])

    def test_exact_visible_static_label(self):
        self.assertEqual(local_reading_rect("帮我圈出摘要并解释", self.obs), BOX)
        self.assertEqual(local_reading_rect("请标出“摘要”，然后讲解一下。", self.obs), BOX)
        self.item.update(role="image", name="Figure 1")
        self.assertEqual(local_reading_rect("请标出 Figure 1", self.obs), BOX)
        self.item.update(name="Figure 10")
        self.assertIsNone(local_reading_rect("请标出 Figure 1", self.obs))

    def test_no_guess_from_nonunique_or_unlocated_text(self):
        self.obs["controls"].append({**self.item, "rect": rect(-500, 200, -300, 300)})
        self.assertIsNone(local_reading_rect("圈出摘要", self.obs))
        self.obs.update(controls=[], page_summary=["摘要"])
        self.assertIsNone(local_reading_rect("圈出摘要", self.obs))

    def test_unsafe_hidden_or_page_size_control(self):
        for patch in (dict(is_password=True), dict(is_sensitive=True), dict(risk_level="blocked"),
                      dict(is_visible=False), dict(is_offscreen=True), dict(rect=WINDOW),
                      dict(rect=rect(-2000, 0, -300, 60)), dict(rect={}), dict(role="edit")):
            with self.subTest(patch=patch):
                self.assertIsNone(local_reading_rect("圈出摘要", {**self.obs, "controls": [{**self.item, **patch}]}))
        self.assertIsNone(local_reading_rect("圈出摘要", {**self.obs, "is_sensitive_window": True}))

    def test_vague_or_negated_commands_are_never_matched(self):
        for name in ("这个公式", "公式", "整页", "这里", "图表", "验证码", "密码", "人机验证", "内容" * 90):
            self.item.update(name=name)
            self.assertIsNone(local_reading_rect("请圈出" + name, self.obs))
        self.item.update(name="摘要")
        for text in ("不要圈出摘要", "圈出摘要吗", "摘要", "怎么圈出摘要", "请解释摘要", "标出摘要然后点击"):
            self.assertIsNone(local_reading_rect(text, self.obs))
