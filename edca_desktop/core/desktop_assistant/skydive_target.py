"""Ground a direct foreground pointer command. UIA owns every clickable result.

Only OCR and the vision locator may suggest coordinates; neither sets a control's
name, role, risk or permission. No data is retained after the command.
"""
from __future__ import annotations

import io
import re

from .skydive_context import capture_error, identity
from .skydive_model import capture_to_png_bytes
from .skydive_planner import screen_rect_bounds
from .skydive_policy import sanitize_vision_candidates
from .skydive_router import _direct_control_match, _in_region, _pointer_label, _UNSAFE_TARGET


def _fail(reason="target_not_found"):
    return None, {"ok": False, "error": reason, "no_input": True}


def _inside(rect, x, y):
    b = screen_rect_bounds(rect)
    return bool(b and b[0] <= x < b[2] and b[1] <= y < b[3])


def _center(r):
    return (r["left"] + r["right"]) // 2, (r["top"] + r["bottom"]) // 2


def _point(s, obs, x, y):
    if not _inside(obs["window_rect"], x, y):
        return
    r = s._send_command(s._session_id, {
        "type": "point_control", "expected_pid": obs["pid"], "x": x, "y": y,
    }, window_hwnd=obs["hwnd"], ttl_ms=2200)
    data = r.get("data") or {}
    c = data.get("control")
    if (r.get("ok") and isinstance(c, dict) and data.get("hwnd") == obs["hwnd"]
            and data.get("pid") == obs["pid"] and data.get("stop_gen") == obs.get("stop_gen")
            and c.get("is_enabled") and _inside(c.get("rect"), x, y)
            and c.get("role") in ("button", "menuitem", "link", "tab", "checkbox",
                                  "edit", "combobox", "textbox", "search")
            and not c.get("is_password") and not c.get("is_sensitive")):
        return dict(c, _landed=(x, y))


def same_target(s, obs, old):
    new = _point(s, obs, *old["_landed"])
    if new and all(old.get(k) == new.get(k) for k in ("name", "role", "rect", "class_name", "risk_level")):
        return new


def resolve_point(s, obs):
    r = s._send_command(s._session_id, {"type": "ping"}, ttl_ms=1000)
    d = r.get("data") or {}
    xy = d.get("cursor")
    if (not r.get("ok") or d.get("foreground_hwnd") != obs["hwnd"] or not isinstance(xy, (tuple,list))
            or len(xy) != 2 or not all(type(i) is int for i in xy)):
        return _fail("reading_pointer_unavailable")
    ctrl = _point(s, obs, *xy)
    if not ctrl or _UNSAFE_TARGET.search(str(ctrl.get("name") or "")):
        return _fail()
    return ctrl, None


def _choose(s, obs, parsed, matches):
    candidates = matches.get("candidates") or []
    if matches.get("matched"):
        return matches["matched"], None
    if not candidates:
        return _fail()
    s._show_numbered_candidates(candidates, parsed, obs)
    return None, {"ok": True, "needs_disambiguation": True, "candidate_count": min(6, len(candidates))}


def _ocr_points(data, label):
    """Only complete OCR words/lines, including space-separated CJK glyphs."""
    if not label:
        return
    names = {"b站": {"哔哩哔哩", "b站", "bilibili"}, "登录": {"登录", "登陆"}}.get(label, {label})
    for row in (data.get("reading_lines") or [])[:200]:
        if not isinstance(row, dict):
            continue
        for word in (row, *(row.get("words") or [])[:80]):
            if (isinstance(word, dict) and screen_rect_bounds(word.get("rect"))
                    and re.sub(r"\s+", "", str(word.get("text") or "")).casefold() in names):
                yield word["rect"]


def _color_reader(data, label):
    """For color-only descriptions, require visible fill in the actual UIA box."""
    hue = {"红色": 0, "橙色": 21, "黄色": 42, "绿色": 85, "青色": 127,
           "蓝色": 157, "紫色": 193, "粉色": 231}.get(label.rstrip("的"))
    if hue is None:
        return None
    from PIL import Image
    png = capture_to_png_bytes(data, max_dim=1080, fast=True)
    if not png:
        return None
    image = Image.open(io.BytesIO(png)).convert("RGB")
    l, t, r, b = screen_rect_bounds(data["rect"])
    def filled(rect):
        box = screen_rect_bounds(rect)
        if not box or not (l <= box[0] < box[2] <= r and t <= box[1] < box[3] <= b):
            return False
        x1, y1, x2, y2 = box
        crop = image.crop((int((x1-l)*image.width/(r-l)), int((y1-t)*image.height/(b-t)),
                           int((x2-l)*image.width/(r-l)), int((y2-t)*image.height/(b-t))))
        if min(crop.size) < 3:
            return False
        patch = crop.resize((12, 8)).convert("HSV")
        return sum(1 for h, sat, val in patch.getdata()
                   if sat >= 78 and val >= 76 and min(abs(h-hue), 256-abs(h-hue)) <= (16 if hue == 157 else 11)) >= 29
    return filled


