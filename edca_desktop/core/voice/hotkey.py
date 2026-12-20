"""Windows global hotkey listener (independent of WebView/browser visibility)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading
from typing import Callable, Optional, Tuple

_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012

_HOTKEY_ID = 0xEDCA


def parse_hotkey(spec: str) -> Optional[Tuple[int, int]]:
    """Parse strings like 'Ctrl+Alt+V' into (modifiers, vk_code)."""
    if not spec or not spec.strip():
        return None
    parts = [p.strip().upper() for p in spec.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return None
    mods = _MOD_NOREPEAT
    key = parts[-1]
    for m in parts[:-1]:
        if m in ("CTRL", "CONTROL"):
            mods |= _MOD_CONTROL
        elif m == "ALT":
            mods |= _MOD_ALT
        elif m == "SHIFT":
            mods |= _MOD_SHIFT
        elif m in ("WIN", "META", "SUPER"):
            mods |= _MOD_WIN
        else:
            return None
    if len(key) == 1 and ("A" <= key <= "Z" or "0" <= key <= "9"):
        vk = ord(key)
    elif key.startswith("F") and key[1:].isdigit():
        num = int(key[1:])
        if 1 <= num <= 12:
            vk = 0x6F + num
        else:
            return None
    elif key == "SPACE":
        vk = 0x20
    else:
        return None
    return (mods, vk)


class GlobalHotkeyListener:
    def __init__(self, on_trigger: Callable[[], None]) -> None:
        self._on_trigger = on_trigger
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._current_spec = ""
        self._active = False
        self._last_error: Optional[str] = None
        self._lock = threading.Lock()

    def status(self) -> dict:
        with self._lock:
            return {
                "active": self._active,
                "hotkey": self._current_spec,
                "error": self._last_error,
            }

    def start(self, spec: str) -> bool:
        self.stop()
        if os.name != "nt":
            with self._lock:
                self._last_error = "非 Windows 环境不支持 Win32 全局热键。"
            return False
        parsed = parse_hotkey(spec)
        if parsed is None:
            with self._lock:
                self._last_error = f"无法解析快捷键：{spec}"
            return False
        mods, vk = parsed
        ready = threading.Event()
        result = {"ok": False}

        def _loop() -> None:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            tid = kernel32.GetCurrentThreadId()
            with self._lock:
                self._thread_id = tid
                self._current_spec = spec
            if not user32.RegisterHotKey(None, _HOTKEY_ID, mods, vk):
                with self._lock:
                    self._active = False
                    self._last_error = f"快捷键 {spec} 注册失败（可能已被其他程序占用）。"
                ready.set()
                return
            with self._lock:
                self._active = True
                self._last_error = None
            result["ok"] = True
            ready.set()
            try:
                msg = wt.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                        try:
                            self._on_trigger()
                        except Exception:
                            pass
            finally:
                user32.UnregisterHotKey(None, _HOTKEY_ID)
                with self._lock:
                    self._active = False
                    self._thread_id = None

        t = threading.Thread(target=_loop, daemon=True, name="edca-voice-hotkey")
        self._thread = t
        t.start()
        ready.wait(timeout=2.0)
        return result["ok"]

    def stop(self) -> None:
        with self._lock:
            tid = self._thread_id
        if tid and os.name == "nt":
            try:
                ctypes.windll.user32.PostThreadMessageW(int(tid), _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
