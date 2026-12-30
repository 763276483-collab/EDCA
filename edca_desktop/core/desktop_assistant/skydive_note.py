"""Local screen notes. Display a non-activating card without typing into any app."""
from __future__ import annotations

import math
import re
import time
from typing import Optional

from ..privacy import redact_sensitive_text
from .skydive_planner import screen_rect_bounds


_PLACES = {
    "左上角": (0, 0), "上方": (1, 0), "右上角": (2, 0),
    "左边": (0, 1), "中间": (1, 1), "右边": (2, 1),
    "左下角": (0, 2), "下方": (1, 2), "右下角": (2, 2),
}
_ALIASES = {
    "左上": "左上角", "左上方": "左上角", "右上": "右上角", "右上方": "右上角",
    "左下": "左下角", "左下方": "左下角", "右下": "右下角", "右下方": "右下角",
    "顶部": "上方", "正上方": "上方", "底部": "下方", "正下方": "下方",
    "左侧": "左边", "右侧": "右边", "正中间": "中间", "正中央": "中间",
    "中央": "中间", "中心": "中间", "正中": "中间",
}
_PLACE = "|".join(sorted((*_PLACES, *_ALIASES), key=len, reverse=True))
_PREFIX = r"^(?:请你?|麻烦你?)?\s*(?:帮我|给我|帮忙)?\s*(?:在|往|到|向|给)\s*"
_SCREEN = r"(?:(?:我的|当前|这个|电脑)?(?:屏幕|桌面|显示器)(?:上)?(?:的)?)"
_VERB = r"(?:写上|写下|写入|写字|写一行字|写(?=[\s：:])|打字|打上|标注(?:一下|上)?|标上|添加批注|显示|输入(?!框|栏|区|法))"
_NOTE = re.compile(
    rf"{_PREFIX}{_SCREEN}?\s*(?P<place>{_PLACE})\s*[，,]?\s*"
    rf"(?:帮我|给我)?{_VERB}\s*(?P<colon>[：:]?)\s*(?P<body>.*)$", re.S,
)
# A malformed placement request must not fall through to generic dictation.
_PLACEMENT = re.compile(
    rf"{_PREFIX}(?=(?:{_SCREEN}|{_PLACE}))(?P<target>.{{1,64}}?){_VERB}", re.S,
)
_EDITOR = re.compile(r"输入框|文本框|编辑框|搜索框|搜索栏|地址栏|输入栏|输入区|编辑区|记事本|文档")
_QUESTION = re.compile(r"^(?:什么|啥|怎么|如何|是否|能不能|[？?])|(?:吗|呢|行不行|可不可以|好不好)[。！!？?]*$|[？?]$")


def screen_note_prefix(command: str) -> bool:
    """Recognize a placement request without swallowing explicitly named editors."""
    if re.search(r"显示(?:着|的|出来|了|什么|哪|啥|为|有)", command):
        return False
    match = _PLACEMENT.match(command.strip()) if isinstance(command, str) else None
    return bool(match and not _EDITOR.search(match["target"]))


def _valid_text(text: str) -> bool:
    return isinstance(text, str) and 0 < len(text) <= 512 and all(line.isprintable() for line in text.split("\n"))


def parse_screen_note(command: str) -> Optional[dict]:
    if not isinstance(command, str):
        return None
    match = _NOTE.fullmatch(command.strip())
    if not match:
        return None
    place = match["place"]
    text = match["body"].strip()
    if not match["colon"] and _QUESTION.search(text):
        return None
    for left, right in (("“", "”"), ("「", "」"), ('"', '"')):
        if text.startswith(left) and text.endswith(right):
            text = text[1:-1].strip()
            break
    if not _valid_text(text):
        return None
    return {"place": _ALIASES.get(place, place), "text": text}


