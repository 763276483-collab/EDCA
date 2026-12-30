"""Read-only paper questions. Never synthesize input, take focus, or query the pointer."""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, Optional

from .models import anon_id
from .skydive_model import capture_to_png_bytes
from .skydive_planner import screen_rect_bounds
from .skydive_reading import (
    ReadingStream, build_reading_system_prompt, build_reading_user_prompt, local_reading_rect,
)
from .skydive_paper_text import local_paper_match
from .skydive_viewport import select_view
from .skydive_context import capture_error, scene_key
from .skydive_router import taskbar_question
from ..privacy import redact_sensitive_text


def _fingerprint(obs):
    return tuple(obs.get(k) for k in ("hwnd", "pid", "app_name", "window_class", "window_title", "window_rect", "monitor_rect", "dpi", "stop_gen"))


def _failure(reason):
    return {"ok": False, "error": reason, "no_input": True}


def _visible_rect(rect, window):
    a, b = screen_rect_bounds(rect), screen_rect_bounds(window)
    return bool(a and b and b[0] <= a[0] < a[2] <= b[2] and b[1] <= a[1] < a[3] <= b[3])


class PaperView:
    """One visible page, bound to one voice turn. Owns no microphone or desktop hooks."""

    def __init__(self, session, obs, trace, started):
        self.s = session
        self.sid = session._session_id
        self.hwnd = obs["hwnd"]
        self.wr = obs["window_rect"]
        self.note_only = False
        self.whole_screen = False
        self.display = _fingerprint(obs)
        self.trace = trace
        self.started = started
        self.shown = None
        self.anchor = None
        self.card_id = anon_id("paper")
        self.closed = threading.Event()
        self.scale = max(1, float(obs.get("dpi") or 96) / 96)
        self.done = False
        self.deadline = 0.0
        self._watching = False

    def current(self):
        if self.closed.is_set() or self.sid != self.s._session_id or not self.s._active:
            return False
        # Limit 0 reads window identity only. Never sample pixels in the watcher.
        obs, _ = self.s._observe(limit=0)
        return bool(obs and _fingerprint(obs) == self.display
                    and self.s.policy.check_reading_allowed(obs, cross_app=self.whole_screen or self.note_only)[0]
                    and not self.closed.is_set())

    def dismiss(self, *, keep_card=False):
        s = self.s
        with s._lock:
            if self.closed.is_set() or s._paper is not self:
                return
            self.closed.set()
            s._paper = None
            if s._session_id != self.sid or not s._client.running:
                return
            card = s._active_card or {}
            if not keep_card and card.get("card_id") == self.card_id and not card.get("pinned"):
                s._active_card = None
                s._client.send_command(self.sid, {"type": "overlay_clear", "keep_pinned": True}, ttl_ms=1000)
            elif self.shown:
                s._client.send_command(self.sid, {"type": "overlay_annotate", "annotations": []}, ttl_ms=1000)

    def _watch(self):
        while not self.closed.wait(0.35):
            try:
                if self.done and time.monotonic() >= self.deadline:
                    self.dismiss(keep_card=True)
                    return
                if self.current():
                    continue
            except Exception:
                pass
            self.dismiss()
            return

    def watch(self):
        if not self._watching and not self.closed.is_set():
            self._watching = True
            threading.Thread(target=self._watch, name="edca-reading-anchor", daemon=True).start()

    def mark(self, rect, origin):
        if not _visible_rect(rect, self.wr) or not self.current():
            return False
        s = self.s
        gap = round(12 * self.scale)
        x, y = rect["right"] + gap, rect["bottom"] + gap
        if x + 2 * gap >= self.wr["right"]:
            x = max(self.wr["left"], rect["left"] - 3 * gap)
        if y + 2 * gap >= self.wr["bottom"]:
            y = max(self.wr["top"], rect["top"] - 3 * gap)
        annotations = [
            {"kind": "ellipse", "id": "paper_target", "rect": rect, "color": "#16BFA3"},
            {"kind": "virtual_cursor", "id": "paper_pin", "x": x, "y": y, "label": "", "clicking": False},
        ]
        with s._lock:
            if self.closed.is_set() or s._paper is not self:
                return False
            sent = s._send_command(self.sid, {"type": "overlay_annotate", "annotations": annotations},
                                   window_hwnd=self.hwnd, ttl_ms=1800)
            if not sent.get("ok"):
                return False
            self.shown = rect.copy()
            self.anchor = {"left": min(x, rect["left"]), "top": min(y, rect["top"]),
                           "right": max(rect["right"], min(x + gap * 2, self.wr["right"])),
                           "bottom": max(rect["bottom"], min(y + gap * 2, self.wr["bottom"]))}
            self.trace.stage_timings_ms.setdefault(origin + "_mark_ms", (time.perf_counter() - self.started) * 1000)
            self.watch()
        return True

    def write(self, body, meta, streaming=False):
        if not self.current():
            return _failure("reading_frame_changed")
        s = self.s
        with s._lock:
            if self.closed.is_set() or s._paper is not self:
                return _failure("reading_frame_changed")
            result = s._show_model_reply_card(
                redact_sensitive_text(body)[0], obs={"window_rect": self.wr},
                model_label=("看屏讲解" if self.whole_screen else "论文讲解") if self.shown else "阅读提示",
                res_meta=meta, card_id=self.card_id, streaming=streaming, anchor_rect=self.anchor,
                bound_hwnd=self.hwnd,
            )
            if not streaming and result.get("ok"):
                self.done = True
                self.deadline = time.monotonic() + 60
                self.watch()
            return dict(result, annotated=bool(self.shown), target_rect=self.shown)


