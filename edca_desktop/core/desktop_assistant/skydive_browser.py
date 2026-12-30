"""Fixed browser destinations and commands. No shell, raw URLs or network clients."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, Optional, Tuple
from urllib.parse import quote

from .skydive_dialogue import contains_sensitive


_BROWSERS = {
    "edge": ("Edge", "Microsoft/Edge/Application/msedge.exe"),
    "chrome": ("Chrome", "Google/Chrome/Application/chrome.exe"),
    "firefox": ("Firefox", "Mozilla Firefox/firefox.exe"),
}

_BILI = r"(?:[bＢ]\s*站|哔\s*站|哔\s*哩\s*哔\s*哩|bili\s*bili)"
_OPEN = r"(?:打开一下|打开|点开|开启|进入|开一下)"
_NEXT = r"(?:(?:然后|接着|接下来|再)\s*[，,]?\s*)?(?:请你?|麻烦你?)?\s*(?:帮我|给我|帮忙)?\s*"
_SEARCH = r"(?:搜索(?:一下)?|搜(?:一下|下)?)\s*[：:]?\s*"
_BILI_HOME = re.compile(rf"{_NEXT}(?:{_OPEN}|去|上)\s*{_BILI}(?:的?(?:首页|网站|官网))?吧?", re.I)
_BILI_SEARCH = re.compile(
    rf"{_NEXT}(?:(?:在|去|到|上)\s*{_BILI}(?:里|上)?|{_OPEN}\s*{_BILI}\s*[，,]?\s*(?:然后|再|并)?)"
    rf"\s*{_SEARCH}(?P<query>.*)", re.I,
)
_CORRECT_SITE = re.compile(
    rf"(?:不对[，,]?|不是[，,])?\s*(?:我说的?是?|我是说|是|就是|我要的?是)\s*{_BILI}[啊呀]?"
    rf"|{_BILI}", re.I,
)
_NEXT_SEARCH = re.compile(rf"{_NEXT}(?:{_SEARCH}|(?:换成|改成|改搜)\s*)(?P<query>.*)")
_UNSAFE_QUERY = re.compile(
    r"[，,。；;！!？?]|://|www\.|(?:javascript|data|file|mailto|about|https?):|(?:^|\s)--"
    r"|然后|之后|接下来|接着|顺便|同时|并且|(?:并|再|后)(?:点|开|关|打开|下载|上传|搜|播放|登录|收藏)"
    r"|不要|先别|不用|算了|别搜|取消|停止|别动|删除|提交|发送|支付|付款|下单|转账"
    r"|什么|怎么|如何|为啥|是否|是不是|能不能|会不会|有没有|可不可以|(?:吗|呢|好不好|行不行|可以不)$"
    r"|^(?:框|栏|按钮|区域)|^(?:啥|一下|下|停)$", re.I,
)


def _valid_query(query: str) -> bool:
    return (0 < len(query) <= 120 and query.isprintable() and query == query.strip()
            and not _UNSAFE_QUERY.search(query) and not contains_sensitive(query))


def browser_destination(site: str, query: str) -> Optional[str]:
    """Build exactly one argument. Never interpolate a host, path or browser flag."""
    if not site and not query:
        return "about:blank"
    if site != "bilibili":
        return None
    if not query:
        return "https://www.bilibili.com/"
    if not _valid_query(query):
        return None
    return "https://search.bilibili.com/all?keyword=" + quote(query, safe="")


def parse_site_command(text: str) -> Optional[Tuple[str, str]]:
    """Only complete, explicit requests can launch a website without context."""
    command = text.strip().rstrip("。！!").strip()
    if _BILI_HOME.fullmatch(command):
        return "bilibili", ""
    match = _BILI_SEARCH.fullmatch(command)
    if match and _valid_query(match["query"]):
        return "bilibili", match["query"]
    return None


def resolve_browser_followup(text: str, prior_site: str, *, searched: bool = False) -> str:
    """Expand an explicit correction or search only within a live browser context."""
    if prior_site not in ("browser", "pending", "bilibili"):
        return ""
    command = text.strip().rstrip("。！!").strip()
    if _CORRECT_SITE.fullmatch(command):
        return "打开B站"
    if prior_site == "bilibili":
        match = _NEXT_SEARCH.fullmatch(command)
        if not searched and re.match(rf"{_NEXT}(?:换成|改成)", command):
            return ""
        if match and _valid_query(match["query"]):
            return "在B站搜索" + match["query"]
    return ""


def _default_browser() -> str:
    try:
        import winreg
        key = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            prog = winreg.QueryValueEx(handle, "ProgId")[0].lower()
        for name, prefix in (("edge", "msedgehtm"), ("chrome", "chromehtml"), ("firefox", "firefoxurl")):
            if prog.startswith(prefix):
                return name
    except (ImportError, OSError, AttributeError):
        pass
    return ""


def resolve_browser(requested: str, allowed_apps: Iterable[str]) -> Tuple[Optional[Path], str]:
    """Never run registry command strings, PATH results or speech as arguments."""
    preferred = requested or _default_browser()
    choices = [preferred] if preferred else list(_BROWSERS)
    roots = [os.environ.get(k) for k in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")]
    for name in choices:
        if name not in _BROWSERS:
            continue
        label, relative = _BROWSERS[name]
        if Path(relative).name not in allowed_apps:
            if preferred:
                return None, "browser_not_allowed"
            continue
        for root in roots:
            if root and Path(root).is_absolute():
                app = Path(root) / relative
                if app.is_file():
                    return app, label
    return None, "browser_not_found"
