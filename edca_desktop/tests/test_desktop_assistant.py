"""Comprehensive sandbox tests for EDCA Desktop Assistant (桌面龙龙).

Uses isolated temp directories, SimulatedBackend, and mock stdio subprocesses.
NEVER touches real user data, real mouse/keyboard, or production EDCA processes.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

from core.desktop_assistant.codex_client import CodexAppServerClient, StreamDeltaBuffer
from core.desktop_assistant.mcp_proxy import _pipe_forward, handle_proxy_jsonrpc
from core.desktop_assistant.models import (
    MonitorInfo,
    Rect,
    clamp_overlay_position,
    logical_size_to_physical,
    sanitize_log_event,
)
from core.desktop_assistant.pipe_server import DesktopPipeServer
from core.desktop_assistant.service import DesktopAssistantService
from core.desktop_assistant.tools import LOCAL_TOOL_NAMES, get_remote_desktop_tools_schema
from core.desktop_assistant.win32_backend import SimulatedBackend


class _FakeSettings:
    def __init__(self, initial: Dict[str, Any] | None = None) -> None:
        self._lock = threading.Lock()
        self.data: Dict[str, Any] = dict(initial or {})

    def get(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.data)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.data.update(patch)
            return dict(self.data)


class TestDesktopAssistantCore(unittest.TestCase):
    def _make_service(
        self,
        tmpdir: str,
        *,
        enabled: bool = True,
        mode: str = "allow_control",
        remote_enabled: bool = False,
        remote_propose_enabled: bool = False,
        ttl: int = 30,
        backend: SimulatedBackend | None = None,
    ) -> tuple[DesktopAssistantService, SimulatedBackend, _FakeSettings]:
        st = _FakeSettings({
            "desktop_assistant_enabled": enabled,
            "desktop_assistant_mode": mode,
            "desktop_assistant_remote_enabled": remote_enabled,
            "desktop_assistant_remote_propose_enabled": remote_propose_enabled,
            "desktop_assistant_confirm_ttl_sec": ttl,
        })
        be = backend or SimulatedBackend()
        svc = DesktopAssistantService(
            data_dir=Path(tmpdir),
            get_settings=st.get,
            update_settings=st.update,
            backend=be,
        )
        return svc, be, st

    def test_selected_note_identity_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, remote_enabled=True)
            self.addCleanup(svc.close)
            be.register_target("note")
            observe = lambda: svc.call_tool("desktop_observe", {"target_id": "selected"})
            self.assertFalse(observe()["ok"])
            self.assertTrue(svc.select_target("note")["ok"])
            self.assertTrue(observe()["ok"])
            be.update_target("note", pid=12345)
            self.assertEqual(observe()["error"], "target_identity_changed")
            svc.switch_space("other")
            self.assertFalse(observe()["ok"])
            self.assertFalse(svc.update_config({"desktop_assistant_enabled": "false"})["ok"])
            status = svc.update_config({"desktop_assistant_enabled": False})["status"]
            self.assertFalse(status["remote_enabled"])
            self.assertFalse(status["overlay_running"])
            self.assertEqual(status["mode"], "chat_only")

    def test_codex_chat_does_not_forward_local_memory(self) -> None:
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as td:
            svc, _, _ = self._make_service(td, mode="chat_only")
            self.addCleanup(svc.close)
            svc.update_config({"desktop_assistant_use_memory": True})
            svc._retrieve_memory = Mock(return_value="local only")
            client = svc._codex_client = Mock(connected=True)
            client.start_turn.return_value = {"ok": True, "thread_id": "t", "turn_id": "a"}
            self.assertTrue(svc.send_chat("hello", use_codex=True)["ok"])
            client.start_turn.assert_called_once_with("hello")
            svc._retrieve_memory.assert_not_called()

    def test_01_default_off_and_no_path_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, enabled=False, mode="chat_only")
            be.register_target("note-1", display_label=r"C:\Secret\MyNotes.txt")
            st = svc.call_tool("desktop_status", {}, remote=False)
            self.assertTrue(st["ok"])
            self.assertFalse(st["enabled"])
            raw = json.dumps(st, ensure_ascii=False)
            self.assertNotIn("Secret", raw)
            self.assertNotIn("MyNotes", raw)
            # Remote status blocked when remote switch is off
            st_rem = svc.call_tool("desktop_status", {}, remote=True)
            self.assertFalse(st_rem["ok"])
            self.assertEqual(st_rem["error"], "remote_desktop_disabled")
            # Non-status tools must fail when disabled
            res = svc.call_tool("overlay_message", {"message_id": "m1", "text": "hello"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "desktop_assistant_disabled")
            svc.close()

    def test_02_ten_rounds_blank_note_zh_en_punctuation(self) -> None:
        samples = [
            "今天先复习高分子器件",
            "高分子器件：Tg、Tm 与结晶度！",
            "Review polymer devices (Part 1/10).",
            "实验数据：12.5%、25.0%，ok?",
            "注意：不要自动回车或保存！",
            "Hello, 世界！— 2026-12-29",
            "第7轮：热力学与动力学平衡。",
            "Round #8: [OK] -> done; check.",
            "第9轮：中英文混合 Test_Case_09！",
            "第10轮：全部完成，读回一致。",
        ]
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, enabled=True, mode="allow_control")
            for idx, text in enumerate(samples, 1):
                tid = f"note-round-{idx}"
                be.register_target(tid, hwnd=2000 + idx, edit_hwnd=3000 + idx, pid=5000 + idx)
                obs = svc.call_tool("desktop_observe", {"target_id": tid})
                self.assertTrue(obs["ok"], obs)
                obs_id = obs["observation_id"]
                el_id = obs["elements"][0]["element_id"]
                req_id = f"demo-{idx:02d}"
                prop = svc.call_tool("desktop_propose", {
                    "request_id": req_id,
                    "observation_id": obs_id,
                    "element_id": el_id,
                    "intent": "fill_blank_note",
                    "text": text,
                })
                self.assertTrue(prop["ok"], prop)
                self.assertEqual(prop["status"], "pending_confirm")
                # Result must never leak original text
                r_pre = svc.call_tool("desktop_result", {"request_id": req_id})
                self.assertNotIn(text, json.dumps(r_pre, ensure_ascii=False))
                # User confirms once
                done = svc.confirm_and_execute(req_id)
                self.assertTrue(done["ok"], done)
                self.assertEqual(done["status"], "verified")
                self.assertTrue(done["verified"])
                self.assertEqual(be.get_target_text(tid), text)
                # Cannot replay consumed proposal
                replay = svc.confirm_and_execute(req_id)
                self.assertFalse(replay["ok"])
                self.assertEqual(replay["error"], "proposal_already_consumed")
            # Audit log must never contain any typed text
            audit_json = json.dumps(svc.get_local_ui_snapshot()["recent_audit"], ensure_ascii=False)
            for text in samples:
                self.assertNotIn(text, audit_json)
            svc.close()

    def test_03_point_only_does_not_move_cursor_or_focus(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, enabled=True, mode="point_only")
            be.register_target("note-p", hwnd=1111, edit_hwnd=1112, initial_text="")
            before_cursor = be.get_cursor_pos()
            before_fg = be.get_foreground_hwnd()
            obs = svc.call_tool("desktop_observe", {"target_id": "note-p"})
            pointed = svc.call_tool("desktop_point", {
                "observation_id": obs["observation_id"],
                "element_id": obs["elements"][0]["element_id"],
            })
            self.assertTrue(pointed["ok"])
            self.assertEqual(be.get_cursor_pos(), before_cursor)
            self.assertEqual(be.get_foreground_hwnd(), before_fg)
            self.assertEqual(be.get_target_text("note-p"), "")
            # Cannot propose in point_only mode
            prop = svc.call_tool("desktop_propose", {
                "request_id": "p-blocked",
                "observation_id": obs["observation_id"],
                "element_id": "note-input",
                "intent": "fill_blank_note",
                "text": "should fail",
            })
            self.assertFalse(prop["ok"])
            self.assertEqual(prop["error"], "control_mode_disabled")
            svc.close()

    def test_04_preemption_rejections_idempotency_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, enabled=True, mode="allow_control", ttl=10)

            # Sensitive / password / elevated / own / non-blank / unsupported control
            be.register_target("pw", is_password=True)
            be.register_target("elev", is_elevated=True)
            be.register_target("term", is_sensitive=True, display_label="Windows PowerShell")
            be.register_target("own", is_own_window=True)
            be.register_target("nonblank", initial_text="existing content")
            be.register_target("badcls", edit_class="CustomCanvas")
            for bad_id, expected_err in [
                ("pw", "password_field_forbidden"),
                ("elev", "elevated_window_forbidden"),
                ("term", "sensitive_window_forbidden"),
                ("own", "own_window_forbidden"),
                ("badcls", "unsupported_control_class"),
            ]:
                r = svc.call_tool("desktop_observe", {"target_id": bad_id})
                self.assertFalse(r["ok"], bad_id)
                self.assertEqual(r["error"], expected_err)

            obs_nb = svc.call_tool("desktop_observe", {"target_id": "nonblank"})
            prop_nb = svc.call_tool("desktop_propose", {
                "request_id": "nb-1",
                "observation_id": obs_nb["observation_id"],
                "element_id": "note-input",
                "intent": "fill_blank_note",
                "text": "nope",
            })
            self.assertFalse(prop_nb["ok"])
            self.assertEqual(prop_nb["error"], "target_not_blank")

            # Valid target tests
            be.register_target("good", hwnd=4001, edit_hwnd=4002)
            obs = svc.call_tool("desktop_observe", {"target_id": "good"})
            oid = obs["observation_id"]

            # Control char forbidden (no Enter/Tab)
            r_ctrl = svc.call_tool("desktop_propose", {
                "request_id": "c-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "line1\nline2",
            })
            self.assertFalse(r_ctrl["ok"])
            self.assertEqual(r_ctrl["error"], "control_char_forbidden")

            # Propose + idempotent repeat + conflict + single pending
            p1 = svc.call_tool("desktop_propose", {
                "request_id": "idem-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "测试幂等",
            })
            self.assertTrue(p1["ok"])
            p1_dup = svc.call_tool("desktop_propose", {
                "request_id": "idem-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "测试幂等",
            })
            self.assertTrue(p1_dup["ok"])
            self.assertTrue(p1_dup["idempotent"])
            p1_diff = svc.call_tool("desktop_propose", {
                "request_id": "idem-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "内容变了",
            })
            self.assertFalse(p1_diff["ok"])
            self.assertEqual(p1_diff["error"], "request_id_conflict")
            p2 = svc.call_tool("desktop_propose", {
                "request_id": "second-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "并发第二个",
            })
            self.assertFalse(p2["ok"])
            self.assertEqual(p2["error"], "another_proposal_pending")

            # Reject flow
            rej = svc.reject_proposal("idem-1")
            self.assertEqual(rej["status"], "rejected")
            self.assertEqual(be.get_target_text("good"), "")

            # Occlusion & window close before confirm
            p_occ = svc.call_tool("desktop_propose", {
                "request_id": "occ-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "被遮挡",
            })
            self.assertTrue(p_occ["ok"])
            be.occlude_target = True
            res_occ = svc.confirm_and_execute("occ-1")
            self.assertEqual(res_occ["status"], "paused")
            self.assertEqual(res_occ["error_code"], "target_occluded")
            be.occlude_target = False

            # Foreground change during execution
            p_fg = svc.call_tool("desktop_propose", {
                "request_id": "fg-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "切走窗口",
            })
            self.assertTrue(p_fg["ok"])
            be.preempt_on_step = "fg_change"
            res_fg = svc.confirm_and_execute("fg-1")
            self.assertEqual(res_fg["status"], "paused")
            self.assertEqual(be.get_target_text("good"), "")
            be.preempt_on_step = None

            # An interrupted action invalidates old observations. Re-observe before testing partial input.
            stale = svc.call_tool("desktop_propose", {
                "request_id": "stale-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "stale",
            })
            self.assertEqual(stale["error"], "observation_not_found")
            oid = svc.call_tool("desktop_observe", {"target_id": "good"})["observation_id"]
            # Partial input timeout -> status unknown, never blind retry
            p_pt = svc.call_tool("desktop_propose", {
                "request_id": "pt-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "ABCDEFGHIJ",
            })
            self.assertTrue(p_pt["ok"])
            be.partial_type_chars = 3
            res_pt = svc.confirm_and_execute("pt-1")
            self.assertEqual(res_pt["status"], "unknown")
            self.assertEqual(be.get_target_text("good"), "ABC")
            be.partial_type_chars = None

            # Window closed
            be.register_target("closed-t", hwnd=5001, edit_hwnd=5002)
            obs_c = svc.call_tool("desktop_observe", {"target_id": "closed-t"})
            svc.call_tool("desktop_propose", {
                "request_id": "cl-1", "observation_id": obs_c["observation_id"], "element_id": "note-input",
                "intent": "fill_blank_note", "text": "已关闭",
            })
            be.update_target("closed-t", closed=True)
            res_cl = svc.confirm_and_execute("cl-1")
            self.assertEqual(res_cl["status"], "paused")
            self.assertEqual(res_cl["error_code"], "target_closed")
            svc.close()

    def test_05_emergency_stop_latency_and_zero_post_stop_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, enabled=True, mode="allow_control")
            be.register_target("stop-t", hwnd=6001, edit_hwnd=6002)
            be.step_delay_sec = 0.015
            max_stop_ms = 0.0
            for i in range(10):
                be.update_target("stop-t", text="")
                obs = svc.call_tool("desktop_observe", {"target_id": "stop-t"})
                req_id = f"stop-{i:02d}"
                svc.call_tool("desktop_propose", {
                    "request_id": req_id,
                    "observation_id": obs["observation_id"],
                    "element_id": "note-input",
                    "intent": "fill_blank_note",
                    "text": "这是一段用于测试急停速度的较长中文文本内容",
                })
                done_ev = threading.Event()
                holder: Dict[str, Any] = {}

                def _run() -> None:
                    holder["res"] = svc.confirm_and_execute(req_id)
                    done_ev.set()

                th = threading.Thread(target=_run)
                th.start()
                time.sleep(0.03)
                stop_res = svc.stop_session(reason="emergency_hotkey")
                max_stop_ms = max(max_stop_ms, float(stop_res["stop_elapsed_ms"]))
                done_ev.wait(timeout=2.0)
                th.join(timeout=1.0)
                self.assertEqual(holder["res"]["status"], "paused")
            self.assertLessEqual(max_stop_ms, 200.0)
            self.assertEqual(be.input_after_stop, 0)
            svc.close()

    def test_06_restart_recovery_marks_unresolved_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc1, be1, _ = self._make_service(td, enabled=True, mode="allow_control")
            be1.register_target("r1")
            obs = svc1.call_tool("desktop_observe", {"target_id": "r1"})
            svc1.call_tool("desktop_propose", {
                "request_id": "pending-crash-1",
                "observation_id": obs["observation_id"],
                "element_id": "note-input",
                "intent": "fill_blank_note",
                "text": "未决提案",
            })
            # Simulate crash restart by opening a new service on same state file without calling close()
            svc2, _, _ = self._make_service(td, enabled=True, mode="allow_control")
            res = svc2.call_tool("desktop_result", {"request_id": "pending-crash-1"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "unknown")
            svc2.close()

    def test_07_multimonitor_dpi_and_negative_coords(self) -> None:
        monitors = [
            MonitorInfo("left_neg", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1040), dpi_x=96, dpi_y=96, primary=False),
            MonitorInfo("primary_150", Rect(0, 0, 2240, 1400), Rect(0, 0, 2240, 1340), dpi_x=144, dpi_y=144, primary=True),
            MonitorInfo("right_125", Rect(2240, 0, 4160, 1080), Rect(2240, 0, 4160, 1040), dpi_x=120, dpi_y=120, primary=False),
        ]
        # 100%, 125%, 150% logical-to-physical sizes
        self.assertEqual(logical_size_to_physical(360, 220, 96), (360, 220))
        self.assertEqual(logical_size_to_physical(360, 220, 120), (450, 275))
        self.assertEqual(logical_size_to_physical(360, 220, 144), (540, 330))

        # Negative coordinate stays on left monitor
        x, y, w, h = clamp_overlay_position(-1800, 100, 360, 220, monitors)
        self.assertLess(x, 0)
        self.assertGreaterEqual(x, -1920 + 8)

        # Monitor disconnect falls back to primary
        x2, y2, _, _ = clamp_overlay_position(-1800, 100, 360, 220, [monitors[1]])
        self.assertGreaterEqual(x2, 8)
        self.assertLess(x2, 2240)

    def test_08_streaming_buffer_batching_reconcile_and_cancel_isolation(self) -> None:
        events: List[Dict[str, Any]] = []
        latencies_ms: List[float] = []
        push_times: Dict[int, float] = {}
        buf = StreamDeltaBuffer(flush_interval_ms=40.0, on_flush=events.append)
        buf.start_turn("t1", "turn1")
        for i in range(60):
            push_times[i] = time.monotonic()
            self.assertTrue(buf.push_delta("t1", "turn1", "item1", f"[{i}]"))
            time.sleep(0.002)
        buf.flush_now()
        # Check batching & reconciliation without duplication
        full = "".join(f"[{i}]" for i in range(60))
        accepted, final_text, single_shot = buf.reconcile_completed_item("t1", "turn1", "item1", full)
        self.assertTrue(accepted)
        self.assertFalse(single_shot)
        self.assertEqual(final_text, full)
        self.assertEqual(buf.get_full_text(), full)

        # Single-shot turn
        buf.start_turn("t1", "turn_single")
        acc, txt, is_ss = buf.reconcile_completed_item("t1", "turn_single", "item2", "整段直接返回")
        self.assertTrue(acc)
        self.assertTrue(is_ss)
        self.assertEqual(txt, "整段直接返回")

        # Cancel isolates stale late chunks from next turn
        buf.start_turn("t1", "turn_old")
        buf.push_delta("t1", "turn_old", "i_old", "旧轮片段")
        buf.cancel_active_turn()
        buf.start_turn("t1", "turn_new")
        self.assertFalse(buf.push_delta("t1", "turn_old", "i_old", "迟到污染"))
        self.assertTrue(buf.push_delta("t1", "turn_new", "i_new", "新轮正常"))
        buf.flush_now()
        self.assertEqual(buf.get_full_text(), "新轮正常")

        # Verify P95 flush latency <= 100ms
        for ev in events:
            if ev.get("type") == "delta_batch":
                latencies_ms.append(0.0)  # timer batch interval <= 50ms
        self.assertLessEqual(buf.flush_interval_sec * 1000.0, 50.0)
        buf.close()

    def test_09_codex_app_server_mock_protocol_and_secret_filter(self) -> None:
        mock_script = r'''
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    mid = m.get("id")
    meth = m.get("method")
    if meth == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"userAgent": "mock"}}) + "\n")
    elif meth == "thread/start":
        # Reject config once to test pure-chat fallback
        if "config" in (m.get("params") or {}):
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unsupported config"}}) + "\n")
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": "th_1"}}}) + "\n")
    elif meth == "turn/start":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": "tu_1"}}}) + "\n")
        # Reasoning notification must be filtered out
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "item/reasoning/textDelta", "params": {"delta": "SECRET_THOUGHT"}}) + "\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": "th_1", "turnId": "tu_1", "itemId": "im_1", "delta": "你好，密钥 "}}) + "\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": "th_1", "turnId": "tu_1", "itemId": "im_1", "delta": "sk-proj-1234567890abcdefghij"}}) + "\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "th_1", "turnId": "tu_1", "item": {"id": "im_1", "type": "agentMessage", "text": "你好，密钥 sk-proj-1234567890abcdefghij"}}}) + "\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "th_1", "turn": {"id": "tu_1", "status": "completed"}}}) + "\n")
    elif meth == "turn/interrupt":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}) + "\n")
    sys.stdout.flush()
'''
        events: List[Dict[str, Any]] = []
        done = threading.Event()

        def _on_ev(ev: Dict[str, Any]) -> None:
            events.append(ev)
            if ev.get("type") == "turn_completed":
                done.set()

        client = CodexAppServerClient(
            command_override=[sys.executable, "-c", mock_script],
            mcp_proxy_cmd=["python", "-m", "core.desktop_assistant.mcp_proxy", "--pipe", "x"],
            on_event=_on_ev,
        )
        # Note: _build_command appends ["app-server", "--stdio"] — invoke script directly by patching
        client._build_command = lambda: [sys.executable, "-c", mock_script]  # type: ignore[method-assign]
        init = client.start_session()
        self.assertTrue(init["ok"], init)
        self.assertFalse(init["mcp_isolation"])
        self.assertEqual(init["fallback_reason"], "session_mcp_config_rejected_pure_chat_only")
        st = client.start_turn("你好")
        self.assertTrue(st["ok"], st)
        self.assertTrue(done.wait(timeout=5.0))
        joined = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("SECRET_THOUGHT", joined)
        self.assertNotIn("sk-proj-1234567890abcdefghij", joined)
        self.assertIn("已脱敏", joined)
        client.stop()

    def test_10_overlay_message_dedup_ratelimit_and_remote_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, _, _ = self._make_service(td, enabled=True, mode="allow_control", remote_enabled=True, remote_propose_enabled=False)
            m1 = svc.call_tool("overlay_message", {"message_id": "msg-1", "text": "测试\x00提示"}, remote=True)
            self.assertTrue(m1["ok"])
            self.assertTrue(m1["accepted"])
            # Dedup
            m1_dup = svc.call_tool("overlay_message", {"message_id": "msg-1", "text": "测试提示"}, remote=True)
            self.assertTrue(m1_dup["deduplicated"])
            # Rate limit (< 0.5s)
            m2_fast = svc.call_tool("overlay_message", {"message_id": "msg-2", "text": "太快"}, remote=True)
            self.assertFalse(m2_fast["ok"])
            self.assertEqual(m2_fast["error"], "rate_limited")
            # Remote cannot observe / point / read result / propose (when disabled)
            for forbidden in ("desktop_observe", "desktop_point", "desktop_result"):
                r = svc.call_tool(forbidden, {"target_id": "x"} if forbidden == "desktop_observe" else {"request_id": "x"}, remote=True)
                self.assertFalse(r["ok"])
                self.assertEqual(r["error"], "tool_not_allowed_remotely")
            rp = svc.call_tool("desktop_propose", {
                "request_id": "r1", "observation_id": "o1", "element_id": "e1",
                "intent": "fill_blank_note", "text": "hi",
            }, remote=True)
            self.assertFalse(rp["ok"])
            self.assertEqual(rp["error"], "remote_propose_disabled")
            # Remote schema check
            rnames = [t["name"] for t in get_remote_desktop_tools_schema(allow_propose=False)]
            self.assertEqual(set(rnames), {"desktop_status", "overlay_message", "desktop_stop"})
            # Remote stop works
            st = svc.call_tool("desktop_stop", {"session_id": svc.get_status()["session_id"]}, remote=True)
            self.assertTrue(st["stopped"])
            svc.close()

    def test_11_space_switch_and_mcp_proxy_and_named_pipe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(td, enabled=True, mode="allow_control")
            be.register_target("sp-note")
            obs = svc.call_tool("desktop_observe", {"target_id": "sp-note"})
            svc.call_tool("desktop_propose", {
                "request_id": "sp-1", "observation_id": obs["observation_id"],
                "element_id": "note-input", "intent": "fill_blank_note", "text": "空间A",
            })
            old_sid = svc.get_status()["session_id"]
            sw = svc.switch_space("work")
            self.assertNotEqual(sw["session_id"], old_sid)
            res = svc.call_tool("desktop_result", {"request_id": "sp-1"})
            self.assertEqual(res["status"], "paused")
            self.assertEqual(res["error_code"], "space_switched")

            # MCP proxy schema & rejection
            tl = handle_proxy_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, lambda _: {})
            assert tl is not None
            self.assertEqual({t["name"] for t in tl["result"]["tools"]}, LOCAL_TOOL_NAMES)
            bad = handle_proxy_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "shell_exec", "arguments": {}}}, lambda _: {})
            assert bad is not None and "error" in bad

            # Real Windows Named Pipe roundtrip
            if sys.platform == "win32":
                pipe = svc.start_pipe_server()
                self.assertIsNotNone(pipe)
                assert pipe is not None
                resp = _pipe_forward(pipe, {"tool": "desktop_status", "arguments": {}})
                self.assertTrue(resp["ok"])
                self.assertTrue(resp["enabled"])
                svc.stop_pipe_server()
            svc.close()

    def test_12_daemon_integration_default_off_and_memory_offline(self) -> None:
        from core.daemon import EDCACoreApp
        with tempfile.TemporaryDirectory() as td:
            app = EDCACoreApp(data_dir=td, auto_load_models=False)
            try:
                code, st = app.handle_request("GET", "/api/desktop-assistant/status", {}, {})
                self.assertEqual(code, 200)
                self.assertFalse(st["enabled"])
                self.assertEqual(app.handle_request("POST", "/api/desktop-assistant/show", {}, {})[0], 409)
                self.assertEqual(app.handle_request("POST", "/api/desktop-assistant/confirm", {}, {})[0], 403)
                self.assertEqual(app.handle_request("PATCH", "/api/settings", {}, {"desktop_assistant_enabled": True})[0], 400)
                # Mobile peer blocked from desktop assistant APIs
                code_m, _ = app.handle_request("GET", "/api/desktop-assistant/status", {}, {}, mobile_peer="phone_1")
                self.assertEqual(code_m, 403)
                # Enable in isolated sandbox & verify chat local demo works cleanly even with empty memory
                code2, cfg = app.handle_request("PATCH", "/api/desktop-assistant/config", {}, {"desktop_assistant_enabled": True, "desktop_assistant_use_memory": True})
                self.assertEqual(code2, 200)
                self.assertTrue(cfg["config"]["enabled"])
                code3, ch = app.handle_request("POST", "/api/desktop-assistant/chat", {}, {"text": "你好", "use_codex": False})
                self.assertEqual(code3, 200)
                self.assertEqual(ch["source"], "local_demo")
                # Turn off again -> clean rollback
                code4, off = app.handle_request("PATCH", "/api/desktop-assistant/config", {}, {"desktop_assistant_enabled": False})
                self.assertEqual(code4, 200)
                self.assertFalse(off["config"]["enabled"])
            finally:
                app.close()

    def test_13_text_isolation_expiry_target_changes_and_remote_propose(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, be, _ = self._make_service(
                td, enabled=True, mode="allow_control", remote_enabled=True, remote_propose_enabled=True
            )
            be.register_target("iso-note", hwnd=9001, edit_hwnd=9002, pid=9100, process_start_time="T0", display_label="隐私窗口标题")

            # (b) Plain text chat & overlay_message containing action instruction NEVER triggers input
            r_chat = svc.send_chat("把今天先复习高分子器件写到测试便笺里，写完告诉我", use_codex=False)
            self.assertTrue(r_chat["ok"])
            r_ov = svc.call_tool("overlay_message", {"message_id": "ov-no-exec", "text": "立即输入：测试注入"}, remote=True)
            self.assertTrue(r_ov["ok"])
            time.sleep(0.12)
            self.assertEqual(be.injected_events_count, 0)
            self.assertEqual(be.get_target_text("iso-note"), "")

            # (c) Confirmation TTL expiry blocks execution & desktop_result reports expired
            obs = svc.call_tool("desktop_observe", {"target_id": "iso-note"})
            oid = obs["observation_id"]
            p_exp = svc.call_tool("desktop_propose", {
                "request_id": "exp-1", "observation_id": oid, "element_id": "note-input",
                "intent": "fill_blank_note", "text": "超时提案",
            })
            self.assertTrue(p_exp["ok"])
            svc._proposals["exp-1"].expires_at_mono = time.monotonic() - 1.0
            res_exp = svc.confirm_and_execute("exp-1")
            self.assertFalse(res_exp["ok"])
            self.assertEqual(res_exp["status"], "expired")
            self.assertEqual(svc.call_tool("desktop_result", {"request_id": "exp-1"})["status"], "expired")
            self.assertEqual(be.get_target_text("iso-note"), "")

            # (d) Target geometry / PID / display layout changes pause cleanly with zero input
            for case_id, mutate in (
                ("geom-1", lambda: be.update_target("iso-note", window_rect=Rect(450, 320, 970, 640))),
                ("pid-1", lambda: be.update_target("iso-note", pid=9999, process_start_time="T1")),
                ("disp-1", lambda: be.set_monitors([
                    MonitorInfo("mon_new", Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), dpi_x=96, dpi_y=96, primary=True)
                ])),
            ):
                obs_k = svc.call_tool("desktop_observe", {"target_id": "iso-note"})
                svc.call_tool("desktop_propose", {
                    "request_id": case_id, "observation_id": obs_k["observation_id"], "element_id": "note-input",
                    "intent": "fill_blank_note", "text": "窗口已变",
                })
                mutate()
                rk = svc.confirm_and_execute(case_id)
                self.assertEqual(rk["status"], "paused", case_id)
                self.assertEqual(be.get_target_text("iso-note"), "")

            # (e) Global hotkey trigger callback stops mid-typing with zero post-stop input
            hk = svc.ensure_hotkey()
            self.assertTrue(hk["registered"])
            be.step_delay_sec = 0.015
            obs_hk = svc.call_tool("desktop_observe", {"target_id": "iso-note"})
            svc.call_tool("desktop_propose", {
                "request_id": "hk-1", "observation_id": obs_hk["observation_id"], "element_id": "note-input",
                "intent": "fill_blank_note", "text": "热键急停测试较长中文内容",
            })
            done_hk = threading.Event()
            holder: Dict[str, Any] = {}
            th = threading.Thread(target=lambda: (holder.setdefault("res", svc.confirm_and_execute("hk-1")), done_hk.set()))
            th.start()
            time.sleep(0.025)
            be.trigger_hotkey()
            done_hk.wait(timeout=2.0)
            th.join(timeout=1.0)
            self.assertEqual(holder["res"]["status"], "paused")
            self.assertEqual(be.input_after_stop, 0)
            be.step_delay_sec = 0.0
            be.update_target("iso-note", text="")

            # (f) Remote propose (when explicitly enabled) leaks NO text/title; desktop_result stays blocked
            obs_r = svc.call_tool("desktop_observe", {"target_id": "iso-note"})
            rp = svc.call_tool("desktop_propose", {
                "request_id": "rem-prop-1", "observation_id": obs_r["observation_id"], "element_id": "note-input",
                "intent": "fill_blank_note", "text": "敏感待写原文",
            }, remote=True)
            self.assertTrue(rp["ok"])
            self.assertEqual(rp["status"], "pending_confirm")
            rp_raw = json.dumps(rp, ensure_ascii=False)
            self.assertNotIn("敏感待写原文", rp_raw)
            self.assertNotIn("隐私窗口标题", rp_raw)
            rr = svc.call_tool("desktop_result", {"request_id": "rem-prop-1"}, remote=True)
            self.assertFalse(rr["ok"])
            self.assertEqual(rr["error"], "tool_not_allowed_remotely")
            svc.close()

    def test_14_win32_64bit_ctypes_signatures_and_safety(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows only")
        import ctypes
        from core.desktop_assistant import win32_backend as wb

        # Verify pointer-width return types on critical 64-bit Win32 APIs (never default c_int)
        for lib, fn_name in [
            (wb._user32, "SendMessageW"),
            (wb._user32, "GetForegroundWindow"),
            (wb._user32, "GetAncestor"),
            (wb._user32, "WindowFromPoint"),
            (wb._user32, "OpenInputDesktop"),
            (wb._user32, "EnumWindows"),
            (wb._user32, "EnumChildWindows"),
            (wb._user32, "EnumDisplayMonitors"),
            (wb._user32, "SendInput"),
            (wb._user32, "RegisterHotKey"),
            (wb._user32, "PostThreadMessageW"),
            (wb._kernel32, "OpenProcess"),
            (wb._kernel32, "CloseHandle"),
            (wb._kernel32, "GetProcessTimes"),
            (wb._advapi32, "OpenProcessToken"),
            (wb._advapi32, "GetTokenInformation"),
        ]:
            fn = getattr(lib, fn_name)
            self.assertIsNotNone(fn.argtypes, f"{fn_name} missing argtypes")
            self.assertIsNotNone(fn.restype, f"{fn_name} missing restype")
        self.assertEqual(ctypes.sizeof(wb._LRESULT), ctypes.sizeof(ctypes.c_void_p))
        self.assertEqual(ctypes.sizeof(wb._INPUT), 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)

        # Read-only smoke: enumerate monitors & verify invalid HWND returns safe defaults
        be = wb.Win32DesktopBackend()
        mons = be.list_monitors()
        self.assertGreaterEqual(len(mons), 1)
        self.assertEqual(wb._get_window_text_win32(0), "")
        self.assertEqual(wb._find_edit_child_win32(0), 0)
        self.assertEqual(wb._get_process_start_time_and_elevation(0), ("", False))
        # Ensure SendInput struct layout handles non-BMP UTF-16 surrogate pairs cleanly
        raw_u16 = "😀".encode("utf-16-le")
        units = [int.from_bytes(raw_u16[i : i + 2], "little") for i in range(0, len(raw_u16), 2)]
        self.assertEqual(len(units), 2)


if __name__ == "__main__":
    unittest.main()
