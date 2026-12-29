"""Unit tests for model thinking-effort normalization and merging in UsageLedgerService."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.usage_ledger import UsageLedgerService, normalize_model_family


class TestUsageModelMerge(unittest.TestCase):
    def test_normalize_model_family_cases(self) -> None:
        cases = [
            ("gemini-4-neon-medium", ("gemini-4-neon", "medium")),
            ("gemini-4-neon-high", ("gemini-4-neon", "high")),
            ("gemini-4-neon-xhigh", ("gemini-4-neon", "xhigh")),
            ("gemini-4-neon-low", ("gemini-4-neon", "low")),
            ("gemini-helium-high", ("gemini-helium", "high")),
            ("gemini-helium-xhigh", ("gemini-helium", "xhigh")),
            ("gemini-helium-medium", ("gemini-helium", "medium")),
            ("gemini-4-hydrogen-tiered-high", ("gemini-4-hydrogen", "tiered-high")),
            ("gemini-4-hydrogen-medium", ("gemini-4-hydrogen", "medium")),
            ("gemini-4-hydrogen-xhigh", ("gemini-4-hydrogen", "xhigh")),
            ("gemini-4-hydrogen-high", ("gemini-4-hydrogen", "high")),
            ("gemini-4-carbon-high", ("gemini-4-carbon", "high")),
            ("gemini-4-carbon-medium", ("gemini-4-carbon", "medium")),
            ("claude-opus-5-5-medium", ("claude-opus-5-5", "medium")),
            ("gemini-3.8-flash-high", ("gemini-3.8-flash", "high")),
            ("Gemini Neon (High)", ("Gemini Neon", "high")),
            ("gpt-6.3-astra (xhigh)", ("gpt-6.3-astra", "xhigh")),
            ("claude-sonnet-4-thinking", ("claude-sonnet-4", "thinking")),
            ("gemini-4-neon-tiered-max", ("gemini-4-neon", "tiered-max")),
            # Must NOT strip legitimate non-effort model suffixes:
            ("qwen-max", ("qwen-max", None)),
            ("deepseek-flash", ("deepseek-flash", None)),
            ("deepseek-v4-flash-0731", ("deepseek-v4-flash-0731", None)),
            ("gpt-6.3-astra", ("gpt-6.3-astra", None)),
            ("codex-auto-review", ("codex-auto-review", None)),
            ("qwen4-35b-a3b-compact-memory", ("qwen4-35b-a3b-compact-memory", None)),
            ("MiniMax-M4", ("MiniMax-M4", None)),
            ("MODEL_PLACEHOLDER_M532", ("MODEL_PLACEHOLDER_M532", None)),
            ("glm-5.2", ("glm-5.2", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_model_family(raw), expected)

    def test_report_merges_effort_and_casing_variants_with_breakdown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="edca_usage_merge_") as td:
            root = Path(td)
            home = root / "home"
            db_dir = root / "db"

            # Seed synthetic Antigravity transcript with multiple neon & hydrogen efforts
            ag_log = home / ".gemini" / "antigravity" / "brain" / "conv_1" / ".system_generated" / "logs" / "transcript.jsonl"
            ag_log.parent.mkdir(parents=True, exist_ok=True)
            ag_lines = [
                {"model": "gemini-4-neon-medium", "input_tokens": 500, "cache_read_tokens": 100, "output_tokens": 50, "created_at": "2026-12-27T10:00:00Z", "step_index": 1},
                {"model": "gemini-4-neon-high", "input_tokens": 300, "cache_read_tokens": 0, "output_tokens": 100, "created_at": "2026-12-27T10:01:00Z", "step_index": 2},
                {"model": "gemini-4-neon-xhigh", "input_tokens": 200, "cache_read_tokens": 50, "output_tokens": 50, "created_at": "2026-12-27T10:02:00Z", "step_index": 3},
                {"model": "gemini-4-neon-low", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 20, "created_at": "2026-12-27T10:03:00Z", "step_index": 4},
                {"model": "gemini-4-hydrogen-tiered-high", "input_tokens": 400, "cache_read_tokens": 0, "output_tokens": 100, "created_at": "2026-12-27T10:04:00Z", "step_index": 5},
                {"model": "gemini-4-hydrogen-medium", "input_tokens": 200, "cache_read_tokens": 0, "output_tokens": 50, "created_at": "2026-12-27T10:05:00Z", "step_index": 6},
                {"model": "claude-opus-5-5-medium", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 50, "created_at": "2026-12-27T10:06:00Z", "step_index": 7},
            ]
            ag_log.write_text("\n".join(json.dumps(x) for x in ag_lines) + "\n", encoding="utf-8")

            # Seed synthetic DSH usage with MiniMax-M4 vs Minimax-M4 casing variants
            dsh_file = home / ".dsh" / ".dshw-usage.json"
            dsh_file.parent.mkdir(parents=True, exist_ok=True)
            dsh_file.write_text(
                json.dumps({
                    "events": [
                        {"ts": 1798365600000, "day": "2026-12-27", "model": "MiniMax-M4", "tokens": 600, "cost": 1.2},
                        {"ts": 1798365700000, "day": "2026-12-27", "model": "Minimax-M4", "tokens": 400, "cost": 0.8},
                    ]
                }),
                encoding="utf-8",
            )

            svc = UsageLedgerService(db_dir, home_override=home)
            rep = svc.get_report(year=2026, source="all", force_refresh=True)
            by_key = {(m["source"], m["model"]): m for m in rep["models"]}

            # 4 neon variants merged into 1
            self.assertIn(("antigravity", "gemini-4-neon"), by_key)
            neon = by_key[("antigravity", "gemini-4-neon")]
            self.assertEqual(neon["tokens"], 650 + 400 + 300 + 120)
            self.assertEqual(neon["events"], 4)
            self.assertEqual(len(neon["variants"]), 4)
            self.assertEqual([v["effort"] for v in neon["variants"]], ["medium", "high", "xhigh", "low"])

            # tiered-high + medium hydrogen merged into 1
            self.assertIn(("antigravity", "gemini-4-hydrogen"), by_key)
            hydro = by_key[("antigravity", "gemini-4-hydrogen")]
            self.assertEqual(hydro["tokens"], 500 + 250)
            self.assertEqual(hydro["events"], 2)

            # Single effort variant normalized cleanly
            self.assertIn(("antigravity", "claude-opus-5-5"), by_key)
            self.assertEqual(by_key[("antigravity", "claude-opus-5-5")]["tokens"], 150)

            # Casing variants merged into highest-token casing ("MiniMax-M4")
            self.assertIn(("dsh", "MiniMax-M4"), by_key)
            mm = by_key[("dsh", "MiniMax-M4")]
            self.assertEqual(mm["tokens"], 1000)
            self.assertAlmostEqual(mm["cost_cny"], 2.0, places=4)
            self.assertEqual(len(mm["variants"]), 2)

            # Total unique model count = 4 (instead of 9 raw names)
            self.assertEqual(len(rep["models"]), 4)


if __name__ == "__main__":
    unittest.main()