def read_paper(s, parsed, target_hwnd, trace, started):
    turn = s._check_turn()
    if not turn or not turn.model_allowed:
        return _failure("reading_unavailable")
    question = parsed.raw_text
    taskbar = taskbar_question(question)
    whole = bool(s._screen_on_request and s._external_vision_enabled)
    active = s._model_client.supports_active_llm()
    visual = s._external_vision_enabled and s._model_client.supports_vision() and active
    if (whole or turn.pointed) and not visual:
        return _failure("reading_no_model")
    obs, err = s._observe(limit=0)
    if not obs:
        return _failure(err)
    allowed, reason = s.policy.check_reading_allowed(obs, cross_app=whole)
    if not allowed:
        return _failure(reason)
    if not obs.get("hwnd") or not obs.get("pid") or (target_hwnd and target_hwnd != obs["hwnd"]):
        return _failure("foreground_window_changed")
    wr = obs.get("window_rect")
    if not screen_rect_bounds(wr):
        return _failure("reading_not_visible")
    view = PaperView(s, obs, trace, started)
    view.whole_screen = whole
    pointer = None
    if turn.pointed and visual and (not taskbar or whole):
        # Only the user's explicit reference grants this one position lookup.
        ping = s._send_command(view.sid, {"type": "ping"}, ttl_ms=1000)
        location = ping.get("data") or {}
        xy = location.get("cursor")
        if (not ping.get("ok") or location.get("foreground_hwnd") != view.hwnd
                or not isinstance(xy, (list,tuple)) or len(xy) != 2 or not all(type(v) is int for v in xy)):
            return _failure("reading_pointer_unavailable")
        pointer = tuple(xy)
        trace.stage_timings_ms["point_reference_ms"] = (time.perf_counter()-started)*1000
    with s._lock:
        s._check_turn()
        s._paper = view
    try:
        if taskbar and not whole:
            return view.write("当前只允许查看应用窗口，无法查看任务栏或屏幕边缘。"
                              "如需查看，请在「应用与权限」开启「问时截一张屏幕」。",
                              {"provider": "local_rules"})
        s._update_ball(visible=True, state="processing", transcript="",
                       action_label="正在读取当前屏幕…" if whole else "正在找原文…")
        if not visual:
            # No external vision permission: exact static UIA labels only. No capture.
            response = s._send_command(view.sid, {"type": "observe_uia", "hwnd": view.hwnd,
                                      "max_controls": 128, "reading": True}, ttl_ms=2800)
            local = response.get("data") or {}
            # Only identity-only observations include monitor geometry.
            if not response.get("ok") or _fingerprint(dict(local, monitor_rect=obs.get("monitor_rect"))) != view.display:
                return _failure("reading_frame_changed")
            rect = local_reading_rect(question, local)
            if not rect:
                return _failure("reading_unavailable")
            if not view.mark(rect, "uia"):
                return _failure("reading_frame_changed")
            return view.write("已按原文标题定位。要结合页面讲解，请在「应用与权限」中检查外部视觉，并选择支持图片的模型。",
                              {"provider": "local_rules", "model": "local_uia"})

        if not view.current():
            return _failure("reading_frame_changed")
        prepare = getattr(s._model_client, "prepare_vision_transport", None)
        if not taskbar and callable(prepare) and not re.search("只圈|只标|不用解释|不要解释", question):
            prepare()
        cap = s._send_command(view.sid, {"type": "capture_region", "hwnd": view.hwnd, "rect": wr,
                              "authorized": True, "max_dim": 1440, "reading_pid": obs["pid"], "whole_screen": whole},
                              window_hwnd=view.hwnd, ttl_ms=5000)
        if not cap.get("ok"):
            return _failure(cap.get("error_code") or "reading_capture_failed")
        data = cap.get("data") or {}
        area = data.get("rect")
        if any(row.get("blocked") for row in (data.get("reading_lines") or []) if isinstance(row, dict)):
            return _failure("sensitive_control_forbidden")
        if whole:
            error = capture_error(obs, data)
            if error:
                return _failure(error)
            view.wr = area
        if data.get("hwnd") != view.hwnd or not _visible_rect(area, view.wr) or not view.current():
            return _failure("reading_frame_changed")
        trace.stage_timings_ms["reading_capture_ms"] = (time.perf_counter() - started) * 1000
        if taskbar and data.get("reading_window_only"):
            return view.write("这次只截到了前台窗口，无法确认任务栏或屏幕边缘的内容。"
                              "如果想切换应用，可以直接说「打开」加应用名。",
                              {"provider": "local_rules"})
        if pointer and not (area["left"] <= pointer[0] < area["right"] and area["top"] <= pointer[1] < area["bottom"]):
            return _failure("reading_pointer_outside")
        rect = None if pointer or taskbar else local_paper_match(question, data, area)
        if rect:
            if not view.mark(rect, "ocr"):
                return _failure("reading_frame_changed")
            if re.search(r"只(?:要|需)?(?:圈|标)|不用解释|不必解释|不要解释", question):
                view.done = True
                view.deadline = time.monotonic() + 60
                s._update_ball(visible=True, state="idle", transcript="", action_label="已圈出原文")
                return {"ok": True, "no_input": True, "annotated": True, "target_rect": rect}
        png = capture_to_png_bytes(data, max_dim=1440, fast=True)
        if not png:
            return _failure("reading_capture_failed")
        image_rect = area
        index = None
        mode = "window"
        cache = {}
        if whole:
            live = s._live
            original = png
            key = scene_key(view.sid, obs, area, png) if live else ""
            try:
                png, image_rect, index, mode = select_view(
                    png, area, question, rect, view.display[:-1], None if taskbar else s._screen_index,
                    pointer=pointer)
            except (OSError, TypeError, ValueError):
                return _failure("reading_capture_failed")
            if mode == "unchanged":
                return view.write("和上次提问时相比，这块屏幕的采样画面没有变化。", {"provider": "local_rules"})
            if live and live.key == key:
                png, image_rect, mode = original, area, "screen"
            if live and image_rect == area and live._enabled():
                cache = {"screen_key": key, "reuse_screen": live.key == key}
            if mode == "screen" and data.get("reading_window_only"):
                mode = "window"
            trace.stage_timings_ms["view_" + mode + "_ms"] = (time.perf_counter() - started) * 1000
        parser = ReadingStream(view.wr, image_rect)
        last_push = 0.0
        failed = False

        def consume(new_rect, delta, final=False):
            nonlocal last_push, failed
            if view.closed.is_set() or failed:
                return
            if new_rect and not view.shown:
                if not view.mark(new_rect, "vision"):
                    failed = True
                    return
            if delta and not final and time.monotonic() - last_push >= 0.12:
                last_push = time.monotonic()
                failed = not view.write(parser.body, {"provider": s._model_client.config.provider},
                                        streaming=True).get("ok")

        if not view.current():
            return _failure("reading_frame_changed")
        label = {"screen": "已截取当前屏幕", "changed": "已截取变化区域", "pointer": "已定位指针附近",
                 "target": "已定位局部", "window": "已截取当前窗口"}[mode]
        s._update_ball(visible=True, state="processing", transcript="", action_label=label + " · 正在讲解…")
        prompt = build_reading_user_prompt(question)
        if taskbar:
            prompt += ("\n请根据当前截图辨认用户提及的任务栏或屏幕边缘。"
                       "图标可能只是固定在任务栏上，不能仅凭图标断定应用正在运行。"
                       "看不到目标或无法确定状态时请明确说明，不要声称已打开或切换应用。")
        if pointer:
            x = int(1000 * (pointer[0] - image_rect["left"]) / (image_rect["right"] - image_rect["left"]))
            y = int(1000 * (pointer[1] - image_rect["top"]) / (image_rect["bottom"] - image_rect["top"]))
            prompt += (f"\n用户明确指向了图中千分比坐标 ({x},{y})，原点为左上角。图中不显示系统指针。"
                       "请优先辨认该点处或紧邻该点的完整公式或对象。只框真实内容，点附近不明确时说明原因。")
        if mode == "changed":
            prompt += "\n图中包含新出现的局部和周围内容，只解释当前可见的部分。"
        elif mode == "screen" and re.search("变化|刚才|不同", question):
            prompt += "\n这张图仅代表当前画面，不能确定先前内容，不要猜测。"
        result = s._complete_prompt(
            prompt, system_prompt=build_reading_system_prompt(),
            timeout_sec=60, image_png_bytes=png, max_tokens=640,
            on_delta=lambda chunk: consume(*parser.feed(chunk)),
            **cache,
        )
        s._check_turn()
        if view.closed.is_set() or failed or not view.current():
            return _failure("reading_frame_changed")
        if not result.get("ok"):
            if view.shown:
                return view.write("已在本机圈出原文。模型暂时没有返回讲解，请稍后重试。", {"provider": "local_rules"})
            return _failure("model_call_failed")
        if result.get("used_vision") is False:
            return _failure("reading_no_image")
        if cache and s._live is live:
            live.remember(obs,key,result)
        if result.get("reused_screen"):
            trace.stage_timings_ms["reused_screen_ms"] = (time.perf_counter()-started)*1000
        consume(*parser.finish(result.get("text") or ""), final=True)
        if failed or view.closed.is_set():
            return _failure("reading_frame_changed")
        body = parser.body.strip() or "没能确认你指的内容。请说出图号、公式编号或几字原文。"
        response = view.write(body, result)
        if response.get("ok") and index:
            with s._lock:
                s._check_turn()
                s._screen_index = index
        return response
    finally:
        if not view.done:
            view.dismiss()
