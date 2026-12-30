"""One presentation capability for local speech and bounded model proposals.

A proposal changes EDCA's own overlay. It has no input, clipboard, screenshot,
application selection, text injection or command execution operations.
"""
from __future__ import annotations

import hashlib
import json
import re
import time

from .models import DEFAULT_CARD_STYLE, DEFAULT_BAR_STYLE, normalize_overlay_style
from .skydive_planner import screen_rect_bounds
from .skydive_style import reading_adjustment


_DIRECTIONS = ("left", "right", "up", "down", "top_left", "top_right", "bottom_left", "bottom_right",
               "top", "bottom", "center_left", "center_right", "center", "avoid")
# One schema drives both the provider and local validation. The caller chooses
# the target and the current card, never a model-generated ID or screen label.
_FIELDS = {
    "action": {"type":"string", "enum":["apply", "clarify"]},
    "size": {"type":"integer", "minimum":0, "maximum":36},
    "delta": {"type":"integer", "minimum":-24, "maximum":24},
    "color": {"type":"string"},
    "weight": {"type":"string", "enum":["", "regular", "bold"]},
    "move": {"type":"string", "enum":["", *_DIRECTIONS]},
    "pixels": {"type":"integer", "minimum":0, "maximum":2000},
}
STYLE_SCHEMA = {"type":"object", "properties":_FIELDS,
                "required":list(_FIELDS), "additionalProperties":False}
SYSTEM = (
    "将用户关于龙龙回答卡外观的要求转换成一组可同时生效的属性。只输出一个 JSON 对象，不调用任何工具。"
    "可用 action 为 apply 或 clarify。绝对字号 size 为 12 到 36，或用相对字号 delta，二者只用一个。"
    "color 取 #RRGGBB，weight 为 regular 或 bold。move 支持四角 top_left、top_right、bottom_left、bottom_right，"
    "居中 center，贴边 top、bottom、center_left、center_right，避开圈出目标 avoid，或 left、right、up、down 加移动距离 pixels。未要求的数值取 0，字符串取空串。"
    "可根据阅读困难、配色喜好、遮挡等自然描述组合调整。不要改变与要求无关的属性。"
    "如果用户在提问、否定、引用，要求操作第三方软件、输入文字，或者目标和功能不明，返回 clarify 并清空更改。"
    "只返回 action,size,delta,color,weight,move,pixels 这七个字段。"
)


def proposal(text):
    if not isinstance(text, str) or len(text) > 1024:
        return {}
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict) or raw.keys() != _FIELDS.keys() or raw["action"] != "apply":
        return {}
    for key, spec in _FIELDS.items():
        value = raw[key]
        if spec["type"] == "integer":
            if type(value) is not int or not spec["minimum"] <= value <= spec["maximum"]:
                return {}
        elif not isinstance(value, str) or ("enum" in spec and value not in spec["enum"]):
            return {}
    if (raw["size"] and (raw["size"] < 12 or raw["delta"])
            or raw["pixels"] and raw["move"] not in ("left","right","up","down")):
        return {}
    change = {}
    if raw["size"]:
        change["font_size"] = raw["size"]
    if raw["delta"]:
        change["font_delta"] = raw["delta"]
    if raw["weight"]:
        change["bold"] = raw["weight"] == "bold"
    if raw["color"]:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", raw["color"]):
            return {}
        change["text_color"] = raw["color"].upper()
    if raw["move"]:
        change["motion"] = dict(direction=raw["move"], pixels=raw["pixels"])
    return change


def _corner(paper):
    """Pick the most distant corner from the marked region without another capture."""
    area = screen_rect_bounds(getattr(paper, "wr", None))
    mark = screen_rect_bounds(getattr(paper, "shown", None))
    if not area or not mark:
        return None
    x = "left" if mark[0]+mark[2] > area[0]+area[2] else "right"
    y = "top" if mark[1]+mark[3] > area[1]+area[3] else "bottom"
    return y + "_" + x


