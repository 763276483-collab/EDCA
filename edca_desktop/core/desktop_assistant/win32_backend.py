"""Restricted Windows Win32 execution backend (ctypes stdlib) + SimulatedBackend.

Enforces:
- Per-monitor DPI awareness and multi-monitor negative coordinate handling
- Process start-time + PID + HWND binding & elevation check
- Blacklist for password/payment/terminal/UAC/secure-desktop windows
- Occlusion check (never clicks own overlay or unrelated foreground window)
- Blank edit control verification (never overwrites existing content)
- No Enter / Send / Save / Ctrl+S / destructive chords
- Emergency stop flag checked before every single input chunk
- Physical mouse/keyboard preemption detection distinguished from self-injection
- Zero keystroke logging
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes
from typing import Any, Callable, Dict, List, Optional, Tuple

from .models import MonitorInfo, Rect, TargetWindowBinding, layout_signature

IS_WINDOWS = sys.platform == "win32"

# Sensitive window/class filters (deny-list; never target these windows).
_SENSITIVE_CLASS_KEYWORDS = (
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "windowsterminal",
    "mintty",
    "putty",
    "credential dialog",
    "nativehwndhost",  # often UAC / system dialogs
)
_SENSITIVE_TITLE_KEYWORDS = (
    "powershell",
    "cmd.exe",
    "command prompt",
    "命令提示符",
    "终端",
    "terminal",
    "password",
    "密码",
    "支付",
    "payment",
    "checkout",
    "bank",
    "银行",
    "支付宝",
    "微信支付",
    "user account control",
    "用户帐户控制",
    "administrator",
    "管理员:",
    "bitwarden",
    "1password",
    "keepass",
)
# Only standard edit controls are allowed in v1.
_ALLOWED_EDIT_CLASSES = frozenset(("edit", "richedit", "richedit20w", "richedit50w", "richeditd2dpt"))
_SELF_EXTRA_INFO = 0x45444341  # 'EDCA' tag on injected events


def _is_sensitive_window(class_name: str, title: str) -> bool:
    cl = (class_name or "").lower()
    tl = (title or "").lower()
    if any(k in cl for k in _SENSITIVE_CLASS_KEYWORDS):
        return True
    if any(k in tl for k in _SENSITIVE_TITLE_KEYWORDS):
        return True
    return False


class BackendError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class BaseDesktopBackend:
    """Common interface implemented by both Win32DesktopBackend and SimulatedBackend."""

    backend_name: str = "base"

    def capabilities(self) -> Dict[str, Any]:
        return {"backend": self.backend_name, "can_observe": False, "can_control": False, "global_hotkey": False}

    def list_monitors(self) -> List[MonitorInfo]:
        return []

    def list_candidate_targets(self) -> List[Dict[str, Any]]:
        return []

    def bind_target(self, target_id: str) -> TargetWindowBinding:
        raise BackendError("not_supported")

    def verify_binding(self, binding: TargetWindowBinding, own_hwnds: Tuple[int, ...] = ()) -> Tuple[bool, str]:
        raise BackendError("not_supported")

    def get_cursor_pos(self) -> Tuple[int, int]:
        return (0, 0)

    def get_foreground_hwnd(self) -> int:
        return 0

    def is_workstation_locked(self) -> bool:
        return False

    def move_click_type_unicode(
        self,
        binding: TargetWindowBinding,
        text: str,
        stop_event: threading.Event,
        own_hwnds: Tuple[int, ...] = (),
        on_preempt: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        raise BackendError("not_supported")

    def read_edit_text(self, binding: TargetWindowBinding) -> Tuple[bool, str, str]:
        """Return (ok, text, error_code)."""
        return (False, "", "not_supported")

    def start_global_hotkey(self, hotkey: str, callback: Callable[[], None]) -> Dict[str, Any]:
        return {"registered": False, "hotkey": hotkey, "error": "not_supported"}

    def stop_global_hotkey(self) -> None:
        pass

    def close(self) -> None:
        self.stop_global_hotkey()


class SimulatedBackend(BaseDesktopBackend):
    """Deterministic in-memory backend for unit tests, CI, and non-interactive sandboxes.

    Still executes the full observe -> authorize -> re-verify -> move -> click ->
    focus -> type -> readback pipeline with preemption and stop checks.
    """

    backend_name = "simulated"

    def __init__(self, monitors: Optional[List[MonitorInfo]] = None) -> None:
        self._lock = threading.RLock()
        self._monitors = monitors or [
            MonitorInfo("mon_0", Rect(0, 0, 2240, 1400), Rect(0, 0, 2240, 1340), dpi_x=144, dpi_y=144, primary=True)
        ]
        self._targets: Dict[str, Dict[str, Any]] = {}
        self._cursor: Tuple[int, int] = (200, 200)
        self._fg_hwnd: int = 100
        self._locked: bool = False
        self._hotkey_registered: bool = False
        self._hotkey_cb: Optional[Callable[[], None]] = None
        self._hotkey_conflict: bool = False
        self.injected_events_count: int = 0
        self.last_stop_at_mono: Optional[float] = None
        self.input_after_stop: int = 0
        self.step_delay_sec: float = 0.0
        self.preempt_on_step: Optional[str] = None  # "move" | "click" | "type" | "fg_change" | "lock"
        self.partial_type_chars: Optional[int] = None
        self.occlude_target: bool = False

    def register_target(
        self,
        target_id: str,
        *,
        hwnd: int = 1001,
        edit_hwnd: int = 1002,
        pid: int = 4242,
        process_start_time: str = "2026-12-29T01:00:00Z",
        display_label: str = "测试便笺（空白）",
        window_rect: Optional[Rect] = None,
        edit_rect: Optional[Rect] = None,
        edit_class: str = "Edit",
        initial_text: str = "",
        is_password: bool = False,
        is_elevated: bool = False,
        is_sensitive: bool = False,
        is_own_window: bool = False,
        closed: bool = False,
    ) -> None:
        with self._lock:
            self._targets[target_id] = {
                "hwnd": hwnd,
                "edit_hwnd": edit_hwnd,
                "pid": pid,
                "process_start_time": process_start_time,
                "display_label": display_label,
                "window_rect": window_rect or Rect(400, 300, 920, 620),
                "edit_rect": edit_rect or Rect(420, 350, 900, 560),
                "edit_class": edit_class,
                "text": initial_text,
                "is_password": is_password,
                "is_elevated": is_elevated,
                "is_sensitive": is_sensitive,
                "is_own_window": is_own_window,
                "closed": closed,
            }

    def update_target(self, target_id: str, **kwargs: Any) -> None:
        with self._lock:
            if target_id in self._targets:
                self._targets[target_id].update(kwargs)

    def get_target_text(self, target_id: str) -> str:
        with self._lock:
            return str(self._targets[target_id]["text"])

    def set_monitors(self, monitors: List[MonitorInfo]) -> None:
        with self._lock:
            self._monitors = list(monitors)

    def capabilities(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "can_observe": True,
            "can_control": True,
            "global_hotkey": self._hotkey_registered,
            "simulated": True,
        }

    def list_monitors(self) -> List[MonitorInfo]:
        with self._lock:
            return list(self._monitors)

    def list_candidate_targets(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "target_id": tid,
                    "label": t["display_label"],
                    "is_blank": len(t["text"]) == 0,
                }
                for tid, t in self._targets.items()
                if not t["closed"] and not t["is_own_window"] and not t["is_sensitive"]
            ]

    def bind_target(self, target_id: str) -> TargetWindowBinding:
        with self._lock:
            t = self._targets.get(target_id)
            if not t or t["closed"]:
                raise BackendError("target_not_found")
            if t["is_own_window"]:
                raise BackendError("own_window_forbidden")
            if t["is_elevated"]:
                raise BackendError("elevated_window_forbidden")
            if t["is_sensitive"] or _is_sensitive_window(t["edit_class"], t["display_label"]):
                raise BackendError("sensitive_window_forbidden")
            if t["is_password"]:
                raise BackendError("password_field_forbidden")
            if t["edit_class"].lower() not in _ALLOWED_EDIT_CLASSES:
                raise BackendError("unsupported_control_class")
            return TargetWindowBinding(
                target_id=target_id,
                hwnd=t["hwnd"],
                pid=t["pid"],
                process_start_time=t["process_start_time"],
                display_label=t["display_label"],
                window_rect=Rect(**t["window_rect"].to_dict()),
                edit_hwnd=t["edit_hwnd"],
                edit_rect=Rect(**t["edit_rect"].to_dict()),
                edit_class=t["edit_class"],
                is_blank=(len(t["text"]) == 0),
                is_password=t["is_password"],
                is_elevated=t["is_elevated"],
                is_sensitive=t["is_sensitive"],
                is_own_window=t["is_own_window"],
                layout_sig=layout_signature(self._monitors),
            )

    def verify_binding(self, binding: TargetWindowBinding, own_hwnds: Tuple[int, ...] = ()) -> Tuple[bool, str]:
        with self._lock:
            if self._locked:
                return (False, "workstation_locked")
            t = self._targets.get(binding.target_id)
            if not t or t["closed"]:
                return (False, "target_closed")
            if binding.hwnd in own_hwnds or t["is_own_window"]:
                return (False, "own_window_forbidden")
            if t["hwnd"] != binding.hwnd or t["pid"] != binding.pid or t["process_start_time"] != binding.process_start_time:
                return (False, "target_identity_changed")
            if t["edit_hwnd"] != binding.edit_hwnd:
                return (False, "control_changed")
            if t["is_password"]:
                return (False, "password_field_forbidden")
            if t["is_elevated"]:
                return (False, "elevated_window_forbidden")
            if t["is_sensitive"]:
                return (False, "sensitive_window_forbidden")
            if t["window_rect"].to_dict() != binding.window_rect.to_dict() or t["edit_rect"].to_dict() != binding.edit_rect.to_dict():
                return (False, "target_geometry_changed")
            if layout_signature(self._monitors) != binding.layout_sig:
                return (False, "display_layout_changed")
            if self.occlude_target:
                return (False, "target_occluded")
            if len(t["text"]) != 0:
                return (False, "target_not_blank")
            return (True, "ok")

    def get_cursor_pos(self) -> Tuple[int, int]:
        with self._lock:
            return self._cursor

    def get_foreground_hwnd(self) -> int:
        with self._lock:
            return self._fg_hwnd

    def is_workstation_locked(self) -> bool:
        with self._lock:
            return self._locked

    def move_click_type_unicode(
        self,
        binding: TargetWindowBinding,
        text: str,
        stop_event: threading.Event,
        own_hwnds: Tuple[int, ...] = (),
        on_preempt: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        if stop_event.is_set():
            return {"status": "paused", "error_code": "stopped_before_start", "typed_chars": 0}
        ok, reason = self.verify_binding(binding, own_hwnds)
        if not ok:
            return {"status": "paused", "error_code": reason, "typed_chars": 0}

        if self.preempt_on_step == "lock":
            self._locked = True
            if on_preempt:
                on_preempt("workstation_locked")
            return {"status": "paused", "error_code": "workstation_locked", "typed_chars": 0}

        cx, cy = binding.edit_rect.center
        self._cursor = (cx, cy)
        if self.step_delay_sec > 0:
            time.sleep(self.step_delay_sec)
        if self.preempt_on_step == "move":
            if on_preempt:
                on_preempt("physical_mouse_move")
            return {"status": "paused", "error_code": "physical_mouse_move", "typed_chars": 0}
        if stop_event.is_set():
            return {"status": "paused", "error_code": "emergency_stop", "typed_chars": 0}

        # Click focuses target
        self._fg_hwnd = binding.hwnd
        if self.preempt_on_step == "fg_change":
            self._fg_hwnd = 99999
            if on_preempt:
                on_preempt("foreground_changed")
            return {"status": "paused", "error_code": "foreground_changed", "typed_chars": 0}
        if self.preempt_on_step == "click":
            if on_preempt:
                on_preempt("physical_input")
            return {"status": "paused", "error_code": "physical_input", "typed_chars": 0}

        typed = 0
        limit = self.partial_type_chars if self.partial_type_chars is not None else len(text)
        for i, ch in enumerate(text):
            if stop_event.is_set():
                return {"status": "paused", "error_code": "emergency_stop", "typed_chars": typed}
            if self._fg_hwnd != binding.hwnd:
                if on_preempt:
                    on_preempt("foreground_changed")
                return {"status": "paused", "error_code": "foreground_changed", "typed_chars": typed}
            if self.preempt_on_step == "type" and i >= max(1, len(text) // 2):
                if on_preempt:
                    on_preempt("physical_input")
                return {"status": "paused", "error_code": "physical_input", "typed_chars": typed}
            if self.step_delay_sec > 0:
                time.sleep(self.step_delay_sec)
                if stop_event.is_set():
                    return {"status": "paused", "error_code": "emergency_stop", "typed_chars": typed}
            with self._lock:
                t = self._targets.get(binding.target_id)
                if not t or t["closed"]:
                    return {"status": "paused", "error_code": "target_closed", "typed_chars": typed}
                if self.last_stop_at_mono is not None and stop_event.is_set():
                    self.input_after_stop += 1
                    return {"status": "paused", "error_code": "emergency_stop", "typed_chars": typed}
                t["text"] += ch
                self.injected_events_count += 1
                typed += 1
            if typed >= limit and limit < len(text):
                return {"status": "unknown", "error_code": "partial_input_timeout", "typed_chars": typed}

        return {
            "status": "ok",
            "error_code": None,
            "typed_chars": typed,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3),
        }

    def read_edit_text(self, binding: TargetWindowBinding) -> Tuple[bool, str, str]:
        with self._lock:
            t = self._targets.get(binding.target_id)
            if not t or t["closed"]:
                return (False, "", "target_closed")
            return (True, str(t["text"]), "ok")

    def trigger_hotkey(self) -> None:
        self.last_stop_at_mono = time.monotonic()
        if self._hotkey_cb:
            self._hotkey_cb()

    def start_global_hotkey(self, hotkey: str, callback: Callable[[], None]) -> Dict[str, Any]:
        if self._hotkey_conflict:
            return {"registered": False, "hotkey": hotkey, "error": "hotkey_conflict"}
        self._hotkey_registered = True
        self._hotkey_cb = callback
        return {"registered": True, "hotkey": hotkey, "error": None}

    def stop_global_hotkey(self) -> None:
        self._hotkey_registered = False
        self._hotkey_cb = None


# ---------------------------------------------------------------------------
# Real Windows Win32 backend (pure ctypes, zero third-party deps)
# ---------------------------------------------------------------------------

def _enable_per_monitor_dpi() -> None:
    if not IS_WINDOWS:
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            if _shcore is not None:
                _shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                _user32.SetProcessDPIAware()
            except Exception:
                pass


if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _advapi32 = ctypes.windll.advapi32
    _shcore = getattr(ctypes.windll, "shcore", None)
    _LRESULT = ctypes.c_ssize_t  # pointer-width signed integer (64-bit on x64)
    _HDESK = wintypes.HANDLE
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _WM_GETTEXTLENGTH = 0x000E
    _WM_GETTEXT = 0x000D
    _WM_HOTKEY = 0x0312
    _WM_QUIT = 0x0012
    _GWL_STYLE = -16
    _ES_PASSWORD = 0x0020
    _GA_ROOT = 2
    _GW_CHILD = 5
    _SM_CXVIRTUALSCREEN = 78
    _SM_CYVIRTUALSCREEN = 79
    _SM_XVIRTUALSCREEN = 76
    _SM_YVIRTUALSCREEN = 77
    _INPUT_MOUSE = 0
    _INPUT_KEYBOARD = 1
    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_VIRTUALDESK = 0x4000
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
    _MOD_ALT = 0x0001
    _MOD_CONTROL = 0x0002
    _MOD_SHIFT = 0x0004
    _MOD_NOREPEAT = 0x4000
    _VK_ESCAPE = 0x1B
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _TOKEN_QUERY = 0x0008
    _TokenElevation = 20
    _MONITORINFOF_PRIMARY = 1

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", _POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("active", wintypes.HWND), ("focus", wintypes.HWND),
                    ("capture", wintypes.HWND), ("menu", wintypes.HWND),
                    ("move", wintypes.HWND), ("caret", wintypes.HWND), ("rect", _RECT)]

    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM
    )

    def _configure_win32_signatures() -> None:
        """Declare exact pointer-width argtypes/restype for 64-bit Windows safety."""
        _user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GUITHREADINFO)]
        _user32.GetGUIThreadInfo.restype = wintypes.BOOL
        _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        _user32.GetAsyncKeyState.restype = ctypes.c_short
        _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetWindowTextW.restype = ctypes.c_int
        _user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        _user32.SendMessageTimeoutW.restype = _LRESULT
        _user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _user32.SendMessageW.restype = _LRESULT
        _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetClassNameW.restype = ctypes.c_int
        _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        _user32.GetWindowRect.restype = wintypes.BOOL
        _user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
        _user32.EnumChildWindows.restype = wintypes.BOOL
        _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        _user32.EnumWindows.restype = wintypes.BOOL
        _user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(_RECT), _MONITORENUMPROC, wintypes.LPARAM]
        _user32.EnumDisplayMonitors.restype = wintypes.BOOL
        _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        _user32.GetMonitorInfoW.restype = wintypes.BOOL
        _user32.IsWindow.argtypes = [wintypes.HWND]
        _user32.IsWindow.restype = wintypes.BOOL
        _user32.IsWindowVisible.argtypes = [wintypes.HWND]
        _user32.IsWindowVisible.restype = wintypes.BOOL
        _user32.IsIconic.argtypes = [wintypes.HWND]
        _user32.IsIconic.restype = wintypes.BOOL
        _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.GetWindowLongW.restype = wintypes.LONG
        _user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
        _user32.SetWindowLongW.restype = wintypes.LONG
        _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        _user32.GetAncestor.restype = wintypes.HWND
        _user32.WindowFromPoint.argtypes = [_POINT]
        _user32.WindowFromPoint.restype = wintypes.HWND
        _user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        _user32.GetCursorPos.restype = wintypes.BOOL
        _user32.GetForegroundWindow.argtypes = []
        _user32.GetForegroundWindow.restype = wintypes.HWND
        _user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _user32.OpenInputDesktop.restype = _HDESK
        _user32.CloseDesktop.argtypes = [_HDESK]
        _user32.CloseDesktop.restype = wintypes.BOOL
        _user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        _user32.GetLastInputInfo.restype = wintypes.BOOL
        _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        _user32.GetSystemMetrics.restype = ctypes.c_int
        _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
        _user32.SendInput.restype = wintypes.UINT
        _user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        _user32.RegisterHotKey.restype = wintypes.BOOL
        _user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.UnregisterHotKey.restype = wintypes.BOOL
        _user32.GetMessageW.argtypes = [ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        _user32.GetMessageW.restype = ctypes.c_int
        _user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _user32.PostThreadMessageW.restype = wintypes.BOOL
        if hasattr(_user32, "SetProcessDpiAwarenessContext"):
            _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            _user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if hasattr(_user32, "SetProcessDPIAware"):
            _user32.SetProcessDPIAware.argtypes = []
            _user32.SetProcessDPIAware.restype = wintypes.BOOL

        _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _kernel32.OpenProcess.restype = wintypes.HANDLE
        _kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        _kernel32.GetProcessTimes.restype = wintypes.BOOL
        _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _kernel32.CloseHandle.restype = wintypes.BOOL
        _kernel32.GetCurrentThreadId.argtypes = []
        _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        _advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        _advapi32.OpenProcessToken.restype = wintypes.BOOL
        _advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
        ]
        _advapi32.GetTokenInformation.restype = wintypes.BOOL

        if _shcore is not None:
            if hasattr(_shcore, "SetProcessDpiAwareness"):
                _shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
                _shcore.SetProcessDpiAwareness.restype = ctypes.c_long
            if hasattr(_shcore, "GetDpiForMonitor"):
                _shcore.GetDpiForMonitor.argtypes = [
                    wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)
                ]
                _shcore.GetDpiForMonitor.restype = ctypes.c_long

    _configure_win32_signatures()


def _edit_message(hwnd: int, msg: int, wp: int = 0, lp: int = 0) -> int:
    result = ctypes.c_size_t()
    if not _user32.SendMessageTimeoutW(hwnd, msg, wp, lp, 0x0002 | 0x0020, 250, ctypes.byref(result)):
        raise BackendError("target_unresponsive")
    return int(result.value)


def _allowed_note_title(hwnd: int, cls: str) -> str:
    # GetWindowTextW reads the caption without synchronously messaging unrelated apps.
    if cls.lower() not in ("notepad", "tktoplevel"):
        return ""
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(hwnd, buf, len(buf))
    title = buf.value
    if not title or _is_sensitive_window(cls, title):
        return ""
    if cls.lower() == "tktoplevel" and not title.startswith("EDCA 测试便笺"):
        return ""
    return title


def _get_window_text_win32(hwnd: int, max_chars: int = 1024) -> str:
    if not IS_WINDOWS or not hwnd:
        return ""
    length = _edit_message(int(hwnd), _WM_GETTEXTLENGTH)
    if length <= 0:
        return ""
    n = min(length + 1, max_chars + 1)
    buf = ctypes.create_unicode_buffer(n)
    buf_ptr = ctypes.cast(buf, ctypes.c_void_p).value or 0
    _edit_message(int(hwnd), _WM_GETTEXT, n, buf_ptr)
    return buf.value


def _get_class_name_win32(hwnd: int) -> str:
    if not IS_WINDOWS or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def _get_window_rect_win32(hwnd: int) -> Rect:
    r = _RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return Rect(int(r.left), int(r.top), int(r.right), int(r.bottom))


def _get_process_start_time_and_elevation(pid: int) -> Tuple[str, bool]:
    if not IS_WINDOWS or pid <= 0:
        return ("", False)
    hproc = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return ("", True)  # Treat unreadable process as potentially elevated
    start_str = ""
    elevated = True
    try:
        ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if _kernel32.GetProcessTimes(hproc, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            ft = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
            start_str = str(ft)
        htok = wintypes.HANDLE()
        if _advapi32.OpenProcessToken(hproc, _TOKEN_QUERY, ctypes.byref(htok)):
            try:
                elev = wintypes.DWORD(0)
                ret_len = wintypes.DWORD(0)
                if _advapi32.GetTokenInformation(htok, _TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)):
                    elevated = bool(elev.value)
            finally:
                _kernel32.CloseHandle(htok)
    finally:
        _kernel32.CloseHandle(hproc)
    return (start_str, elevated or not start_str)


def _find_edit_child_win32(root_hwnd: int) -> int:
    if not IS_WINDOWS or not root_hwnd:
        return 0
    found = [0]

    def _cb(hwnd: int, _lp: int) -> bool:
        try:
            h = int(hwnd or 0)
            if h and _user32.IsWindowVisible(h):
                cls = _get_class_name_win32(h).lower()
                if cls in _ALLOWED_EDIT_CLASSES:
                    found[0] = h
                    return False
        except Exception:
            return True
        return True

    cb_ref = _WNDENUMPROC(_cb)
    _user32.EnumChildWindows(int(root_hwnd), cb_ref, 0)
    return found[0]


def _parse_hotkey(hotkey: str) -> Tuple[int, int]:
    """Parse hotkey like 'Ctrl+Alt+Esc' into (mods, vk). Defaults to Ctrl+Alt+Esc."""
    mods = _MOD_NOREPEAT if IS_WINDOWS else 0
    vk = _VK_ESCAPE if IS_WINDOWS else 0x1B
    parts = [p.strip().lower() for p in (hotkey or "Ctrl+Alt+Esc").split("+") if p.strip()]
    for p in parts:
        if p in ("ctrl", "control"):
            mods |= _MOD_CONTROL
        elif p == "alt":
            mods |= _MOD_ALT
        elif p == "shift":
            mods |= _MOD_SHIFT
        elif p in ("esc", "escape"):
            vk = _VK_ESCAPE
        elif len(p) == 1 and p.isalnum():
            vk = ord(p.upper())
    return (mods, vk)


class Win32DesktopBackend(BaseDesktopBackend):
    """Real Windows Win32 backend using ctypes SendInput + RegisterHotKey."""

    backend_name = "win32"

    def __init__(self) -> None:
        if not IS_WINDOWS:
            raise BackendError("not_windows")
        _enable_per_monitor_dpi()
        self._hotkey_thread: Optional[threading.Thread] = None
        self._hotkey_thread_id: int = 0
        self._hotkey_ready = threading.Event()
        self._hotkey_result: Dict[str, Any] = {"registered": False, "hotkey": "", "error": "not_started"}
        self._registered_targets: Dict[str, int] = {}  # target_id -> root_hwnd
        self._lock = threading.RLock()

    def capabilities(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "can_observe": True,
            "can_control": True,
            "global_hotkey": bool(self._hotkey_result.get("registered")),
            "simulated": False,
        }

    def list_monitors(self) -> List[MonitorInfo]:
        monitors: List[MonitorInfo] = []

        def _cb(hmon: int, _hdc: int, _lprc: Any, _lp: int) -> bool:
            try:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if hmon and _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    dpi_x, dpi_y = wintypes.UINT(96), wintypes.UINT(96)
                    if _shcore is not None:
                        try:
                            _shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
                        except Exception:
                            pass
                    monitors.append(
                        MonitorInfo(
                            monitor_id=f"mon_{len(monitors)}",
                            bounds=Rect(mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom),
                            work_area=Rect(mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom),
                            dpi_x=int(dpi_x.value or 96),
                            dpi_y=int(dpi_y.value or 96),
                            primary=bool(mi.dwFlags & _MONITORINFOF_PRIMARY),
                        )
                    )
            except Exception:
                return True
            return True

        cb_ref = _MONITORENUMPROC(_cb)
        _user32.EnumDisplayMonitors(None, None, cb_ref, 0)
        return monitors

    def register_hwnd_target(self, target_id: str, hwnd: int) -> None:
        with self._lock:
            self._registered_targets[target_id] = int(hwnd)

    def list_candidate_targets(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []

        def _cb(hwnd: int, _lp: int) -> bool:
            try:
                h = int(hwnd or 0)
                if not h or not _user32.IsWindowVisible(h) or _user32.IsIconic(h):
                    return True
                cls = _get_class_name_win32(h)
                title = _allowed_note_title(h, cls)
                if not title:
                    return True
                edit_hwnd = _find_edit_child_win32(h)
                if not edit_hwnd:
                    return True
                tid = f"hwnd_{h}"
                if _user32.GetWindowLongW(edit_hwnd, _GWL_STYLE) & _ES_PASSWORD:
                    return True
                length = _edit_message(edit_hwnd, _WM_GETTEXTLENGTH)
                with self._lock:
                    self._registered_targets[tid] = h
                out.append({"target_id": tid, "label": title[:48], "is_blank": length == 0})
            except Exception:
                return True
            return True

        cb_ref = _WNDENUMPROC(_cb)
        _user32.EnumWindows(cb_ref, 0)
        return out

    def bind_target(self, target_id: str) -> TargetWindowBinding:
        with self._lock:
            hwnd = self._registered_targets.get(target_id, 0)
        if not hwnd or not _user32.IsWindow(hwnd):
            raise BackendError("target_not_found")
        cls = _get_class_name_win32(hwnd)
        title = _allowed_note_title(hwnd, cls)
        if not title:
            raise BackendError("sensitive_window_forbidden")
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        start_time, elevated = _get_process_start_time_and_elevation(int(pid.value))
        if elevated:
            raise BackendError("elevated_window_forbidden")
        edit_hwnd = _find_edit_child_win32(hwnd)
        if not edit_hwnd:
            raise BackendError("unsupported_control_class")
        edit_cls = _get_class_name_win32(edit_hwnd)
        style = _user32.GetWindowLongW(edit_hwnd, _GWL_STYLE)
        if style & _ES_PASSWORD:
            raise BackendError("password_field_forbidden")
        length = _edit_message(edit_hwnd, _WM_GETTEXTLENGTH)
        return TargetWindowBinding(
            target_id=target_id,
            hwnd=int(hwnd),
            pid=int(pid.value),
            process_start_time=start_time,
            display_label=title[:48] or "未命名窗口",
            window_rect=_get_window_rect_win32(hwnd),
            edit_hwnd=int(edit_hwnd),
            edit_rect=_get_window_rect_win32(edit_hwnd),
            edit_class=edit_cls,
            is_blank=(length == 0),
            is_password=False,
            is_elevated=False,
            is_sensitive=False,
            is_own_window=False,
            layout_sig=layout_signature(self.list_monitors()),
        )

    def verify_binding(self, binding: TargetWindowBinding, own_hwnds: Tuple[int, ...] = ()) -> Tuple[bool, str]:
        if self.is_workstation_locked():
            return (False, "workstation_locked")
        if binding.hwnd in own_hwnds:
            return (False, "own_window_forbidden")
        if not _user32.IsWindow(binding.hwnd) or not _user32.IsWindowVisible(binding.hwnd):
            return (False, "target_closed")
        if _user32.IsIconic(binding.hwnd):
            return (False, "target_minimized")
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(binding.hwnd, ctypes.byref(pid))
        start_time, elevated = _get_process_start_time_and_elevation(int(pid.value))
        if int(pid.value) != binding.pid or start_time != binding.process_start_time:
            return (False, "target_identity_changed")
        if elevated:
            return (False, "elevated_window_forbidden")
        if (not _allowed_note_title(binding.hwnd, _get_class_name_win32(binding.hwnd))
                or not _user32.IsWindow(binding.edit_hwnd)
                or _find_edit_child_win32(binding.hwnd) != binding.edit_hwnd
                or _get_class_name_win32(binding.edit_hwnd) != binding.edit_class):
            return (False, "control_changed")
        style = _user32.GetWindowLongW(binding.edit_hwnd, _GWL_STYLE)
        if style & _ES_PASSWORD:
            return (False, "password_field_forbidden")
        cur_wrect = _get_window_rect_win32(binding.hwnd)
        cur_erect = _get_window_rect_win32(binding.edit_hwnd)
        if cur_wrect.to_dict() != binding.window_rect.to_dict() or cur_erect.to_dict() != binding.edit_rect.to_dict():
            return (False, "target_geometry_changed")
        if layout_signature(self.list_monitors()) != binding.layout_sig:
            return (False, "display_layout_changed")
        # Occlusion check at edit control center
        cx, cy = cur_erect.center
        hit_hwnd = int(_user32.WindowFromPoint(_POINT(cx, cy)) or 0)
        hit_root = int(_user32.GetAncestor(hit_hwnd, _GA_ROOT) or 0) if hit_hwnd else 0
        if hit_root in own_hwnds or hit_hwnd in own_hwnds:
            return (False, "own_overlay_occluding")
        if hit_root != binding.hwnd or hit_hwnd != binding.edit_hwnd:
            return (False, "target_occluded")
        # Blank check
        try:
            length = _edit_message(binding.edit_hwnd, _WM_GETTEXTLENGTH)
        except BackendError:
            return (False, "target_unresponsive")
        if length != 0:
            return (False, "target_not_blank")
        return (True, "ok")

    def get_cursor_pos(self) -> Tuple[int, int]:
        pt = _POINT()
        _user32.GetCursorPos(ctypes.byref(pt))
        return (int(pt.x), int(pt.y))

    def get_foreground_hwnd(self) -> int:
        return int(_user32.GetForegroundWindow() or 0)

    def is_workstation_locked(self) -> bool:
        try:
            hdesk = _user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
            if not hdesk:
                return True
            _user32.CloseDesktop(hdesk)
            return False
        except Exception:
            return False

    def _get_last_input_tick(self) -> int:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if _user32.GetLastInputInfo(ctypes.byref(lii)):
            return int(lii.dwTime)
        return 0

    def _send_mouse_abs(self, px: int, py: int, flags: int = 0) -> None:
        vx = _user32.GetSystemMetrics(_SM_XVIRTUALSCREEN)
        vy = _user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)
        vw = max(1, _user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN) - 1)
        vh = max(1, _user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN) - 1)
        nx = int(round((px - vx) * 65535.0 / vw))
        ny = int(round((py - vy) * 65535.0 / vh))
        inp = _INPUT()
        inp.type = _INPUT_MOUSE
        inp.u.mi = _MOUSEINPUT(nx, ny, 0, _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK | flags, 0, _SELF_EXTRA_INFO)
        if _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
            raise BackendError("mouse_input_failed")

    def _send_unicode_char(self, ch: str) -> None:
        raw_u16 = ch.encode("utf-16-le")
        units = [int.from_bytes(raw_u16[i : i + 2], "little") for i in range(0, len(raw_u16), 2)]
        arr = (_INPUT * (2 * len(units)))()
        for idx, code in enumerate(units):
            down = arr[2 * idx]
            down.type = _INPUT_KEYBOARD
            down.u.ki = _KEYBDINPUT(0, code, _KEYEVENTF_UNICODE, 0, _SELF_EXTRA_INFO)
            up = arr[2 * idx + 1]
            up.type = _INPUT_KEYBOARD
            up.u.ki = _KEYBDINPUT(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, _SELF_EXTRA_INFO)
        if _user32.SendInput(len(arr), arr, ctypes.sizeof(_INPUT)) != len(arr):
            raise BackendError("keyboard_input_failed")

    def move_click_type_unicode(
        self,
        binding: TargetWindowBinding,
        text: str,
        stop_event: threading.Event,
        own_hwnds: Tuple[int, ...] = (),
        on_preempt: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        if stop_event.is_set():
            return {"status": "paused", "error_code": "stopped_before_start", "typed_chars": 0}
        ok, reason = self.verify_binding(binding, own_hwnds)
        if not ok:
            return {"status": "paused", "error_code": reason, "typed_chars": 0}

        cx, cy = binding.edit_rect.center
        if stop_event.is_set():
            return {"status": "paused", "error_code": "emergency_stop", "typed_chars": 0}
        self._send_mouse_abs(cx, cy)
        time.sleep(0.03)
        if stop_event.is_set():
            return {"status": "paused", "error_code": "emergency_stop", "typed_chars": 0}
        cur_x, cur_y = self.get_cursor_pos()
        if abs(cur_x - cx) > 6 or abs(cur_y - cy) > 6:
            if on_preempt:
                on_preempt("physical_mouse_move")
            return {"status": "paused", "error_code": "physical_mouse_move", "typed_chars": 0}

        # Re-check occlusion before click
        ok, reason = self.verify_binding(binding, own_hwnds)
        if not ok:
            return {"status": "paused", "error_code": reason, "typed_chars": 0}

        if stop_event.is_set() or any(_user32.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 16, 17, 18, 91, 92)):
            return {"status": "paused", "error_code": "input_interrupted", "typed_chars": 0}
        self._send_mouse_abs(cx, cy, _MOUSEEVENTF_LEFTDOWN)
        self._send_mouse_abs(cx, cy, _MOUSEEVENTF_LEFTUP)
        time.sleep(0.06)

        if self.get_foreground_hwnd() != binding.hwnd:
            if on_preempt:
                on_preempt("foreground_changed")
            return {"status": "paused", "error_code": "foreground_changed", "typed_chars": 0}

        typed = 0
        expected_x, expected_y = self.get_cursor_pos()
        for ch in text:
            if stop_event.is_set():
                return {"status": "paused", "error_code": "emergency_stop", "typed_chars": typed}
            if self.is_workstation_locked():
                if on_preempt:
                    on_preempt("workstation_locked")
                return {"status": "paused", "error_code": "workstation_locked", "typed_chars": typed}
            if self.get_foreground_hwnd() != binding.hwnd:
                if on_preempt:
                    on_preempt("foreground_changed")
                return {"status": "paused", "error_code": "foreground_changed", "typed_chars": typed}
            px, py = self.get_cursor_pos()
            if abs(px - expected_x) > 8 or abs(py - expected_y) > 8:
                if on_preempt:
                    on_preempt("physical_mouse_move")
                return {"status": "paused", "error_code": "physical_mouse_move", "typed_chars": typed}
            focus = _GUITHREADINFO()
            focus.cbSize = ctypes.sizeof(focus)
            if (not _user32.GetGUIThreadInfo(0, ctypes.byref(focus))
                    or focus.focus != binding.edit_hwnd or focus.active != binding.hwnd
                    or _user32.GetWindowLongW(binding.edit_hwnd, _GWL_STYLE) & _ES_PASSWORD
                    or any(_user32.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 16, 17, 18, 91, 92))
                    or _get_window_text_win32(binding.edit_hwnd, 1024) != text[:typed]
                    or stop_event.is_set()):
                if on_preempt:
                    on_preempt("focus_or_input_changed")
                return {"status": "paused", "error_code": "focus_or_input_changed", "typed_chars": typed}
            self._send_unicode_char(ch)
            typed += 1
            time.sleep(0.008)

        return {
            "status": "ok",
            "error_code": None,
            "typed_chars": typed,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3),
        }

    def read_edit_text(self, binding: TargetWindowBinding) -> Tuple[bool, str, str]:
        if not _user32.IsWindow(binding.edit_hwnd):
            return (False, "", "target_closed")
        try:
            if _find_edit_child_win32(binding.hwnd) != binding.edit_hwnd:
                return (False, "", "control_changed")
            return (True, _get_window_text_win32(binding.edit_hwnd, 4096), "ok")
        except BackendError:
            return (False, "", "readback_failed")

    def start_global_hotkey(self, hotkey: str, callback: Callable[[], None]) -> Dict[str, Any]:
        self.stop_global_hotkey()
        mods, vk = _parse_hotkey(hotkey)
        self._hotkey_ready.clear()

        def _pump() -> None:
            self._hotkey_thread_id = int(_kernel32.GetCurrentThreadId())
            hk_id = 0x4DCA
            ok = bool(_user32.RegisterHotKey(None, hk_id, mods, vk))
            if not ok:
                self._hotkey_result = {"registered": False, "hotkey": hotkey, "error": "hotkey_conflict"}
                self._hotkey_ready.set()
                return
            self._hotkey_result = {"registered": True, "hotkey": hotkey, "error": None}
            self._hotkey_ready.set()
            msg = _MSG()
            try:
                while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == _WM_HOTKEY and msg.wParam == hk_id:
                        try:
                            callback()
                        except Exception:
                            pass
            finally:
                _user32.UnregisterHotKey(None, hk_id)

        self._hotkey_thread = threading.Thread(target=_pump, daemon=True, name="edca-desktop-hotkey")
        self._hotkey_thread.start()
        self._hotkey_ready.wait(timeout=2.0)
        return dict(self._hotkey_result)

    def stop_global_hotkey(self) -> None:
        tid = self._hotkey_thread_id
        if tid and IS_WINDOWS and self._hotkey_thread and self._hotkey_thread.is_alive():
            try:
                _user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._hotkey_thread is not None and self._hotkey_thread.is_alive():
            self._hotkey_thread.join(timeout=1.5)
        self._hotkey_thread = None
        self._hotkey_thread_id = 0
        self._hotkey_result = {"registered": False, "hotkey": "", "error": "stopped"}
