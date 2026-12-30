"""Exercise the session as a continuous listener, without a desktop or provider."""
import json
import unittest
from unittest.mock import Mock

from core.desktop_assistant.models import DEFAULT_CARD_STYLE, DEFAULT_BAR_STYLE
from core.desktop_assistant.skydive_appearance import proposal
from core.desktop_assistant.skydive_dialogue import Dialogue
from core.desktop_assistant.skydive_session import SkydiveSessionService


PROPOSAL = dict(action="apply", size=22, delta=0, color="#fcd34d", weight="bold",
                move="top_left", pixels=0)
RECT = dict(left=20, top=40, right=740, bottom=350)


class SessionAppearance(unittest.TestCase):
    def setUp(self):
        v = Mock()
        v.status.return_value = {"asr": {"available": True}}
        v.set_continuous.return_value = {"ok": True}
        self.exe = Mock(running=True)
        self.exe.start.return_value = {"ok": True}
        self.exe.send_command.side_effect = self.send
        self.model = Mock()
        self.model.config.provider = "codex"
        self.model.supports_active_llm.return_value = True
        self.model.complete_prompt.return_value = {"ok": True, "text": json.dumps(PROPOSAL)}
        self.store = Mock(return_value={"ok": True})
        self.ops = []
        self.s = SkydiveSessionService(voice=v, client=self.exe, model_client=self.model,
                                        on_config_patch=self.store)
        self.addCleanup(self.s.close)
        self.assertTrue(self.s.start_session(start_mic=True, continuous_voice=True)["ok"])
        self.s._active_card = {"card_id": "reply_1", "body": "Private body. • 中文列表"}
        self.ops.clear()

    def send(self, sid, cmd, **unused):
        self.ops.append(cmd.copy())
        if cmd["type"] != "overlay_style":
            return {"ok": True, "data": {"card_rect": RECT.copy()}}
        target = "bar" if cmd["target"] == "input_bar" else "card"
        return {"ok": True, "data": {
            target+"_style": {k: cmd[k] for k in DEFAULT_CARD_STYLE}, target+"_rect": RECT.copy()}}

    @property
    def styles(self):
        return [c for c in self.ops if c["type"] == "overlay_style"]

    def say(self, text):
        result = self.s.execute_voice_command(text)
        self.assertTrue(result.get("no_input") and result.get("ok"), (text, result))
        return result

    def test_atomic_composition_and_same_stream(self):
        card = self.s._active_card
        card["streaming"] = True
        self.s._arm_dialogue(Dialogue().remember("旧提问", "旧回答"))
        status = self.say("把回答框的字调成黄色，放大两号，移到右下角")
        self.assertEqual(status["style"], dict(font_size=20, text_color="#FFFF00", bold=False))
        self.assertEqual(len(self.styles), 1)
        self.assertEqual(self.styles[0]["direction"], "bottom_right")
        self.assertEqual(self.say("再大点")["style"]["font_size"], 22)
        self.assertTrue(self.say("加粗")["style"]["bold"])
        self.assertEqual(self.say("恢复默认样式")["style"], DEFAULT_CARD_STYLE)
        self.assertIs(self.s._active_card, card)
        self.assertTrue(card["streaming"])
        self.assertIn("中文列表", card["body"])
        self.assertEqual(self.s._dialogue.history, (("旧提问", "旧回答"),))
        self.assertEqual({c["type"] for c in self.ops}, {"overlay_style", "overlay_ball"})
        self.model.complete_prompt.assert_not_called()
        self.store.assert_called_with({"desktop_assistant_card_style": DEFAULT_CARD_STYLE})

    def test_polite_request_requires_address_and_postfix_objects_work(self):
        self.assertEqual(self.say("你能不能把你的字放大一点").get("status"), "ignored_background")
        self.assertEqual(self.say("龙龙，你能不能把你的字放大一点")["style"]["font_size"], 18)
        self.assertEqual(self.say("帮我调大一下字体")["style"]["font_size"], 20)
        self.assertEqual(self.say("把字放大到24号")["style"]["font_size"], 24)
        self.say("把文字框放到屏幕下边")
        self.assertEqual(self.styles[-1]["direction"], "bottom")
        self.say("把这个回答框整体往右挪一点")
        self.assertEqual(self.styles[-1]["direction"], "right")
        self.model.complete_prompt.assert_not_called()

    def test_note_and_bar_are_addressed_separately(self):
        self.s._active_card["card_id"] = "note_one"
        self.s._card_position = {"x": 1, "y": 2}
        self.say("把批注的字调成蓝色，加粗，挪到左上角")
        self.assertEqual(self.s._active_card["position"], {"x": 20, "y": 40})
        self.assertEqual(self.s._card_position, {"x": 1, "y": 2})
        self.say("把悬浮输入条字号调到二十二")
        self.assertEqual(self.say("再大点")["style"]["font_size"], 24)
        self.assertEqual(self.say("再往左挪一点")["target"], "input_bar")
        self.assertNotIn("card_id", self.styles[-1])
        self.assertEqual(self.say("把回答框的字设为#336699")["style"]["text_color"], "#336699")
        self.assertEqual(self.s._bar_style["text_color"], DEFAULT_BAR_STYLE["text_color"])
        self.model.complete_prompt.assert_not_called()

    def test_unseen_phrasing_requires_wake_and_uses_properties_only(self):
        request = "把解释卡收拾得像夜间阅读那样"
        self.assertEqual(self.say(request)["status"], "ignored_background")
        self.model.complete_prompt.assert_not_called()
        self.s._arm_dialogue(Dialogue().remember("问题", "正文"))
        result = self.say("龙龙，" + request)
        self.assertEqual(result["style"], dict(font_size=22, text_color="#FCD34D", bold=True))
        self.assertEqual(self.styles[0]["direction"], "top_left")
        self.model.complete_prompt.assert_called_once()
        args, kwargs = self.model.complete_prompt.call_args
        self.assertNotIn("Private", args[0])
        self.assertNotIn("正文", args[0])
        self.assertNotIn("image_png_bytes", kwargs)
        self.assertFalse(kwargs["output_schema"]["additionalProperties"])
        self.assertEqual(self.s._dialogue.history, (("问题", "正文"),))
        self.assertTrue(all(c["type"] in ("overlay_style", "overlay_ball") for c in self.ops))

    def test_no_implicit_model_or_unknown_operation(self):
        for update in [dict(action="clarify"), dict(op="click"), dict(delta=3),
                       dict(color="red"), dict(size=True), dict(size=37),
                       dict(move="arbitrary"), dict(pixels=500), dict(weight="huge")]:
            self.assertEqual(proposal(json.dumps({**PROPOSAL, **update})), {})
        self.model.complete_prompt.return_value["text"] = '{"op":"shell"}'
        result = self.s.execute_voice_command("龙龙，让回答框看起来像一张羊皮纸")
        self.assertEqual(result.get("error"), "style_unclear")
        self.assertFalse(self.styles)
        self.store.assert_not_called()
        self.assertEqual(self.s._active_card["card_id"], "reply_1")

    def test_local_readability_and_repeat_without_model(self):
        self.assertEqual(self.say("让回答卡读起来更省眼睛一点")["status"], "ignored_background")
        self.assertEqual(self.say("龙龙，让回答卡读起来更省眼睛一点")["style"]["font_size"], 18)
        self.assertEqual(self.say("龙龙，让它读起来更省眼睛一点")["style"]["font_size"], 20)
        self.model.complete_prompt.assert_not_called()
        self.model.complete_prompt.return_value["text"] = json.dumps(dict(PROPOSAL, move=""))
        cmd = "龙龙，把回复框的字换成杏仁色"
        self.say(cmd)
        self.assertEqual(len(self.s._style_cache), 1)
        self.assertNotIn("杏仁", str(self.s._style_cache))
        self.say("把字调成20号，改成白色")
        self.say(cmd)
        self.assertEqual(self.model.complete_prompt.call_count, 2)
        self.say("恢复默认样式")
        self.say("把字放大两号")
        self.say(cmd)
        self.assertEqual(self.model.complete_prompt.call_count, 2)
        self.s.stop_session()
        self.assertFalse(self.s._style_cache)

    def test_late_style_cannot_change_new_answer(self):
        def finish(*args, **kwargs):
            self.s._active_card = {"card_id": "new", "body": "new"}
            return {"ok": True, "text": json.dumps(PROPOSAL)}
        self.model.complete_prompt.side_effect = finish
        result = self.s.execute_voice_command("龙龙，把这个回复框的字换成薰衣草色")
        self.assertEqual(result.get("error"), "style_stale")
        self.assertFalse(self.styles)
        self.assertEqual(self.s._active_card["card_id"], "new")
        self.store.assert_not_called()

    def test_unmarked_and_marked_avoidance(self):
        result = self.s.execute_voice_command("别让这个框挡着公式")
        self.assertEqual(result.get("error"), "no_marked_target")
        self.assertFalse(self.styles)
        self.s._paper = Mock(card_id="reply_1", wr=dict(left=-1600, top=0, right=0, bottom=900),
                             shown=dict(left=-500, top=40, right=-200, bottom=100))
        self.say("别让这个框挡着公式")
        self.assertEqual(self.styles[-1]["direction"], "bottom_left")
        self.s._paper.dismiss.assert_not_called()
        self.model.complete_prompt.assert_not_called()

    def test_preset_when_card_hidden_and_reject_failed_save(self):
        self.s._active_card = None
        self.say("把字调大")
        self.assertEqual(self.say("再大点")["style"]["font_size"], 20)
        self.store.return_value = {"ok": False}
        self.assertFalse(self.say("把字改成黄色")["saved"])
        before = self.s._card_style.copy()
        self.store.reset_mock()
        self.exe.send_command.side_effect = lambda *a, **k: {"ok": False, "error_code": "no_render"}
        self.assertEqual(self.s.execute_voice_command("把字调小")["error"], "no_render")
        self.assertEqual(self.s._card_style, before)
        self.store.assert_not_called()

    def test_settings_reload_and_invalid_values(self):
        style = dict(font_size=27, bold=True, text_color="#007788")
        self.assertTrue(self.s.set_styles(style, DEFAULT_BAR_STYLE)["ok"])
        self.assertFalse(self.s.set_styles(dict(style, bold=1), DEFAULT_BAR_STYLE)["ok"])
        self.assertEqual(self.s._card_style, style)
        self.assertEqual(len(self.styles), 1)
        self.store.assert_not_called()
        self.assertTrue(self.s.start_session(start_mic=True, continuous_voice=True, card_style=style)["ok"])
        self.assertEqual(self.s._card_style, style)
        self.assertEqual(self.styles[-1]["text_color"], "#007788")
        self.assertEqual(len(self.styles), 2)
