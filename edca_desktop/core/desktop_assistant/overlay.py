"""Desktop Longlong (桌面龙龙) floating overlay + click-through purple pointer.

Design requirements from EDCA_Desktop_Codex_Plan.md:
- Initial size ~360x220 logical px, soft purple accent, draggable, resizable, collapsible/hidden
- Remembers in-bounds position across monitor layouts
- Clear source badge: 本地演示 / Codex / ChatGPT 工具消息
- Clear mode selector: 仅聊天 / 只指示 / 允许操作 (explicitly warns "将使用系统鼠标")
- Never steals keyboard focus on show/status updates; only takes focus when clicking input
- Separate click-through purple pointer & target box overlay (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE)
- Persistent Stop button + global hotkey status notice
- Local confirmation card binds one-shot authorization and displays preview text
"""

from __future__ import annotations

import ctypes
import queue
import subprocess
import threading
import time
from pathlib import Path
from .models import anon_id
import sys
import tkinter as tk
from typing import Any, Dict, Optional

from .models import clamp_overlay_position
from .service import DesktopAssistantService

IS_WINDOWS = sys.platform == "win32"

_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOPMOST = 0x00000008
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020
_HWND_TOPMOST = -1

_SOURCE_LABELS = {
    "local_demo": "本地演示",
    "codex": "Codex",
    "chatgpt_tool": "ChatGPT 工具消息",
}

_MODE_LABELS = {
    "chat_only": "仅聊天",
    "point_only": "只指示",
    "allow_control": "允许操作",
}

_TRANS_KEY = "#ff00ff"


def _ensure_overlay_user32() -> Any:
    from ctypes import wintypes

    u32 = ctypes.windll.user32
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetWindowLongW.restype = wintypes.LONG
    u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    u32.SetWindowLongW.restype = wintypes.LONG
    u32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    u32.SetWindowPos.restype = wintypes.BOOL
    u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetAncestor.restype = wintypes.HWND
    return u32


