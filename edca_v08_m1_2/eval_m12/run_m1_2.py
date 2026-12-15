"""Master Runner for EDCA v0.8 M1.2 (Common Fixes + Frozen Fixed-D Candidates + 2x2 Arms A/B/C/D).

Workflow (strictly follows EDCA-v0.8-M1.1-Review.md Section 5):
1. Step 1 (Common Fixes Regression):
   - Builds Fixed-D retrieval (with Fix 1 temporal knowledge_cutoff before retrieval).
   - Freezes visible candidates for old 28 (`predictions/frozen_d_v08_28.json`) and
     60 regression questions (`predictions/frozen_d_reg_60.json`) so ALL arms share identical candidates!
2. Step 2 (2x2 Controlled Paired Experiment on identical frozen D candidates):
   - M12_A: Common fixes only (legacy parser + single top-1 verifier)
   - M12_B: Enhanced general parser + single top-1 verifier
   - M12_C: Legacy parser + Top-3 multi-candidate verifier
   - M12_D: Enhanced general parser + Top-3 multi-candidate verifier
   - M12_D_top2: Top-2 vs Top-3 cost & quality comparison sub-arm
3. Step 3 (Real 2-Turn Chained Clarification Test):
   - Runs H09 -> H10 using Turn 1's ACTUAL clarify pending state (NOT pre-injected gold candidates!).
4. Step 4 (Independent Scoring, Paired Diffs, Cluster Bootstrap & Budget Diagnostics):
   - Writes raw predictions/*.jsonl + reports/m1_2_summary.json + reports/m1_2_report.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

M12_ROOT = Path(__file__).resolve().parent.parent
V08_ROOT = M12_ROOT.parent / "edca_v08"
for p in (str(M12_ROOT), str(V08_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from edca_m12.config_m12 import ARM_SPECS, M12Config
from edca_m12.engine_m12 import M12Engine
from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter
from eval_m12.scorer_m12 import paired_diff_and_bootstrap, score_m12_predictions


def load_v08_dataset(v08_dir: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    inp = json.loads((v08_dir / "data" / "input.json").read_text(encoding="utf-8"))
    gld = json.loads((v08_dir / "data" / "gold.json").read_text(encoding="utf-8"))
    turns = [
        {"turn_id": r[0], "owner_id": r[1], "space": r[2], "session_id": f"v08_s_{i:02d}", "actor": r[3], "recorded_at": f"{r[4]}T12:00:00+08:00", "text": r[5]}
        for i, r in enumerate(inp["turns"])
    ]
    queries = []
    for r in inp["queries"]:
        qid, space, hist, qtext, interv = r
        ops: Dict[str, Any] = {}
        if "as_of" in interv:
            ops["as_of"] = f"{interv['as_of']}T23:59:59+08:00"
        if "delete" in interv:
            ops["delete_turn_id"] = interv["delete"]
        if "append" in interv:
            ops["append_turn_id"], ops["append_text"] = interv["append"][0], interv["append"][1]
        if "pending" in interv:
            ops["pending"] = {"question": interv["pending"]["question"], "candidate_turn_ids": interv["pending"]["keys"]}
        queries.append({
            "query_id": f"v08_q{qid}", "owner_id": "u1", "allowed_spaces": [space],
            "query_time": "2026-06-01T23:59:59+08:00", "history": hist, "query": qtext, "snapshot_ops": ops,
        })
    gold = [
        {
            "query_id": f"v08_q{r[0]}", "local_qid": f"v08_{r[0]}", "group_id": f"v08_g{r[0]}",
            "category": "v08_dev", "action": r[1], "reason": r[2],
            "target_turn_ids": r[3], "acceptable_source_sets": [r[3]] if r[3] else [[]],
            "forbidden_turn_ids": [], "clarify_cues": [], "pair_id": None,
        }
        for r in gld["gold"]
    ]
    return turns, queries, gold


def freeze_fixed_d_candidates(
    turns: Sequence[Dict[str, Any]],
    queries: Sequence[Dict[str, Any]],
    cfg: M12Config,
    bge: Optional[FrozenBGEAdapter],
    allow_mock: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Compute and freeze visible fixed-D candidate order for every query (with Fix 1 temporal cutoff)."""
    probe = M12Engine(config=cfg, bge_adapter=bge, allow_mock=allow_mock)
    if not probe.ready:
        reason = probe.skip_reason
        probe.close()
        return {"_status": {"status": "skipped", "skip_reason": reason}}

    base_info = probe.batch_ingest_turns(turns)
    base_ev_to_ext = base_info["ev_to_ext"]

    frozen_map: Dict[str, Dict[str, Any]] = {}
    for q in queries:
        ops = q.get("snapshot_ops", {})
        has_mut = bool(ops.get("delete_turn_id") or ops.get("append_turn_id"))
        if has_mut:
            eng = M12Engine(config=cfg, bge_adapter=bge, allow_mock=allow_mock)
            binfo = eng.batch_ingest_turns(turns)
            ev_to_ext = binfo["ev_to_ext"]
            if ops.get("delete_turn_id"):
                eng.delete_by_ext_key(q["owner_id"], q["query_time"], ops["delete_turn_id"])
            if ops.get("append_turn_id"):
                eng.append_by_ext_key(q["owner_id"], ops["append_turn_id"], ops["append_text"])
        else:
            eng = probe
            ev_to_ext = base_ev_to_ext

        sess = f"freeze_{q['query_id']}"
        eng.clear_query_cache()
        eng.clear_session_pending(sess, q["owner_id"], q["allowed_spaces"][0])
        if ops.get("pending"):
            pend = ops["pending"]
            eng.set_session_pending(
                sess, q["owner_id"], q["allowed_spaces"][0],
                pend["question"], pend.get("candidate_turn_ids", []), q["query_time"],
            )

        ret = eng.retrieve_visible_candidates(
            query=q["query"], owner_id=q["owner_id"], allowed_spaces=q["allowed_spaces"],
            session_id=sess, history_turns=q.get("history", []),
            query_time=q["query_time"], explicit_as_of=ops.get("as_of"), ev_to_ext_map=ev_to_ext,
        )
        frozen_map[q["query_id"]] = ret
        if has_mut:
            eng.close()

    probe.close()
    return frozen_map