def locate_foreground(s, obs, parsed):
    """Called after UIA label lookup misses. Never dispatch an action directly."""
    if (not s._screen_on_request or not s._external_vision_enabled or s._continuous_watch
            or not parsed.target_hint or not obs.get("monitor_rect")):
        return _fail()
    turn = s._check_turn()
    if not turn or turn.native_generation is None:
        return _fail()
    label = _pointer_label(parsed.target_hint)
    if _UNSAFE_TARGET.search(parsed.target_hint):
        return _fail()
    response = s._send_command(s._session_id, {
        "type": "capture_region", "hwnd": obs["hwnd"], "reading_pid": obs["pid"],
        "authorized": True, "rect": obs["window_rect"], "whole_screen": True, "max_dim": 1440,
    }, window_hwnd=obs["hwnd"], ttl_ms=5000)
    if not response.get("ok"):
        return _fail(response.get("error_code") or "reading_capture_failed")
    data = response.get("data") or {}
    error = capture_error(obs, data)
    if error:
        return _fail(error)
    window = obs["window_rect"]
    def find(boxes):
        confirmed, visited = {}, set()
        for box in boxes:
            if not screen_rect_bounds(box):
                continue
            point = _center(box)
            if (point in visited or not _inside(window, *point) or not _inside(data["rect"], *point)
                    or not _in_region({"rect": box}, window, parsed.direction)):
                continue
            if len(visited) >= 6:
                return _fail()
            visited.add(point)
            ctrl = _point(s, obs, *point)
            if not ctrl or ctrl.get("risk_level") != "safe":
                continue
            if parsed.meta.get("exact_only") and re.sub(r"\s+", "", ctrl["name"]).casefold() != label:
                continue
            if color and color(ctrl["rect"]):
                ctrl["color"] = label.rstrip("的")
            confirmed[screen_rect_bounds(ctrl["rect"])] = ctrl
        matches = _direct_control_match(list(confirmed.values()), parsed.target_hint,
                                        parsed.direction, parsed.role_hint, window)
        if matches.get("candidates"):
            return _choose(s, obs, parsed, matches)
        return None

    try:
        color = _color_reader(data, label)
    except (OSError, ValueError, TypeError, ImportError):
        return _fail("reading_capture_failed")
    if color:
        boxes = [c["rect"] for c in obs.get("controls", []) if c.get("role") == "button"
                 and c.get("is_enabled") and c.get("risk_level") == "safe" and color(c["rect"])]
    else:
        boxes = _ocr_points(data, label)
    local = find(boxes)
    if local:
        return local
    # Unaddressed voice may only use the explicitly enabled automatic screen
    # session, and only for unambiguous control descriptions, never free text.
    live = s._live
    if (parsed.meta.get("exact_only") or parsed.meta.get("position_only")
            or not turn.model_allowed and (not live or not live._enabled())
            or not s._model_client.supports_vision()):
        return _fail()
    with s._model_dispatch:
        current, err = s._observe(limit=0)
        if not current or identity(current) != identity(obs):
            return _fail(err if not current else "foreground_window_changed")
        if not turn.model_allowed and (s._live is not live or not live._enabled()):
            return _fail()
        s._note_model_request(pointer_lookup=True)
        # No OCR text, hidden controls, desktop history or conversation.
        req = dict(target_hint=parsed.target_hint, direction=parsed.direction, role_hint=parsed.role_hint,
                   capture={k: data[k] for k in ("rect", "image_bmp_base64") if k in data})
        try:
            locator = s._external_vision_fn or s._model_client.locate_vision_target
            raw = locator(req)
            found = sanitize_vision_candidates(raw)
        except Exception:
            return _fail("model_call_failed")
        current, err = s._observe(limit=0)
        if not current or identity(current) != identity(obs):
            return _fail(err if not current else "foreground_window_changed")
        return find(c["rect"] for c in found) or _fail()