def _normalize(before, change, defaults):
    result = dict(defaults if change.get("reset") else before)
    if change.keys() - {"reset", "font_size", "text_color", "bold", "motion", "font_delta", "target"}:
        return None
    if "font_delta" in change:
        delta = change["font_delta"]
        if type(delta) is not int or abs(delta)>24 or "font_size" in change:
            return None
        result["font_size"] = min(36,max(12,result["font_size"]+delta))
    result.update((key, change[key]) for key in defaults if key in change)
    return normalize_overlay_style(result)


def sync_styles(s, card_style, bar_style):
    """Called under the session lock for settings changes and executor startup."""
    card = normalize_overlay_style(card_style)
    bar = normalize_overlay_style(bar_style)
    if not card or not bar:
        return {"ok":False,"error":"invalid_overlay_style"}
    for name, value in (("card",card),("input_bar",bar)):
        attr = "_card_style" if name == "card" else "_bar_style"
        if getattr(s,attr) == value:
            continue
        if s._active and s._client.running:
            r = s._client.send_command(s._session_id,{"type":"overlay_style","target":name,**value},ttl_ms=1800)
            if not r.get("ok"):
                return {"ok":False,"error":r.get("error_code") or "style_update_failed"}
        setattr(s,attr,value)
        s._style_revision += 1
    return {"ok":True}


def apply_style(s, changes, trace, started, *, local=True, error=""):
    """Apply in place, including while an answer is still streaming."""
    with s._lock:
        s._check_turn()
        result = {"ok": False, "error": error} if error else _apply_locked(s, changes)
        ok = bool(result.get("ok"))
        trace.result = "ok" if ok else "blocked"
        trace.blocked_reason = "" if ok else result.get("error") or "style_update_failed"
        trace.step_count = int(ok)
        if ok:
            where = "输入条" if result["target"] == "input_bar" else "回答框"
            label = f'{where} · {result["style"]["font_size"]} 号'
            if result.get("saved") is False:
                label += " · 仅本次生效"
        else:
            label = {
                "no_movable_card":"当前没有可移动的回答框",
                "no_marked_target":"当前没有圈出的目标，可以直接说“移到右下角”",
                "confirmation_active":"请先处理待确认操作",
                "style_unclear":"请说想调整的颜色、大小或位置",
                "style_stale":"回答框已变化，已取消调整",
            }.get(trace.blocked_reason, "样式调整未完成")
        if not s._busy_turn or not local:
            s._update_ball(visible=True, state="continuous" if s._continuous_voice else "idle",
                           transcript="", action_label=label, compact_idle=False)
        trace.stage_timings_ms["style_ms"] = (time.perf_counter()-started)*1000
        if local:
            if trace.source == "voice":
                s._voice_filter["local"] += 1
            trace.stage_timings_ms["total_ms"] = trace.stage_timings_ms["style_ms"]
            s.policy.record_trace(trace)
        return dict(result,kind="overlay_style",no_input=True,trace_id=trace.trace_id)


