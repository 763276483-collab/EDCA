"""Fixed Bilibili routes. No browser, voice capture, network or desktop access."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from core.desktop_assistant.skydive_browser import browser_destination, resolve_browser_followup
from core.desktop_assistant.skydive_listening import direct_local_command
from core.desktop_assistant.skydive_router import parse_voice_command
from core.desktop_assistant.skydive_session import SkydiveSessionService


class BilibiliRoutes(TestCase):
    def assert_site(self, text, query=""):
        parsed = parse_voice_command(text)
        self.assertEqual((parsed.kind, parsed.site, parsed.site_query),
                         ("open_browser", "bilibili", query))
        self.assertTrue(direct_local_command(parsed, candidates=False, pending=False))

    def test_explicit_browser_commands(self):
        for text in ("打开 b 站", "帮我打开B站", "打开哔站", "打开 bilibili", "帮我打开哔哩哔哩",
                     "请帮我打开Ｂ站首页。", "然后打开B站", "去 B 站", "帮我上 B 站"):
            with self.subTest(text=text):
                self.assert_site(text)
        self.assertEqual(browser_destination("", ""), "about:blank")
        self.assertEqual(browser_destination("bilibili", ""), "https://www.bilibili.com/")

    def test_search_term_is_literal(self):
        for text, query in (("在 B 站 搜索 猫咪", "猫咪"), ("请在哔哩哔哩上搜一下游戏攻略", "游戏攻略"),
                            ("打开B站，然后搜索输入法", "输入法"), ("打开B站搜索下雨", "下雨"),
                            ("去b站搜C++ & C# 中文/教程", "C++ & C# 中文/教程")):
            with self.subTest(text=text):
                self.assert_site(text, query)
                url = urlsplit(browser_destination("bilibili", query))
                self.assertEqual((url.scheme, url.netloc, url.path, url.fragment),
                                 ("https", "search.bilibili.com", "/all", ""))
                self.assertEqual(parse_qs(url.query), {"keyword": [query]})

    def test_correction_only_with_browser_context(self):
        for text in ("B站", "我说的是 b 站", "是哔哩哔哩", "我是说哔站", "不对，我说的是B站"):
            with self.subTest(text=text):
                self.assertNotEqual(parse_voice_command(text).kind, "open_browser")
                for site in ("browser", "pending", "bilibili"):
                    self.assertEqual(resolve_browser_followup(text, site), "打开B站")
                self.assertEqual(resolve_browser_followup(text, ""), "")
                self.assertEqual(resolve_browser_followup(text, "chat"), "")

    def test_search_followups_only_after_bilibili(self):
        for text, query in (("然后搜索猫咪", "猫咪"), ("再搜一下游戏攻略", "游戏攻略"),
                            ("换成风铃", "风铃"), ("接着，帮我搜索摄影", "摄影")):
            with self.subTest(text=text):
                for site in ("browser", "pending", ""):
                    self.assertEqual(resolve_browser_followup(text, site), "")
                if text.startswith("换成"):
                    self.assertEqual(resolve_browser_followup(text, "bilibili"), "")
                followup = resolve_browser_followup(text, "bilibili", searched=True)
                self.assertEqual(followup, "在B站搜索" + query)
                self.assert_site(followup, query)

    def test_never_treat_conversation_or_dictation_as_a_site_command(self):
        for text in ("打开B站？", "怎么打开哔哩哔哩", "我说的是B站吗", "那个是B站", "不要打开B站",
                     "不是B站", "不是我说的是B站", "我想去B站", "打开B站然后下载", "打开B站啊我想起来了",
                     "然后搜索框在哪", "在B站搜索框里输入猫咪", "打开B站 https://example.invalid",
                     "然后搜索", "然后搜索一下", "再搜什么", "输入打开B站"):
            with self.subTest(text=text):
                self.assertNotEqual(parse_voice_command(text).kind, "open_browser")
                self.assertEqual(resolve_browser_followup(text, "bilibili"), "")
        self.assertEqual(parse_voice_command("输入打开B站").literal_text, "打开B站")
        self.assertEqual(parse_voice_command("在B站搜索猫咪，停").kind, "stop")

    def test_invalid_destinations_and_unsafe_searches(self):
        self.assertIsNone(browser_destination("", "猫咪"))
        self.assertIsNone(browser_destination("https://example.invalid", ""))
        for query in ("--some-flag", "http://example.invalid", "javascript:abc", "密码", "验证码123456",
                      "猫咪然后下载", "游戏并播放", "猫咪可以吗", "猫\n猫", "猫" * 121):
            with self.subTest(query=query):
                self.assertIsNone(browser_destination("bilibili", query))
                self.assertNotEqual(parse_voice_command("在B站搜索" + query).kind, "open_browser")
                self.assertEqual(resolve_browser_followup("然后搜索" + query, "bilibili"), "")

    @patch("core.desktop_assistant.skydive_session.subprocess.Popen")
    @patch("core.desktop_assistant.skydive_session.resolve_browser")
    def test_execution_rechecks_app_and_target(self, resolve, launch):
        app = Path("Browsers/msedge.exe")
        resolve.return_value = app, "Edge"
        service = MagicMock(_active=True, _continuous_watch=False, _allowed_apps=[], _sim_mode=False)
        trace = Mock(step_count=0)
        execute = SkydiveSessionService._exec_open_browser
        parsed = parse_voice_command("在B站搜索C++ & C#")
        self.assertEqual(execute(service, parsed, trace, 0)["error"], "browser_not_allowed")
        service._allowed_apps = [app.name]
        service._continuous_watch = True
        self.assertFalse(execute(service, parsed, trace, 0)["ok"])
        service._continuous_watch = False
        parsed.site = "unknown"
        self.assertEqual(execute(service, parsed, trace, 0)["error"], "invalid_browser_target")
        launch.assert_not_called()
        parsed.site = "bilibili"
        result = execute(service, parsed, trace, 0)
        self.assertTrue(result["has_query"])
        self.assertNotIn(parsed.site_query, str(result))
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], [
            str(app), "https://search.bilibili.com/all?keyword=C%2B%2B%20%26%20C%23",
        ])
        self.assertFalse(launch.call_args.kwargs["shell"])
