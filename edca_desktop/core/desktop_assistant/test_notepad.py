"""Standalone blank test notepad process with standard Win32 EDIT control.

Provides a strictly READ-ONLY loopback verification endpoint (ephemeral port)
that reports {text, length, hwnd, edit_hwnd, pid, is_blank} for automated QA.
NEVER provides any write/set endpoint — real automation must go through mouse/keyboard.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict


def _start_readonly_server(get_state: Any, port: int = 0) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != "/state":
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(get_state(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="edca-test-notepad-ro")
    t.start()
    return srv


def run_test_notepad(title: str = "EDCA 测试便笺（空白）", info_port: int = 0, *, verify: bool = True) -> None:
    if sys.platform != "win32":
        print(json.dumps({"error": "windows_only"}), flush=True)
        return

    import tkinter as tk
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
    user32.MoveWindow.restype = wintypes.BOOL
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _WM_GETTEXTLENGTH = 0x000E
    _WM_GETTEXT = 0x000D

    # Create a Tkinter root with a native Win32 child EDIT control embedded inside.
    root = tk.Tk()
    root.title(title)
    root.geometry("460x280+260+200")
    root.configure(bg="#faf8ff")

    header = tk.Label(
        root,
        text="EDCA 隔离测试便笺 · 仅用于只读回验演示（无自动保存/发送）",
        bg="#f3effc",
        fg="#4c1d95",
        font=("Microsoft YaHei UI", 9),
        pady=6,
    )
    header.pack(fill="x")

    host = tk.Frame(root, bg="#ffffff", bd=1, relief="solid")
    host.pack(fill="both", expand=True, padx=12, pady=12)
    root.update_idletasks()

    parent_hwnd = int(host.winfo_id())
    root_hwnd = int(user32.GetAncestor(parent_hwnd, 2) or root.winfo_id())

    # Standard Win32 EDIT control (WS_CHILD | WS_VISIBLE | ES_MULTILINE | ES_AUTOVSCROLL | WS_VSCROLL)
    WS_CHILD = 0x40000000
    WS_VISIBLE = 0x10000000
    WS_VSCROLL = 0x00200000
    ES_MULTILINE = 0x0004
    ES_AUTOVSCROLL = 0x0040
    ES_LEFT = 0x0000
    edit_hwnd = int(
        user32.CreateWindowExW(
            0,
            "EDIT",
            "",
            WS_CHILD | WS_VISIBLE | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL | ES_LEFT,
            4,
            4,
            max(100, host.winfo_width() - 8),
            max(80, host.winfo_height() - 8),
            parent_hwnd,
            None,
            kernel32.GetModuleHandleW(None),
            None,
        )
    )

    def _on_resize(_ev: Any = None) -> None:
        w = max(80, host.winfo_width() - 8)
        h = max(60, host.winfo_height() - 8)
        user32.MoveWindow(edit_hwnd, 4, 4, w, h, True)

    host.bind("<Configure>", _on_resize)

    def _get_state() -> Dict[str, Any]:
        length = int(user32.SendMessageW(edit_hwnd, _WM_GETTEXTLENGTH, 0, 0))
        text = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            buf_ptr = ctypes.cast(buf, ctypes.c_void_p).value or 0
            user32.SendMessageW(edit_hwnd, _WM_GETTEXT, length + 1, buf_ptr)
            text = buf.value
        return {
            "pid": os.getpid(),
            "hwnd": root_hwnd,
            "edit_hwnd": edit_hwnd,
            "length": length,
            "is_blank": length == 0,
            "text": text,
        }

    if not verify:
        root.mainloop()
        return
    srv = _start_readonly_server(_get_state, port=info_port)
    actual_port = int(srv.server_address[1])
    print(
        json.dumps(
            {
                "ready": True,
                "pid": os.getpid(),
                "hwnd": root_hwnd,
                "edit_hwnd": edit_hwnd,
                "verify_url": f"http://127.0.0.1:{actual_port}/state",
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        root.mainloop()
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", default="EDCA 测试便笺（空白）")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-server", action="store_true")
    args = ap.parse_args()
    run_test_notepad(title=args.title, info_port=args.port, verify=not args.no_server)


if __name__ == "__main__":
    main()
