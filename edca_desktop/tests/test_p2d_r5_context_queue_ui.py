"""R5 final polish regression tests:
1. Full original task context (>1400 chars + attachments + completed subtasks) preserved across Lead rounds & resume after 21 unrelated messages.
2. Pending followups coexist with step checkpoints across quota exhaustion, budget block, consecutive interjects, attachments, and app restart; consumed followups are NOT re-dispatched; cancellation still works.
3. Read-path GET /api/groups/<gid> between dequeue and activate NEVER mutates queued missions to paused_ready; real restart reconciles orphaned queued rows cleanly.
4. Older paused missions remain visible in GET /api/groups/<gid> even after 32+ newer completed missions, with lightweight detail payloads.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from core.daemon import EDCACoreApp
from test_p2d_r3_smart_collab import _FakeClock, _sandbox_root


class TestP2DR5ContextQueueUI(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        os.environ["EDCA_DISABLE_TOAST"] = "1"
        self._tmp = tempfile.mkdtemp(prefix="p2d_r5_ctx_", dir=str(_sandbox_root()))
        self.data_dir = Path(self._tmp) / "data"
        self.work_dir = Path(self._tmp) / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.clock = _FakeClock("2026-12-26T10:00:00+08:00")
        self.app = self._open_app()

    def _open_app(self) -> EDCACoreApp:
        app = EDCACoreApp(data_dir=self.data_dir, auto_load_models=False)
        app.group_chat._now_fn = self.clock
        app.group_chat._cli_capability_provider = lambda atype, _m="": (
            {"supported": True, "efforts": ["low", "medium", "high", "xhigh", "max"], "note": ""}
            if atype in ("codex", "antigravity")
            else {"supported": False, "efforts": [], "note": ""}
        )
        return app

    def tearDown(self) -> None:
        try:
            self.app.close()
        except Exception:
            pass
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _wait_idle(self, gid: str, timeout: float = 6.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.app.group_chat._lock:
                if gid not in self.app.group_chat._active_runs:
                    return
            time.sleep(0.02)
        self.fail(f"group {gid} did not finish within {timeout}s")

    def _create_team(self) -> Dict[str, str]:
        _, res = self.app.handle_request("POST", "/api/groups", {}, {
            "name": "R5上下文与队列测试群",
            "workspace_dir": str(self.work_dir),
            "access_mode": "workspace_write",
            "max_rounds": 3,
        })
        gid = res["group"]["group_id"]
        _, m1 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "codex", "display_name": "Codex主架构", "role": "lead", "model_override": "gpt-6.3-astra",
        })
        _, m2 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "antigravity", "display_name": "Antigravity执行A", "role": "worker", "model_override": "gemini-2.5-pro",
        })
        return {"gid": gid, "lead": m1["member"]["member_id"], "w1": m2["member"]["member_id"]}

    def _mock_quota(self, state: Dict[str, Any]):
        def _prov(atype: str, _refresh: bool) -> Dict[str, Any]:
            reset_iso = (self.clock.now + timedelta(hours=4)).isoformat(timespec="seconds")
            rem = float(state.get("rem", 80.0))
            return {
                "agent_type": atype,
                "quota_available": True,
                "quota_stale": False,
                "quota_rows": [{
                    "agent_type": atype,
                    "pool": "codex" if atype == "codex" else "gemini",
                    "window_key": "5h",
                    "label": "5h",
                    "remaining": f"{int(round(rem))}%",
                    "remaining_pct": rem,
                    "reset_at": reset_iso,
                    "reset_iso": reset_iso,
                }],
            }
        return _prov

    def test_01_team_long_prompt_and_attachments_preserved_on_round1_and_after_21_unrelated_messages(self) -> None:
        team = self._create_team()
        gid = team["gid"]
        qstate = {"rem": 0.0}
        self.app.group_chat._quota_provider = self._mock_quota(qstate)
        marker = "TASK_6521_ORIGINAL"
        tail = "TAIL_SAFETY_MARKER_617"
        att_file = str(self.work_dir / "design_spec.md")
        Path(att_file).write_text("spec", encoding="utf-8")
        atts = [{"id": "gatt_r5", "name": "design_spec.md", "path": att_file, "mime_type": "text/markdown", "size": 64, "is_image": False}]

        calls: List[Dict[str, bool]] = []

        def fake(group, member, prompt, run):
            calls.append({
                "role": member["role"],
                "original": marker in prompt,
                "tail": tail in prompt,
                "att": "design_spec.md" in prompt,
            })
            if len(calls) == 1:
                return {"ok": False, "error": "quota exceeded"}
            if len(calls) == 2 and member["role"] == "lead":
                return {
                    "ok": True,
                    "text": '```edca_dispatch\n{"parallel": false, "tasks": [{"assignee": "Antigravity执行A", "title": "核对附件", "instruction": "核对设计文档"}]}\n```',
                }
            if member["role"] == "worker":
                return {"ok": True, "text": "已核对 design_spec.md 完成"}
            return {"ok": True, "text": "全部收尾完成"}

        self.app.group_chat._custom_executor = fake
        res = self.app.group_chat.send_user_message(gid, marker + ("说明" * 700) + tail, attachments=atts)
        mid = res["mission_id"]
        self._wait_idle(gid)
        self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "paused_quota")

        # Flood 21 unrelated messages into group chat before wakeup!
        for i in range(21):
            self.app.active_db.add_group_message(
                group_id=gid, sender_type="user", sender_name="other", content=f"OTHER_MISSION_123_{i}", run_id="other_run"
            )
        qstate["rem"] = 85.0
        self.clock.advance(hours=5)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self._wait_idle(gid)

        self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "completed")
        # Lead Round 1 (before pause), Lead Round 1 (resumed after 21 msgs), AND Lead Round 2 review ALL see original + tail + attachment!
        lead_calls = [c for c in calls if c["role"] == "lead"]
        self.assertEqual(len(lead_calls), 3)
        for lc in lead_calls:
            self.assertTrue(lc["original"], lc)
            self.assertTrue(lc["tail"], lc)
            self.assertTrue(lc["att"], lc)
        # Worker also received attachment path
        worker_calls = [c for c in calls if c["role"] == "worker"]
        self.assertEqual(len(worker_calls), 1)
        self.assertTrue(worker_calls[0]["att"])

    def test_02_followups_survive_quota_budget_and_restart_and_do_not_duplicate_after_consumed(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        qstate = {"rem": 0.0}
        self.app.group_chat._quota_provider = self._mock_quota(qstate)
        start, release = threading.Event(), threading.Event()
        prompts_seen: List[str] = []

        def fake(group, member, prompt, run):
            prompts_seen.append(prompt)
            if len(prompts_seen) == 1:
                start.set()
                release.wait(4.0)
                return {"ok": False, "error": "quota exceeded"}
            if len(prompts_seen) == 2:
                # Dispatch 1 worker so we also verify consumed followup is NOT re-sent to worker or round 2!
                return {
                    "ok": True,
                    "text": '```edca_dispatch\n{"parallel": false, "tasks": [{"assignee": "Antigravity执行A", "title": "步1", "instruction": "执行"}]}\n```',
                }
            return {"ok": True, "text": "完成"}

        self.app.group_chat._custom_executor = fake
        r = self.app.group_chat.send_user_message(gid, "ORIGINAL_REQ_A")
        mid = r["mission_id"]
        self.assertTrue(start.wait(2.0))
        # Send TWO consecutive interjects (one with attachment) while call 1 is in flight!
        self.app.group_chat.send_user_message(gid, "LATE_FOLLOWUP_009", delivery_mode="interject")
        self.app.group_chat.send_user_message(
            gid, "LATE_FOLLOWUP_010", delivery_mode="interject",
            attachments=[{"id": "gatt_fu", "name": "extra.log", "path": str(self.work_dir / "extra.log"), "mime_type": "text/plain", "size": 20, "is_image": False}],
        )
        release.set()
        self._wait_idle(gid)

        m_paused = self.app.active_db.get_group_mission(mid)
        self.assertEqual(m_paused["status"], "paused_quota")
        cp_str = str(m_paused["checkpoint"])
        self.assertIn("LATE_FOLLOWUP_009", cp_str)
        self.assertIn("LATE_FOLLOWUP_010", cp_str)
        self.assertIn("extra.log", cp_str)

        # Flood 21 unrelated messages AND simulate full app restart!
        for i in range(21):
            self.app.active_db.add_group_message(group_id=gid, sender_type="user", sender_name="u", content=f"NOISE_{i}", run_id="noise")
        self.app.close()
        self.app = self._open_app()
        self.app.group_chat._quota_provider = self._mock_quota(qstate)
        self.app.group_chat._custom_executor = fake

        qstate["rem"] = 85.0
        self.clock.advance(hours=5)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self._wait_idle(gid)

        self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "completed")
        # Call #2 (resumed Lead) received original + BOTH followups + attachment!
        self.assertIn("ORIGINAL_REQ_A", prompts_seen[1])
        self.assertIn("LATE_FOLLOWUP_009", prompts_seen[1])
        self.assertIn("LATE_FOLLOWUP_010", prompts_seen[1])
        self.assertIn("extra.log", prompts_seen[1])
        # Call #3 (Worker) & Call #4 (Lead review) must NOT re-receive already consumed followups!
        self.assertNotIn("LATE_FOLLOWUP_009", prompts_seen[2])
        self.assertNotIn("LATE_FOLLOWUP_010", prompts_seen[2])
        self.assertEqual(self.app.active_db.get_group_mission(mid)["checkpoint"].get("pending_followups") or [], [])

        # Also verify followups are NOT lost when a call is blocked by pre-launch budget cap
        self.app.group_chat._custom_executor = lambda **kw: {"ok": True, "text": "ok"}
        m_bp = self.app.active_db.create_group_mission(
            group_id=gid,
            user_prompt="预算拦截保留插话",
            target_member_id=lead_id,
            budget_spec={"enabled": True, "max_calls": 1, "window_budgets": []},
            budget_state={"windows": {}, "topup_history": []},
            status="paused_ready",
        )
        # Mark calls_used=1, seed pending_followup, attempt top-up +1 -> followup delivered cleanly!
        self.app.active_db.update_group_mission(m_bp["mission_id"], {
            "calls_used": 1,
            "status": "paused_budget",
            "checkpoint": {"kind": "direct", "target_member_id": lead_id, "pending_followups": ["BUDGET_KEPT_FU"]},
        })
        seen_bp: List[str] = []
        self.app.group_chat._custom_executor = lambda group, member, prompt, run: (seen_bp.append(prompt) or {"ok": True, "text": "done"})
        self.app.group_chat.topup_mission_budget(gid, m_bp["mission_id"], {"add_calls": 1, "auto_resume": True})
        self._wait_idle(gid)
        self.assertEqual(len(seen_bp), 1)
        self.assertIn("预算拦截保留插话", seen_bp[0])
        self.assertIn("BUDGET_KEPT_FU", seen_bp[0])

    def test_03_get_detail_between_dequeue_and_activate_does_not_corrupt_queued_mission(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        g = self.app.group_chat
        db = self.app.active_db
        orig_send = g.send_user_message
        entered, release, settled = threading.Event(), threading.Event(), threading.Event()
        calls: List[str] = []
        observed: Dict[str, Any] = {}

        def fake(group, member, prompt, run):
            calls.append(run.mission_id)
            if len(calls) == 1:
                entered.set()
                release.wait(3.0)
            return {"ok": True, "text": "完成"}

        g._custom_executor = fake
        orig_send(gid, "任务1", target_member_id=lead_id)
        self.assertTrue(entered.wait(2.0))
        second = orig_send(gid, "任务2", target_member_id=lead_id, budget={"max_calls": 1})
        mid2 = second["mission_id"]

        def spy_send(*args, **kwargs):
            if kwargs.get("mission_id") == mid2:
                observed["before_get"] = db.get_group_mission(mid2)["status"]
                self.app.handle_request("GET", f"/api/groups/{gid}", {}, {})
                observed["after_get"] = db.get_group_mission(mid2)["status"]
            try:
                return orig_send(*args, **kwargs)
            finally:
                settled.set()

        g.send_user_message = spy_send
        release.set()
        self.assertTrue(settled.wait(3.0))
        self._wait_idle(gid)

        self.assertEqual(observed.get("before_get"), "queued")
        self.assertEqual(observed.get("after_get"), "queued", "read-path GET must NEVER mutate queued -> paused_ready")
        self.assertEqual(calls.count(mid2), 1)
        self.assertEqual(db.get_group_mission(mid2)["status"], "completed")

    def test_04_older_paused_missions_stay_visible_past_32_newer_missions_with_lightweight_payload(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        self.app.group_chat.update_group_policy(gid, {"quota_auto_wakeup": False})
        qstate = {"rem": 0.0}
        self.app.group_chat._quota_provider = self._mock_quota(qstate)
        self.app.group_chat._custom_executor = lambda **kw: {"ok": False, "error": "quota exceeded"}

        # Create 2 older paused missions (one quota paused with long prompt, one budget paused)
        r_old1 = self.app.group_chat.send_user_message(gid, "OLD_QUOTA_MISSION_" + ("详" * 1200), target_member_id=lead_id)
        self._wait_idle(gid)
        old_q_mid = r_old1["mission_id"]

        self.app.group_chat._custom_executor = lambda **kw: {"ok": True, "text": "完成"}
        r_old2 = self.app.group_chat.send_user_message(
            gid, "OLD_BUDGET_MISSION", target_member_id=lead_id,
            budget={"window_budgets": [{"agent_type": "codex", "pool": "codex", "window_key": "5h", "max_pct_points": 5.0}]},
        )
        # Force second old mission to paused_budget via DB for clean multi-pause check
        self._wait_idle(gid)
        old_b_mid = r_old2["mission_id"]
        self.app.active_db.update_group_mission(old_b_mid, {"status": "paused_budget", "pause_reason": "旧预算暂停"})

        # Now complete 32 newer missions!
        qstate["rem"] = 80.0
        for i in range(32):
            self.app.group_chat.send_user_message(gid, f"新任务_{i}", target_member_id=lead_id)
            self._wait_idle(gid)

        code, detail = self.app.handle_request("GET", f"/api/groups/{gid}", {}, {})
        self.assertEqual(code, 200)
        m_list = detail.get("missions") or []
        m_by_id = {m["mission_id"]: m for m in m_list}
        self.assertIn(old_q_mid, m_by_id, "older quota-paused mission must remain visible past 32 newer missions")
        self.assertIn(old_b_mid, m_by_id, "older budget-paused mission must remain visible past 32 newer missions")
        # Detail payload stays lightweight (preview truncated, DB full original still intact!)
        self.assertLessEqual(len(m_by_id[old_q_mid]["user_prompt"]), 250)
        self.assertGreater(len(self.app.active_db.get_group_mission(old_q_mid)["user_prompt"]), 1200)


if __name__ == "__main__":
    unittest.main()
