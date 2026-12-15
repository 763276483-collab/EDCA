"""Missing-Materials & Deep Diagnostics Runner for EDCA v0.8 M1.2 (Review Section 5).

Completes all missing items called out in EDCA-v0.8-M1.1-Review.md:
1. Independent history-off (`no_history`) and detail-verification-off (`no_detail_verification`)
   ablations on C and D.
2. Fixed 3-Arm Impression & Exception Diagnostic: passes the ACTUAL generated Turn-1 system
   output (impression summary / unrelated answer) into Turn-2 history — NOT just the Turn-1 question!
3. Real Verified-Evidence Format Compression Comparison: measures `5_field`, `compact`, and
   `minimal_3_field` on the ACTUAL verified evidence packs produced across the 60 regression queries
   (across budgets 128, 256, 512 chars), plus clarifies/status non-evidence overhead.
4. Low-Cost Input Size Statistics: median/max chars for verified evidence vs Top-2 vs Top-3 raw
   candidate packs across the 39 answerable questions (explicitly labeled as local char estimates, NOT tokens).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

M12_ROOT = Path(__file__).resolve().parent.parent
V08_ROOT = M12_ROOT.parent / "edca_v08"
for p in (str(M12_ROOT), str(V08_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from edca_m12.config_m12 import M12Config
from edca_m12.engine_m12 import M12Engine
from edca_m12.evidence_formats import measure_payload_char_breakdown
from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter
from eval_m12.run_m1_2 import freeze_fixed_d_candidates, run_arm_on_frozen
from eval_m12.scorer_m12 import score_m12_predictions


def run_history_and_verification_ablations(
    ch_turns, ch_queries, ch_gold, base_cfg: M12Config, bge: Optional[FrozenBGEAdapter], allow_mock: bool = False
) -> Dict[str, Any]:
    turn_rec_map = {t["turn_id"]: t["recorded_at"] for t in ch_turns}
    out: Dict[str, Any] = {}
    for ret_name, use_bge in [("C_lexical", False), ("D_hybrid_bge", True)]:
        if use_bge and (bge is None or not bge.available):
            out[ret_name] = {"status": "skipped", "reason": "BGE unavailable"}
            continue
        out[ret_name] = {}
        for abl_name, h_on, v_on in [
            ("full", True, True),
            ("no_history", False, True),
            ("no_detail_verification", True, False),
        ]:
            c = base_cfg.with_arm("M12_D")
            c.use_bge = use_bge
            c.enable_history = h_on
            c.enable_detail_verification = v_on
            frozen = freeze_fixed_d_candidates(ch_turns, ch_queries, c, bge if use_bge else None, allow_mock=allow_mock)
            preds = run_arm_on_frozen("M12_D", ch_queries, frozen, c)
            sc = score_m12_predictions(preds, ch_gold, turn_recorded_at_map=turn_rec_map)
            out[ret_name][abl_name] = {
                "strict_pass": sc["overall"]["strict_pass"],
                "answerable_right": sc["answerable_breakdown"]["grounded_right"],
                "ungrounded_read_on_missing": sc["safety_and_clarify"]["ungrounded_read_on_missing"],
                "by_category": sc["by_category"],
            }
    return out


def run_fixed_three_arm_impression_exception(cfg: M12Config) -> Dict[str, Any]:
    """Fixed 3-arm impression/exception diagnostic: passes Turn 1's ACTUAL generated summary/evidence
    into Turn 2 history alongside the Turn 1 user query!
    """
    groups = json.loads((M12_ROOT / "data" / "impression_diag_data.json").read_text(encoding="utf-8"))["groups"]
    out: Dict[str, Any] = {}
    c_cfg = cfg.with_arm("M12_D")
    c_cfg.use_bge = False

    for g in groups:
        gid = g["diag_group_id"]
        out[gid] = {}
        turns = [
            {"turn_id": tk, "owner_id": ow, "space": sp, "session_id": f"s_{i}", "actor": ac, "recorded_at": f"{dt}T12:00:00+08:00", "text": txt}
            for i, (tk, ow, sp, ac, dt, txt) in enumerate(g["turns"])
        ]
        for arm in ("direct_exception", "after_unrelated", "after_summary"):
            eng = M12Engine(config=c_cfg)
            binfo = eng.batch_ingest_turns(turns)
            ev_to_ext = binfo["ev_to_ext"]
            hist: List[str] = []
            turn1_log: Optional[Dict[str, Any]] = None

            if arm == "after_unrelated":
                r1 = eng.query(g["unrelated_query"], "u_m1", ["diag_imp"], ev_to_ext_map=ev_to_ext)
                t1_out = r1["serialized_evidence_text"] or "（无长期记忆注入，直接回答常识/无关问题）"
                hist = [g["unrelated_query"], f"上轮实际结果：{t1_out}"]
                turn1_log = {"action": r1["pred_action"], "sources": r1["pred_source_ids"]}
            elif arm == "after_summary":
                r1 = eng.query(g["summary_query"], "u_m1", ["diag_imp"], ev_to_ext_map=ev_to_ext)
                t1_out = r1["serialized_evidence_text"] or "（无记录）"
                hist = [g["summary_query"], f"上轮实际概括依据：{t1_out}"]
                turn1_log = {"action": r1["pred_action"], "sources": r1["pred_source_ids"], "excluded_retells": (r1.get("aggregate_candidates_used") or {}).get("excluded_retells", [])}

            r2 = eng.query(g["exception_query"], "u_m1", ["diag_imp"], history_turns=hist, ev_to_ext_map=ev_to_ext)
            out[gid][arm] = {
                "turn1_actual": turn1_log,
                "turn2_action": r2["pred_action"],
                "turn2_reason": r2["pred_reason"],
                "turn2_selected_sources": r2["pred_source_ids"],
                "gold_exception": g["gold_exception"],
                "pass": (r2["pred_action"] == "recall") and (set(r2["pred_source_ids"]) == set(g["gold_exception"])),
            }
            eng.close()
    return out


def run_real_verified_pack_compression(pred_jsonl_path: Path) -> Dict[str, Any]:
    """Compare 5_field vs compact vs minimal_3_field on ACTUAL verified evidence packs from predictions!"""
    if not pred_jsonl_path.exists():
        return {"status": "skipped", "reason": f"Missing {pred_jsonl_path.name}; run eval_m12/run_m1_2.py first."}
    rows = [json.loads(line) for line in pred_jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    recall_rows = [r for r in rows if r.get("pred_action") == "recall" and r.get("evidence_spans")]

    by_fmt: Dict[str, Any] = {}
    for fmt in ("5_field", "compact", "minimal_3_field"):
        totals, bodies, metas = [], [], []
        for r in recall_rows:
            items = [
                {
                    "ref_id": sp["ref_id"], "source_category": "experience",
                    "event_at": "", "recorded_at": "",
                    "supported_attribute": sp.get("supported_attribute", "fact"),
                    "excerpt": sp["excerpt"],
                }
                for sp in r["evidence_spans"]
            ]
            br = measure_payload_char_breakdown(items, None, None, fmt=fmt)
            totals.append(br["evidence_total_chars"])
            bodies.append(br["evidence_body_chars"])
            metas.append(br["evidence_meta_chars"])
        by_fmt[fmt] = {
            "recall_pack_count": len(totals),
            "total_chars": sum(totals),
            "total_body_chars": sum(bodies),
            "total_meta_chars": sum(metas),
            "median_chars": round(statistics.median(totals), 2) if totals else 0.0,
            "max_chars": max(totals) if totals else 0,
            "fit_budget": {str(b): sum(1 for x in totals if x <= b) for b in (128, 256, 512)},
        }

    # Low-cost candidate size summary across all rows
    top2_sizes = [r["low_cost_candidate_estimates"]["top2_raw_candidates"]["total_chars"] for r in rows if r.get("low_cost_candidate_estimates")]
    top3_sizes = [r["low_cost_candidate_estimates"]["top3_raw_candidates"]["total_chars"] for r in rows if r.get("low_cost_candidate_estimates")]
    clar_total = sum(r.get("char_breakdown", {}).get("clarify_chars", 0) for r in rows)
    stat_total = sum(r.get("char_breakdown", {}).get("status_hint_chars", 0) for r in rows)

    return {
        "status": "ok",
        "source_file": pred_jsonl_path.name,
        "formats_on_real_verified_packs": by_fmt,
        "non_evidence_overhead_chars": {"clarify_chars": clar_total, "status_hint_chars": stat_total},
        "low_cost_raw_candidate_pack_chars": {
            "top2_median": round(statistics.median(top2_sizes), 2) if top2_sizes else 0.0,
            "top2_max": max(top2_sizes) if top2_sizes else 0,
            "top3_median": round(statistics.median(top3_sizes), 2) if top3_sizes else 0.0,
            "top3_max": max(top3_sizes) if top3_sizes else 0,
            "note": "Local char estimates only; cannot be converted directly to billed API tokens.",
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="EDCA v0.8 M1.2 Diagnostics Runner")
    parser.add_argument("--config", default=str(M12_ROOT / "config_m1_2.json"))
    parser.add_argument("--bge-path", default=None)
    parser.add_argument("--mock-plugins", action="store_true")
    args = parser.parse_args()

    cfg = M12Config.from_json_file(args.config)
    if args.bge_path:
        cfg.bge_model_name = args.bge_path
    bge = MockBGEAdapter() if args.mock_plugins else FrozenBGEAdapter(model_path=cfg.bge_model_name, num_threads=cfg.bge_num_threads, device=cfg.bge_device)

    ch_turns = json.loads((M12_ROOT / "data" / "challenge_turns.json").read_text(encoding="utf-8"))["turns"]
    ch_queries = json.loads((M12_ROOT / "data" / "challenge_queries.json").read_text(encoding="utf-8"))["queries"]
    ch_gold = json.loads((M12_ROOT / "data" / "challenge_gold.json").read_text(encoding="utf-8"))["gold"]

    report = {
        "history_and_verification_ablations": run_history_and_verification_ablations(ch_turns, ch_queries, ch_gold, cfg, bge, allow_mock=args.mock_plugins),
        "fixed_three_arm_impression_exception": run_fixed_three_arm_impression_exception(cfg),
        "real_verified_pack_compression": run_real_verified_pack_compression(M12_ROOT / "predictions" / "reg_60_M12_D.jsonl"),
    }
    out_path = M12_ROOT / "diagnostics" / "m1_2_diagnostics_report.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"M1.2 diagnostics written to {out_path}")


if __name__ == "__main__":
    main()