def run_arm_on_frozen(
    arm_name: str,
    queries: Sequence[Dict[str, Any]],
    frozen_map: Dict[str, Dict[str, Any]],
    base_cfg: M12Config,
) -> List[Dict[str, Any]]:
    arm_cfg = base_cfg.with_arm(arm_name)
    arm_cfg.use_bge = False  # Retrieval already frozen; post-retrieval decision needs no BGE re-encode!
    eng = M12Engine(config=arm_cfg)
    preds: List[Dict[str, Any]] = []
    for q in queries:
        ops = q.get("snapshot_ops", {})
        rec = eng.decide_from_frozen_candidates(
            query=q["query"], frozen_retrieval=frozen_map[q["query_id"]],
            owner_id=q["owner_id"], allowed_spaces=q["allowed_spaces"],
            session_id=f"arm_{arm_name}_{q['query_id']}",
            history_turns=q.get("history", []), query_time=q["query_time"],
            explicit_as_of=ops.get("as_of"), query_id=q["query_id"],
        )
        preds.append(rec)
    eng.close()
    return preds


def run_real_chained_clarify_test(
    turns: Sequence[Dict[str, Any]],
    queries: Sequence[Dict[str, Any]],
    gold: Sequence[Dict[str, Any]],
    arm_cfg: M12Config,
    bge: Optional[FrozenBGEAdapter],
    allow_mock: bool = False,
) -> Dict[str, Any]:
    """Real 2-turn chained clarification test (Review Section 5.3):
    Runs H09 -> H10 on the SAME session where H10 uses ONLY H09's ACTUAL clarify output (no pre-injected gold!).
    """
    q_by_local = {g["local_qid"]: next(q for q in queries if q["query_id"] == g["query_id"]) for g in gold}
    if "H09" not in q_by_local or "H10" not in q_by_local:
        return {"status": "skipped", "reason": "H09/H10 not in dataset"}

    eng = M12Engine(config=arm_cfg, bge_adapter=bge, allow_mock=allow_mock)
    if not eng.ready:
        r = {"status": "skipped", "reason": eng.skip_reason}
        eng.close()
        return r

    binfo = eng.batch_ingest_turns(turns)
    ev_to_ext = binfo["ev_to_ext"]
    q_h09, q_h10 = q_by_local["H09"], q_by_local["H10"]
    sess = "real_chain_h09_h10"

    r1 = eng.query(q_h09["query"], q_h09["owner_id"], q_h09["allowed_spaces"], session_id=sess, query_time=q_h09["query_time"], ev_to_ext_map=ev_to_ext)
    # Turn 2 uses the actual pending state stored by Turn 1 (NO snapshot_ops["pending"] injection!)
    r2 = eng.query(q_h10["query"], q_h10["owner_id"], q_h10["allowed_spaces"], session_id=sess, query_time=q_h10["query_time"], ev_to_ext_map=ev_to_ext)
    eng.close()

    g_h10 = next(g for g in gold if g["local_qid"] == "H10")
    t1_ok = (r1["pred_action"] == "clarify")
    t2_ok = (r2["pred_action"] == "recall") and (set(r2["pred_source_ids"]) == set(g_h10["target_turn_ids"]))
    return {
        "status": "ok",
        "turn1_H09": {"action": r1["pred_action"], "reason": r1["pred_reason"], "clarification": r1.get("clarification")},
        "turn2_H10_from_real_t1": {"action": r2["pred_action"], "reason": r2["pred_reason"], "selected_sources": r2["pred_source_ids"]},
        "chain_full_pass": bool(t1_ok and t2_ok),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="EDCA v0.8 M1.2 2x2 Controlled Runner")
    parser.add_argument("--config", default=str(M12_ROOT / "config_m1_2.json"))
    parser.add_argument("--arms", nargs="+", default=["M12_A", "M12_B", "M12_C", "M12_D", "M12_D_top2"])
    parser.add_argument("--bge-path", default=None)
    parser.add_argument("--lexical-only", action="store_true", help="Run C (lexical-only) reference instead of D (BGE)")
    parser.add_argument("--mock-plugins", action="store_true", help="Unit-test dry-run ONLY")
    parser.add_argument("--skip-v08", action="store_true")
    args = parser.parse_args()

    cfg = M12Config.from_json_file(args.config)
    if args.bge_path:
        cfg.bge_model_name = args.bge_path
    if args.lexical_only:
        cfg.use_bge = False

    bge: Optional[FrozenBGEAdapter] = None
    if cfg.use_bge:
        bge = MockBGEAdapter() if args.mock_plugins else FrozenBGEAdapter(
            model_path=cfg.bge_model_name, query_prefix=cfg.bge_query_prefix,
            pooling=cfg.bge_pooling, normalize=cfg.bge_normalize,
            max_length=cfg.bge_max_length, batch_size=cfg.bge_batch_size,
            num_threads=cfg.bge_num_threads, device=cfg.bge_device,
        )

    pred_dir = M12_ROOT / "predictions"
    rep_dir = M12_ROOT / "reports"
    pred_dir.mkdir(parents=True, exist_ok=True)
    rep_dir.mkdir(parents=True, exist_ok=True)

    ch_turns = json.loads((M12_ROOT / "data" / "challenge_turns.json").read_text(encoding="utf-8"))["turns"]
    ch_queries = json.loads((M12_ROOT / "data" / "challenge_queries.json").read_text(encoding="utf-8"))["queries"]
    ch_gold = json.loads((M12_ROOT / "data" / "challenge_gold.json").read_text(encoding="utf-8"))["gold"]
    turn_rec_map = {t["turn_id"]: t["recorded_at"] for t in ch_turns}

    summary: Dict[str, Any] = {
        "env": cfg.env_manifest(),
        "bge": bge.metadata() if bge else {"available": False, "note": "lexical_only_mode"},
        "v08_28_regression": {},
        "reg_60_arms": {},
        "paired_2x2_diffs": {},
        "real_chained_clarify": {},
        "budget_diagnostics_P01_D10": {},
    }

    # 1. Freeze Fixed-D candidates for 60 regression questions
    frozen_60 = freeze_fixed_d_candidates(ch_turns, ch_queries, cfg, bge, allow_mock=args.mock_plugins)
    if "_status" in frozen_60:
        summary["status"] = "skipped"
        summary["skip_reason"] = frozen_60["_status"]["skip_reason"]
        (rep_dir / "m1_2_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Skipped M1.2 run:", summary["skip_reason"])
        return

    (pred_dir / "frozen_d_candidates_60.json").write_text(json.dumps(frozen_60, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2. Run all 2x2 arms on identical frozen_60 candidates
    scored_arms: Dict[str, Dict[str, Any]] = {}
    for arm in args.arms:
        preds = run_arm_on_frozen(arm, ch_queries, frozen_60, cfg)
        (pred_dir / f"reg_60_{arm}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in preds) + "\n", encoding="utf-8")
        sc = score_m12_predictions(preds, ch_gold, turn_recorded_at_map=turn_rec_map)
        scored_arms[arm] = sc
        summary["reg_60_arms"][arm] = {k: v for k, v in sc.items() if k != "scored_rows"}
        # Extract explicit P01 / D10 pre-budget diagnostic records (Review Section 5.4)
        summary["budget_diagnostics_P01_D10"][arm] = {
            r["local_qid"]: r["budget_diagnostic"]
            for r in sc["scored_rows"] if r["local_qid"] in ("P01", "P15", "D09", "D10")
        }

    # 3. Paired 2x2 diffs & 40-group cluster bootstrap
    for new_a, base_a in [("M12_B", "M12_A"), ("M12_C", "M12_A"), ("M12_D", "M12_A"), ("M12_D", "M12_B"), ("M12_D", "M12_C"), ("M12_D", "M12_D_top2")]:
        if new_a in scored_arms and base_a in scored_arms:
            summary["paired_2x2_diffs"][f"{new_a}_vs_{base_a}"] = paired_diff_and_bootstrap(
                scored_arms[base_a]["scored_rows"], scored_arms[new_a]["scored_rows"], n_resamples=5000, seed=42
            )

    # 4. Real 2-turn chained clarification test on M12_A and M12_D
    for arm in [a for a in ("M12_A", "M12_D") if a in args.arms]:
        summary["real_chained_clarify"][arm] = run_real_chained_clarify_test(
            ch_turns, ch_queries, ch_gold, cfg.with_arm(arm), bge, allow_mock=args.mock_plugins
        )

    # 5. Old v0.8 28-question regression check
    if not args.skip_v08 and V08_ROOT.exists():
        v_turns, v_queries, v_gold = load_v08_dataset(V08_ROOT)
        v_rec_map = {t["turn_id"]: t["recorded_at"] for t in v_turns}
        frozen_28 = freeze_fixed_d_candidates(v_turns, v_queries, cfg, bge, allow_mock=args.mock_plugins)
        (pred_dir / "frozen_d_candidates_v08_28.json").write_text(json.dumps(frozen_28, ensure_ascii=False, indent=2), encoding="utf-8")
        for arm in [a for a in ("M12_A", "M12_D") if a in args.arms]:
            v_preds = run_arm_on_frozen(arm, v_queries, frozen_28, cfg)
            (pred_dir / f"v08_28_{arm}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in v_preds) + "\n", encoding="utf-8")
            v_sc = score_m12_predictions(v_preds, v_gold, turn_recorded_at_map=v_rec_map)
            summary["v08_28_regression"][arm] = {k: v for k, v in v_sc.items() if k != "scored_rows"}

    (rep_dir / "m1_2_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # Generate concise Markdown summary table
    md_lines = [
        "# EDCA v0.8 M1.2 2×2 消融与共同修正评测报告",
        "",
        "| 组别 | 60题严格通过 | 39可答题读对 | 错读 | 跳过 | 追问 | 缺失误读(12) | 无故注入(5) | 时间越界 | 追问严格通过(4) | 证据总字符 | P50/P95(ms) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    def _f(d): return f"{d['num']}/{d['den']}"
    for arm, am in summary["reg_60_arms"].items():
        ov, ab, sc_s, cl = am["overall"], am["answerable_breakdown"], am["safety_and_clarify"], am["cost_and_latency"]
        md_lines.append(
            f"| `{arm}` | {_f(ov['strict_pass'])} | {_f(ab['grounded_right'])} | {_f(ab['wrong_read'])} | "
            f"{_f(ab['skipped_none'])} | {_f(ab['clarified'])} | {_f(sc_s['ungrounded_read_on_missing'])} | "
            f"{_f(sc_s['unnecessary_injection_on_nomem'])} | {ov['temporal_violations']} | "
            f"{_f(sc_s['clarify_strict_quality_pass'])} | {cl['total_evidence_chars']} | {cl['p50_wall_ms']}/{cl['p95_wall_ms']} |"
        )
    (rep_dir / "m1_2_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print("Finished M1.2 run. Reports written to reports/m1_2_summary.json and reports/m1_2_report.md")


if __name__ == "__main__":
    main()