def _apply_exstyle(hwnd: int, *, click_through: bool = False, no_activate: bool = True) -> None:
    if not IS_WINDOWS or not hwnd:
        return
    try:
        u32 = _ensure_overlay_user32()
        ex = int(u32.GetWindowLongW(int(hwnd), _GWL_EXSTYLE))
        ex |= _WS_EX_TOPMOST
        if no_activate:
            ex |= _WS_EX_NOACTIVATE
        if click_through:
            ex |= _WS_EX_LAYERED | _WS_EX_TRANSPARENT
        u32.SetWindowLongW(int(hwnd), _GWL_EXSTYLE, ex)
        u32.SetWindowPos(
            int(hwnd), ctypes.c_void_p(_HWND_TOPMOST), 0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
    except Exception:
        pass


class ClickThroughPointerOverlay:
    """Separate click-through purple target box & pointer window."""

    def __init__(self, master: tk.Tk) -> None:
        self.win = tk.Toplevel(master)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        if IS_WINDOWS:
            self.win.attributes("-transparentcolor", _TRANS_KEY)
        self.win.configure(bg=_TRANS_KEY)
        self.canvas = tk.Canvas(self.win, bg=_TRANS_KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.win.update_idletasks()
        self.hwnd = int(self.win.winfo_id())
        if IS_WINDOWS:
            u32 = _ensure_overlay_user32()
            root_h = int(u32.GetAncestor(self.hwnd, 2) or self.hwnd)
            self.hwnd = root_h
            _apply_exstyle(self.hwnd, click_through=True, no_activate=True)

    def show_target(self, rect: Dict[str, int], label: str = "目标输入区") -> None:
        pad = 6
        x = int(rect["left"]) - pad
        y = int(rect["top"]) - pad - 24
        w = max(24, int(rect["right"]) - int(rect["left"]) + pad * 2)
        h = max(24, int(rect["bottom"]) - int(rect["top"]) + pad * 2 + 24)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.canvas.delete("all")
        # Purple dashed frame + corner dot indicator
        self.canvas.create_rectangle(3, 24, w - 3, h - 3, outline="#7c3aed", width=3)
        self.canvas.create_rectangle(2, 2, min(w - 2, 130), 22, fill="#7c3aed", outline="#5b21b6")
        self.canvas.create_text(8, 12, text=f"◆ {label}", fill="#ffffff", anchor="w", font=("Microsoft YaHei UI", 8, "bold"))
        self.canvas.create_oval(w // 2 - 5, (24 + h) // 2 - 5, w // 2 + 5, (24 + h) // 2 + 5, fill="#a78bfa", outline="#ffffff", width=2)
        self.win.deiconify()
        if IS_WINDOWS:
            _apply_exstyle(self.hwnd, click_through=True, no_activate=True)

    def hide(self) -> None:
        self.win.withdraw()


class DesktopLonglongOverlay:
    """Floating companion UI (initial ~360x220 logical px)."""

    def __init__(self, service: DesktopAssistantService, events=None) -> None:
        self.service = service
        self._events: "queue.Queue[Dict[str, Any]]" = events if events is not None else queue.Queue()
        self._busy = False
        self._deadline = 0.0
        self._pointer_timer = None
        self._selected = ""
        self._next_maintenance = time.monotonic() + 5
        self._drag_origin = (0, 0)
        self._collapsed = False
        self._stream_text = ""

        backend = self.service._ensure_backend()
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.protocol("WM_DELETE_WINDOW", self._hide)
        self.root.title("EDCA 桌面龙龙")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#1f1b2e")
        self.root.minsize(280, 28)

        # Compute initial geometry clamped within active monitor work area.
        cfg = self.service.get_config()
        w, h, x, y = 378, 274, 120, 120
        try:
            monitors = backend.list_monitors()
            if monitors:
                pri = next((m for m in monitors if m.primary), monitors[0])
                scale = pri.scale_x
                lw = int(round(378 * scale))
                lh = int(round(274 * scale))
                if cfg.overlay_pos:
                    x, y, w, h = clamp_overlay_position(
                        cfg.overlay_pos["x"], cfg.overlay_pos["y"], max(lw, cfg.overlay_pos["w"]), max(lh, cfg.overlay_pos["h"]), monitors
                    )
                else:
                    wa = pri.work_area
                    x, y, w, h = clamp_overlay_position(wa.right - lw - 20, wa.bottom - lh - 20, lw, lh, monitors)
        except Exception:
            pass
        self._size = (w, h)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

        self._build_ui()
        self.pointer = ClickThroughPointerOverlay(self.root)
        self.root.update_idletasks()
        own_hwnd = int(self.root.winfo_id())
        if IS_WINDOWS:
            u32 = _ensure_overlay_user32()
            own_hwnd = int(u32.GetAncestor(own_hwnd, 2) or own_hwnd)
            _apply_exstyle(own_hwnd, click_through=False, no_activate=True)
        self.root.deiconify()
        self.service.set_own_hwnds((own_hwnd, self.pointer.hwnd))
        self.service.register_ui_callback(self._events.put)
        event_queue = self._events
        self.service.set_pointer_callback(lambda payload: event_queue.put({"type": "_ptr", "payload": payload}))
        self._fit()
        self._set_out("输入问题后点「发送」与 Codex 对话。\n试用指示框或填写便笺，请先切换模式。")
        self.root.after(40, self._drain_events)

    def _build_ui(self) -> None:
        # Outer purple accent border
        frame = tk.Frame(self.root, bg="#1f1b2e", highlightbackground="#8b5cf6", highlightthickness=2)
        frame.pack(fill="both", expand=True)

        # Title / drag bar
        bar = tk.Frame(frame, bg="#2b2342", height=30)
        bar.pack(fill="x")
        bar.bind("<Button-1>", self._start_drag)
        bar.bind("<B1-Motion>", self._on_drag)
        bar.bind("<ButtonRelease-1>", self._save_pos)

        title = tk.Label(bar, text="◆ 桌面龙龙", bg="#2b2342", fg="#e9d5ff", font=("Microsoft YaHei UI", 9, "bold"))
        title.pack(side="left", padx=8)
        title.bind("<Button-1>", self._start_drag)
        title.bind("<B1-Motion>", self._on_drag)
        title.bind("<ButtonRelease-1>", self._save_pos)

        self.badge_source = tk.Label(bar, text="Codex", bg="#4c1d95", fg="#f3e8ff", font=("Microsoft YaHei UI", 8), padx=5, pady=1)
        self.badge_source.pack(side="left", padx=3)

        self.btn_stop = tk.Button(bar, text="停止", bg="#dc2626", fg="#ffffff", bd=0, padx=7, pady=1, font=("Microsoft YaHei UI", 8, "bold"), command=self._on_stop)
        self.btn_stop.pack(side="right", padx=4, pady=3)

        btn_fold = tk.Button(bar, text="—", bg="#3b3158", fg="#ddd6fe", bd=0, padx=5, command=self._toggle_collapse)
        btn_fold.pack(side="right", padx=2, pady=3)

        btn_hide = tk.Button(bar, text="×", bg="#3b3158", fg="#ddd6fe", bd=0, padx=5, command=self._hide)
        btn_hide.pack(side="right", padx=2, pady=3)

        self.body = tk.Frame(frame, bg="#1f1b2e")
        self.body.pack(fill="both", expand=True, padx=8, pady=6)

        # Mode strip
        mrow = tk.Frame(self.body, bg="#1f1b2e")
        mrow.pack(fill="x", pady=(0, 4))
        self.mode_var = tk.StringVar(value=self.service.get_config().mode)
        for key, label in _MODE_LABELS.items():
            rb = tk.Radiobutton(
                mrow,
                text=label,
                variable=self.mode_var,
                value=key,
                bg="#1f1b2e",
                fg="#d8b4fe",
                selectcolor="#4c1d95",
                activebackground="#1f1b2e",
                font=("Microsoft YaHei UI", 8),
                command=self._on_mode_change,
            )
            rb.pack(side="left", padx=2)
        self.lbl_mouse_warn = tk.Label(mrow, text="", bg="#1f1b2e", fg="#fbbf24", font=("Microsoft YaHei UI", 8))
        self.lbl_mouse_warn.pack(side="right")
        self.actions = tk.Frame(self.body, bg="#1f1b2e")
        def action(label, command):
            button = tk.Button(self.actions, text=label, command=command, bd=0, padx=5, pady=2,
                               font=("Microsoft YaHei UI", 8), bg="#3b3158", fg="#ede9fe")
            button.pack(side="left", padx=(0, 4))
            return button
        action("新建测试便笺", self._new_note)
        self.target_button = action("选择空白便笺", self._choose)
        self.action_button = action("指示位置", self._act)

        # Status & reply area
        self.lbl_status = tk.Label(self.body, text="仅发送你输入的消息，不附带 EDCA 记忆", bg="#1f1b2e", fg="#a78bfa", anchor="w", font=("Microsoft YaHei UI", 8))
        self.lbl_status.pack(fill="x")

        self.txt_out = tk.Text(self.body, height=3, width=24, bg="#151221", fg="#f5f3ff", bd=0, wrap="word", font=("Microsoft YaHei UI", 9))
        self.txt_out.pack(fill="both", expand=True, pady=4)
        self.txt_out.configure(state="disabled")

        # Confirmation panel (hidden until proposal pending)
        self.confirm_frame = tk.Frame(self.body, bg="#31204f", bd=1, relief="solid")
        self.lbl_confirm = tk.Label(self.confirm_frame, text="", bg="#31204f", fg="#f5f3ff", anchor="w", justify="left", wraplength=self._size[0]-52, font=("Microsoft YaHei UI", 8))
        self.lbl_confirm.pack(fill="x", padx=6, pady=3)
        cbtns = tk.Frame(self.confirm_frame, bg="#31204f")
        cbtns.pack(fill="x", padx=6, pady=(0, 4))
        self._pending_req_id: Optional[str] = None
        tk.Button(cbtns, text="允许本次操作", bg="#7c3aed", fg="#ffffff", bd=0, padx=8, pady=2, command=self._on_confirm).pack(side="left", padx=2)
        tk.Button(cbtns, text="拒绝", bg="#4b5563", fg="#ffffff", bd=0, padx=8, pady=2, command=self._on_reject).pack(side="left", padx=4)

        # Input row
        irow = tk.Frame(self.body, bg="#1f1b2e")
        irow.pack(fill="x", pady=(2, 0))
        self.local_demo = tk.BooleanVar(self.root, False)
        tk.Checkbutton(irow, text="本地演示", variable=self.local_demo, command=self._source_changed,
                       font=("Microsoft YaHei UI", 8), bg="#1f1b2e", selectcolor="#4c1d95",
                       activebackground="#1f1b2e", fg="#d8b4fe").pack(side="left")
        self.entry = tk.Entry(irow, width=10, bg="#2b2342", fg="#f5f3ff", insertbackground="#c4b5fd", bd=0, font=("Microsoft YaHei UI", 9))
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.entry.bind("<Button-1>", lambda _e: self.entry.focus_force())
        self.entry.bind("<Return>", lambda _e: self._on_send())
        tk.Button(irow, text="发送", bg="#7c3aed", fg="#ffffff", bd=0, padx=10, pady=3, font=("Microsoft YaHei UI", 8), command=self._on_send).pack(side="right", padx=(5, 0))

        self._refresh_mode_warning()

    def _source_changed(self) -> None:
        if not self._busy:
            self.badge_source.configure(text="本地演示" if self.local_demo.get() else "Codex")
        self.lbl_status.configure(text="离线演示，不调用模型" if self.local_demo.get() else "仅发送你输入的消息，不附带 EDCA 记忆")

    def _fit(self) -> None:
        self.root.update_idletasks()
        w, h = self._size
        if self._collapsed:
            h = self.btn_stop.master.winfo_reqheight() + 4
        else:
            h = max(h, self.body.winfo_reqheight() + self.btn_stop.master.winfo_reqheight() + 18)
        x, y = self.root.winfo_x(), self.root.winfo_y()
        if self.service._backend:
            x, y, w, h = clamp_overlay_position(x, y, w, h, self.service._backend.list_monitors())
        if self._collapsed:
            h = self.btn_stop.master.winfo_reqheight() + 4
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _refresh_mode_warning(self) -> None:
        mode = self.mode_var.get()
        self.actions.pack_forget()
        if mode != "chat_only":
            self.actions.pack(fill="x", before=self.lbl_status, pady=(0, 4))
        self.action_button.configure(text="预览填写" if mode == "allow_control" else "指示位置")
        self.lbl_mouse_warn.configure(text="将使用系统鼠标" if mode == "allow_control" else "")
        if mode == "allow_control":
            self.service._ensure_backend()
            if not self.service.get_status()["hotkey"]["registered"]:
                self.lbl_status.configure(text="急停热键冲突，已禁止输入。请关闭占用热键的软件。")
        if hasattr(self, "pointer"):
            self.pointer.hide()
            self._fit()

    def _new_note(self) -> None:
        try:
            subprocess.Popen([sys.executable, "-m", "core.desktop_assistant.test_notepad", "--no-server"],
                cwd=str(Path(__file__).resolve().parents[2]), creationflags=subprocess.CREATE_NO_WINDOW)
            self.lbl_status.configure(text="打开后请点「选择空白便笺」")
        except OSError:
            self.lbl_status.configure(text="无法打开测试便笺")

    def _choose(self) -> None:
        menu = tk.Menu(self.root, tearoff=False)
        try:
            for i, item in enumerate(self.service.list_targets(), 1):
                if item["is_blank"]:
                    menu.add_command(label=f"{i}  {item['label']}", command=lambda t=item: self._select(t))
            if menu.index("end") is None:
                self.lbl_status.configure(text="没有可选的空白便笺，可先点「新建测试便笺」")
                return
            menu.tk_popup(self.target_button.winfo_rootx(), self.target_button.winfo_rooty()+self.target_button.winfo_height())
        finally:
            menu.grab_release()

    def _select(self, item: Dict[str, Any]) -> None:
        res = self.service.select_target(item["target_id"])
        self._selected = item["target_id"] if res.get("ok") else ""
        self.target_button.configure(text="更换便笺" if self._selected else "选择空白便笺")
        self.lbl_status.configure(text=("已选  " + item["label"][:22]) if self._selected else "无法选择，请检查便笺是否空白")

    def _act(self) -> None:
        if not self._selected:
            self._choose()
            return
        result = self.service.call_tool("desktop_observe", {"target_id": "selected"})
        if not result.get("ok") or not result["elements"][0]["is_blank"]:
            self.lbl_status.configure(text="请重新选择可见的空白便笺")
            return
        args = {"observation_id": result["observation_id"], "element_id": result["elements"][0]["element_id"]}
        if self.mode_var.get() == "point_only":
            result = self.service.call_tool("desktop_point", args)
            self.lbl_status.configure(text="已标出输入位置，5 秒后隐藏")
        else:
            args.update(request_id=anon_id("local"), intent="fill_blank_note", text=self.entry.get())
            result = self.service.call_tool("desktop_propose", args)
        if not result.get("ok"):
            self.lbl_status.configure(text="请在输入框填入 1 至 500 字单行文字，或先处理待确认操作")

    def _hide(self) -> None:
        self._on_stop()
        if self.mode_var.get() != "chat_only":
            self.service.update_config({"desktop_assistant_mode": "chat_only"})
        self.root.withdraw()

    def _start_drag(self, ev: tk.Event) -> None:
        self._drag_origin = (ev.x_root - self.root.winfo_x(), ev.y_root - self.root.winfo_y())

    def _on_drag(self, ev: tk.Event) -> None:
        nx = ev.x_root - self._drag_origin[0]
        ny = ev.y_root - self._drag_origin[1]
        self.root.geometry(f"+{nx}+{ny}")

    def _save_pos(self, _ev: tk.Event) -> None:
        pos = {
            "x": int(self.root.winfo_x()),
            "y": int(self.root.winfo_y()),
            "w": self._size[0],
            "h": self._size[1],
        }
        self.service.update_config({"desktop_assistant_overlay_pos": pos})

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        if self._collapsed:
            self.body.pack_forget()
        else:
            self.body.pack(fill="both", expand=True, padx=8, pady=6)
        self._fit()

    def _on_mode_change(self) -> None:
        self.service.update_config({"desktop_assistant_mode": self.mode_var.get()})
        self._refresh_mode_warning()

    def _clear_card(self) -> None:
        self._pending_req_id = None
        self.confirm_frame.pack_forget()
        self._fit()

    def _on_stop(self) -> None:
        self.service.stop_session(reason="overlay_stop_button")
        self._clear_card()
        self.pointer.hide()
        self.lbl_status.configure(text="已停止，待执行授权已撤销")

    def _background(self, fn, kind: str) -> None:
        events = self._events
        def run():
            try:
                result = fn()
            except Exception:
                result = {"ok": False, "error": "request_failed"}
            events.put({"type": kind, "result": result})
        threading.Thread(target=run, daemon=True).start()

    def _on_confirm(self) -> None:
        request = self._pending_req_id
        if request:
            service = self.service
            self.pointer.hide()
            self._clear_card()
            self.lbl_status.configure(text="正在核验目标…")
            self._background(lambda: service.confirm_and_execute(request), "_executed")

    def _on_reject(self) -> None:
        if self._pending_req_id:
            self.service.reject_proposal(self._pending_req_id)
            self._clear_card()
            self.lbl_status.configure(text="已拒绝操作提案")

    def _on_send(self) -> None:
        text = self.entry.get().strip()
        if not text or self._busy or self._pending_req_id:
            return
        self.service._ensure_backend()
        self._busy = True
        self.entry.delete(0, "end")
        self._stream_text = ""
        self._set_out("正在准备回复…")
        codex = not self.local_demo.get()
        service = self.service
        self.badge_source.configure(text="Codex" if codex else "本地演示")
        self.lbl_status.configure(text="正在连接 Codex…" if codex else "本地演示")
        self._background(lambda: service.send_chat(text, use_codex=codex), "_sent")

    def _set_out(self, text: str) -> None:
        self.txt_out.configure(state="normal")
        self.txt_out.delete("1.0", "end")
        self.txt_out.insert("1.0", text)
        self.txt_out.see("end")
        self.txt_out.configure(state="disabled")

    def _drain_events(self) -> None:
        try:
            while True:
                ev = self._events.get_nowait()
                t = ev.get("type")
                if t == "close":
                    self.root.destroy()
                    return
                if t == "show":
                    self.root.deiconify()
                    if self._collapsed:
                        self._toggle_collapse()
                    self._fit()
                elif t == "space_switched":
                    self.entry.delete(0, "end")
                    self._stream_text = ""
                    self._set_out("")
                    self._selected = ""
                    self.target_button.configure(text="选择空白便笺")
                elif t == "mode":
                    self.mode_var.set(ev["mode"])
                    self._refresh_mode_warning()
                elif t == "_sent":
                    if not ev["result"].get("ok"):
                        self._busy = False
                        self.lbl_status.configure(text="请求未完成")
                        self._set_out("无法开始对话，请检查 Codex 登录和连接，或勾选「本地演示」。")
                    elif self._busy:
                        self.lbl_status.configure(text="正在回复…")
                elif t == "_executed":
                    result = ev["result"]
                    self.lbl_status.configure(text="已填写并核对文字" if result.get("verified") else "未完成，请检查目标、遮挡或急停热键")
                elif t == "turn_completed":
                    self._busy = False
                    if not self._pending_req_id:
                        self.lbl_status.configure(text="回复完成" if ev.get("status") == "completed" else "对话中断，请重试")
                elif t in ("error", "disconnected") and self._busy:
                    self._busy = False
                    self.lbl_status.configure(text="连接已中断")
                    self._set_out("Codex 未完成回复，请检查连接后重试。")
                elif t == "_ptr":
                    p = ev.get("payload")
                    if p:
                        if self._pointer_timer:
                            self.root.after_cancel(self._pointer_timer)
                        self._pointer_timer = self.root.after(5000, self.pointer.hide)
                        self.pointer.show_target(p["rect"], p.get("label", "目标输入区"))
                    else:
                        self.pointer.hide()
                elif t == "delta_batch":
                    for chunk in (ev.get("items") or {}).values():
                        self._stream_text += chunk
                    self._set_out(self._stream_text)
                elif t == "reconcile":
                    self._stream_text = str(ev.get("text") or "")
                    suffix = "（整段返回）" if ev.get("single_shot") else ""
                    self._set_out(self._stream_text)
                    if suffix:
                        self.lbl_status.configure(text=f"已完成{suffix}")
                elif t == "overlay_message":
                    m = ev.get("message") or {}
                    self.badge_source.configure(text=_SOURCE_LABELS.get(str(m.get("source")), "ChatGPT 工具消息"))
                    self._set_out(str(m.get("text") or ""))
                elif t == "proposal_pending":
                    p = ev.get("proposal") or {}
                    if self._collapsed:
                        self._toggle_collapse()
                    self._deadline = time.monotonic() + p.get("expires_in_sec", 0)
                    self._pending_req_id = p.get("request_id")
                    self.lbl_confirm.configure(
                        text=f"目标：{p.get('target_label')}\n拟输入：{p.get('text')}\n（将使用系统鼠标，仅本次有效）"
                    )
                    self.confirm_frame.pack(fill="x", pady=3, before=self.txt_out)
                    self._fit()
                    self.lbl_status.configure(text="等待本机确认…")
                elif t == "proposal_updated":
                    st = ev.get("status") or {}
                    if self._pending_req_id == st.get("request_id"):
                        self._clear_card()
                    self.lbl_status.configure(text="已核验" if st.get("verified") else "操作已结束，未确认写入")
                elif t == "stopped":
                    self._busy = False
                    self.pointer.hide()
                    self._clear_card()
                    if ev.get("reason") not in ("target_changed", "mode_downgraded"):
                        self.lbl_status.configure(text="已停止，待执行授权已撤销")
        except queue.Empty:
            pass
        if self._pending_req_id and time.monotonic() > self._deadline:
            self.service.reject_proposal(self._pending_req_id, "expired")
            self._clear_card()
            self.lbl_status.configure(text="确认已超时，请重新发起")
        if time.monotonic() >= self._next_maintenance:
            self._next_maintenance = time.monotonic() + 5
            if not self._busy and self.service.maybe_release_idle_executor():
                if self._selected:
                    self.lbl_status.configure(text="空闲已释放，请重新选择便笺")
                    self._selected = ""
                    self.target_button.configure(text="选择空白便笺")
        self.root.after(40, self._drain_events)

    def run(self) -> None:
        self.root.mainloop()
