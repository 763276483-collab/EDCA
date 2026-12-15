"""One-Click Agent Deployment CLI for EDCA v0.8 M1.3.

Designed so an orchestrating agent (e.g., Gemini) with a separate `hydrogen` subagent can run
the entire M1.3 pipeline cleanly, serially, with hash-keyed breakpoint resume and 0 leakage!

Commands:
  python3 deploy_agent.py init-check                                # Run local tests + verify prompt & sealed data
  python3 deploy_agent.py prepare-retrievals --bge-path <path>      # Freeze Fixed-D retrievals for regression_60 & unseen_24
  python3 deploy_agent.py dispatch --stage <0..6> [--cmd <bridge>]  # Export/dispatch isolated requests for a stage
  python3 deploy_agent.py status                                    # Show progress, pending queue & logical calls spent (<=382)
  python3 deploy_agent.py score                                     # Score completed predictions + export blind review queue + REPORT.md
  python3 deploy_agent.py recompute                                 # Run read-only independent integrity & char conservation verifier
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

M13_ROOT = Path(__file__).resolve().parent
M12_ROOT = M13_ROOT.parent / "edca_v08_m1_2"
V08_ROOT = M13_ROOT.parent / "edca_v08"
for _p in (str(M13_ROOT), str(M12_ROOT), str(V08_ROOT)):
    if Path(_p).exists() and _p not in sys.path:
        sys.path.insert(0, _p)

from edca_m12.models_adapter import FrozenBGEAdapter
from edca_m13.config_m13 import M13Config
from edca_m13.protocol import FileQueueHydrogenClient, SubagentIdentity, SubprocessCommandClient
from edca_m13.retriever_m13 import FixedDRetrieverM13
from edca_m13.runner import M13Orchestrator, _load_jsonl
from recompute.verify_and_recompute import verify_artifacts
from scores.scorer_m13 import export_blind_review_queue, score_single_record
from scores.stats_and_cost import (
    analyze_k3_added_third_record,
    compute_marginal_token_and_cost,
    paired_delta_and_cluster_bootstrap,
    render_report_and_conclusion,
    summarize_condition,
)


def _make_client(cfg: M13Config, cmd: Optional[List[str]]) -> Any:
    prompt_text = (M13_ROOT / cfg.reader_prompt_path).read_text(encoding="utf-8")
    ident = SubagentIdentity(subagent_name=cfg.subagent_name)
    if cmd:
        return SubprocessCommandClient(cmd, prompt_text, identity=ident)
    return FileQueueHydrogenClient(M13_ROOT / "requests" / "outbox", M13_ROOT / "predictions" / "inbox", prompt_text, identity=ident)


def cmd_init_check(_args: argparse.Namespace) -> None:
    print("=== 1. Local M1.3 Unit Tests (0 Hydrogen calls) ===")
    r1 = subprocess.run([sys.executable, "tests/test_m1_3.py"], cwd=M13_ROOT)
    if r1.returncode != 0:
        raise SystemExit(r1.returncode)
    print("=== 2. Sealed Manifest Verification ===")
    r2 = subprocess.run([sys.executable, "manifest/seal_manifest.py", "--verify"], cwd=M13_ROOT)
    if r2.returncode != 0:
        raise SystemExit(r2.returncode)
    print("init-check PASSED.")


def cmd_prepare_retrievals(args: argparse.Namespace) -> None:
    cfg = M13Config.from_json_file(M13_ROOT / "config_m1_3.json")
    if args.bge_path:
        cfg.bge_model_name = args.bge_path
    bge = None if args.lexical_only else FrozenBGEAdapter(
        model_path=cfg.bge_model_name, query_prefix=cfg.bge_query_prefix,
        pooling=cfg.bge_pooling, normalize=cfg.bge_normalize,
        max_length=cfg.bge_max_length, batch_size=cfg.bge_batch_size,
        num_threads=cfg.bge_num_threads, device=cfg.bge_device,
    )
    ret = FixedDRetrieverM13(cfg, bge_adapter=bge, lexical_only_override=args.lexical_only)
    if not ret.ready:
        raise SystemExit(f"Retriever NOT ready (anti-silent-fallback): {ret.skip_reason}")
    orch = M13Orchestrator(M13_ROOT, cfg, retriever=ret)

    for ds in ("regression_60", "unseen_24"):
        turns = json.loads((M13_ROOT / "data" / f"{ds}_turns.json").read_text(encoding="utf-8"))["turns"]
        queries = json.loads((M13_ROOT / "data" / f"{ds}_queries.json").read_text(encoding="utf-8"))["queries"]
        res = orch.prepare_retrievals(ds, turns, queries, force=args.force)
        print(f"Prepared retrieval/{ds}_fixed_d.json ({len(res)} queries, mode={next(iter(res.values())).get('retriever_mode')})")


def cmd_dispatch(args: argparse.Namespace) -> None:
    cfg = M13Config.from_json_file(M13_ROOT / "config_m1_3.json")
    client = _make_client(cfg, args.cmd)
    splits = json.loads((M13_ROOT / "data" / "fixed_splits.json").read_text(encoding="utf-8"))

    # Retriever is only needed dynamically for Stage 6 (H09 real Turn-2 branches)
    ret = None
    if args.stage == 6:
        if args.bge_path:
            cfg.bge_model_name = args.bge_path
        bge = None if args.lexical_only else FrozenBGEAdapter(model_path=cfg.bge_model_name, num_threads=cfg.bge_num_threads, device=cfg.bge_device)
        ret = FixedDRetrieverM13(cfg, bge_adapter=bge, lexical_only_override=args.lexical_only)

    orch = M13Orchestrator(M13_ROOT, cfg, retriever=ret, client=client)

    if args.stage == 0:
        res = orch.run_stage_0_smoke()
    elif args.stage in (1, 2):
        ds = "regression_60"
        turns = json.loads((M13_ROOT / "data" / f"{ds}_turns.json").read_text(encoding="utf-8"))["turns"]
        queries = json.loads((M13_ROOT / "data" / f"{ds}_queries.json").read_text(encoding="utf-8"))["queries"]
        rets = json.loads((M13_ROOT / "retrieval" / f"{ds}_fixed_d.json").read_text(encoding="utf-8"))
        q_subset = set(splits["pilot_12"]["query_ids"] if args.stage == 1 else splits["remaining_48"]["query_ids"])
        stage_lbl = "stage_1_pilot_12" if args.stage == 1 else "stage_2_remaining_48"
        pkts = [
            orch.build_condition_packet(stage_lbl, ds, q, rets[q["query_id"]], turns, cond, fmt="trace")
            for q in queries if q["query_id"] in q_subset
            for cond in ("N", "V", "K2", "K3")
        ]
        res = orch.dispatch_packets(pkts, stage_lbl, shuffle_seed=cfg.seed + args.stage)
    elif args.stage == 3:
        ds = "unseen_24"
        turns = json.loads((M13_ROOT / "data" / f"{ds}_turns.json").read_text(encoding="utf-8"))["turns"]
        queries = json.loads((M13_ROOT / "data" / f"{ds}_queries.json").read_text(encoding="utf-8"))["queries"]
        rets = json.loads((M13_ROOT / "retrieval" / f"{ds}_fixed_d.json").read_text(encoding="utf-8"))
        pkts = [
            orch.build_condition_packet("stage_3_unseen_24", ds, q, rets[q["query_id"]], turns, cond, fmt="trace")
            for q in queries for cond in ("N", "V", "K2", "K3")
        ]
        res = orch.dispatch_packets(pkts, "stage_3_unseen_24", shuffle_seed=cfg.seed + 3)
    elif args.stage == 4:
        ds = "unseen_24"
        turns = json.loads((M13_ROOT / "data" / f"{ds}_turns.json").read_text(encoding="utf-8"))["turns"]
        queries = json.loads((M13_ROOT / "data" / f"{ds}_queries.json").read_text(encoding="utf-8"))["queries"]
        rets = json.loads((M13_ROOT / "retrieval" / f"{ds}_fixed_d.json").read_text(encoding="utf-8"))
        sub_ids = set(splits["unseen_f_and_natural_12"]["query_ids"])
        pkts = [
            orch.build_condition_packet("stage_4_full_history_f", ds, q, rets[q["query_id"]], turns, "F", fmt="trace")
            for q in queries if q["query_id"] in sub_ids
        ]
        res = orch.dispatch_packets(pkts, "stage_4_full_history_f", shuffle_seed=cfg.seed + 4)
    elif args.stage == 5:
        ds = "unseen_24"
        turns = json.loads((M13_ROOT / "data" / f"{ds}_turns.json").read_text(encoding="utf-8"))["turns"]
        queries = json.loads((M13_ROOT / "data" / f"{ds}_queries.json").read_text(encoding="utf-8"))["queries"]
        rets = json.loads((M13_ROOT / "retrieval" / f"{ds}_fixed_d.json").read_text(encoding="utf-8"))
        sub_ids = set(splits["unseen_f_and_natural_12"]["query_ids"])
        pkts = [
            orch.build_condition_packet("stage_5_natural_12", ds, q, rets[q["query_id"]], turns, cond, fmt="natural")
            for q in queries if q["query_id"] in sub_ids for cond in ("N", "K2")
        ]
        res = orch.dispatch_packets(pkts, "stage_5_natural_12", shuffle_seed=cfg.seed + 5)
    elif args.stage == 6:
        reg_turns = json.loads((M13_ROOT / "data" / "regression_60_turns.json").read_text(encoding="utf-8"))["turns"]
        reg_queries = json.loads((M13_ROOT / "data" / "regression_60_queries.json").read_text(encoding="utf-8"))["queries"]
        res = orch.run_stage_6_h09_real_chain(reg_turns, reg_queries)
    else:
        raise SystemExit(f"Invalid stage {args.stage}; expected 0..6.")

    print(f"Stage {args.stage} result:", json.dumps(res, ensure_ascii=False, indent=2))
    print(f"Total logical requests spent so far: {orch.total_logical_requests_spent()} / {cfg.total_logical_request_cap}")


def cmd_status(_args: argparse.Namespace) -> None:
    cfg = M13Config.from_json_file(M13_ROOT / "config_m1_3.json")
    orch = M13Orchestrator(M13_ROOT, cfg)
    outbox = sorted((M13_ROOT / "requests" / "outbox").glob("*.json")) if (M13_ROOT / "requests" / "outbox").exists() else []
    inbox = sorted((M13_ROOT / "predictions" / "inbox").glob("*.json")) if (M13_ROOT / "predictions" / "inbox").exists() else []
    pending = [p.name for p in outbox if not (M13_ROOT / "predictions" / "inbox" / p.name).exists()]
    print(json.dumps({
        "completed_logical_requests": orch.total_logical_requests_spent(),
        "logical_request_cap": cfg.total_logical_request_cap,
        "outbox_total": len(outbox),
        "inbox_total": len(inbox),
        "pending_awaiting_hydrogen": len(pending),
        "next_pending_files": pending[:5],
    }, ensure_ascii=False, indent=2))


def cmd_score(_args: argparse.Namespace) -> None:
    cfg = M13Config.from_json_file(M13_ROOT / "config_m1_3.json")
    blind_path = M13_ROOT / "scores" / "blind_review_judgments.jsonl"
    blind_map = {r["request_id"]: r for r in _load_jsonl(blind_path)} if blind_path.exists() else {}

    all_reqs = {r["request_id"]: r for f in sorted((M13_ROOT / "requests").glob("*_requests.jsonl")) for r in _load_jsonl(f)}
    all_preds = [r for f in sorted((M13_ROOT / "predictions").glob("*_predictions.jsonl")) for r in _load_jsonl(f)]
    all_usage = [r for f in sorted((M13_ROOT / "usage").glob("*_usage.jsonl")) for r in _load_jsonl(f)]

    recomp = verify_artifacts(M13_ROOT)
    summary: Dict[str, Any] = {
        "version": cfg.version,
        "recompute_passed": recomp["passed"],
        "recompute_issues": recomp["issues"],
        "datasets": {},
    }

    all_scored: List[Dict[str, Any]] = []
    pred_map = {p["request_id"]: p for p in all_preds}
    merged_gold: Dict[str, Dict[str, Any]] = {}

    for ds in ("regression_60", "unseen_24"):
        gold_rows = json.loads((M13_ROOT / "data" / f"{ds}_gold.json").read_text(encoding="utf-8"))["gold"]
        gmap = {g["query_id"]: g for g in gold_rows}
        merged_gold.update(gmap)
        ret_path = M13_ROOT / "retrieval" / f"{ds}_fixed_d.json"
        rmap = json.loads(ret_path.read_text(encoding="utf-8")) if ret_path.exists() else {}

        ds_preds = [p for p in all_preds if p.get("dataset") == ds and p.get("format") == "trace"]
        if not ds_preds:
            continue
        by_cond: Dict[str, List[Dict[str, Any]]] = {}
        for p in ds_preds:
            sr = score_single_record(p, all_reqs.get(p["request_id"], {}), rmap.get(p["query_id"], {}), gmap[p["query_id"]], blind_map)
            by_cond.setdefault(p["condition"], []).append(sr)
            all_scored.append(sr)

        ds_summary: Dict[str, Any] = {"conditions": {}, "paired_deltas": {}, "k3_third_record_analysis": {}, "marginal_cost": {}}
        for cond, rows in sorted(by_cond.items()):
            ds_summary["conditions"][cond] = summarize_condition(rows)

        for new_c, base_c in [("K2", "V"), ("K3", "K2"), ("K2", "N")]:
            if new_c in by_cond and base_c in by_cond:
                ds_summary["paired_deltas"][f"{new_c}_minus_{base_c}"] = paired_delta_and_cluster_bootstrap(
                    by_cond[base_c], by_cond[new_c], n_resamples=cfg.bootstrap_resamples, seed=cfg.bootstrap_seed
                )
        if "K2" in by_cond and "K3" in by_cond:
            ds_summary["k3_third_record_analysis"] = analyze_k3_added_third_record(by_cond["K2"], by_cond["K3"])

        u_n = [u for u in all_usage if u.get("condition") == "N" and u.get("query_id") in gmap and u.get("format") == "trace"]
        u_k2 = [u for u in all_usage if u.get("condition") == "K2" and u.get("query_id") in gmap and u.get("format") == "trace"]
        if u_n and u_k2:
            ds_summary["marginal_cost"]["K2_minus_N"] = compute_marginal_token_and_cost(u_n, u_k2, cfg.pricing_per_million)

        summary["datasets"][ds] = ds_summary

    (M13_ROOT / "scores" / "scored_records.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in all_scored) + ("\n" if all_scored else ""),
        encoding="utf-8", newline="\n",
    )
    q_cnt = export_blind_review_queue(all_scored, pred_map, merged_gold, M13_ROOT / "scores" / "blind_review_queue.jsonl")
    summary["blind_review_pending_count"] = q_cnt

    (M13_ROOT / "scores" / "m1_3_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    render_report_and_conclusion(summary, M13_ROOT)
    print(f"Scoring complete. Blind review items exported: {q_cnt}. Summary -> scores/m1_3_summary.json, REPORT.md, CONCLUSION.md")


def cmd_recompute(_args: argparse.Namespace) -> None:
    rep = verify_artifacts(M13_ROOT)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if not rep["passed"]:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="EDCA v0.8 M1.3 One-Click Agent Deployment CLI")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("init-check")

    p_ret = sub.add_parser("prepare-retrievals")
    p_ret.add_argument("--bge-path", default=None)
    p_ret.add_argument("--lexical-only", action="store_true")
    p_ret.add_argument("--force", action="store_true")

    p_disp = sub.add_parser("dispatch")
    p_disp.add_argument("--stage", type=int, required=True, help="0=smoke4, 1=pilot12, 2=rem48, 3=unseen24, 4=F12, 5=natural12, 6=H09chain")
    p_disp.add_argument("--cmd", nargs="+", default=None, help="Optional CLI command bridge to call Hydrogen")
    p_disp.add_argument("--bge-path", default=None)
    p_disp.add_argument("--lexical-only", action="store_true")

    sub.add_parser("status")
    sub.add_parser("score")
    sub.add_parser("recompute")

    args = parser.parse_args()
    {
        "init-check": cmd_init_check,
        "prepare-retrievals": cmd_prepare_retrievals,
        "dispatch": cmd_dispatch,
        "status": cmd_status,
        "score": cmd_score,
        "recompute": cmd_recompute,
    }[args.subcmd](args)


if __name__ == "__main__":
    main()