def _apply_locked(s, changes):
    target = changes.get("target", "card")
    if not changes or target not in ("card", "input_bar"):
        return {"ok":False,"error":"style_unclear"}
    bar = target == "input_bar"
    card = s._active_card or {}
    cid = card.get("card_id")
    if card.get("confirm_action_id") or s.policy.get_pending_cards():
        return {"ok":False,"error":"confirmation_active"}
    field = "bar_style" if bar else "card_style"
    before = getattr(s,"_"+field)
    style = _normalize(before, changes, DEFAULT_BAR_STYLE if bar else DEFAULT_CARD_STYLE)
    if not style:
        return {"ok":False,"error":"style_unclear"}
    cmd = dict(type="overlay_style",target=target,**style)
    if cid and not bar:
        cmd["card_id"] = cid
    move = changes.get("motion")
    if move:
        if not bar and not cid:
            return {"ok":False,"error":"no_movable_card"}
        direction, pixels = move.get("direction"), move.get("pixels",0)
        if direction == "avoid":
            direction = _corner(s._paper) if getattr(s._paper,"card_id",None) == cid and not bar else None
            if not direction:
                return {"ok":False,"error":"no_marked_target"}
        if direction not in _DIRECTIONS or type(pixels) is not int or not 0 <= pixels <= 2000:
            return {"ok":False,"error":"style_unclear"}
        cmd.update(direction=direction,pixels=pixels)
    response = s._client.send_command(s._session_id, cmd, ttl_ms=2200)
    data = response.get("data") or {}
    rendered = data.get(field) or {}
    if (not response.get("ok") or not isinstance(rendered,dict)
            or normalize_overlay_style({k: rendered.get(k) for k in style}) != style):
        return {"ok":False,"error":response.get("error_code") or "style_update_failed"}
    setattr(s,"_"+field,style)
    s._style_revision += 1
    s._style_followup = (target, cid or "", time.perf_counter()+20)
    rect = data.get("bar_rect" if bar else "card_rect")
    if not bar and cid:
        s._moved_card = (cid,time.perf_counter()+20)
        if screen_rect_bounds(rect):
            card["card_rect"] = rect
            if move:
                pos = {"x":rect["left"],"y":rect["top"]}
                if cid.startswith("note_"):
                    card["position"] = pos
                else:
                    s._card_position = pos
    saved = None
    if before != style and s._on_config_patch is not None:
        try:
            ack = s._on_config_patch({"desktop_assistant_"+field:dict(style)})
            saved = not isinstance(ack,dict) or bool(ack.get("ok"))
        except Exception:
            saved = False
    return {"ok": True,"target": target,"style": dict(style),"saved": saved,"card_rect": rect if not bar else None,
            "bar_rect": rect if bar else None}


def prepare_style(s, utterance, *, bar, card_id):
    """Under the session lock, only after an explicit request for overlay styling."""
    target = "input_bar" if bar else "card"
    quick = reading_adjustment(utterance, has_card=bool(card_id))
    if quick:
        return "overlay_style", {**quick, "target":target}
    # Same prompt, target and starting values must match. Do not retain the
    # utterance, card ID, screen, or a copy of the conversation in the cache.
    prompt = json.dumps({
        "request": utterance, "target": target,
        "current": s._bar_style if bar else s._card_style,
        "has_card": bool(card_id), "has_mark": bool(getattr(s._paper,"shown",None)),
    }, ensure_ascii=False, sort_keys=True)
    key = hashlib.sha256(prompt.encode("utf-8")).digest()
    if key in s._style_cache:
        return "overlay_style", dict(s._style_cache[key])
    if s._busy_turn or not s._model_client.supports_active_llm():
        return "overlay_style", {}
    return "plan_style", {"id":card_id, "version":s._style_revision, "target":target,
                          "prompt":prompt, "key":key}


def plan_style(s, parsed, trace, started):
    """Interpret a new phrasing once. Validate the whole reply before any UI change."""
    with s._model_dispatch:
        s._check_turn()
        req = parsed.meta
        result = s._complete_prompt(
            req["prompt"],
            system_prompt=SYSTEM, output_schema=STYLE_SCHEMA, on_delta=lambda _: None,
            max_tokens=200, timeout_sec=18)
        s._check_turn()
        change = proposal(result.get("text")) if result.get("ok") else {}
        with s._lock:
            s._check_turn()
            if (req["version"] != s._style_revision
                    or req["id"] != str((s._active_card or {}).get("card_id") or "")):
                return apply_style(s, {}, trace, started, local=False, error="style_stale")
            if change:
                change["target"] = req["target"]
            result = apply_style(s, change, trace, started, local=False)
            if result.get("ok") and "motion" not in change:
                if len(s._style_cache) >= 16:
                    s._style_cache.pop(next(iter(s._style_cache)))
                s._style_cache[req["key"]] = dict(change)
            return result
