"""Comprehensive R4 regression tests for budget bypasses, queue cancel/promote races,
final-step budget completion, failure terminal states, wakeup TOCTOU races, cumulative
retry caps across restarts, and strict budget/top-up validation.

Strictly isolated under sandbox/, using fake clocks, fake quotas, mock capabilities
and mock executors. Zero real model calls, zero real schedules or toasts.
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


class TestP2DR4BudgetWakeupEdges(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        os.environ["EDCA_DISABLE_TOAST"] = "1"
        self._tmp = tempfile.mkdtemp(prefix="p2d_r4_edges_", dir=str(_sandbox_root()))
        self.data_dir = Path(self._tmp) / "data"
        self.work_dir = Path(self._tmp) / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.clock = _FakeClock("2026-12-26T10:00:00+08:00")
        self.app = self._open_app()

    def _open_app(self) -> EDCACoreApp:
        app = EDCACoreApp(data_dir=self.data_dir, auto_load_models=False)
        app.group_chat._now_fn = self.clock
        app.group_chat._cli_capability_provider = lambda atype, _model="": (
            {"supported": True, "efforts": ["low", "medium", "high", "xhigh", "max"], "note": ""}
            if atype == "codex"
            else (
                {"supported": True, "efforts": ["none", "low", "medium", "high", "xhigh", "max"], "note": ""}
                if atype == "antigravity"
                else {"supported": False, "efforts": [], "note": "unsupported"}
            )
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
        self.fail(f"group {gid} run did not become idle within {timeout}s")

    def _create_team(self, *, auto_effort: bool = False) -> Dict[str, str]:
        code, res = self.app.handle_request("POST", "/api/groups", {}, {
            "name": "R4边界测试群",
            "workspace_dir": str(self.work_dir),
            "access_mode": "workspace_write",
            "max_rounds": 3,
        })
        self.assertEqual(code, 200, res)
        gid = res["group"]["group_id"]
        if auto_effort:
            self.app.handle_request("PATCH", f"/api/groups/{gid}/policy", {}, {"auto_effort_enabled": True})
        _, m1 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "codex", "display_name": "Codex主架构", "role": "lead", "model_override": "gpt-6.3-astra",
        })
        _, m2 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "antigravity", "display_name": "Antigravity执行A", "role": "worker", "model_override": "gemini-2.5-pro",
        })
        _, m3 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "antigravity", "display_name": "Antigravity执行B", "role": "worker", "model_override": "gemini-2.5-pro",
        })
        return {"gid": gid, "lead": m1["member"]["member_id"], "w1": m2["member"]["member_id"], "w2": m3["member"]["member_id"]}

    def _mock_quota_factory(self, state: Dict[str, Any]):
        def _provider(atype: str, refresh: bool) -> Dict[str, Any]:
            cb = state.pop("hook", None)
            if cb:
                cb()
            reset_iso = (self.clock.now + timedelta(hours=4)).isoformat(timespec="seconds")
            rem = state.get("rem", 60.0)
            pool = "codex" if atype == "codex" else "gemini"
            return {
                "agent_type": atype,
                "quota_available": True,
                "quota_stale": False,
                "quota_source": "模拟账户",
                "quota_rows": [{
                    "agent_type": atype,
                    "pool": pool,
                    "window_key": "5h",
                    "label": "5h",
                    "remaining": f"{int(round(rem))}%",
                    "remaining_pct": float(rem),
                    "reset_at": reset_iso,
                    "reset_iso": reset_iso,
                }],
            }
        return _provider

    def test_01_plain_interject_inherits_budget_pauses_at_cap_and_topup_runs_followup_only(self) -> None:
        team = self._create_team()
        gid = team["gid"]
        lead_id = team["lead"]
        started, release = threading.Event(), threading.Event()
        calls: List[Dict[str, Any]] = []

        def fake(group, member, prompt, run):
            m = self.app.active_db.get_group_mission(run.mission_id)
            calls.append({"mid": run.mission_id, "cap": m["max_calls"], "prompt": prompt})
            if len(calls) == 1:
                started.set()
                release.wait(3.0)
            return {"ok": True, "text": "已完成当前步骤"}

        self.app.group_chat._custom_executor = fake
        r1 = self.app.group_chat.send_user_message(gid, "原始任务第一步", target_member_id=lead_id, budget={"max_calls": 1})
        self.assertTrue(r1["ok"] and started.wait(2.0))
        m1_id = r1["mission_id"]

        # Plain interject (no independent budget/effort) arrives while M1 is running
        try:
            rj = self.app.group_chat.send_user_message(gid, "普通插话补充问题", delivery_mode="interject")
            self.assertTrue(rj["ok"])
            self.assertEqual(rj["mission_id"], m1_id)
        finally:
            release.set()

        self._wait_idle(gid)
        time.sleep(0.15)
        self._wait_idle(gid)

        # Must NOT have spawned a new unlimited mission or exceeded max_calls=1!
        self.assertEqual(len(calls), 1)
        all_m = self.app.active_db.list_group_missions(gid)
        self.assertEqual(len(all_m), 1)
        m1 = self.app.active_db.get_group_mission(m1_id)
        self.assertEqual(m1["status"], "paused_budget")
        self.assertEqual(m1["calls_used"], 1)
        self.assertEqual(m1["checkpoint"].get("kind"), "followup")

        # User manually tops up +1 call -> runs ONLY the pending followup under the SAME mission_id!
        top = self.app.group_chat.topup_mission_budget(gid, m1_id, {"add_calls": 1, "auto_resume": True})
        self.assertTrue(top["ok"] and top["resumed"])
        self._wait_idle(gid)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["mid"], m1_id)
        self.assertIn("普通插话补充问题", calls[1]["prompt"])
        self.assertNotIn("原始任务第一步\n", calls[1]["prompt"].split("直接回应：")[-1])
        m1_end = self.app.active_db.get_group_mission(m1_id)
        self.assertEqual(m1_end["status"], "completed")
        self.assertEqual(m1_end["calls_used"], 2)

        # Plain interject when mission STILL has budget headroom continues under SAME mission_id
        calls.clear()
        started2, release2 = threading.Event(), threading.Event()

        def fake2(group, member, prompt, run):
            calls.append({"mid": run.mission_id, "prompt": prompt})
            if len(calls) == 1:
                started2.set()
                release2.wait(3.0)
            return {"ok": True, "text": "ok"}

        self.app.group_chat._custom_executor = fake2
        r2 = self.app.group_chat.send_user_message(gid, "带余量任务", target_member_id=lead_id, budget={"max_calls": 3})
        self.assertTrue(r2["ok"] and started2.wait(2.0))
        try:
            self.app.group_chat.send_user_message(gid, "余量内插话", delivery_mode="interject")
        finally:
            release2.set()
        self._wait_idle(gid)
        time.sleep(0.25)
        self._wait_idle(gid)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["mid"], r2["mission_id"])
        self.assertEqual(calls[1]["mid"], r2["mission_id"])
        self.assertEqual(self.app.active_db.get_group_mission(r2["mission_id"])["calls_used"], 2)

    def test_02_independent_interject_and_promote_preserve_id_budget_target_attachments_effort(self) -> None:
        team = self._create_team()
        gid = team["gid"]
        lead_id, w1_id = team["lead"], team["w1"]
        started, release = threading.Event(), threading.Event()
        seen: List[Dict[str, Any]] = []

        def fake(group, member, prompt, run):
            m = self.app.active_db.get_group_mission(run.mission_id)
            seen.append({
                "mid": run.mission_id,
                "member_id": member["member_id"],
                "cap": m["max_calls"],
                "effort_mode": m["effort_mode"],
                "manual_effort": m["manual_effort"],
                "atts": len(m["attachments"]),
            })
            if len(seen) == 1:
                started.set()
                release.wait(3.0)
            return {"ok": True, "text": "ok"}

        self.app.group_chat._custom_executor = fake
        r1 = self.app.group_chat.send_user_message(gid, "任务1", target_member_id=lead_id, budget={"max_calls": 1})
        self.assertTrue(started.wait(2.0))
        try:
            # Queue item A
            qa = self.app.group_chat.send_user_message(
                gid, "排队A", target_member_id=lead_id, delivery_mode="queue", budget={"max_calls": 3}
            )
            # Queue item B with target=w1, attachment, budget=2, manual=low
            att = [{"id": "gatt_1", "name": "spec.md", "path": str(self.work_dir / "spec.md"), "mime_type": "text/markdown", "size": 120, "is_image": False}]
            qb = self.app.group_chat.send_user_message(
                gid, "排队B", target_member_id=w1_id, attachments=att, delivery_mode="queue",
                budget={"max_calls": 2}, effort_mode="manual", manual_effort="low",
            )
            # Promote B twice (must be idempotent and place B ahead of A preserving all fields!)
            p1 = self.app.group_chat.promote_queued_message(gid, qb["queue_item"]["queue_id"])
            p2 = self.app.group_chat.promote_queued_message(gid, qb["queue_item"]["queue_id"])
            self.assertTrue(p1["ok"] and p2["ok"])
            self.assertEqual(p1["mission_id"], qb["mission_id"])
            # Interject C with independent budget -> priority queued at front ahead of B!
            ic = self.app.group_chat.send_user_message(
                gid, "独立预算插话C", target_member_id=lead_id, delivery_mode="interject",
                budget={"max_calls": 2}, effort_mode="manual", manual_effort="high",
            )
            self.assertTrue(ic["ok"] and ic["priority_queued"])
            self.assertNotEqual(ic["mission_id"], r1["mission_id"])
        finally:
            release.set()

        # Wait for all 4 missions (1 -> C -> B -> A) to drain cleanly
        deadline = time.monotonic() + 8.0
        while len(seen) < 4 and time.monotonic() < deadline:
            time.sleep(0.05)
        self._wait_idle(gid)

        self.assertEqual([x["mid"] for x in seen], [r1["mission_id"], ic["mission_id"], qb["mission_id"], qa["mission_id"]])
        self.assertEqual((seen[1]["cap"], seen[1]["effort_mode"], seen[1]["manual_effort"]), (2, "manual", "high"))
        self.assertEqual((seen[2]["cap"], seen[2]["member_id"], seen[2]["effort_mode"], seen[2]["manual_effort"], seen[2]["atts"]), (2, w1_id, "manual", "low", 1))
        self.assertEqual(len(self.app.active_db.list_group_missions(gid)), 4)

    def test_03_cancel_delete_clear_queued_sync_db_never_recreate_or_block_valid(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        started, release = threading.Event(), threading.Event()
        seen: List[str] = []

        def fake(group, member, prompt, run):
            seen.append(run.mission_id)
            if len(seen) == 1:
                started.set()
                release.wait(3.0)
            return {"ok": True, "text": "ok"}

        self.app.group_chat._custom_executor = fake
        r1 = self.app.group_chat.send_user_message(gid, "主任务", target_member_id=lead_id, budget={"max_calls": 1})
        self.assertTrue(started.wait(2.0))
        try:
            q_cancel = self.app.group_chat.send_user_message(gid, "待取消1", target_member_id=lead_id, delivery_mode="queue", budget={"max_calls": 2})
            q_delete = self.app.group_chat.send_user_message(gid, "待撤回2", target_member_id=lead_id, delivery_mode="queue", budget={"max_calls": 2})
            q_keep = self.app.group_chat.send_user_message(gid, "保留执行3", target_member_id=lead_id, delivery_mode="queue", budget={"max_calls": 2})
            self.app.group_chat.cancel_mission(gid, q_cancel["mission_id"])
            self.app.group_chat.delete_queued_message(gid, q_delete["queue_item"]["queue_id"])
        finally:
            release.set()

        deadline = time.monotonic() + 6.0
        while len(seen) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        self._wait_idle(gid)
        time.sleep(0.2)
        self._wait_idle(gid)

        # Cancelled & deleted head items must NOT execute or block q_keep!
        self.assertEqual(seen, [r1["mission_id"], q_keep["mission_id"]])
        self.assertEqual(self.app.active_db.get_group_mission(q_cancel["mission_id"])["status"], "cancelled")
        self.assertEqual(self.app.active_db.get_group_mission(q_delete["mission_id"])["status"], "cancelled")
        self.assertEqual(self.app.active_db.get_group_mission(q_keep["mission_id"])["status"], "completed")

        # Explicitly invoking send_user_message with a cancelled mission_id MUST skip & NEVER create a new mission!
        before_cnt = len(self.app.active_db.list_group_missions(gid))
        skip_res = self.app.group_chat.send_user_message(gid, "不应新建", mission_id=q_cancel["mission_id"])
        self.assertFalse(skip_res["ok"])
        self.assertTrue(skip_res.get("skipped"))
        self.assertEqual(len(self.app.active_db.list_group_missions(gid)), before_cnt)

        # clear_queued_messages must cancel DB queued rows too!
        orphan = self.app.active_db.create_group_mission(group_id=gid, user_prompt="队列清理测试", status="queued")
        self.app.group_chat.clear_queued_messages(gid)
        self.assertEqual(self.app.active_db.get_group_mission(orphan["mission_id"])["status"], "cancelled")

        # Read-path GET must NEVER mutate a live queued row; real service restart reconciles orphaned `queued` -> `paused_ready`
        orphan2 = self.app.active_db.create_group_mission(group_id=gid, user_prompt="重启孤儿队列", status="queued")
        self.app.group_chat.get_group_detail(gid)
        self.assertEqual(self.app.active_db.get_group_mission(orphan2["mission_id"])["status"], "queued")
        self.app.close()
        self.app = self._open_app()
        self.assertEqual(self.app.active_db.get_group_mission(orphan2["mission_id"])["status"], "paused_ready")

    def test_04_final_success_at_budget_completes_without_replay_and_auth_error_fails_cleanly(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        state: Dict[str, Any] = {"rem": 60.0}
        self.app.group_chat._quota_provider = self._mock_quota_factory(state)
        calls: List[str] = []

        def fake_consume(group, member, prompt, run):
            calls.append(run.mission_id)
            state["rem"] -= 6.0  # Consumes 6pt on a 5pt budget during the final successful reply
            return {"ok": True, "text": "最终答复已完成！"}

        self.app.group_chat._custom_executor = fake_consume
        budget = {"window_budgets": [{"agent_type": "codex", "pool": "codex", "window_key": "5h", "max_pct_points": 5.0}]}

        # 1. Direct @member final reply -> completed immediately, preserves 6.0pt usage, refuses top-up replay!
        _, rd = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "直接点名完成任务", "target_member_id": lead_id, "budget": budget,
        })
        self._wait_idle(gid)
        md = self.app.active_db.get_group_mission(rd["mission_id"])
        self.assertEqual(md["status"], "completed")
        self.assertAlmostEqual(md["budget_state"]["windows"]["codex:codex:5h"]["used_pct_points"], 6.0, places=2)
        c_top, _ = self.app.handle_request("POST", f"/api/groups/{gid}/missions/{rd['mission_id']}/topup", {}, {"add_window_pct": {"codex:codex:5h": 10.0}})
        self.assertEqual(c_top, 400)
        self.assertEqual(len(calls), 1)

        # 2. Lead final reply (no subtasks) crossing budget -> completed, no replay!
        state["rem"] = 60.0
        _, rl = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "主Agent直接终答", "budget": budget})
        self._wait_idle(gid)
        self.assertEqual(self.app.active_db.get_group_mission(rl["mission_id"])["status"], "completed")

        # 3. Council final verdict crossing budget -> completed, no replay!
        state["rem"] = 60.0

        def fake_council_consume(group, member, prompt, run):
            calls.append(run.mission_id)
            if "主参谋裁决书" in prompt:
                state["rem"] -= 4.0  # Total codex consumption = 2 + 4 = 6pt > 5pt ON the final verdict!
                return {"ok": True, "text": "### 一、一致共识\n共识达成\n### 四、可执行行动清单\n- [ ] 完成"}
            if member["agent_type"] == "codex":
                state["rem"] -= 2.0  # Blind opinion stays under 5pt budget
            return {"ok": True, "text": "独立盲评观点"}

        self.app.group_chat._custom_executor = fake_council_consume
        self.app.handle_request("DELETE", f"/api/groups/{gid}/members/{team['w2']}", {}, {})
        _, rc = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "参谋讨论终答", "mode": "council", "council_rounds": 1, "budget": budget})
        self._wait_idle(gid)
        mc_end = self.app.active_db.get_group_mission(rc["mission_id"])
        self.assertEqual(mc_end["status"], "completed")
        self.assertAlmostEqual(mc_end["budget_state"]["windows"]["codex:codex:5h"]["used_pct_points"], 6.0, places=2)

        # 3b. Goal final step crossing budget -> completed, no replay!
        state["rem"] = 60.0
        self.app.handle_request("POST", f"/api/groups/{gid}/goals", {}, {"items": [{"title": "末步预算完成目标"}]})
        self.app.group_chat._custom_executor = lambda **kw: (state.__setitem__("rem", state["rem"] - 6.0) or {"ok": True, "text": "目标完成\n[GOAL_STATUS: DONE]"})
        _, rg = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "推进最终目标", "mode": "goal", "max_steps": 2, "budget": budget})
        self._wait_idle(gid)
        self.assertEqual(self.app.active_db.get_group_mission(rg["mission_id"])["status"], "completed")

        # 4. Auth error -> terminal `failed`, group `idle`, 0 wakeup schedules!
        self.app.group_chat._custom_executor = lambda **kw: {"ok": False, "error": "invalid credentials"}
        _, ra = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "鉴权失败测试", "target_member_id": lead_id})
        self._wait_idle(gid)
        ma = self.app.active_db.get_group_mission(ra["mission_id"])
        self.assertEqual(ma["status"], "failed")
        self.assertEqual(self.app.active_db.get_group(gid)["status"], "idle")
        self.assertEqual(len(self.app.active_db.list_group_schedules(gid)), 0)

    def test_05_wakeup_toctou_policy_delete_workspace_extra_pool_and_concurrent_poll(self) -> None:
        for scenario in (
            "disable_policy_during_probe",
            "delete_schedule_during_probe",
            "change_workspace_before_wake",
            "change_extra_workspaces_before_wake",
            "change_member_pool_before_wake",
            "concurrent_poll_single_launch",
        ):
            with self.subTest(scenario=scenario):
                team = self._create_team()
                gid = team["gid"]
                target_id = team["w1"] if scenario == "change_member_pool_before_wake" else team["lead"]
                state: Dict[str, Any] = {"rem": 0.0, "mode": "quota"}
                calls: List[str] = []
                self.app.group_chat._quota_provider = self._mock_quota_factory(state)

                def fake(group, member, prompt, run):
                    calls.append(run.mission_id)
                    if state["mode"] == "quota":
                        return {"ok": False, "error": "quota exceeded"}
                    return {"ok": True, "text": "恢复完成"}

                self.app.group_chat._custom_executor = fake
                _, r = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
                    "content": f"场景 {scenario}", "target_member_id": target_id,
                })
                self._wait_idle(gid)
                mid = r["mission_id"]
                sc = next(x for x in self.app.active_db.list_group_schedules(gid) if x["enabled"])

                if scenario == "disable_policy_during_probe":
                    state["hook"] = lambda: self.app.group_chat.update_group_policy(gid, {"quota_auto_wakeup": False})
                elif scenario == "delete_schedule_during_probe":
                    state["hook"] = lambda: self.app.group_chat.delete_group_schedule(gid, sc["schedule_id"])
                elif scenario == "change_workspace_before_wake":
                    other = self.work_dir / f"other_{scenario}"
                    other.mkdir(exist_ok=True)
                    self.app.group_chat.update_group(gid, {"workspace_dir": str(other)})
                elif scenario == "change_extra_workspaces_before_wake":
                    extra = self.work_dir / f"extra_{scenario}"
                    extra.mkdir(exist_ok=True)
                    self.app.group_chat.update_group_policy(gid, {"extra_workspaces": [str(extra)]})
                elif scenario == "change_member_pool_before_wake":
                    # Switch Antigravity member from Gemini pool -> Claude/GPT pool
                    self.app.group_chat.update_member(gid, target_id, {"model_override": "claude-sonnet-4-5"})

                state["mode"] = "ok"
                state["rem"] = 80.0
                self.clock.advance(hours=6)

                if scenario == "concurrent_poll_single_launch":
                    barrier = threading.Barrier(6)
                    threads = [
                        threading.Thread(target=lambda: (barrier.wait(), self.app.group_chat.poll_due_schedules(self.clock.now)))
                        for _ in range(6)
                    ]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join()
                    self._wait_idle(gid)
                    self.assertEqual(len(calls), 2, "concurrent pollers must launch due wakeup at most once")
                    self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "completed")
                else:
                    self.app.group_chat.poll_due_schedules(self.clock.now)
                    self._wait_idle(gid)
                    self.assertEqual(len(calls), 1, f"{scenario} must block model invocation")
                    self.assertEqual(sum(bool(x["enabled"]) for x in self.app.active_db.list_group_schedules(gid)), 0)

    def test_06_repeated_quota_error_cumulative_retries_across_restarts_and_manual_resume(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        self.app.group_chat.update_group_policy(gid, {"quota_max_retries": 2})
        state: Dict[str, Any] = {"rem": 0.0, "mode": "quota"}
        calls: List[str] = []
        self.app.group_chat._quota_provider = self._mock_quota_factory(state)

        def fake(group, member, prompt, run):
            calls.append(run.mission_id)
            if state["mode"] == "quota":
                return {"ok": False, "error": "quota exceeded"}
            return {"ok": True, "text": "手动恢复成功"}

        self.app.group_chat._custom_executor = fake
        _, r = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "重复额度失败测试", "target_member_id": lead_id})
        self._wait_idle(gid)
        mid = r["mission_id"]
        self.assertEqual(len(calls), 1)

        # Wakeup #1 (probe says 80% recovered, model STILL errors quota exceeded -> calls=2, retry_used=1)
        state["rem"] = 80.0
        self.clock.advance(hours=6)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self._wait_idle(gid)
        self.assertEqual(len(calls), 2)
        m1 = self.app.active_db.get_group_mission(mid)
        self.assertEqual(m1["wakeup_retries_used"], 1)

        # Simulate full app restart between retry #1 and retry #2!
        self.app.close()
        self.app = self._open_app()
        self.app.group_chat._quota_provider = self._mock_quota_factory(state)
        self.app.group_chat._custom_executor = fake

        # Wakeup #2 (calls=3, retry_used=2 == max_retries -> schedule disabled!)
        # Wakeup #3 & #4 must execute 0 extra calls!
        for _ in range(3):
            self.clock.advance(hours=6)
            self.app.group_chat.poll_due_schedules(self.clock.now)
            self._wait_idle(gid)

        self.assertEqual(len(calls), 3, "initial call + 2 auto retries must cap strictly at 3 calls")
        m_end = self.app.active_db.get_group_mission(mid)
        self.assertEqual(m_end["status"], "paused_quota")
        self.assertEqual(m_end["wakeup_retries_used"], 2)
        self.assertEqual(m_end["wakeup_max_retries"], 2)
        self.assertEqual(sum(bool(x["enabled"]) for x in self.app.active_db.list_group_schedules(gid)), 0)

        # User can STILL manually resume once quota truly works!
        state["mode"] = "ok"
        res_man = self.app.group_chat.resume_mission(gid, mid, trigger="manual")
        self.assertTrue(res_man["ok"])
        self._wait_idle(gid)
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "completed")

    def test_07_strict_budget_validation_and_independent_rebase_topup(self) -> None:
        team = self._create_team()
        gid, lead_id = team["gid"], team["lead"]
        calls = {"n": 0}
        self.app.group_chat._custom_executor = lambda **kw: (calls.__setitem__("n", calls["n"] + 1) or {"ok": True, "text": "ok"})

        # Invalid max_calls must be rejected with 400 and NEVER treated as unlimited!
        for bad_n in (0, 0.5, -1, "0", "0.5", "-2", True, "abc"):
            code, res = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
                "content": "非法次数测试", "target_member_id": lead_id, "budget": {"max_calls": bad_n},
            })
            self.assertEqual(code, 400, f"max_calls={bad_n!r} must be rejected: {res}")
            self.assertFalse(res["ok"])

        # Invalid window max_pct_points must also be rejected!
        for bad_pct in (0, -5, 101, "abc", True):
            code, res = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
                "content": "非法窗口预算测试", "target_member_id": lead_id,
                "budget": {"window_budgets": [{"agent_type": "codex", "pool": "codex", "window_key": "5h", "max_pct_points": bad_pct}]},
            })
            self.assertEqual(code, 400, f"max_pct_points={bad_pct!r} must be rejected: {res}")

        self.assertEqual(calls["n"], 0)
        self.assertEqual(len(self.app.active_db.list_group_missions(gid)), 0)

        # Valid window-only config with explicit max_calls=None MUST still be accepted!
        state: Dict[str, Any] = {"rem": 60.0}
        self.app.group_chat._quota_provider = self._mock_quota_factory(state)
        code_ok, res_ok = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "仅窗口预算合法配置", "target_member_id": lead_id,
            "budget": {"max_calls": None, "window_budgets": [{"agent_type": "codex", "pool": "codex", "window_key": "5h", "max_pct_points": 5.0}]},
        })
        self.assertEqual(code_ok, 200, res_ok)
        self._wait_idle(gid)
        self.assertIsNone(self.app.active_db.get_group_mission(res_ok["mission_id"])["max_calls"])

        # Independent rebase_windows=True MUST NOT implicitly add calls or percentage points!
        m_untrack = self.app.active_db.create_group_mission(
            group_id=gid,
            user_prompt="独立基线确认测试",
            target_member_id=lead_id,
            budget_spec={"enabled": True, "max_calls": 4, "window_budgets": [{"budget_key": "codex:codex:5h", "agent_type": "codex", "pool": "codex", "window_key": "5h", "label": "5h", "max_pct_points": 5.0}]},
            budget_state={"windows": {"codex:codex:5h": {"budget_key": "codex:codex:5h", "agent_type": "codex", "pool": "codex", "window_key": "5h", "label": "5h", "max_pct_points": 5.0, "carried_used_pct_points": 0.0, "used_pct_points": 2.0, "baseline_remaining_pct": 60.0, "baseline_reset_ts": 100.0, "last_remaining_pct": 58.0, "last_checked_at": "", "status": "untrackable", "status_reason": "window reset"}}, "topup_history": []},
            status="paused_untrackable",
        )
        c_rb, r_rb = self.app.handle_request("POST", f"/api/groups/{gid}/missions/{m_untrack['mission_id']}/topup", {}, {
            "rebase_windows": True, "auto_resume": False,
        })
        self.assertEqual(c_rb, 200, r_rb)
        m_after = self.app.active_db.get_group_mission(m_untrack["mission_id"])
        self.assertEqual(m_after["status"], "paused_ready")
        self.assertEqual(m_after["max_calls"], 4, "rebase-only must NOT add calls")
        self.assertAlmostEqual(m_after["budget_state"]["windows"]["codex:codex:5h"]["max_pct_points"], 5.0, places=3)
        self.assertAlmostEqual(m_after["budget_state"]["windows"]["codex:codex:5h"]["carried_used_pct_points"], 2.0, places=3)


if __name__ == "__main__":
    unittest.main()
