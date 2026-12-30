"""Exercise voice admission through native command dispatch without real input."""
import base64
import io
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_session import SkydiveSessionService
from core.desktop_assistant.skydive_context import ScreenContext
from core.desktop_assistant.models import AssistantConfig


def rect(x, y, w=80, h=40):
    return dict(left=x, top=y, right=x+w, bottom=y+h)


def control(label, x=800, y=100, role="button", risk="safe"):
    return dict(name=label, role=role, control_id=f"b{x}-{y}", is_enabled=True, is_password=False,
                risk_level=risk, rect=rect(x,y))


class ForegroundTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock(running=True)
        self.backend.start.return_value = {"ok": True}
        self.backend.send_command.side_effect = self.command
        self.calls, self.hits = [], []
        self.view = dict(hwnd=7, pid=20, app_name="gemini.exe", stop_gen=6, window_title="Demo",
                         window_rect=rect(0,0,1000,800), monitor_rect=rect(0,0,1000,800),
                         controls=[control("登录",10), control("登录")])
        self.cap = dict(rect=self.view["monitor_rect"], hwnd=7, reading_lines=[])
        self.point = control("设置")
        self.voice = Mock()
        self.voice.status.return_value = {"asr": {"available": True}, "mode":"continuous"}
        self.voice.set_continuous.return_value = {"ok": True}
        self.voice.is_current.return_value = True
        self.model = Mock()
        self.model.config.provider = "codex"
        self.model.supports_vision.return_value = True
        self.model.locate_vision_target.return_value = []
        self.session = SkydiveSessionService(voice=self.voice, client=self.backend, model_client=self.model)
        self.addCleanup(self.session.close)
        no_background = patch.object(ScreenContext, "start", autospec=True)
        self.launch = no_background.start()
        self.addCleanup(no_background.stop)
        self.start()
        self.say = self.session.execute_voice_command

    def start(self, enabled=True):
        self.assertTrue(self.session.start_session(
            foreground_control=enabled, start_mic=True, continuous_voice=True, allowed_apps=["notepad.exe"],
            screen_on_request=True, screen_context=True, external_vision_enabled=True)["ok"])

    def command(self, sid, cmd, **args):
        kind = cmd["type"]
        self.calls.append(kind)
        if kind in ("click_at", "move_cursor", "scroll_steps", "point_control"):
            self.assertEqual((cmd["expected_pid"],args["window_hwnd"],args["expected_stop_gen"]), (20,7,6))
            if kind != "point_control":
                self.hits.append((kind, cmd["x"], cmd["y"]))
        data = {}
        if kind == "observe_uia":
            data = self.view.copy()
            if not cmd["max_controls"]:
                data["controls"] = []
        elif kind == "ping":
            data = dict(foreground_hwnd=7, cursor=[811,105], stop_gen=6)
        elif kind == "point_control":
            data = dict(pid=20, hwnd=7, stop_gen=6, control=self.point)
        elif kind == "capture_region":
            self.assertTrue(cmd["whole_screen"])
            self.assertEqual(cmd["reading_pid"],20)
            data = self.cap
        return {"ok": True, "data": data}

    def test_no_hotkey_no_wake_no_model(self):
        self.session._on_voice_final("帮我点一下右上角那个登录按钮", {"generation":1,"ptt":False})
        self.say("往下滚一点")
        self.say("把鼠标移到右上角那个登录按钮")
        self.assertEqual(self.hits,[("click_at",840,120),("scroll_steps",500,400),("move_cursor",840,120)])
        self.assertNotIn("capture_region", self.calls)
        self.assertNotIn("ping", self.calls)
        self.model.locate_vision_target.assert_not_called()
        self.model.complete_prompt.assert_not_called()
        self.assertEqual(self.session.get_status()["allowed_apps"], ["notepad.exe"])

    def test_pointer_is_explicit(self):
        for words in ("点这里", "不要点登录", "我刚刚让他点开设置的时候"):
            self.say(words)
        self.assertNotIn("ping", self.calls)
        self.assertFalse(self.hits)
        self.say("点我鼠标指的地方")
        self.assertEqual(self.calls.count("ping"), 1)
        self.assertEqual(self.hits, [("click_at",811,105)])

    def test_choose_by_voice_and_recheck(self):
        self.assertTrue(self.say("点击登录")["needs_disambiguation"])
        self.assertFalse(self.hits)
        self.say("选二")
        self.assertEqual(len(self.hits),1)
        self.assertTrue(self.say("点右上角")["needs_disambiguation"])
        self.view["pid"] = 21
        self.assertFalse(self.say("选一")["ok"])
        self.assertEqual(len(self.hits),1)

    def test_opt_out_and_keyboard_scope(self):
        self.assertFalse(AssistantConfig.from_settings({}).foreground_control)
        self.assertFalse(AssistantConfig.from_settings({"desktop_assistant_foreground_control":"false"}).foreground_control)
        self.assertEqual(self.say("全选")["error"], "app_not_in_session_whitelist")
        self.view["controls"] = [dict(control("搜索框", role="edit"), has_focus=True)]
        self.assertEqual(self.say("输入蓝色风铃")["error"], "app_not_in_session_whitelist")
        self.start(False)
        self.assertEqual(self.say("点右上角的登录")["error"], "app_not_in_session_whitelist")
        self.assertFalse(self.hits)
        self.assertNotIn("type_unicode", self.calls)

    def test_interrupted_command_not_replayed_or_permanently_paused(self):
        self.say("点击登录")
        first = self.session._live
        self.session._handle_executor_event({"event":"user_takeover","touch":"button"})
        self.assertTrue(first._enabled())
        self.assertFalse(self.session.get_status()["has_disambiguation"])
        self.session.stop_session("topbar_stop")
        self.assertTrue(first.done.is_set())
        self.say("今天天气很好")
        self.assertIsNone(self.session._live)
        self.say("龙龙继续")
        self.assertTrue(self.session._live._enabled())
        self.assertEqual(self.launch.call_count,2)
        self.assertFalse(self.hits)
        self.session.stop_session("overlay_stop_button")
        self.say("点右上角的登录")
        self.assertTrue(self.session._live._enabled())
        self.assertEqual(self.hits,[("click_at",840,120)])
        self.session.close()
        self.assertIsNone(self.session._live)

    def test_restore_paused_session_until_new_command(self):
        result = self.session.start_session(
            foreground_control=True, start_mic=True, continuous_voice=True,
            external_vision_enabled=True, screen_on_request=True, screen_context=True, start_paused=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.session.get_status()["screen_context_state"],"paused")
        self.assertIsNone(self.session._live)
        self.say("嗯嗯")
        self.assertIsNone(self.session._live)
        self.say("点右上角的登录")
        self.assertTrue(self.session._live._enabled())
        self.assertEqual(self.hits,[("click_at",840,120)])

    def test_ocr_point_verified_no_cloud(self):
        self.view["controls"]=[]
        self.cap["reading_lines"]=[dict(text="设置", rect=rect(805,105,40,20))]
        self.assertTrue(self.say("点开设置")["ok"])
        self.assertEqual(self.hits,[("click_at",825,115)])
        self.assertIn("point_control", self.calls)
        self.model.locate_vision_target.assert_not_called()
        self.point=control("确认付款",risk="confirm_required")
        self.assertFalse(self.say("点开设置")["ok"])
        self.assertEqual(len(self.hits),1)

    def test_color_in_visible_button(self):
        from PIL import Image,ImageDraw
        im=Image.new("RGB",(1000,800),"white")
        ImageDraw.Draw(im).rectangle([450,350,529,389],fill="#1866df")
        buf=io.BytesIO()
        im.save(buf,format="BMP")
        self.cap["image_bmp_base64"]=base64.b64encode(buf.getvalue()).decode()
        self.view["controls"]=[control("设置",350,350),control("菜单",450,350)]
        self.point = self.view["controls"][1]
        self.assertTrue(self.say("点击中间那个蓝色的按钮")["ok"])
        self.assertEqual(self.hits,[("click_at",490,370)])
        self.model.locate_vision_target.assert_not_called()

    def test_visual_locator_cannot_authorize_a_click(self):
        self.view["controls"]=[]
        self.model.locate_vision_target.return_value=[dict(label="设置",rect=rect(800,100))]
        self.point=control("重新加载")
        self.assertFalse(self.say("点开设置")["ok"])
        self.assertFalse(self.hits)
        self.point=control("设置")
        self.assertTrue(self.say("点开设置")["ok"])
        self.assertEqual(self.hits,[("click_at",840,120)])
        self.assertNotIn("reading_lines",self.model.locate_vision_target.call_args[0][0]["capture"])
        self.say("点击历史记录")
        self.assertEqual(self.model.locate_vision_target.call_count,2)
        self.model.locate_vision_target.side_effect = self.page_changed
        self.say("点开设置")
        self.assertEqual(len(self.hits),1)

    def page_changed(self, req):
        self.view["window_title"]="different"
        return [dict(rect=rect(800,100))]

    def test_forbidden_and_sensitive_targets(self):
        self.view["app_name"]="consent.exe"
        self.assertFalse(self.say("点右上角的登录")["ok"])
        self.view.update(app_name="gemini.exe",is_elevated=True)
        self.assertFalse(self.say("点右上角的登录")["ok"])
        self.view.update(is_elevated=False,controls=[])
        self.cap["reading_lines"]=[dict(text="验证码",rect=rect(800,100))]
        self.assertFalse(self.say("点开设置")["ok"])
        self.model.locate_vision_target.assert_not_called()
        self.assertFalse(self.hits)
