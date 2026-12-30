"""Parse local app intents, without looking at the desktop or starting a process."""
from __future__ import annotations

import re
import unicodedata


# Exact names only, inside a complete command. These are never executable paths.
# Less distinctive Paraformer transcriptions may only find a running window.
_WEAK_GEMINI = {"germany", "germanic", "gera"}
_NAMES = {
    "gemini": ("Gemini", {"gemini", "gymany", "gmini", "germini", "germinic",
                          "gerine", "gerina", "吉米尼", "杰米尼", "杰米奈", "杰米妮"} | _WEAK_GEMINI),
    "weixin": ("微信", {"微信", "weixin", "wechat"}),
    "qq": ("QQ", {"qq", "腾讯qq"}),
    "notepad": ("记事本", {"记事本", "notepad"}),
    "msedge": ("Edge", {"edge", "微软edge", "microsoftedge", "edge浏览器", "微软edge浏览器"}),
    "chrome": ("Chrome", {"chrome", "googlechrome", "chrome浏览器", "谷歌浏览器"}),
    "winword": ("Word", {"word", "微软word", "microsoftword"}),
    "excel": ("Excel", {"excel", "微软excel", "microsoftexcel"}),
    "powerpnt": ("PowerPoint", {"powerpoint", "ppt", "microsoftpowerpoint"}),
    "code": ("VS Code", {"vscode", "visualstudiocode"}),
    "chatgpt": ("ChatGPT", {"chatgpt"}),
    "codex": ("Codex", {"codex"}),
}
_APPS = {alias: app for app, (_, names) in _NAMES.items() for alias in names}
for _alias in _NAMES["gemini"][1]:
    _APPS["谷歌" + _alias] = _APPS["google" + _alias] = "gemini"

_ALIASES = "|".join(map(re.escape, sorted(_APPS, key=len, reverse=True)))
_NAME = rf"(?P<name>{_ALIASES})"
_BOTTOM = r"(?:屏幕|桌面)?(?:最底下|底下|底部|下方|下面)"
_BAR = rf"(?:{_BOTTOM}的?)?任务栏(?:里面|上面|里|内|上|中)?"
_PLACE = rf"(?:{_BAR}|{_BOTTOM})"
_TARGET = (
    rf"(?:(?:我)?(?:电脑|桌面)上的?)?(?P<place>(?:在|从)?{_PLACE}的?)?"
    rf"(?:那个)?{_NAME}(?:应用|客户端|软件|窗口|图标)?"
)
_TAIL = (
    rf"(?P<tail>,?(?:就?是)?(?:{_PLACE}的?那个|(?:它|这个软件)?(?:已经)?在{_PLACE}"
    r"(?:已经)?(?:开启|打开|启动|运行|开着|运行着)?了?))?"
)
_POLITE = r"(?:请你?|麻烦你?|我想让你|你)?(?:帮我|给我|帮忙)?"
_OPEN = r"(?:(?:点击)?打开(?:一下)?|点开|开启|启动|开一下)"
_FOCUS = r"(?:切换到|切到|切回|调出|调出来|切出来|唤出|切换至|点击一下|点击|点一下|点)"
_COMMAND = re.compile(
    rf"{_POLITE}(?P<verb>{_OPEN}|{_FOCUS}){_TARGET}{_TAIL}[吧啊呀]?"
)
_RAISE = re.compile(
    rf"{_POLITE}(?:把|将){_TARGET}(?P<verb>{_OPEN}|切出来|调出来|切回来|调到前台|切到前台|显示出来|唤出来)"
    rf"{_TAIL}[吧啊呀]?"
)
_BARE = re.compile(rf"{_TARGET}{_TAIL}[啊呀]?")
# Only strip a negative clause when an explicit positive correction follows it.
_CORRECTION = re.compile(
    rf"^(?:(?:不对|不是(?:打开|点开|切到)?(?:浏览器|这个|那个|它|{_ALIASES})?),?)?"
    r"(?:我说的是要|我说的是|我是说|我要的是|应该是|就是|是),?"
)
_STATE = r"(?:打开|开|开启|运行|启动)"
_QUERY = re.compile(
    rf"(?:请问|帮我看看|帮我看一下|看看)?{_TARGET}(?:现在)?(?:已经)?"
    rf"(?:在{_BAR}(?:吗|么|没有|没)|在不在{_BAR}|是不是在{_BAR}"
    rf"|{_STATE}(?:了|着)?(?:没有|没|吗|么)|(?:有没有|是否|是不是)(?:已经)?{_STATE}(?:了|着)?)"
)
_QUERY_FIRST = re.compile(
    rf"(?:请问|帮我看看|帮我看一下|看看)?(?:{_BAR})?(?:(?:有没有|是否有)|有(?=.*[吗么]$)){_NAME}[吗么]?"
)


def parse_app_request(text: str, *, correction: bool = False) -> dict:
    """Return one closed-set app request, or {}. The caller strips any wake word."""
    if not isinstance(text, str) or not text or len(text) > 160 or "\n" in text or "\r" in text:
        return {}
    command = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold()).rstrip("。.!")
    if correction:
        command = _CORRECTION.sub("", command, count=1)

    question = command.rstrip("?")
    match = _QUERY.fullmatch(question) or _QUERY_FIRST.fullmatch(question)
    query = match is not None
    if not query:
        match = _COMMAND.fullmatch(command) or _RAISE.fullmatch(command)
        if not match and correction:
            match = _BARE.fullmatch(command)
    if not match:
        return {}

    name = match["name"]
    app = _APPS[name]
    parts = match.groupdict()
    opening = bool(re.fullmatch(_OPEN, parts.get("verb") or ""))
    existing = bool(parts.get("place") or parts.get("tail") or not opening)
    # Preserve the existing open_browser route and its browser preference logic.
    if app in {"msedge", "chrome"} and not existing:
        return {}
    return {"app": app, "label": _NAMES[app][0], "query": query,
            "running_only": existing or app != "gemini" or name in _WEAK_GEMINI}


def previous_app_status(text: str, label: str) -> dict:
    """A prior app name can resolve a status question, never a second action."""
    if not label or not re.match(r"^(?:那|那么)?(?:它|他|这个应用|这个软件)", text):
        return {}
    question = re.sub(r"^(?:那么|那)?(?:它|他|这个应用|这个软件)", label, text, count=1)
    request = parse_app_request(question)
    return request if request.get("query") else {}
