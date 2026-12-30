"""Local app grammar tests. No OS, audio, desktop, or model access."""
import unittest

from core.desktop_assistant.skydive_app_speech import parse_app_request


class AppSpeechTests(unittest.TestCase):
    def assert_gemini(self, text, *, running=False, query=False, correction=False):
        self.assertEqual(parse_app_request(text, correction=correction), {
            "app": "gemini", "label": "Gemini", "running_only": running, "query": query,
        }, text)

    def test_open_and_synthetic_transcriptions(self):
        for text in ("打开Gemini", "你帮我打开Ｇｅｍｉｎｉ！", "帮我打开Gymany", "打开吉米尼",
                     "请帮我启动谷歌 Gemini", "打开 gerine", "打开 germinic",
                     "帮我打开 gmini", "打开谷歌 germini", "开启 Google Gemini"):
            self.assert_gemini(text)
        for text in ("打开 germany", "帮我打开 Germanic", "把 gera 切出来"):
            self.assert_gemini(text, running=True)

    def test_only_existing_windows(self):
        for text in ("打开底部任务栏里的 Gemini", "把Gemini切出来", "帮我把 gerina 调出来",
                     "点开任务栏上的 germanic", "帮我打开Gymany，底下那个", "切到Gemini",
                     "帮我打开Gemini，它已经在底部任务栏里开启了", "调出屏幕下方的Gemini",
                     "请切换到任务栏上的那个谷歌 Gemini 窗口", "点一下任务栏里的 Gemini 图标"):
            self.assert_gemini(text, running=True)

    def test_explicit_natural_app_names(self):
        for text in ("点击打开Gemini", "你帮我打开一下Gemini", "我想让你帮我打开Gemini",
                     "帮我打开那个Gemini", "打开电脑上的Gemini", "麻烦你打开我电脑上的那个Gemini"):
            self.assert_gemini(text)
        self.assert_gemini("点击下面任务栏上的Gemini图标", running=True)

    def test_corrections_require_recent_context(self):
        for text in ("我说的是打开Gymany，它已经在底部任务栏里开启了", "不是，我是说切到Gemini",
                     "不是微信，是Gemini", "我说的是Gemini", "Gemini", "底下那个Gemini"):
            self.assertEqual(parse_app_request(text), {}, text)
            self.assert_gemini(text, correction=True, running=True)
        self.assert_gemini("不是打开浏览器，是打开Gymany", correction=True)

    def test_status_questions_are_read_only(self):
        for text in ("Gemini 在任务栏里吗？", "Gemini 打开了没有", "Gemini有没有打开",
                     "帮我看看 Gemini 开着吗", "任务栏里有没有Gemini", "任务栏里有Gemini吗？",
                     "Gemini 在不在底部任务栏上", "请问 Gemini 是否已经运行"):
            self.assert_gemini(text, running=True, query=True)

    def test_other_known_apps_never_launch(self):
        for name, app in (("微信", "weixin"), ("QQ", "qq"), ("记事本", "notepad"),
                          ("Edge", "msedge"), ("Chrome", "chrome"), ("Word", "winword"),
                          ("Excel", "excel"), ("PowerPoint", "powerpnt"), ("VS Code", "code"),
                          ("ChatGPT", "chatgpt"), ("Codex", "codex")):
            parsed = parse_app_request("切换到" + name)
            self.assertEqual(parsed["app"], app)
            self.assertTrue(parsed["running_only"])
            self.assertFalse(parsed["query"])
        self.assertTrue(parse_app_request("打开微信")["running_only"])
        self.assertTrue(parse_app_request("打开任务栏上的 Edge")["running_only"])

    def test_no_nested_commands_or_negative_actions(self):
        for text in ("", "不要打开Gemini", "先别调出Gemini", "不是打开Gemini", "不是Gemini",
                     "不是，我说的是不要打开Gemini", "我没说打开Gemini", "不对，不是打开Gemini",
                     "打开Gemini吗", "打开Gemini？", "我刚才说打开Gemini", "怎么打开Gemini",
                     "解释一下Gemini", "打开Gemini，别动", "打开Gemini并发送消息",
                     "先切到微信再打开Gemini", "输入打开Gemini", "打开Gemini.exe", "打开cmd",
                     "打开https://gemini.google.com", "打开Gemini\n删除", "打开Gemini --flag",
                     "打开浏览器", "打开Chrome", "打开谷歌浏览器", "打开Edge", "打开B站"):
            for correction in (True, False):
                self.assertEqual(parse_app_request(text, correction=correction), {}, text)
