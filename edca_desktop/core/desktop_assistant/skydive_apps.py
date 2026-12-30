"""Read-only discovery of supported, visible Windows desktop app windows.

No title matching, command-line inspection, arbitrary paths or taskbar clicks.
Only the native executor may bring an existing window to the foreground.
"""
from __future__ import annotations

import ctypes as ct
import os
import re
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path


_APPS = frozenset("gemini notepad weixin wechat qq msedge chrome firefox winword excel powerpnt code chatgpt codex wps feishu telegram obsidian zotero".split())


@dataclass(frozen=True)
class AppWindow:
    hwnd: int
    pid: int
    exe: str
    foreground: bool = False
    minimized: bool = False


def _gemini_home():
    local = os.environ.get("LOCALAPPDATA")
    if not local or not Path(local).is_absolute():
        return None
    return Path(local) / "Google" / "Gemini"


def gemini_launcher():
    """Fixed Google launcher supplied with the desktop installation."""
    home = _gemini_home()
    if not home:
        return None
    try:
        launcher = home / "Gemini.exe"
        if launcher.is_file() and launcher.resolve(strict=True) == launcher:
            return launcher
    except (OSError, RuntimeError):
        pass
    return None


def _expected(path, app):
    if app not in _APPS:
        return False
    file = Path(path)
    if app in ("weixin", "wechat"):
        return file.name.lower() in ("wechat.exe","weixin.exe")
    if file.name.lower() != app + ".exe":
        return False
    if app == "gemini":
        home = _gemini_home()
        return bool(home and (file.parent == home or (file.parent.parent == home
                    and re.fullmatch(r"app-\d+(?:\.\d+){1,4}", file.parent.name))))
    return True


def windows_for(app):
    """Return Z-ordered main windows only. Keep window titles and paths out of IPC."""
    if os.name != "nt" or app not in _APPS:
        return []
    user = ct.WinDLL("user32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    dwm = ct.WinDLL("dwmapi")
    cb = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user.EnumWindows.argtypes = (cb, wt.LPARAM)
    user.GetWindow.argtypes = (wt.HWND, wt.UINT)
    user.GetWindow.restype = wt.HWND
    user.GetForegroundWindow.restype = wt.HWND
    user.GetWindowLongW.argtypes = (wt.HWND, ct.c_int)
    user.GetWindowThreadProcessId.argtypes = (wt.HWND, ct.POINTER(wt.DWORD))
    for fn in (user.IsWindowVisible, user.IsIconic, user.IsWindowEnabled, user.GetWindowTextLengthW):
        fn.argtypes = (wt.HWND,)
    dwm.DwmGetWindowAttribute.argtypes = (wt.HWND, wt.DWORD, ct.c_void_p, wt.DWORD)
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD))
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    paths, result = {}, []
    current = user.GetForegroundWindow()

    def executable(pid):
        if pid not in paths:
            paths[pid] = ""
            handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                try:
                    buf = ct.create_unicode_buffer(32768)
                    n = wt.DWORD(len(buf))
                    if kernel.QueryFullProcessImageNameW(handle, 0, buf, ct.byref(n)):
                        paths[pid] = buf.value
                finally:
                    kernel.CloseHandle(handle)
        return paths[pid]

    @cb
    def visit(hwnd, _):
        if not user.IsWindowVisible(hwnd) or not user.IsWindowEnabled(hwnd) or user.GetWindow(hwnd, 4):
            return True
        if user.GetWindowLongW(hwnd, -20) & (0x80 | 0x08000000):  # tool or no-activate
            return True
        pid = wt.DWORD()
        if not user.GetWindowThreadProcessId(hwnd, ct.byref(pid)) or not pid.value:
            return True
        path = executable(pid.value)
        if not _expected(path, app) or not user.GetWindowTextLengthW(hwnd):
            return True
        cloaked = wt.DWORD()
        if dwm.DwmGetWindowAttribute(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked)) or cloaked.value:
            return True
        result.append(AppWindow(hwnd, pid.value, Path(path).name.lower(), hwnd == current,
                                bool(user.IsIconic(hwnd))))
        return True

    if not user.EnumWindows(visit, 0):
        raise OSError("window_enumeration_failed")
    return result
