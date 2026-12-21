import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from core.daemon import EDCACoreApp


class TestGroupModes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = EDCACoreApp(self.tmp.name, auto_load_models=False)
        self.addCleanup(self.app.close)
        self.gid = self.app.group_chat.create_group({"name": "参谋与长跑测试群"})["group"]["group_id"]
        self.app.active_db.add_group_member(self.gid, "codex", "Codex主裁", role="lead")
        self.app.active_db.add_group_member(self.gid, "antigravity", "Antigravity参谋", role="worker")

    def _wait_idle(self, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.app.group_chat._lock:
                if self.gid not in self.app.group_chat._active_runs:
                    return
            time.sleep(0.05)
        self.fail("group run did not finish in time")

    def test_council_two_round_flow(self):
        def fake_invoke(group, member, prompt, run, timeout_sec=None):
            if "独立盲评" in prompt:
                return {"ok": True, "text": f"{member['display_name']} 独立观点：建议采用方案 A。"}
            if "交叉挑刺" in prompt:
                return {"ok": True, "text": f"{member['display_name']} 挑刺：注意边界并发。"}
            return {"ok": True, "text": "### 一、一致共识\n达成一致\n### 四、可执行行动清单\n- [ ] 补齐测试"}

        with patch.object(self.app.group_chat, "_invoke_member", side_effect=fake_invoke):
            code, res = self.app.handle_request(
                "POST",
                f"/api/groups/{self.gid}/messages",
                {},
                {"content": "讨论缓存架构", "mode": "council", "council_rounds": 2},
            )
            self.assertEqual(code, 200, res)
            self._wait_idle()

        detail = self.app.group_chat.get_group_detail(self.gid)
        stages = [m["meta"].get("council_stage") for m in detail["messages"] if m.get("meta", {}).get("council_stage")]
        self.assertEqual(stages.count("blind"), 2)
        self.assertEqual(stages.count("critique"), 2)
        self.assertEqual(stages.count("verdict"), 1)
        verdict = next(m for m in detail["messages"] if m.get("meta", {}).get("is_verdict"))
        self.assertEqual(verdict["role_badge"], "主参谋裁决书")

    def test_goal_loop_auto_compact_and_schedule_autopause(self):
        # Batch create 2 goals
        code, created = self.app.handle_request(
            "POST",
            f"/api/groups/{self.gid}/goals",
            {},
            {"items": [{"title": "目标1：实现核心逻辑", "acceptance": "测试通过"}, {"title": "目标2：需要人工确认发版"}]},
        )
        self.assertEqual(code, 200, created)
        self.assertEqual(len(created["goals"]), 2)

        step_calls = []

        def fake_invoke(group, member, prompt, run, timeout_sec=None):
            step_calls.append(prompt)
            if len(step_calls) == 1:
                return {"ok": True, "text": "第一步推进中。\n[GOAL_STATUS: CONTINUE]"}
            if len(step_calls) == 2:
                return {"ok": True, "text": "目标1已完成。\n[GOAL_STATUS: DONE]"}
            return {"ok": True, "text": "需要用户确认生产密钥。\n[GOAL_STATUS: BLOCKED: 缺少生产凭据]"}

        # Force estimated context >= 60% on first check to verify 60% auto-compact
        orig_est = self.app.group_chat._estimate_member_context
        est_calls = {"n": 0}

        def fake_est(member, messages, policy):
            est_calls["n"] += 1
            base = orig_est(member, messages, policy)
            if est_calls["n"] == 1:
                base["usage_pct"] = 62.5
            return base

        with patch.object(self.app.group_chat, "_invoke_member", side_effect=fake_invoke), \
             patch.object(self.app.group_chat, "_estimate_member_context", side_effect=fake_est):
            code, res = self.app.handle_request(
                "POST",
                f"/api/groups/{self.gid}/messages",
                {},
                {"content": "开始推进目标", "mode": "goal", "max_steps": 5, "budget_minutes": 30},
            )
            self.assertEqual(code, 200, res)
            self._wait_idle()

        goals = self.app.active_db.list_group_goals(self.gid)
        self.assertEqual(goals[0]["status"], "done")
        self.assertEqual(goals[1]["status"], "blocked")

        msgs = self.app.active_db.list_group_messages(self.gid, limit=50)
        self.assertTrue(any(m.get("meta", {}).get("auto_compact") for m in msgs))
        self.assertTrue(any(m.get("meta", {}).get("goal_blocked") for m in msgs))

        # Mark second goal done and verify advance_goals schedule auto-pauses when all done
        self.app.active_db.update_group_goal(goals[1]["goal_id"], {"status": "done"})
        code, sc = self.app.handle_request(
            "POST",
            f"/api/groups/{self.gid}/schedules",
            {},
            {"title": "定时推进目标", "prompt": "继续推进", "schedule_type": "interval", "interval_minutes": 60, "advance_goals": True},
        )
        self.assertEqual(code, 200, sc)
        sid = sc["schedule"]["schedule_id"]
        past = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat(timespec="seconds")
        self.app.active_db.update_group_schedule(sid, {"next_run_at": past})
        self.app.group_chat.poll_due_schedules()
        updated_sched = self.app.active_db.get_group_schedule(sid)
        self.assertFalse(updated_sched["enabled"])


if __name__ == "__main__":
    unittest.main()