def _position(area, place, body, scale):
    """Mirror floating_dock::compute_reply_card_rect using physical top-left coordinates."""
    left, top, right, bottom = area
    w, h = right - left, bottom - top
    margin = round(14 * scale)
    logical_width = 620 if "```" in body or len(body) > 220 else 560 if len(body) > 90 else 480
    width = min(w, round(logical_width * scale), max(w - 2 * margin, round(280 * scale)))
    per_line = max(12, int(max(width / scale - 36, 200) / (15.5 * 0.92)))
    lines = sum(max(1, math.ceil(sum(0.56 if c.isascii() else 1 for c in line) / per_line))
                for line in body.split("\n"))
    height = min(h, max(round(128 * scale), min(round((80 + lines * 23.5) * scale), round(h * 0.55))))

    def offset(space, index):
        edge = min(space // 2, margin)
        return (edge, space // 2, space - edge)[index]

    col, row = _PLACES[place]
    x, y = left + offset(w - width, col), top + offset(h - height, row)
    return {"x": x, "y": y}, {"left": x, "top": y, "right": x + width, "bottom": y + height}


def show_screen_note(s, parsed, target_hwnd, trace, started):
    # models imports the router, which imports this module to recognize notes.
    from .models import anon_id
    from .skydive_paper import PaperView
    from .skydive_policy import is_forbidden_app

    def failure(reason):
        return {"ok": False, "no_input": True, "error": reason}

    s._check_turn()
    note = parsed.meta or {}
    place, text = note.get("place"), note.get("text")
    if not isinstance(place, str) or place not in _PLACES or not _valid_text(text) or not text.strip():
        return failure("screen_note_invalid")
    if redact_sensitive_text(text)[1]:
        return failure("sensitive_control_forbidden")
    obs, err = s._observe(limit=0)
    if not obs:
        return failure(err)
    if obs.get("is_elevated"):
        return failure("elevated_window_forbidden")
    if obs.get("blocked_reason") or obs.get("is_sensitive_window") or is_forbidden_app(obs.get("app_name")):
        return failure(obs.get("blocked_reason") or "sensitive_window_forbidden")
    if not obs.get("pid") or not obs.get("hwnd") or (target_hwnd and target_hwnd != obs["hwnd"]):
        return failure("foreground_window_changed")
    window = screen_rect_bounds(obs.get("window_rect"))
    area = screen_rect_bounds(obs.get("monitor_work_rect") or obs.get("window_rect"))
    if not window or not area:
        return failure("reading_not_visible")

    view = PaperView(s, obs, trace, started)
    view.note_only = True
    view.card_id = anon_id("note")
    position, anchor = _position(area, place, text, view.scale)
    card = {"card_id": view.card_id, "title": "屏幕批注", "body": text, "pinned": False,
            "position": position, "anchor_rect": anchor, "copyable": True, "streaming": False}
    with s._lock:
        s._check_turn()
        s._paper = view
    try:
        if not view.current():
            return failure("reading_frame_changed")
        with s._lock:
            s._check_turn()
            if view.closed.is_set() or s._paper is not view:
                return failure("reading_frame_changed")
            reply = s._send_command(view.sid, {"type": "overlay_reply_card", **card}, ttl_ms=2500)
            if not reply.get("ok"):
                return failure(reply.get("error_code") or "reply_card_failed")
            s._active_card = card
        if not view.current():
            return failure("reading_frame_changed")
        with s._lock:
            s._check_turn()
            if view.closed.is_set() or s._paper is not view:
                return failure("reading_frame_changed")
            trace.stage_timings_ms["note_show_ms"] = max(0, time.perf_counter() - started) * 1000
            view.deadline = float("inf")
            view.watch()
            s._update_ball(visible=True, state="idle", transcript="", action_label="已添加屏幕批注")
            view.done = True
        return {"ok": True, "no_input": True, "annotated": True, "place": place,
                "card_id": view.card_id, "card_rect": (reply.get("data") or {}).get("card_rect") or anchor}
    finally:
        if not view.done:
            view.dismiss()
