"""Offline acceptance cases for activated windows and voice followups."""
from unittest.mock import Mock, patch
import unittest
from core.desktop_assistant.skydive_session import SkydiveSessionService
from core.desktop_assistant.skydive_apps import AppWindow
from core.desktop_assistant.skydive_context import ScreenContext

_MOD = "core.desktop_assistant.skydive_session."
WIN = AppWindow(880, 712, "gemini.exe")


class AppSwitchTests(unittest.TestCase):
    def setUp(self):
        v, self.m, self.exe = Mock(), Mock(), Mock(running=True)
        v.status.return_value = {"asr":{"available": True}}
        v.set_continuous.return_value = {"ok": True}
        v.is_current.return_value = True
        self.m.config.provider = "codex"
        self.m.config.display_label.return_value = "test"
        self.m.complete_prompt.return_value = {"ok":True,"text":"请再说一次"}
        self.exe.start.return_value = {"ok": True}
        self.sent = []
        self.ack = dict(focused=True, pid=712, hwnd=880, app_name="gemini.exe",stop_gen=3)
        self.exe.send_command.side_effect = self.send
        self.s = SkydiveSessionService(voice=v, client=self.exe, model_client=self.m)
        self.addCleanup(self.s.close)
        for name, target in (("lookup",_MOD+"windows_for"), ("launch",_MOD+"subprocess.Popen"),
                             ("bg",_MOD+"ScreenContext.start"),("launcher",_MOD+"gemini_launcher")):
            p = patch(target)
            setattr(self,name,p.start())
            self.addCleanup(p.stop)
        self.lookup.return_value = [WIN]
        self.s.start_session(start_mic=True, continuous_voice=True, allowed_apps=[],
                             screen_on_request=True, screen_context=True, external_vision_enabled=True,
                             foreground_control=True)
        self.say = self.s.execute_voice_command

    def send(self, sid, cmd, **opts):
        action = cmd["type"]
        self.sent.append(action)
        if action == "activate_app":
            self.assertEqual(opts["window_hwnd"],880)
            self.assertEqual(opts["expected_stop_gen"],3)
            self.assertEqual(cmd,dict(type=action, hwnd=880, app_name="gemini.exe", expected_pid=712))
            return {"ok":True, "data": self.ack}
        return {"ok":True, "data":dict(hwnd=22,pid=123,stop_gen=3)}

    def test_direct_and_corrected(self):
        self.say("龙龙说说日落")
        self.assertEqual(self.m.complete_prompt.call_count,1)
        for phrase in ("我说的是打开Gymany，它已经在底部任务栏里开启了。",
                       "龙荣帮我打开 germini", "把Gemini切出来", "点击任务栏上的 Gemini 图标"):
            self.assertEqual(self.say(phrase)["status"],"activated",phrase)
        self.assertEqual(self.sent.count("activate_app"),4)
        self.assertEqual(self.m.complete_prompt.call_count,1)
        self.launch.assert_not_called()
        self.assertFalse({"click_at","capture_region","focus_window","press_shortcut"}.intersection(self.sent))
        self.assertEqual(self.s.get_status()["allowed_apps"],[])

    def test_already_open_and_query(self):
        self.lookup.return_value = [AppWindow(880,712,"gemini.exe",True)]
        self.assertEqual(self.say("打开Gemini")["status"],"already_foreground")
        for q in ("那它在任务栏里吗", "龙龙，Gemini打开了没有"):
            r = self.say(q)
            self.assertTrue(r["no_input"])
            self.assertIn("前台",r["reply"])
        self.assertNotIn("activate_app",self.sent)
        self.m.complete_prompt.assert_not_called()
        self.launch.assert_not_called()

    def test_uncertain_homophones_never_launch(self):
        self.lookup.return_value = []
        for q in ("打开germany","切到Gemini","点开任务栏上的Gymany"):
            self.assertFalse(self.say(q)["ok"])
        self.launcher.assert_not_called()
        self.launch.assert_not_called()
        self.assertNotIn("activate_app",self.sent)

    def test_mismatch_and_ambiguous(self):
        self.ack["pid"]=42
        self.assertFalse(self.say("打开Gemini")["ok"])
        self.lookup.return_value = [WIN,AppWindow(881,712,"gemini.exe")]
        self.assertEqual(self.say("打开Gemini")["error"],"app_window_ambiguous")
        self.assertEqual(self.sent.count("activate_app"),1)
        self.launch.assert_not_called()

    def test_ambient_and_quoted_name_is_not_a_command(self):
        for text in ("不要打开Gemini","Gymany","龙荣举个例子","我刚才说打开Gemini","怎么打开Gemini"):
            self.say(text)
        self.lookup.assert_not_called()
        self.launch.assert_not_called()
        self.assertNotIn("activate_app",self.sent)
