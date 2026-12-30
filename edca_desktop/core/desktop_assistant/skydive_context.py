"""Optional foreground page prefetch. No microphone, control actions or persistent history."""
from __future__ import annotations

import hashlib
import re
import threading
import time

from .skydive_model import capture_to_png_bytes
from .skydive_planner import screen_rect_bounds
from .skydive_reading import build_reading_system_prompt


def identity(obs):
    return tuple(obs.get(k) for k in ("hwnd", "pid", "app_name", "window_class",
                 "window_title", "window_rect", "monitor_rect", "dpi"))


def scene_key(sid, obs, area, png):
    h = hashlib.sha256(repr((sid, identity(obs), area)).encode("utf8"))
    h.update(png)
    return h.hexdigest()


def capture_error(obs, data):
    if data.get("hwnd") != obs.get("hwnd"):
        return "reading_frame_changed"
    screen, area = screen_rect_bounds(obs.get("monitor_rect")), screen_rect_bounds(data.get("rect"))
    if not area or not screen:
        return "reading_frame_changed"
    if data.get("reading_window_only") is True:
        win = screen_rect_bounds(obs.get("window_rect"))
        if not win or any(not (b[0] <= area[0] < area[2] <= b[2] and b[1] <= area[1] < area[3] <= b[3])
                          for b in (win, screen)):
            return "reading_frame_changed"
    elif area != screen:
        return "reading_frame_changed"
    if data.get("reading_ocr_unavailable"):
        return "reading_ocr_unavailable"
    for row in data.get("reading_lines") or []:
        if not isinstance(row, dict) or row.get("blocked") or re.search(
                r"(?i)验证码|私钥|密钥|口令|密码|api[-_ ]?key\s*[:=]|bearer\s+\S+|sk-[\w-]{16,}|-----begin .*private", str(row.get("text") or "")):
            return "sensitive_control_forbidden"
    return ""


def _difference(a, b):
    if not a or not b or len(a) != 96 or len(b) != 96:
        return 96
    return sum(x != y for x, y in zip(a, b))


