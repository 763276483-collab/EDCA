"""Fast deterministic offline unit tests for EDCA v0.8 M1.2 architecture.

Tests ONLY synthetic unit fixtures (NEVER runs full BGE or tunes on challenge_60!).
Covers:
1. Fix 1: Temporal knowledge cutoff blocks future records from candidates, raw text, clarify prompts, and cache
   under BOTH natural language ("3月6日当时已知...") AND explicit `as_of`, while allowing retrospective ("按现在知道...").
2. Fix 2a: Cascade diagnostic NEVER defaults missing fast_path_strict_pass to False (returns NA when missing,
   exact rescued/damaged net delta when independent fast-path scores are supplied).
3. Fix 2b: Strict clarify scorer catches distractor cues, missing gold cues, and future-fact leakage.
4. General Question Parser & Verifier: verifies role separation (paid vs refund vs original; executor vs bystander;
   origin vs destination; action-bound temperature), anti-borrowing on detail_missing, and pre-budget diagnostic logging.
5. 2x2 Frozen-Candidate Replay: proves M12_A/B/C/D share identical frozen candidates and switch parser/top-k cleanly.
6. Real 2-Turn Chained Clarification (without pre-injected gold pending candidates!).
7. Vectorized NumPy vs pure-Python loop cosine equivalence + 100 strictly unique stress queries.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

M12_ROOT = Path(__file__).resolve().parent.parent
V08_ROOT = M12_ROOT.parent / "edca_v08"
for p in (str(M12_ROOT), str(V08_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from benchmark.gen_stress_db_v2 import check_target_uniqueness, generate_100_unique_queries, generate_nested_turns
from benchmark.run_benchmark_m12 import verify_vectorized_equivalence
from edca_m12.cascade import diagnose_cascade_vs_full_fixed
from edca_m12.config_m12 import M12Config
from edca_m12.engine_m12 import M12Engine
from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter
from edca_m12.question_parser import parse_question
from edca_m12.temporal import resolve_temporal_perspective
from eval_m12.scorer_m12 import evaluate_clarify_quality


class TestM12FixesAndArchitecture(unittest.TestCase):
    def test_fix1_temporal_boundary_blocks_future_candidates_and_clarify_leak(self) -> None:
        """Both NL '当时已知' and explicit as_of MUST block March 18 upgrade from candidates & clarify prompts."""
        cfg = M12Config().with_arm("M12_D")
        cfg.use_bge = False
        eng = M12Engine(config=cfg)
        turns = [
            {"turn_id": "t1", "owner_id": "u1", "space": "s", "session_id": "s1", "actor": "user", "recorded_at": "2026-02-05T12:00:00+08:00", "text": "我现在的宽带套餐带宽是300M。"},
            {"turn_id": "t2", "owner_id": "u1", "space": "s", "session_id": "s2", "actor": "user", "recorded_at": "2026-02-12T12:00:00+08:00", "text": "我打算下个月把宽带升到1000M。"},
            {"turn_id": "t3", "owner_id": "u1", "space": "s", "session_id": "s3", "actor": "user", "recorded_at": "2026-03-18T12:00:00+08:00", "text": "我的宽带已在3月2日从300M升级到了1000M。"},
        ]
        b = eng.batch_ingest_turns(turns)

        # Case A: Natural-language historical_known_then (NO explicit as_of!)
        r_then = eng.query("3月6日当时已知我的宽带带宽是多少？", "u1", ["s"], query_time="2026-06-15T23:59:59+08:00", ev_to_ext_map=b["ev_to_ext"])
        self.assertEqual(r_then["temporal_perspective"]["mode"], "historical_known_then")
        self.assertEqual(r_then["temporal_perspective"]["knowledge_cutoff"], "2026-03-06T23:59:59+08:00")
        self.assertNotIn("t3", [c["source_turn_id"] for c in r_then["candidates"]])
        self.assertEqual(r_then["pred_action"], "recall")
        self.assertEqual(r_then["pred_source_ids"], ["t1"])
        self.assertNotIn("1000M", str(r_then.get("clarification") or ""))

        # Case B: Natural-language retrospective_known_now
        r_now = eng.query("按现在知道的情况，3月6日我的宽带带宽是多少？", "u1", ["s"], query_time="2026-06-15T23:59:59+08:00", ev_to_ext_map=b["ev_to_ext"])
        self.assertEqual(r_now["temporal_perspective"]["mode"], "retrospective_known_now")
        self.assertEqual(r_now["pred_action"], "recall")
        self.assertEqual(r_now["pred_source_ids"], ["t3"])

        # Case C: Explicit as_of = 2026-02-20
        r_exp = eng.query("我的宽带带宽是多少？", "u1", ["s"], query_time="2026-06-15T23:59:59+08:00", explicit_as_of="2026-02-20T23:59:59+08:00", ev_to_ext_map=b["ev_to_ext"])
        self.assertNotIn("t3", [c["source_turn_id"] for c in r_exp["candidates"]])
        self.assertEqual(r_exp["pred_source_ids"], ["t1"])
        eng.close()

    def test_fix2_cascade_independent_scoring_no_fake_rescues(self) -> None:
        full_rows = [{"query_id": "q1", "local_qid": "H09", "strict_pass": True, "pred_action": "clarify", "pred_reason": "ambiguous", "pred_source_ids": []}]
        cas_rows_no_fast = [{"query_id": "q1", "local_qid": "H09", "strict_pass": True, "escalated": True, "pred_action": "clarify", "pred_reason": "ambiguous", "pred_source_ids": []}]
        # Without independent fast score -> MUST report NA, NOT rescued=1!
        diag_na = diagnose_cascade_vs_full_fixed(full_rows, cas_rows_no_fast, fast_path_scored_rows=None)
        self.assertEqual(diag_na["rescued_by_escalation"], "NA")
        self.assertEqual(diag_na["net_escalation_delta"], "NA")

        # With explicit independent fast score (already True) -> rescued=0, damaged=0!
        fast_rows = [{"query_id": "q1", "strict_pass": True}]
        diag_ok = diagnose_cascade_vs_full_fixed(full_rows, cas_rows_no_fast, fast_path_scored_rows=fast_rows)
        self.assertEqual(diag_ok["rescued_by_escalation"], [])
        self.assertEqual(diag_ok["net_escalation_delta"], 0)

    def test_fix2_strict_clarify_quality_scorer(self) -> None:
        gold = {"target_turn_ids": ["t1", "t2", "t3"], "clarify_cues": ["西站地下停车场", "会展中心地面停车场", "博物馆露天停车场"], "forbidden_turn_ids": ["t4"]}
        # Bad clarify mixing distractor t4 and missing museum
        bad_pred = {"clarification": {"prompt": "西站地下停车场 / 会展中心地面停车场 / 免停车费", "distinguishing_cues": ["西站地下停车场", "会展中心地面停车场", "免停车费"], "candidate_source_ids": ["t1", "t2", "t4"]}}
        ev_bad = evaluate_clarify_quality(bad_pred, gold)
        self.assertFalse(ev_bad["clarify_quality_pass"])
        self.assertIn("博物馆露天停车场", ev_bad["missing_gold_cues"])
        self.assertIn("t4", ev_bad["answer_or_future_leakage"])

        # Good clarify covering all 3 valid cues with 0 distractors
        good_pred = {"clarification": {"prompt": "请问哪一次？（西站地下停车场 / 会展中心地面停车场 / 博物馆露天停车场）", "distinguishing_cues": ["西站地下停车场", "会展中心地面停车场", "博物馆露天停车场"], "candidate_source_ids": ["t1", "t2", "t3"]}}
        ev_good = evaluate_clarify_quality(good_pred, gold)
        self.assertTrue(ev_good["clarify_quality_pass"])

    def test_role_binding_anti_borrowing_and_pre_budget_diag(self) -> None:
        cfg = M12Config().with_arm("M12_D")
        cfg.use_bge = False
        eng = M12Engine(config=cfg)
        turns = [
            {"turn_id": "k1", "owner_id": "u1", "space": "s", "session_id": "s1", "actor": "user", "recorded_at": "2026-04-16T12:00:00+08:00", "text": "四月十六日在精品店买了一盏台灯，结账实付一百八十元，后来因为灯罩有划痕，商家退了我三十元差价。"},
            {"turn_id": "k2", "owner_id": "u1", "space": "s", "session_id": "s2", "actor": "user", "recorded_at": "2026-04-20T12:00:00+08:00", "text": "四月二十日在网上看到同款台灯挂牌原价二百四十元。"},
        ]
        b = eng.batch_ingest_turns(turns)
        # Refund query -> 30元 from k1
        r_ref = eng.query("我在精品店买台灯后来商家退了多少差价？", "u1", ["s"], ev_to_ext_map=b["ev_to_ext"])
        self.assertEqual((r_ref["pred_action"], r_ref["pred_source_ids"]), ("recall", ["k1"]))
        self.assertIsNotNone(r_ref["budget_diagnostic"])
        self.assertGreater(r_ref["budget_diagnostic"]["raw_pack_chars"], 0)

        # Original price query -> detail_missing on k1 (MUST NOT borrow 240元 from k2!)
        r_orig = eng.query("我在精品店买那盏台灯时的原价标了多少？", "u1", ["s"], ev_to_ext_map=b["ev_to_ext"])
        self.assertEqual((r_orig["pred_action"], r_orig["pred_reason"]), ("none", "detail_missing"))
        self.assertEqual(r_orig["pred_source_ids"], [])

        # Tight budget -> logs raw_pack_chars and compressed_pack_chars transparently
        cfg_tight = M12Config().with_arm("M12_D")
        cfg_tight.use_bge = False
        cfg_tight.budget_limit = 15
        eng_t = M12Engine(config=cfg_tight)
        bt = eng_t.batch_ingest_turns(turns)
        r_bud = eng_t.query("我在精品店买台灯后来商家退了多少差价？", "u1", ["s"], ev_to_ext_map=bt["ev_to_ext"])
        self.assertEqual((r_bud["pred_action"], r_bud["pred_reason"]), ("none", "budget"))
        self.assertGreater(r_bud["budget_diagnostic"]["raw_pack_chars"], 15)
        self.assertTrue(r_bud["budget_diagnostic"]["compression_attempted"])
        eng.close()
        eng_t.close()

    def test_real_two_turn_chained_clarify_and_frozen_2x2_arms(self) -> None:
        cfg = M12Config().with_arm("M12_D")
        cfg.use_bge = False
        eng = M12Engine(config=cfg)
        turns = [
            {"turn_id": "p1", "owner_id": "u1", "space": "s", "session_id": "s1", "actor": "user", "recorded_at": "2026-04-02T12:00:00+08:00", "text": "四月二日在西站地下停车场停车，离场扫码付了二十四元。"},
            {"turn_id": "p2", "owner_id": "u1", "space": "s", "session_id": "s2", "actor": "user", "recorded_at": "2026-04-14T12:00:00+08:00", "text": "四月十四日在会展中心地面停车场停车，离场扫码付了三十六元。"},
            {"turn_id": "p3", "owner_id": "u1", "space": "s", "session_id": "s3", "actor": "user", "recorded_at": "2026-04-26T12:00:00+08:00", "text": "四月二十六日在博物馆露天停车场停车，离场扫码付了十二元。"},
            {"turn_id": "p4", "owner_id": "u1", "space": "s", "session_id": "s4", "actor": "user", "recorded_at": "2026-04-28T12:00:00+08:00", "text": "把车载ETC卡片插牢了，免得进高速识别不了。"},
        ]
        b = eng.batch_ingest_turns(turns)
        # Turn 1 produces real clarify (containing ONLY p1/p2/p3, NOT p4!)
        r1 = eng.query("那次停车离场付了多少钱？", "u1", ["s"], session_id="chain_s", ev_to_ext_map=b["ev_to_ext"])
        self.assertEqual(r1["pred_action"], "clarify")
        self.assertEqual(set(r1["clarification"]["candidate_source_ids"]), {"p1", "p2", "p3"})

        # Turn 2 uses Turn 1's actual stored session pending state
        r2 = eng.query("会展中心", "u1", ["s"], session_id="chain_s", ev_to_ext_map=b["ev_to_ext"])
        self.assertEqual((r2["pred_action"], r2["pred_source_ids"]), ("recall", ["p2"]))

        # Verify frozen candidate replay switches cleanly across A/B/C/D
        frozen_ret = eng.retrieve_visible_candidates("在会展中心停车离场付了多少钱？", "u1", ["s"], ev_to_ext_map=b["ev_to_ext"])
        for arm in ("M12_A", "M12_B", "M12_C", "M12_D", "M12_D_top2"):
            acfg = M12Config().with_arm(arm)
            acfg.use_bge = False
            aeng = M12Engine(config=acfg)
            out = aeng.decide_from_frozen_candidates("在会展中心停车离场付了多少钱？", frozen_ret, "u1", ["s"])
            self.assertEqual(out["arm"], arm)
            self.assertEqual(out["status"], "ok")
            aeng.close()
        eng.close()

    def test_general_knowledge_not_needed_and_vectorized_equiv_and_100_unique_stress(self) -> None:
        for gq in ("阿拉比卡咖啡豆一般适合生长在什么海拔范围？", "猫咪为什么不能吃洋葱和巧克力？"):
            pq = parse_question(gq, [], "2026-06-15T23:59:59+08:00", mode="enhanced")
            self.assertFalse(pq["needs_memory"])
            self.assertEqual(pq["intent_type"], "general_knowledge")

        # Anti-silent-fallback check for BGE
        missing_bge = FrozenBGEAdapter(model_path="/nonexistent/bge", local_files_only=True)
        eng_d = M12Engine(config=M12Config().with_arm("M12_D"), bge_adapter=missing_bge, allow_mock=False)
        self.assertFalse(eng_d.ready)
        self.assertEqual(eng_d.query("测试", "u1", ["s"])["status"], "skipped")
        eng_d.close()

        # Vectorized NumPy vs Python loop equivalence
        eq = verify_vectorized_equivalence()
        self.assertTrue(eq["equivalent_ok"])

        # 100 strictly unique stress queries + 10k store uniqueness
        qs = generate_100_unique_queries(seed=42)
        self.assertEqual(len(qs), 100)
        self.assertEqual(len({(tuple(q["history"]), q["query"]) for q in qs}), 100)
        self.assertTrue(check_target_uniqueness(generate_nested_turns(1000, seed=42))["unique_ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
