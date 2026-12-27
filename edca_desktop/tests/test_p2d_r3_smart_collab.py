"""Comprehensive isolated tests for EDCA 2D R3 Smart Collaboration Upgrade:
- A: Local deterministic task difficulty & reasoning effort (Codex + Antigravity standalone --effort, precedence, fallback)
- B: Persistent per-task budget ("任务资金": hard call-count reservation under concurrency, per-pool window pct accounting,
     untrackable/stale/cross-window-reset safety, manual top-up & continue, zero bypass)
- C: Subscription quota auto-wakeup (dual-window latest reset + buffer, strict error classification,
     bounded unknown-reset retries without model calls, multi-task isolation, worker checkpoint resume without duplicate writes,
     restart idempotency & >300-char prompt preservation, invalidation on cancel/policy-off/delete/complete, council & goal modes).

Strictly uses sandbox/ temp DBs, fake clocks, mock quotas, mock CLI capabilities, and mock executors.
Zero real model calls, zero real CLI invocations, zero real schedules or toasts.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.daemon import EDCACoreApp
from core.group_chat import (
    _is_quota_exhausted_error,
    _resolve_quota_wakeup_time,
    build_group_agent_argv,
)
from core.group_collaboration import (
    assess_task_difficulty,
    classify_agent_error,
    parse_agy_help_effort_capability,
    resolve_reasoning_effort,
)


def _sandbox_root() -> Path:
    env_dir = os.environ.get("EDCA_DATA_DIR")
    p = Path(env_dir) if env_dir else (ROOT / "sandbox")
    p.mkdir(parents=True, exist_ok=True)
    return p


class _FakeClock:
    def __init__(self, iso_start: str = "2026-12-26T10:00:00+08:00") -> None:
        self.now = datetime.fromisoformat(iso_start)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


class TestP2DR3SmartCollaboration(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        os.environ["EDCA_DISABLE_TOAST"] = "1"
        self._tmp = tempfile.mkdtemp(prefix="p2d_r3_collab_", dir=str(_sandbox_root()))
        self.data_dir = Path(self._tmp) / "data"
        self.work_dir = Path(self._tmp) / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.clock = _FakeClock("2026-12-26T10:00:00+08:00")
        self.app = self._open_app()

    def _open_app(self) -> EDCACoreApp:
        app = EDCACoreApp(data_dir=self.data_dir, auto_load_models=False)
        app.group_chat._now_fn = self.clock
        # Default mock capabilities so tests NEVER invoke real CLI binaries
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
            "name": "R3智能协作测试群",
            "workspace_dir": str(self.work_dir),
            "access_mode": "workspace_write",
            "max_rounds": 3,
        })
        self.assertEqual(code, 200, res)
        gid = res["group"]["group_id"]
        if auto_effort:
            self.app.handle_request("PATCH", f"/api/groups/{gid}/policy", {}, {"auto_effort_enabled": True})
        _, m1 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "codex",
            "display_name": "Codex主架构",
            "role": "lead",
            "model_override": "gpt-6.3-astra",
        })
        _, m2 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "antigravity",
            "display_name": "Antigravity执行A",
            "role": "worker",
            "model_override": "gemini-2.5-pro",
        })
        _, m3 = self.app.handle_request("POST", f"/api/groups/{gid}/members", {}, {
            "agent_type": "antigravity",
            "display_name": "Antigravity执行B",
            "role": "worker",
            "model_override": "gemini-2.5-pro",
        })
        return {
            "gid": gid,
            "lead": m1["member"]["member_id"],
            "w1": m2["member"]["member_id"],
            "w2": m3["member"]["member_id"],
        }

    # ------------------------------------------------------------------
    # A. Auto Reasoning Effort Tests
    # ------------------------------------------------------------------

    def test_01_argv_codex_and_antigravity_standalone_effort(self) -> None:
        fake_exe = str(self.work_dir / "fake_cli.exe")
        Path(fake_exe).write_text("stub", encoding="utf-8")
        info = {"path": fake_exe}

        # Antigravity: standalone --effort, NEVER concatenated into --model!
        argv_agy, _, err_agy = build_group_agent_argv(
            "antigravity",
            info,
            "implement feature",
            str(self.work_dir),
            model_override="gemini-2.5-pro@high",
        )
        self.assertEqual(err_agy, "")
        self.assertIn("--model", argv_agy)
        self.assertEqual(argv_agy[argv_agy.index("--model") + 1], "gemini-2.5-pro")
        self.assertNotIn("gemini-2.5-pro@high", argv_agy)
        self.assertIn("--effort", argv_agy)
        self.assertEqual(argv_agy[argv_agy.index("--effort") + 1], "high")

        # Explicit effort_override overrides member @effort
        argv_agy2, _, _ = build_group_agent_argv(
            "antigravity",
            info,
            "quick check",
            str(self.work_dir),
            model_override="gemini-2.5-pro@high",
            effort_override="low",
        )
        self.assertEqual(argv_agy2[argv_agy2.index("--effort") + 1], "low")

        # Fallback suppression via "__default__" removes --effort while keeping --model
        argv_agy_fb, _, _ = build_group_agent_argv(
            "antigravity",
            info,
            "old cli",
            str(self.work_dir),
            model_override="gemini-2.5-pro@high",
            effort_override="__default__",
        )
        self.assertEqual(argv_agy_fb[argv_agy_fb.index("--model") + 1], "gemini-2.5-pro")
        self.assertNotIn("--effort", argv_agy_fb)

        # Codex uses -c model_reasoning_effort=... and respects effort_override
        argv_cdx, _, err_cdx = build_group_agent_argv(
            "codex",
            info,
            "arch review",
            str(self.work_dir),
            model_override="gpt-6.3-astra@low",
            effort_override="high",
        )
        self.assertEqual(err_cdx, "")
        self.assertEqual(argv_cdx[argv_cdx.index("--model") + 1], "gpt-6.3-astra")
        self.assertIn("model_reasoning_effort=high", argv_cdx)

    def test_02_difficulty_rules_and_subtask_isolation(self) -> None:
        s1 = assess_task_difficulty("查询当前目录文件列表")
        self.assertEqual((s1["level"], s1["suggested_effort"]), ("simple", "low"))

        s2 = assess_task_difficulty("修改按钮文案把确定改成保存")
        self.assertEqual((s2["level"], s2["suggested_effort"]), ("simple", "low"))

        n1 = assess_task_difficulty("编写设置表单功能并修复提交校验报错")
        self.assertEqual((n1["level"], n1["suggested_effort"]), ("normal", "medium"))

        c1 = assess_task_difficulty("设计持久化并发任务队列架构，解决多线程竞态与事务一致性问题")
        self.assertEqual((c1["level"], c1["suggested_effort"]), ("complex", "high"))

        # Trivial subtask inside a complex parent mission MUST still score simple/low!
        sub_simple = assess_task_difficulty(
            "设计整个分布式并发事务架构并重构前后端",
            subtask_title="修改提示文案",
            subtask_instruction="把弹窗里的错别字改掉",
        )
        self.assertEqual((sub_simple["level"], sub_simple["suggested_effort"]), ("simple", "low"))

    def test_03_effort_precedence_and_capability_degradation(self) -> None:
        # 1. Disabled auto-effort + no manual -> default untouched
        r_def = resolve_reasoning_effort(
            agent_type="antigravity",
            member_model_override="gemini-2.5-pro",
            group_policy={"auto_effort_enabled": False},
            message_effort_mode="follow_group",
            difficulty={"level": "complex", "suggested_effort": "high"},
        )
        self.assertEqual(r_def["effective_effort"], "")
        self.assertEqual(r_def["source"], "default")

        # 2. Follow group respects member manual even when group auto-effort is enabled
        r_mem = resolve_reasoning_effort(
            agent_type="codex",
            member_model_override="gpt-6.3-astra@xhigh",
            group_policy={"auto_effort_enabled": True},
            message_effort_mode="follow_group",
            difficulty={"level": "simple", "suggested_effort": "low"},
            supports_effort=True,
            supported_efforts=["low", "medium", "high", "xhigh"],
        )
        self.assertEqual(r_mem["effective_effort"], "xhigh")
        self.assertEqual(r_mem["source"], "member_manual")

        # 3. Per-message explicit AUTO overrides BOTH group disabled AND member manual!
        r_auto = resolve_reasoning_effort(
            agent_type="codex",
            member_model_override="gpt-6.3-astra@xhigh",
            group_policy={"auto_effort_enabled": False},
            message_effort_mode="auto",
            difficulty={"level": "simple", "suggested_effort": "low"},
            supports_effort=True,
            supported_efforts=["low", "medium", "high", "xhigh"],
        )
        self.assertEqual(r_auto["effective_effort"], "low")
        self.assertEqual(r_auto["source"], "message_auto")

        # 4. Per-message explicit MANUAL wins over everything
        r_man = resolve_reasoning_effort(
            agent_type="antigravity",
            member_model_override="gemini-2.5-pro@low",
            group_policy={"auto_effort_enabled": True},
            message_effort_mode="manual",
            message_manual_effort="high",
            difficulty={"level": "simple", "suggested_effort": "low"},
            supports_effort=True,
            supported_efforts=["none", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(r_man["effective_effort"], "high")
        self.assertEqual(r_man["source"], "message_manual")

        # 5. Old Antigravity CLI without --effort falls back cleanly with notice
        old_cap = parse_agy_help_effort_capability("Usage: agy [options]\n  --model <id>\n  --sandbox\n")
        self.assertFalse(old_cap["supported"])
        r_old = resolve_reasoning_effort(
            agent_type="antigravity",
            member_model_override="gemini-2.5-pro",
            group_policy={"auto_effort_enabled": True},
            message_effort_mode="auto",
            difficulty={"level": "complex", "suggested_effort": "high"},
            supports_effort=old_cap["supported"],
            supported_efforts=old_cap["efforts"],
            capability_note=old_cap["note"],
        )
        self.assertEqual(r_old["effective_effort"], "")
        self.assertTrue(r_old["fallback_applied"])
        self.assertIn("--effort", r_old["fallback_reason"])

        # 6. Codex unsupported level (`minimal` when only low/medium/high supported) downgrades to `low`
        r_fb = resolve_reasoning_effort(
            agent_type="codex",
            member_model_override="gpt-6.3-astra",
            group_policy={"auto_effort_enabled": False},
            message_effort_mode="manual",
            message_manual_effort="minimal",
            supports_effort=True,
            supported_efforts=["low", "medium", "high"],
        )
        self.assertEqual(r_fb["effective_effort"], "low")
        self.assertTrue(r_fb["fallback_applied"])

    def test_04_unlimited_no_budget_compat_and_zero_quota_probes(self) -> None:
        team = self._create_team(auto_effort=False)
        probe_calls = {"n": 0}

        def spy_quota(atype: str, refresh: bool) -> Dict[str, Any]:
            probe_calls["n"] += 1
            return {"agent_type": atype, "quota_available": True, "quota_stale": False, "quota_rows": []}

        cap_calls = {"n": 0}

        def spy_cap(atype: str, model: str = "") -> Dict[str, Any]:
            cap_calls["n"] += 1
            return {"supported": True, "efforts": ["low", "medium", "high"], "note": ""}

        self.app.group_chat._quota_provider = spy_quota
        self.app.group_chat._cli_capability_provider = spy_cap

        seen_efforts: List[str] = []

        def fake_exec(group, member, prompt, run):
            seen_efforts.append(member["_resolved_effort"]["effective_effort"])
            return {"ok": True, "text": "已完成简单确认，无需额外预算或配额探测。"}

        self.app.group_chat._custom_executor = fake_exec
        code, res = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {
            "content": "测试一下兼容模式",
        })
        self.assertEqual(code, 200, res)
        self._wait_idle(team["gid"])
        self.assertEqual(probe_calls["n"], 0, "unlimited task must NEVER probe quotas extra")
        self.assertEqual(cap_calls["n"], 0, "disabled auto-effort with no manual override must NOT probe capabilities")
        self.assertEqual(seen_efforts, [""])
        mission = self.app.active_db.get_group_mission(res["mission_id"])
        self.assertEqual(mission["status"], "completed")

    # ------------------------------------------------------------------
    # B. Task Budget ("任务资金") Tests
    # ------------------------------------------------------------------

    def test_05_concurrent_call_reservation_hard_cap_and_refund_rules(self) -> None:
        team = self._create_team()
        mission = self.app.active_db.create_group_mission(
            group_id=team["gid"],
            user_prompt="并发上限压测",
            budget_spec={"enabled": True, "max_calls": 3, "window_budgets": []},
            budget_state={"windows": {}, "topup_history": []},
        )
        mid = mission["mission_id"]

        # 8 concurrent threads race against hard cap max_calls=3 -> EXACTLY 3 succeed!
        barrier = threading.Barrier(8)
        results: List[bool] = []
        rlock = threading.Lock()

        def _racer() -> None:
            barrier.wait()
            r = self.app.active_db.reserve_mission_call(mid)
            with rlock:
                results.append(bool(r.get("ok")))

        threads = [threading.Thread(target=_racer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count(True), 3, f"must never overshoot max_calls=3: {results}")
        self.assertEqual(results.count(False), 5)

        # Refund 1 unlaunched call -> calls_reserved drops from 3 to 2, calls_used stays 0
        self.app.active_db.settle_mission_call(mid, launched=False)
        m1 = self.app.active_db.get_group_mission(mid)
        self.assertEqual((m1["calls_used"], m1["calls_reserved"]), (0, 2))
        # Settle 2 launched calls (e.g., 1 failure + 1 retry) -> calls_used == 2
        self.app.active_db.settle_mission_call(mid, launched=True)
        self.app.active_db.settle_mission_call(mid, launched=True)
        m2 = self.app.active_db.get_group_mission(mid)
        self.assertEqual((m2["calls_used"], m2["calls_reserved"]), (2, 0))

        # End-to-end parallel workers with pre_launch_failed refund & hard cap max_calls=2
        team2 = self._create_team()
        launched_count = {"n": 0}

        def exec_cap(group, member, prompt, run):
            if member["role"] == "lead":
                return {
                    "ok": True,
                    "text": (
                        "派发两项并行任务\n```edca_dispatch\n"
                        '{"parallel": true, "tasks": ['
                        '{"assignee": "Antigravity执行A", "title": "任务A", "instruction": "执行A"},'
                        '{"assignee": "Antigravity执行B", "title": "任务B", "instruction": "执行B"}'
                        "]}\n```"
                    ),
                }
            with rlock:
                launched_count["n"] += 1
            return {"ok": True, "text": f"{member['display_name']} 完成"}

        self.app.group_chat._custom_executor = exec_cap
        code, sres = self.app.handle_request("POST", f"/api/groups/{team2['gid']}/messages", {}, {
            "content": "并行执行并严格限制最多2次调用",
            "budget": {"max_calls": 2},
        })
        self.assertEqual(code, 200, sres)
        self._wait_idle(team2["gid"])
        m_cap = self.app.active_db.get_group_mission(sres["mission_id"])
        # Lead took call #1, ONLY ONE worker can take call #2; the other worker is atomically blocked!
        self.assertEqual(m_cap["calls_used"], 2)
        self.assertEqual(launched_count["n"], 1)
        self.assertEqual(m_cap["status"], "paused_budget")

    def test_06_window_pct_budget_pause_topup_continue_and_no_wakeup_bypass(self) -> None:
        team = self._create_team()
        # Live numeric Codex 5h remaining starts at 60.0%
        quota_state = {"codex_5h": 60.0}
        reset_iso = (self.clock.now + timedelta(hours=4)).isoformat(timespec="seconds")

        def mock_quota(atype: str, refresh: bool) -> Dict[str, Any]:
            if atype == "codex":
                rem = quota_state["codex_5h"]
                return {
                    "agent_type": "codex",
                    "quota_available": True,
                    "quota_stale": False,
                    "quota_source": "模拟账户",
                    "quota_rows": [{
                        "agent_type": "codex",
                        "pool": "codex",
                        "window_key": "5h",
                        "label": "GPT 5h",
                        "remaining": f"{int(round(rem))}%",
                        "remaining_pct": rem,
                        "reset_at": reset_iso,
                        "reset_iso": reset_iso,
                    }],
                }
            return {
                "agent_type": atype,
                "quota_available": True,
                "quota_stale": False,
                "quota_rows": [{
                    "agent_type": "antigravity",
                    "pool": "gemini",
                    "window_key": "5h",
                    "label": "Gemini 5h",
                    "remaining": "80%",
                    "remaining_pct": 80.0,
                    "reset_at": reset_iso,
                    "reset_iso": reset_iso,
                }],
            }

        self.app.group_chat._quota_provider = mock_quota
        call_log: List[str] = []

        def mock_exec(group, member, prompt, run):
            call_log.append(member["display_name"])
            if member["role"] == "lead":
                if "第 1/" in prompt:
                    # Lead call #1 consumes 5.1 percentage points (60.0% -> 54.9%) -> hits 5pt budget!
                    quota_state["codex_5h"] = 54.9
                    return {
                        "ok": True,
                        "text": (
                            "拆给执行A\n```edca_dispatch\n"
                            '{"parallel": false, "tasks": ['
                            '{"assignee": "Antigravity执行A", "title": "写测试", "instruction": "实现单测"}'
                            "]}\n```"
                        ),
                    }
                quota_state["codex_5h"] = 52.0
                return {"ok": True, "text": "已验收完成全部内容！"}
            return {"ok": True, "text": "执行A已完成单测。"}

        self.app.group_chat._custom_executor = mock_exec
        code, res = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {
            "content": "实现模块并限制 Codex 5h 最多用 5 个百分点",
            "budget": {
                "window_budgets": [{
                    "agent_type": "codex",
                    "pool": "codex",
                    "window_key": "5h",
                    "label": "Codex 主池 · 5h 窗口",
                    "max_pct_points": 5.0,
                }],
            },
        })
        self.assertEqual(code, 200, res)
        self._wait_idle(team["gid"])
        mid = res["mission_id"]

        m_paused = self.app.active_db.get_group_mission(mid)
        self.assertEqual(m_paused["status"], "paused_budget")
        # Worker must NOT have launched after Lead's call exceeded 5pt budget!
        self.assertEqual(call_log, ["Codex主架构"])
        # Zero auto-wakeup schedules allowed for budget exhaustion!
        wakeups = [s for s in self.app.active_db.list_group_schedules(team["gid"]) if s.get("schedule_kind") == "quota_wakeup"]
        self.assertEqual(len(wakeups), 0)

        # Direct resume WITHOUT top-up MUST be refused!
        c_res, r_res = self.app.handle_request("POST", f"/api/groups/{team['gid']}/missions/{mid}/resume", {}, {})
        self.assertEqual(c_res, 400, r_res)

        # Even if a rogue wakeup schedule existed and fired after quota reset, it MUST NOT bypass paused_budget!
        rogue = self.app.active_db.upsert_quota_wakeup_schedule(
            group_id=team["gid"],
            mission_id=mid,
            step_key="rogue",
            title="rogue",
            prompt="rogue",
            next_run_at=(self.clock.now - timedelta(minutes=1)).isoformat(timespec="seconds"),
        )
        out_poll = self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertTrue(any(x.get("reason") == "blocked_task_budget" for x in out_poll))
        self.assertFalse(self.app.active_db.get_group_schedule(rogue["schedule_id"])["enabled"])
        self.assertEqual(call_log, ["Codex主架构"])

        # Manual user top-up (+10 percentage points) & auto_resume completes the mission cleanly!
        c_top, r_top = self.app.handle_request("POST", f"/api/groups/{team['gid']}/missions/{mid}/topup", {}, {
            "add_window_pct": {"codex:codex:5h": 10.0},
            "auto_resume": True,
        })
        self.assertEqual(c_top, 200, r_top)
        self.assertTrue(r_top["resumed"])
        self._wait_idle(team["gid"])
        m_done = self.app.active_db.get_group_mission(mid)
        self.assertEqual(m_done["status"], "completed")
        # Lead Round 1 was NOT re-run; resumed directly at Worker A -> Lead Round 2!
        self.assertEqual(call_log, ["Codex主架构", "Antigravity执行A", "Codex主架构"])

    def test_07_cross_window_reset_and_untrackable_or_stale_quota_pauses_safely(self) -> None:
        team = self._create_team()
        mode_q = {"kind": "unavailable", "rem": 60.0, "reset_h": 4}

        def mock_quota(atype: str, refresh: bool) -> Dict[str, Any]:
            if mode_q["kind"] == "unavailable":
                return {"agent_type": atype, "quota_available": False, "quota_stale": False, "quota_status": "rpc failed", "quota_rows": []}
            if mode_q["kind"] == "stale":
                return {"agent_type": atype, "quota_available": True, "quota_stale": True, "quota_status": "stale", "quota_rows": []}
            rt = (self.clock.now + timedelta(hours=mode_q["reset_h"])).isoformat(timespec="seconds")
            return {
                "agent_type": atype,
                "quota_available": True,
                "quota_stale": False,
                "quota_rows": [{
                    "agent_type": atype,
                    "pool": "codex" if atype == "codex" else "gemini",
                    "window_key": "5h",
                    "label": "5h",
                    "remaining": f"{int(mode_q['rem'])}%",
                    "remaining_pct": mode_q["rem"],
                    "reset_at": rt,
                    "reset_iso": rt,
                }],
            }

        self.app.group_chat._quota_provider = mock_quota
        invoked = {"n": 0}
        self.app.group_chat._custom_executor = lambda **kw: (invoked.__setitem__("n", invoked["n"] + 1) or {"ok": True, "text": "ok"})
        wb = {"window_budgets": [{"agent_type": "codex", "pool": "codex", "window_key": "5h", "max_pct_points": 5.0}]}

        # 1. Unavailable quota -> paused_untrackable, 0 model invocations!
        _, r1 = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {"content": "任务1", "target_member_id": team["lead"], "budget": wb})
        self._wait_idle(team["gid"])
        self.assertEqual(self.app.active_db.get_group_mission(r1["mission_id"])["status"], "paused_untrackable")
        self.assertEqual(invoked["n"], 0)

        # 2. Stale quota -> paused_untrackable, 0 model invocations!
        mode_q["kind"] = "stale"
        _, r2 = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {"content": "任务2", "target_member_id": team["lead"], "budget": wb})
        self._wait_idle(team["gid"])
        self.assertEqual(self.app.active_db.get_group_mission(r2["mission_id"])["status"], "paused_untrackable")
        self.assertEqual(invoked["n"], 0)

        # 3. Cross-window reset mid-mission -> preserves prior used_pct_points & pauses_untrackable!
        mode_q["kind"] = "ok"
        mode_q["rem"] = 60.0
        mode_q["reset_h"] = 4

        def exec_with_reset(group, member, prompt, run):
            invoked["n"] += 1
            if invoked["n"] == 1:
                # Call 1 uses 2pt (60 -> 58), dispatches worker; then BEFORE round 2, window resets (58 -> 100, reset_h=9)!
                mode_q["rem"] = 58.0
                return {
                    "ok": True,
                    "text": '```edca_dispatch\n{"parallel": false, "tasks": [{"assignee": "Antigravity执行A", "title": "步1", "instruction": "做步1"}]}\n```',
                }
            if member["role"] == "worker":
                mode_q["rem"] = 100.0
                mode_q["reset_h"] = 9
                return {"ok": True, "text": "步1完成"}
            return {"ok": True, "text": "全部收尾完成"}

        self.app.group_chat._custom_executor = exec_with_reset
        _, r3 = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {"content": "跨窗口测试", "budget": wb})
        self._wait_idle(team["gid"])
        m3 = self.app.active_db.get_group_mission(r3["mission_id"])
        self.assertEqual(m3["status"], "paused_untrackable")
        # Previous 2.0pt consumption MUST be preserved, NEVER reset to 0!
        self.assertAlmostEqual(m3["budget_state"]["windows"]["codex:codex:5h"]["used_pct_points"], 2.0, places=2)

        # User confirms rebase via topup(rebase_windows=True) -> keeps carried_used=2.0 and finishes cleanly!
        c_rb, r_rb = self.app.handle_request("POST", f"/api/groups/{team['gid']}/missions/{r3['mission_id']}/topup", {}, {
            "rebase_windows": True,
            "auto_resume": True,
        })
        self.assertEqual(c_rb, 200, r_rb)
        self._wait_idle(team["gid"])
        m3_end = self.app.active_db.get_group_mission(r3["mission_id"])
        self.assertEqual(m3_end["status"], "completed")
        self.assertGreaterEqual(m3_end["budget_state"]["windows"]["codex:codex:5h"]["carried_used_pct_points"], 2.0)

    # ------------------------------------------------------------------
    # C. Auto-Wakeup on Quota Recovery Tests
    # ------------------------------------------------------------------

    def test_08_dual_window_latest_reset_pool_isolation_and_error_classification(self) -> None:
        now = datetime.fromisoformat("2026-12-26T10:00:00+08:00")
        t_5h = now + timedelta(hours=1)     # 11:00
        t_week = now + timedelta(hours=12)  # 22:00
        expected = t_week + timedelta(minutes=3)  # 22:03

        # Codex dual exhausted windows -> MUST pick 22:03!
        rows = [
            {"label": "5h", "remaining": "0%", "reset_at": t_5h.isoformat()},
            {"label": "week", "remaining": "0%", "reset_at": t_week.isoformat()},
        ]
        with patch("core.group_chat._probe_codex_quota_rpc", return_value=({"rows": rows}, "")), \
             patch("core.group_chat._read_recent_codex_quota_from_logs", return_value=None):
            w_codex, _ = _resolve_quota_wakeup_time("codex", {}, "quota exceeded", {"quota_wakeup_buffer_minutes": 3}, now)
        self.assertEqual(w_codex, expected)

        # Antigravity dual exhausted Gemini windows + unrelated Claude/GPT window -> picks Gemini's LATEST (22:03)!
        t_claude = now + timedelta(hours=20)
        tab = "\n".join([
            f"Gemini Models\t5h Limit Remaining\t0%\t{t_5h.isoformat()}",
            f"Gemini Models\tweek Limit Remaining\t0%\t{t_week.isoformat()}",
            f"Claude/GPT Models\tweek Limit Remaining\t0%\t{t_claude.isoformat()}",
        ])
        with patch("core.group_chat._resolve_agy_exe", return_value=sys.executable), \
             patch("core.group_chat._run_model_probe_cmd", return_value=(0, tab, "")):
            w_agy, _ = _resolve_quota_wakeup_time(
                "antigravity", {}, "quota exceeded", {"quota_wakeup_buffer_minutes": 3}, now, model_override="gemini-2.5-pro"
            )
        self.assertEqual(w_agy, expected)

        # Strict error classification: auth / probe / transient / budget MUST NOT trigger quota wakeup!
        self.assertEqual(classify_agent_error("quota probe unavailable: invalid credentials"), "auth_error")
        self.assertFalse(_is_quota_exhausted_error("quota probe unavailable: invalid credentials"))
        self.assertEqual(classify_agent_error("HTTP 401 Unauthorized: login required"), "auth_error")
        self.assertFalse(_is_quota_exhausted_error("HTTP 401 Unauthorized: login required"))
        self.assertEqual(classify_agent_error("quota probe unavailable: timeout"), "probe_error")
        self.assertFalse(_is_quota_exhausted_error("quota probe unavailable: timeout"))
        self.assertEqual(classify_agent_error("HTTP 429 Too Many Requests: server busy"), "transient_rate_limit")
        self.assertFalse(_is_quota_exhausted_error("HTTP 429 Too Many Requests: server busy"))
        self.assertEqual(classify_agent_error("任务预算已耗尽：10/10"), "task_budget_exhausted")
        self.assertFalse(_is_quota_exhausted_error("任务预算已耗尽：10/10"))
        self.assertEqual(classify_agent_error("You've hit your weekly usage limit. Quota exceeded."), "quota_exhausted")
        self.assertTrue(_is_quota_exhausted_error("You've hit your weekly usage limit. Quota exceeded."))

    def test_09_unknown_reset_bounded_retries_and_no_model_call_when_unrecovered(self) -> None:
        team = self._create_team()
        self.app.handle_request("PATCH", f"/api/groups/{team['gid']}/policy", {}, {
            "quota_auto_wakeup": True,
            "quota_fallback_wait_minutes": 30,
            "quota_max_retries": 2,
        })
        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex" if atype == "codex" else "gemini",
                "window_key": "5h",
                "label": "5h",
                "remaining": "0%",
                "remaining_pct": 0.0,
                "reset_at": "",
            }],
        }
        model_calls = {"n": 0}

        def exec_exhausted(**kw):
            model_calls["n"] += 1
            return {"ok": False, "error": "You've hit your usage limit: quota exceeded"}

        self.app.group_chat._custom_executor = exec_exhausted
        _, res = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {
            "content": "触发未知重置时间额度耗尽",
            "target_member_id": team["lead"],
        })
        self._wait_idle(team["gid"])
        self.assertEqual(model_calls["n"], 1)

        scheds = [s for s in self.app.active_db.list_group_schedules(team["gid"]) if s.get("schedule_kind") == "quota_wakeup"]
        self.assertEqual(len(scheds), 1)
        sid = scheds[0]["schedule_id"]
        self.assertEqual(scheds[0]["max_retries"], 2)

        # Wakeup attempt #1 at +31m while STILL 0% -> NO model call, retry_count=1, still enabled
        self.clock.advance(minutes=31)
        out1 = self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(model_calls["n"], 1, "must NOT invoke model when quota still unrecovered")
        self.assertEqual(out1[0]["reason"], "quota_not_recovered")
        s1 = self.app.active_db.get_group_schedule(sid)
        self.assertTrue(s1["enabled"])
        self.assertEqual(s1["retry_count"], 1)

        # Wakeup attempt #2 at +31m while STILL 0% -> NO model call, max_retries=2 reached, disabled!
        self.clock.advance(minutes=31)
        out2 = self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(model_calls["n"], 1, "must NOT invoke model when retries exhausted")
        self.assertEqual(out2[0]["reason"], "retries_exhausted")
        s2 = self.app.active_db.get_group_schedule(sid)
        self.assertFalse(s2["enabled"])

    def test_10_two_distinct_tasks_same_group_do_not_overwrite_wakeups(self) -> None:
        team = self._create_team()
        reset_iso = (self.clock.now + timedelta(hours=2)).isoformat(timespec="seconds")
        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex" if atype == "codex" else "gemini",
                "window_key": "5h",
                "label": "5h",
                "remaining": "0%",
                "remaining_pct": 0.0,
                "reset_at": reset_iso,
                "reset_iso": reset_iso,
            }],
        }
        self.app.group_chat._custom_executor = lambda **kw: {"ok": False, "error": "quota exceeded"}

        _, r1 = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {
            "content": "独立任务一：修复日志导出",
            "target_member_id": team["lead"],
        })
        self._wait_idle(team["gid"])

        _, r2 = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {
            "content": "独立任务二：补充文档说明",
            "target_member_id": team["lead"],
        })
        self._wait_idle(team["gid"])

        self.assertNotEqual(r1["mission_id"], r2["mission_id"])
        wakeups = [
            s for s in self.app.active_db.list_group_schedules(team["gid"])
            if s.get("schedule_kind") == "quota_wakeup" and s.get("enabled")
        ]
        self.assertEqual(len(wakeups), 2, f"two distinct missions must NOT overwrite each other: {wakeups}")
        self.assertEqual({w["mission_id"] for w in wakeups}, {r1["mission_id"], r2["mission_id"]})

    def test_11_worker_exhaustion_preserves_completed_writes_and_resumes_only_unfinished(self) -> None:
        team = self._create_team(auto_effort=True)
        reset_iso = (self.clock.now + timedelta(hours=2)).isoformat(timespec="seconds")
        quota_rem = {"gemini": 0.0}

        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex" if atype == "codex" else "gemini",
                "window_key": "5h",
                "label": "5h",
                "remaining": f"{int(quota_rem['gemini'] if atype == 'antigravity' else 80)}%",
                "remaining_pct": quota_rem["gemini"] if atype == "antigravity" else 80.0,
                "reset_at": reset_iso,
                "reset_iso": reset_iso,
            }],
        }

        write_counts = {"w1": 0, "w2": 0, "lead": 0}
        worker_efforts: Dict[str, str] = {}

        def exec_worker_exhaust(group, member, prompt, run):
            if member["role"] == "lead":
                write_counts["lead"] += 1
                if write_counts["lead"] == 1:
                    return {
                        "ok": True,
                        "text": (
                            "按顺序拆分两个写任务：\n```edca_dispatch\n"
                            '{"parallel": false, "tasks": ['
                            '{"assignee": "Antigravity执行A", "title": "修改按钮文案", "instruction": "把文案改成提交"},'
                            '{"assignee": "Antigravity执行B", "title": "修复并发事务竞态", "instruction": "实现原子锁与幂等恢复"}'
                            "]}\n```"
                        ),
                    }
                return {"ok": True, "text": "两项子任务已全部完成并验收通过！"}
            if member["member_id"] == team["w1"]:
                write_counts["w1"] += 1
                worker_efforts["w1"] = member["_resolved_effort"]["effective_effort"]
                return {"ok": True, "text": "执行A已完成文案写操作。"}
            # Worker B hits quota first time, succeeds after recovery!
            worker_efforts["w2"] = member["_resolved_effort"]["effective_effort"]
            if quota_rem["gemini"] <= 0.0:
                return {"ok": False, "error": "Antigravity quota exceeded: 5-hour usage limit reached"}
            write_counts["w2"] += 1
            return {"ok": True, "text": "执行B已完成并发事务写操作。"}

        self.app.group_chat._custom_executor = exec_worker_exhaust
        _, sres = self.app.handle_request("POST", f"/api/groups/{team['gid']}/messages", {}, {
            "content": "完成前后端改造与并发修复",
        })
        self._wait_idle(team["gid"])
        mid = sres["mission_id"]

        # Verify paused_quota (NOT completed!), Worker A ran once (with low effort), Worker B failed on quota (with high effort)
        m_paused = self.app.active_db.get_group_mission(mid)
        self.assertEqual(m_paused["status"], "paused_quota")
        self.assertEqual(write_counts, {"lead": 1, "w1": 1, "w2": 0})
        self.assertEqual(worker_efforts["w1"], "low")
        self.assertEqual(worker_efforts["w2"], "high")

        # Advance clock past reset+buffer and restore Gemini quota -> wakeup resumes ONLY Worker B + Lead review!
        quota_rem["gemini"] = 100.0
        self.clock.advance(hours=2, minutes=5)
        triggered = self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(len(triggered), 1)
        self.assertTrue(triggered[0]["ok"])
        self._wait_idle(team["gid"])

        # Worker A's completed write MUST NOT have been re-executed!
        self.assertEqual(write_counts, {"lead": 2, "w1": 1, "w2": 1})
        self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "completed")

    def test_12_restart_idempotency_and_long_message_over_300_chars(self) -> None:
        team = self._create_team()
        gid = team["gid"]
        lead_id = team["lead"]
        long_prompt = ("这是一段超过300字的长任务需求说明，" * 28) + "TAIL_MARKER_950_END"
        self.assertGreater(len(long_prompt), 500)
        reset_iso = (self.clock.now + timedelta(hours=1)).isoformat(timespec="seconds")

        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex",
                "window_key": "5h",
                "label": "5h",
                "remaining": "0%",
                "remaining_pct": 0.0,
                "reset_at": reset_iso,
                "reset_iso": reset_iso,
            }],
        }
        self.app.group_chat._custom_executor = lambda **kw: {"ok": False, "error": "quota exceeded"}
        _, sres = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": long_prompt,
            "target_member_id": lead_id,
        })
        self._wait_idle(gid)
        mid = sres["mission_id"]

        # Simulate FULL app shutdown & restart after wakeup time passed while closed!
        self.app.close()
        self.clock.advance(hours=1, minutes=10)
        self.app = self._open_app()
        received_prompts: List[str] = []
        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex",
                "window_key": "5h",
                "label": "5h",
                "remaining": "100%",
                "remaining_pct": 100.0,
                "reset_at": (self.clock.now + timedelta(hours=5)).isoformat(timespec="seconds"),
            }],
        }

        def exec_after_restart(group, member, prompt, run):
            received_prompts.append(prompt)
            return {"ok": True, "text": "重启后完整接续完成。"}

        self.app.group_chat._custom_executor = exec_after_restart
        out1 = self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(len(out1), 1)
        self.assertTrue(out1[0]["ok"])
        self._wait_idle(gid)

        # Full >300-char prompt preserved without truncation!
        self.assertEqual(len(received_prompts), 1)
        self.assertIn("TAIL_MARKER_950_END", received_prompts[0])
        self.assertEqual(self.app.active_db.get_group_mission(mid)["status"], "completed")

        # Polling again is strictly idempotent (0 duplicate runs!)
        out2 = self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(len(out2), 0)
        self.assertEqual(len(received_prompts), 1)

    def test_13_invalidation_on_cancel_disable_policy_delete_group(self) -> None:
        team = self._create_team()
        gid = team["gid"]
        reset_iso = (self.clock.now + timedelta(hours=1)).isoformat(timespec="seconds")
        quota_rem = {"v": 0.0}
        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex",
                "window_key": "5h",
                "label": "5h",
                "remaining": f"{int(quota_rem['v'])}%",
                "remaining_pct": quota_rem["v"],
                "reset_at": reset_iso,
            }],
        }
        calls = {"n": 0}
        self.app.group_chat._custom_executor = lambda **kw: (calls.__setitem__("n", calls["n"] + 1) or {"ok": False, "error": "quota exceeded"})

        # 1. Disable quota_auto_wakeup policy -> invalidates pending wakeup
        _, r1 = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "测试策略关闭", "target_member_id": team["lead"]})
        self._wait_idle(gid)
        self.app.handle_request("PATCH", f"/api/groups/{gid}/policy", {}, {"quota_auto_wakeup": False})
        quota_rem["v"] = 100.0
        self.clock.advance(hours=2)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(calls["n"], 1)

        # 2. Re-enable, create another wakeup, cancel mission -> invalidates pending wakeup
        self.app.handle_request("PATCH", f"/api/groups/{gid}/policy", {}, {"quota_auto_wakeup": True})
        quota_rem["v"] = 0.0
        _, r2 = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {"content": "测试取消任务", "target_member_id": team["lead"]})
        self._wait_idle(gid)
        c_can, _ = self.app.handle_request("POST", f"/api/groups/{gid}/missions/{r2['mission_id']}/cancel", {}, {})
        self.assertEqual(c_can, 200)
        quota_rem["v"] = 100.0
        self.clock.advance(hours=2)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self.assertEqual(calls["n"], 2)

        # 3. Delete group -> cascades & deletes all missions/schedules
        self.app.handle_request("DELETE", f"/api/groups/{gid}", {}, {})
        self.assertEqual(self.app.active_db.list_group_schedules(gid), [])
        self.assertEqual(self.app.active_db.list_group_missions(gid), [])

    def test_14_council_and_goal_modes_checkpoint_wakeup_and_budget(self) -> None:
        # Part A: Council mode blind stage worker quota exhaustion -> resume skips already-completed blind opinion!
        team = self._create_team()
        gid = team["gid"]
        # Keep 2 members (lead + w1) for crisp council test
        self.app.handle_request("DELETE", f"/api/groups/{gid}/members/{team['w2']}", {}, {})
        reset_iso = (self.clock.now + timedelta(hours=1)).isoformat(timespec="seconds")
        quota_rem = {"gemini": 0.0}
        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex" if atype == "codex" else "gemini",
                "window_key": "5h",
                "label": "5h",
                "remaining": f"{int(quota_rem['gemini'] if atype == 'antigravity' else 100)}%",
                "remaining_pct": quota_rem["gemini"] if atype == "antigravity" else 100.0,
                "reset_at": reset_iso,
            }],
        }
        blind_calls = {"lead": 0, "w1": 0}
        verdict_calls = {"n": 0}

        def exec_council(group, member, prompt, run):
            if "主参谋裁决书" in prompt:
                verdict_calls["n"] += 1
                return {"ok": True, "text": "### 一、一致共识\n共识达成\n### 四、可执行行动清单\n- [ ] 执行验证"}
            if "第1阶段独立盲评" in prompt:
                if member["member_id"] == team["lead"]:
                    blind_calls["lead"] += 1
                    return {"ok": True, "text": "Codex 独立盲评方案"}
                if quota_rem["gemini"] <= 0.0:
                    return {"ok": False, "error": "quota exceeded"}
                blind_calls["w1"] += 1
                return {"ok": True, "text": "Antigravity 独立盲评方案"}
            return {"ok": True, "text": "交叉挑刺意见"}

        self.app.group_chat._custom_executor = exec_council
        _, rc = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "讨论缓存一致性架构",
            "mode": "council",
            "council_rounds": 1,
        })
        self._wait_idle(gid)
        self.assertEqual(self.app.active_db.get_group_mission(rc["mission_id"])["status"], "paused_quota")
        self.assertEqual(blind_calls, {"lead": 1, "w1": 0})
        self.assertEqual(verdict_calls["n"], 0)

        quota_rem["gemini"] = 100.0
        self.clock.advance(hours=1, minutes=5)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self._wait_idle(gid)
        # Lead blind opinion MUST NOT be re-run; only w1 blind + verdict ran!
        self.assertEqual(blind_calls, {"lead": 1, "w1": 1})
        self.assertEqual(verdict_calls["n"], 1)
        self.assertEqual(self.app.active_db.get_group_mission(rc["mission_id"])["status"], "completed")

        # Part B: Goal mode — quota wakeup resumes unfinished goal & NEVER auto-confirms BLOCKED dangerous goal!
        self.app.handle_request("POST", f"/api/groups/{gid}/goals", {}, {
            "items": [
                {"title": "目标1：补齐日志"},
                {"title": "目标2：高危删表需用户确认"},
            ],
        })
        goal_calls = {"g1": 0, "g2": 0}
        quota_rem["codex"] = 0.0
        self.app.group_chat._quota_provider = lambda atype, _r: {
            "agent_type": atype,
            "quota_available": True,
            "quota_stale": False,
            "quota_rows": [{
                "agent_type": atype,
                "pool": "codex" if atype == "codex" else "gemini",
                "window_key": "5h",
                "label": "5h",
                "remaining": f"{int(quota_rem.get('codex', 100))}%",
                "remaining_pct": quota_rem.get("codex", 100.0),
                "reset_at": (self.clock.now + timedelta(hours=1)).isoformat(timespec="seconds"),
            }],
        }

        def exec_goal(group, member, prompt, run):
            if "目标1" in prompt and "[done] 目标1" not in prompt:
                if quota_rem["codex"] <= 0.0:
                    return {"ok": False, "error": "usage limit reached: quota exceeded"}
                goal_calls["g1"] += 1
                return {"ok": True, "text": "目标1完成。\n[GOAL_STATUS: DONE]"}
            goal_calls["g2"] += 1
            return {"ok": True, "text": "涉及高危删表，需人工确认。\n[GOAL_STATUS: BLOCKED: 需用户确认高危操作]"}

        self.app.group_chat._custom_executor = exec_goal
        _, rg = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "开始推进目标清单",
            "mode": "goal",
            "max_steps": 4,
        })
        self._wait_idle(gid)
        self.assertEqual(self.app.active_db.get_group_mission(rg["mission_id"])["status"], "paused_quota")

        quota_rem["codex"] = 100.0
        self.clock.advance(hours=1, minutes=5)
        self.app.group_chat.poll_due_schedules(self.clock.now)
        self._wait_idle(gid)
        goals_after = self.app.active_db.list_group_goals(gid)
        self.assertEqual(goals_after[0]["status"], "done")
        self.assertEqual(goals_after[1]["status"], "blocked")
        self.assertEqual(goal_calls, {"g1": 1, "g2": 1})

        # Part C: Goal mode with hard max_calls=1 pauses as paused_budget (NO auto-wakeup!)
        self.app.handle_request("POST", f"/api/groups/{gid}/goals", {}, {
            "items": [{"title": "目标3：预算控制验证"}],
        })
        self.app.group_chat._custom_executor = lambda **kw: {"ok": True, "text": "继续推进中。\n[GOAL_STATUS: CONTINUE]"}
        _, rgb = self.app.handle_request("POST", f"/api/groups/{gid}/messages", {}, {
            "content": "按预算推进目标3",
            "mode": "goal",
            "max_steps": 3,
            "budget": {"max_calls": 1},
        })
        self._wait_idle(gid)
        mgb = self.app.active_db.get_group_mission(rgb["mission_id"])
        self.assertEqual(mgb["calls_used"], 1)
        self.assertEqual(mgb["status"], "paused_budget")
        active_wakeups_gb = [
            s for s in self.app.active_db.list_group_schedules(gid)
            if s.get("schedule_kind") == "quota_wakeup" and s.get("mission_id") == rgb["mission_id"] and s.get("enabled")
        ]
        self.assertEqual(len(active_wakeups_gb), 0)


if __name__ == "__main__":
    unittest.main()