class ScreenContext:
    """One owner per enabled desktop session. Every upload is checked again after capture."""
    def __init__(self, session):
        self.s = session
        self.sid = session._session_id
        self.done = threading.Event()
        self.sending = threading.Event()
        self.state = "tracking"
        self.key = ""
        self.page = None
        self.since = self.next_sample = self.next_send = self.defer = 0.0
        self.base = self.candidate = None
        self.sent = self.reused = self.samples = 0
        self.reason = ""

    def stats(self):
        return dict(sent=self.sent, reused=self.reused, samples=self.samples, reason=self.reason)

    def remember(self, obs, key, result):
        if self.done.is_set():
            return
        self.page, self.key = identity(obs), key
        self.state, self.reason = "ready", ""
        self.next_sample = time.monotonic() + 2.8
        if result.get("reused_screen"):
            self.reused += 1
        else:
            self.base = None
            self.next_send = time.monotonic() + 12

    def start(self):
        threading.Thread(target=self._run, name="edca-page-context", daemon=True).start()

    def _forget(self):
        self.key = ""
        forget = getattr(self.s._model_client, "forget_screen", None)
        if callable(forget):
            forget()

    def yield_to_user(self):
        self.defer = time.monotonic() + 3
        if self.sending.is_set():
            self.s._interrupt_model()

    def stop(self):
        self.done.set()
        self.yield_to_user()
        self._forget()
        self.state = "paused"

    def _enabled(self):
        s = self.s
        return (not self.done.is_set() and s._active and s._live is self and s._session_id == self.sid
                and s._context_enabled and s._screen_on_request and s._external_vision_enabled
                and not s._stop_event.is_set() and s._client.running and s._model_client.config.provider == "codex"
                and s._allow_screen_context())

    def _idle(self):
        s = self.s
        if (s._busy_turn or s.policy.has_pending() or s._disambiguation_candidates
                or time.monotonic() < self.defer or time.perf_counter() - s._last_manual_input < 1.1):
            return False
        voice = s._voice.activity() if hasattr(type(s._voice), "activity") else s._voice.status()
        return not (voice.get("decoding") or voice.get("mode") in ("listening", "recording", "ptt", "ptt_holding"))

    def _obs(self):
        obs, _ = self.s._observe(limit=0)
        if (not obs or not obs.get("pid") or not obs.get("hwnd") or not obs.get("monitor_rect")
                or not self.s.policy.check_reading_allowed(obs, cross_app=True)[0]
                or str(obs.get("app_name", "")).lower() in ("edca.exe", "edca-skydive-executor.exe")
                or re.search(r"(?i)\bEDCA\b|隐私浏览|无痕模式|inprivate|incognito|private browsing", obs.get("window_title") or "")):
            return None
        return obs

    def _capture(self, obs, preview):
        if self.done.is_set():
            return {"ok": False, "error_code": "observer_stopped"}
        return self.s._client.send_command(self.sid, {
            "type": "capture_region", "authorized": True, "whole_screen": True, "preview_only": preview,
            "hwnd": obs["hwnd"], "reading_pid": obs["pid"], "rect": obs["window_rect"],
            "max_dim": 208 if preview else 1440,
        }, window_hwnd=obs["hwnd"], expected_stop_gen=obs.get("stop_gen"), ttl_ms=5000)

    def _run(self):
        while not self.done.wait(.55):
            try:
                self.tick(time.monotonic())
            except Exception:
                self.state, self.reason = "error", "screen_check_failed"
                if self.done.wait(3):
                    break

    def _capture_failed(self, reason, now):
        # Typing, scrolling and task switching can invalidate an in-flight
        # frame. Drop that frame and let a fresh observation settle.
        if reason in ("stale_stop_generation", "foreground_window_changed", "reading_frame_changed"):
            self.state, self.reason, self.next_sample = "tracking", "", now + 1.1
        else:
            self.state, self.reason, self.next_sample = "protected", reason, now + 6

    def tick(self, now):
        if not self._enabled():
            if self.key:
                self._forget()
            self.page, self.state = None, "paused"
            return
        if self.s._busy_turn is not None:
            return
        obs = self._obs()
        if not obs:
            if self.key:
                self._forget()
            self.page, self.state = None, "protected"
            return
        page = identity(obs)
        if page != self.page:
            if self.key:
                self._forget()
            self.page, self.since, self.next_sample = page, now, now + 1.1
            self.state, self.base, self.candidate, self.reason = "tracking", None, None, ""
            return
        if now < self.next_sample or now < self.next_send or now - self.since < 1.05:
            return
        if self.done.is_set() or not self._idle():
            return
        self.next_sample = now + 2.8
        small = self._capture(obs, True)
        tiles = (small.get("data") or {}).get("tile_hashes")
        if not small.get("ok") or not isinstance(tiles, list) or len(tiles) != 96:
            self._capture_failed(small.get("error_code") or "preview_failed", now)
            return
        self.samples += 1
        if _difference(tiles, self.base) < 28:
            self.candidate = None
            if self.key and self.state == "tracking":
                self.state, self.reason = "ready", ""
            return
        if self.base and _difference(tiles, self.candidate) > 7:
            self.candidate = tiles
            return
        if not self._enabled() or not self._idle():
            return
        response = self._capture(obs, False)
        data = response.get("data") or {}
        err = capture_error(obs, data) if response.get("ok") else response.get("error_code") or "capture_failed"
        if err:
            self._capture_failed(err, now)
            return
        png = capture_to_png_bytes(data, max_dim=1440, fast=True)
        if not png:
            self.state, self.reason = "error", "reading_capture_failed"
            return
        key = scene_key(self.sid, obs, data["rect"], png)
        if self.key == key:
            self.base, self.state, self.reason = tiles, "ready", ""
            return
        if not self.s._model_dispatch.acquire(blocking=False):
            return
        try:
            current = self._obs()
            if (not current or identity(current) != page or current.get("stop_gen") != obs.get("stop_gen")
                    or not self._enabled() or not self._idle()):
                return
            self.sending.set()
            if self.done.is_set() or not self._idle():
                return
            self.state, self.reason = "sending", ""
            self.sent += 1
            self.next_send = now + 12
            self.base, self.candidate = tiles, None
            result = self.s._model_client.complete_prompt(
                '只预读这张当前画面，供稍后提问。不要操作、描述或转录，只返回 {"box":null}。',
                system_prompt=build_reading_system_prompt(), image_png_bytes=png, screen_key=key,
                timeout_sec=18, max_tokens=28)
            if not self._enabled():
                return
            if result.get("ok") and result.get("used_vision"):
                self.key, self.state = key, "ready"
            else:
                self.key, self.state, self.reason = "", "error", "prefetch_interrupted" if result.get("interrupted") else "prefetch_failed"
        finally:
            self.sending.clear()
            self.s._model_dispatch.release()
