"""Regression tests for Antigravity embedded-effort model ID vs standalone --effort conflict."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.group_chat import build_group_agent_argv
from core.group_collaboration import (
    extract_model_embedded_effort,
    resolve_reasoning_effort,
)


class TestAgyModelEffortCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.fake_exe = str(Path(self._td.name) / "fake_agy.exe")
        Path(self.fake_exe).write_text("stub", encoding="utf-8")
        self.info = {"installed": True, "path": self.fake_exe}

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_extract_model_embedded_effort_matches_real_agy_models(self) -> None:
        cases = {
            "gemini-helium-high": "high",
            "gemini-helium-xhigh": "xhigh",
            "gemini-helium-medium": "medium",
            "gemini-helium-low": "low",
            "gemini-4-neon-high": "high",
            "gemini-4-carbon-low": "low",
            "gemini-4-hydrogen-xhigh": "xhigh",
            "claude-opus-5-5-medium": "medium",
            "claude-sonnet-5-5-high": "high",
            "gemini-helium-high@medium": "high",
            "gemini-pro-orchestrator-neon": "",
            "gemini-pro-orchestrator": "",
            "gemini-2.5-pro": "",
            "gemini-2.5-pro@high": "",
        }
        for model_id, expected in cases.items():
            self.assertEqual(
                extract_model_embedded_effort("antigravity", model_id),
                expected,
                f"mismatch for {model_id}",
            )
        # Codex models must NOT be stripped by Antigravity suffix rule
        self.assertEqual(extract_model_embedded_effort("codex", "gpt-5.4-high"), "")

    def test_resolve_reasoning_effort_suppresses_conflicting_flag_and_keeps_model(self) -> None:
        # Repro: auto-effort suggests medium while member model is explicitly gemini-helium-high
        r = resolve_reasoning_effort(
            agent_type="antigravity",
            member_model_override="gemini-helium-high",
            group_policy={"auto_effort_enabled": True},
            message_effort_mode="follow_group",
            difficulty={"level": "normal", "suggested_effort": "medium", "reason": "常规任务"},
            supports_effort=True,
            supported_efforts=["none", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(r["effective_effort"], "")
        self.assertEqual(r["model_embedded_effort"], "high")
        self.assertTrue(r["fallback_applied"])
        self.assertIn("gemini-helium-high", r["fallback_reason"])
        self.assertIn("medium", r["fallback_reason"])

        # Same level (high vs high): no conflict, still omits redundant --effort
        r_same = resolve_reasoning_effort(
            agent_type="antigravity",
            member_model_override="gemini-helium-high",
            group_policy={"auto_effort_enabled": True},
            difficulty={"level": "complex", "suggested_effort": "high", "reason": "复杂任务"},
            supports_effort=True,
        )
        self.assertEqual(r_same["effective_effort"], "")
        self.assertFalse(r_same["fallback_applied"])

        # Base/orchestrator model without embedded suffix keeps auto-effort active!
        r_orch = resolve_reasoning_effort(
            agent_type="antigravity",
            member_model_override="gemini-pro-orchestrator-neon",
            group_policy={"auto_effort_enabled": True},
            difficulty={"level": "normal", "suggested_effort": "medium", "reason": "常规任务"},
            supports_effort=True,
        )
        self.assertEqual(r_orch["effective_effort"], "medium")
        self.assertFalse(r_orch["fallback_applied"])

        # Codex keeps auto-effort completely unchanged
        r_codex = resolve_reasoning_effort(
            agent_type="codex",
            member_model_override="gpt-5.4",
            group_policy={"auto_effort_enabled": True},
            difficulty={"level": "normal", "suggested_effort": "medium", "reason": "常规任务"},
            supports_effort=True,
        )
        self.assertEqual(r_codex["effective_effort"], "medium")

    def test_build_argv_defense_in_depth_never_emits_conflict(self) -> None:
        # Even direct callers passing effort_override="medium" with gemini-helium-high must not conflict
        argv, _, err = build_group_agent_argv(
            "antigravity",
            self.info,
            "测试",
            str(Path(self._td.name)),
            access_mode="read_only",
            model_override="gemini-helium-high",
            effort_override="medium",
        )
        self.assertEqual(err, "")
        self.assertIsNotNone(argv)
        assert argv is not None
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-helium-high")
        self.assertNotIn("--effort", argv)

        # Base model with explicit @effort still passes standalone --effort
        argv_base, _, err_base = build_group_agent_argv(
            "antigravity",
            self.info,
            "测试",
            str(Path(self._td.name)),
            access_mode="read_only",
            model_override="gemini-2.5-pro@high",
            effort_override="medium",
        )
        self.assertEqual(err_base, "")
        assert argv_base is not None
        self.assertEqual(argv_base[argv_base.index("--model") + 1], "gemini-2.5-pro")
        self.assertEqual(argv_base[argv_base.index("--effort") + 1], "medium")

        # Manual @effort override on suffixed model must not emit conflicting --effort either
        argv_at, _, err_at = build_group_agent_argv(
            "antigravity",
            self.info,
            "测试",
            str(Path(self._td.name)),
            access_mode="read_only",
            model_override="claude-opus-5-5-low@high",
            effort_override=None,
        )
        self.assertEqual(err_at, "")
        assert argv_at is not None
        self.assertEqual(argv_at[argv_at.index("--model") + 1], "claude-opus-5-5-low")
        self.assertNotIn("--effort", argv_at)

    def test_full_auto_effort_switch_and_argv_matrix(self) -> None:
        cwd = str(Path(self._td.name))
        matrix = [
            # (agent, model, auto_enabled, msg_mode, msg_manual, diff_effort, exp_model, exp_effort_flag, exp_codex_cfg)
            ("antigravity", "gemini-helium-high", False, "follow_group", "", "medium", "gemini-helium-high", None, None),
            ("antigravity", "gemini-helium-high", True, "follow_group", "", "medium", "gemini-helium-high", None, None),
            ("antigravity", "gemini-helium-high", True, "manual", "low", "high", "gemini-helium-high", None, None),
            ("antigravity", "gemini-4-neon-medium", True, "follow_group", "", "high", "gemini-4-neon-medium", None, None),
            ("antigravity", "gemini-pro-orchestrator-neon", False, "follow_group", "", "medium", "gemini-pro-orchestrator-neon", None, None),
            ("antigravity", "gemini-pro-orchestrator-neon", True, "follow_group", "", "medium", "gemini-pro-orchestrator-neon", "medium", None),
            ("antigravity", "gemini-pro-orchestrator-neon", False, "manual", "low", "high", "gemini-pro-orchestrator-neon", "low", None),
            ("codex", "gpt-5.4", False, "follow_group", "", "medium", "gpt-5.4", None, None),
            ("codex", "gpt-5.4", True, "follow_group", "", "medium", "gpt-5.4", None, "model_reasoning_effort=medium"),
            ("codex", "gpt-5.4", False, "manual", "high", "low", "gpt-5.4", None, "model_reasoning_effort=high"),
        ]
        for agent, model, auto_on, mode, manual, diff_eff, exp_m, exp_eff, exp_cfg in matrix:
            res = resolve_reasoning_effort(
                agent_type=agent,
                member_model_override=model,
                group_policy={"auto_effort_enabled": auto_on},
                message_effort_mode=mode,
                message_manual_effort=manual,
                difficulty={"level": "normal", "suggested_effort": diff_eff, "reason": "matrix"},
                supports_effort=True,
            )
            eff_arg = res["effective_effort"] or "__default__"
            argv, _, err = build_group_agent_argv(
                agent,
                self.info,
                "hi",
                cwd,
                access_mode="read_only",
                model_override=model,
                effort_override=eff_arg,
            )
            self.assertEqual(err, "", f"{agent}/{model}/{auto_on}/{mode}")
            assert argv is not None
            self.assertEqual(argv.count("--model"), 1)
            self.assertEqual(argv[argv.index("--model") + 1], exp_m)
            if agent == "antigravity":
                self.assertLessEqual(argv.count("--effort"), 1)
                if exp_eff is None:
                    self.assertNotIn("--effort", argv, f"{agent}/{model}/{auto_on}/{mode}")
                else:
                    self.assertEqual(argv[argv.index("--effort") + 1], exp_eff)
            else:
                cfgs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "-c"]
                self.assertLessEqual(len(cfgs), 1)
                if exp_cfg is None:
                    self.assertEqual(cfgs, [])
                else:
                    self.assertEqual(cfgs, [exp_cfg])


if __name__ == "__main__":
    unittest.main()
