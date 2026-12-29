"""User-scoped Windows Named Pipe IPC server for the restricted MCP proxy.

Only accepts JSON-line tool calls from the current Windows user SID.
Falls back gracefully on non-Windows platforms.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
from typing import Any, Callable, Dict, Optional

IS_WINDOWS = sys.platform == "win32"


def generate_pipe_name() -> str:
    return rf"\\.\pipe\edca_desktop_{os.getpid()}_{secrets.token_hex(6)}"


class DesktopPipeServer:
    """Minimal Windows Named Pipe JSONL server restricted to the current user."""

    def __init__(self, handler: Callable[[Dict[str, Any]], Dict[str, Any]], pipe_name: Optional[str] = None) -> None:
        self.pipe_name = pipe_name or generate_pipe_name()
        self._handler = handler
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.running: bool = False
        self.last_error: str = ""

    def start(self) -> bool:
        if not IS_WINDOWS:
            self.last_error = "named_pipe_windows_only"
            return False
        if self.running:
            return True
        self._stop.clear()
        self._ready.clear()
        self.last_error = ""
        self.running = True
        self._thread = threading.Thread(target=self._serve_loop, daemon=True, name="edca-desktop-pipe")
        self._thread.start()
        self._ready.wait(timeout=2.0)
        if self.last_error:
            self.running = False
            return False
        return True

    def stop(self) -> None:
        self._stop.set()
        self.running = False
        # Unblock ConnectNamedPipe by opening a short dummy client if possible.
        if IS_WINDOWS:
            try:
                with open(self.pipe_name, "r+b", buffering=0) as f:
                    f.write(b"\n")
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _create_user_only_pipe(self) -> Any:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
        kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

        PIPE_ACCESS_DUPLEX = 0x00000003
        PIPE_TYPE_BYTE = 0x00000000
        PIPE_READMODE_BYTE = 0x00000000
        PIPE_WAIT = 0x00000000
        PIPE_REJECT_REMOTE_CLIENTS = 0x00000008

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL),
            ]

        # Restrict DACL to current user SID via SDDL (OW = owner rights).
        sd = ctypes.c_void_p()
        sddl = "D:(A;;GA;;;OW)"
        sa_ptr = None
        sa_obj = None
        if advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
            sa_obj = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
            sa_ptr = ctypes.byref(sa_obj)

        try:
            handle = kernel32.CreateNamedPipeW(
                self.pipe_name,
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                4,
                65536,
                65536,
                0,
                sa_ptr,
            )
            return handle
        finally:
            if sd:
                kernel32.LocalFree(sd)

    def _serve_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        kernel32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        first = True

        while not self._stop.is_set():
            handle = self._create_user_only_pipe()
            if handle in (None, 0, INVALID_HANDLE_VALUE, -1):
                self.last_error = "create_named_pipe_failed"
                if first:
                    self._ready.set()
                break
            if first:
                self._ready.set()
                first = False
            try:
                connected = kernel32.ConnectNamedPipe(handle, None)
                if not connected and kernel32.GetLastError() != 535:  # ERROR_PIPE_CONNECTED
                    continue
                if self._stop.is_set():
                    break
                buf = ctypes.create_string_buffer(65536)
                read_bytes = wintypes.DWORD(0)
                if kernel32.ReadFile(handle, buf, 65536, ctypes.byref(read_bytes), None) and read_bytes.value > 0:
                    raw = buf.raw[: read_bytes.value].strip()
                    if not raw:
                        continue
                    try:
                        req = json.loads(raw.decode("utf-8"))
                        resp = self._handler(req) if isinstance(req, dict) else {"ok": False, "error": "invalid_request"}
                    except Exception:
                        resp = {"ok": False, "error": "pipe_handler_error"}
                    out = json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n"
                    written = wintypes.DWORD(0)
                    kernel32.WriteFile(handle, out, len(out), ctypes.byref(written), None)
                    kernel32.FlushFileBuffers(handle)
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}"
            finally:
                try:
                    kernel32.DisconnectNamedPipe(handle)
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
