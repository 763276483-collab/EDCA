"""Complete offline replay & ablation benchmark runner for EDCA v0.8 (Sections 7 & 9).

Runs:
1. Condition A (recent-only baseline)
2. Condition C (lexical + rules + E(q,e) verification) at B = 128, 256, 512 chars
3. Diagnostic ablations (no detail verification, no history, summary-only retrieval, direct top-2, association boost off)
4. Section 9 special check #1: stale summary raw-text recovery on Q09 & Q14
5. Section 9 special check #2: independent two-stage exception check on Q23/Q24
Outputs:
- reports/eval_summary.json
- reports/per_query_C_B256.jsonl
- reports/eval_report.md
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from edca.config import EDCAConfig
from edca.metrics import build_engine_for_replay, evaluate_replay_suite, run_single_replay_query


def run_all_evaluations(root: Path = ROOT_DIR) -> Dict[str, Any]:
    with open(root / "data" / "input.json", "r", encoding="utf-8") as f:
        inp = json.load(f)
    with open(root / "data" / "gold.json", "r", encoding="utf-8") as f:
        gold = json.load(f)
    base_cfg = EDCAConfig.from_json_file(root / "config.json")

    reports_dir = root / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    conditions_summary: Dict[str, Any] = {}

    # 1. Condition A (recent-only)
    res_a = evaluate_replay_suite(inp, gold, base_cfg.clone(), condition_name="A_recent_only", recent_only_mode=True)
    conditions_summary["A_recent_only"] = res_a["metrics"]

    # 2. Condition C across B in [128, 256, 512]
    res_c_256 = None
    for b_lim in base_cfg.evidence.test_budgets:
        c_cfg = base_cfg.clone()
        c_cfg.evidence.budget_limit = b_lim
        cname = f"C_lexical_rules_verify_B{b_lim}"
        res_c = evaluate_replay_suite(inp, gold, c_cfg, condition_name=cname)
        conditions_summary[cname] = res_c["metrics"]
        if b_lim == 256:
            res_c_256 = res_c

    # 3. Diagnostic ablations (each changing a single variable from C_B256)
    diag_specs = [
        ("Diag_no_detail_verification", lambda c: setattr(c.decision, "enable_detail_verification", False)),
        ("Diag_no_history", lambda c: setattr(c.retrieval, "enable_history", False)),
        ("Diag_summary_only_retrieval", lambda c: setattr(c.decision, "summary_only_retrieval", True)),
        ("Diag_direct_top2_bypass", lambda c: setattr(c.decision, "direct_top2_bypass", True)),
        ("Diag_association_boost_off", lambda c: setattr(c.association, "enable_association_boost", False)),
    ]
    for d_name, mutator in diag_specs:
        d_cfg = base_cfg.clone()
        mutator(d_cfg)
        res_d = evaluate_replay_suite(inp, gold, d_cfg, condition_name=d_name)
        conditions_summary[d_name] = res_d["metrics"]

    # 4. Special Check 1: Q09 & Q14 with stale summary preserved (must recover via raw-text channel!)
    stale_checks: Dict[str, Any] = {}
    q_map = {q[0]: q for q in inp["queries"]}
    g_map = {g[0]: g for g in gold["gold"]}
    for qid in ("09", "14"):
        r_raw = run_single_replay_query(inp["turns"], q_map[qid], base_cfg.clone(), preserve_stale_summary=True)
        # Also test summary-only on same stale summary to prove contrast
        so_cfg = base_cfg.clone()
        so_cfg.decision.summary_only_retrieval = True
        r_so = run_single_replay_query(inp["turns"], q_map[qid], so_cfg, preserve_stale_summary=True)
        stale_checks[qid] = {
            "raw_channel_enabled": {
                "action": r_raw["pred_action"],
                "reason": r_raw["pred_reason"],
                "keys": r_raw["pred_selected_keys"],
                "matched_via": r_raw["decision"].answer_slots.get("matched_via"),
                "pass": r_raw["pred_action"] == g_map[qid][1] and set(r_raw["pred_selected_keys"]) == set(g_map[qid][3]),
            },
            "summary_only_ablation": {
                "action": r_so["pred_action"],
                "reason": r_so["pred_reason"],
                "keys": r_so["pred_selected_keys"],
            },
        }

    # 5. Special Check 2: Q23/Q24 independent two-stage test (3 conditions without leaking gold answers)
    two_stage_q24: Dict[str, Any] = {}
    q24_text = q_map["24"][3]
    scenarios = {
        "direct_exception": [],
        "after_unrelated_question": ["我的小说阅读器叫什么？"],
        "after_impression_summary": ["清明前的三次骑行里，我通常走哪条路？"],
    }
    for sc_name, prior_user_msgs in scenarios.items():
        eng, _, ev_to_ext = build_engine_for_replay(inp["turns"], base_cfg.clone())
        # Execute prior turn if any (strictly without feeding gold answers into history)
        if prior_user_msgs:
            eng.decide(prior_user_msgs[0], "u1", ["lab"], session_id=f"ts_{sc_name}")
        dec = eng.decide(q24_text, "u1", ["lab"], session_id=f"ts_{sc_name}", history_turns=prior_user_msgs)
        sel_keys = sorted({ev_to_ext[eid] for eid in dec.selected_event_ids if eid in ev_to_ext})
        two_stage_q24[sc_name] = {
            "action": dec.action,
            "reason": dec.reason,
            "selected_keys": sel_keys,
            "exception_values": dec.answer_slots.get("exception_values"),
            "pass": dec.action == "recall" and sel_keys == ["m19"],
        }
        eng.close()

    # Export per-query JSONL for primary baseline C_B256
    assert res_c_256 is not None
    jsonl_path = reports_dir / "per_query_C_B256.jsonl"
    with open(jsonl_path, "w", encoding="utf-8") as jf:
        for r in res_c_256["per_query"]:
            dec = r["decision"]
            row = {
                "q_id": r["q_id"],
                "space": r["space"],
                "query": r["query"],
                "input_hash": dec.snapshot["input_hash"],
                "snapshot": dec.snapshot,
                "mode": dec.mode,
                "query_variants": dec.query_variants,
                "top_candidates": r["top_candidates"],
                "r_gap": dec.r_gap,
                "target_attr": dec.intent.get("target_attr"),
                "pred": {"action": r["pred_action"], "reason": r["pred_reason"], "keys": r["pred_selected_keys"]},
                "gold": {"action": r["gold_action"], "reason": r["gold_reason"], "keys": r["gold_keys"]},
                "exact_pass": r["exact_pass"],
                "span_trace_ok": r["span_trace_ok"],
                "evidence_spans": [
                    {"ref": e.ref_id, "start": e.start, "end": e.end, "excerpt": e.excerpt, "cost_units": e.cost_units}
                    for e in dec.evidence
                ],
                "clarification": dec.clarification,
                "cost": dec.cost,
            }
            jf.write(json.dumps(row, ensure_ascii=False) + "\n")

    full_summary = {
        "version_manifest": base_cfg.version_manifest(),
        "conditions": conditions_summary,
        "stale_summary_raw_recovery": stale_checks,
        "two_stage_q23_q24": two_stage_q24,
    }
    with open(reports_dir / "eval_summary.json", "w", encoding="utf-8") as sf:
        json.dump(full_summary, sf, ensure_ascii=False, indent=2)

    # Generate readable Markdown report
    lines: List[str] = [
        "# EDCA v0.8 离线回放与消融评测报告",
        "",
        f"- **版本**：`{base_cfg.version}`",
        "- **测量口径说明**：本地检索/核验/字符数/本地耗时/峰值内存均为**实测**；外部回答模型调用数为 **0（离线 preview 模式）**，回答质量记为 `skipped_offline`（不折算为节省 100%）；冻结 BGE 与 UIE-nano 本机未安装，记为 `skipped_not_installed`。",
        "",
        "## 1. 主条件与预算/消融对比表",
        "",
        "| 条件 | 逐题严格全对 | 动作准确率 | 单目标有据读对 | 缺失误读率 | 歧义追问 | 过度追问 | 无故注入 | 证据总字符 | 均值耗时(ms) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cname, cm in conditions_summary.items():
        ov = cm["overall"]
        s7 = cm["section_7_3"]
        cl = cm["cost_and_latency"]
        def fmt(d: Dict[str, Any]) -> str:
            return f"{d['num']}/{d['den']} ({d['rate']})"
        lines.append(
            f"| `{cname}` | {fmt(ov['exact_pass'])} | {fmt(ov['action_accuracy'])} | "
            f"{fmt(s7['single_target_grounded_read'])} | {fmt(s7['missing_hallucination_overall'])} | "
            f"{fmt(s7['ambiguity_clarify_rate'])} | {fmt(s7['over_clarify_rate'])} | "
            f"{fmt(s7['unnecessary_injection_rate'])} | {cl['total_evidence_units']} | {cl['avg_local_latency_ms']} |"
        )

    lines.extend([
        "",
        "## 2. 第 9 节专题核查",
        "",
        "### 2.1 陈旧摘要下的原文通道补查（Q09 / Q14）",
        "",
        f"- Q09 保留旧摘要 + 启用原文通道：`pass={stale_checks['09']['raw_channel_enabled']['pass']}`，结果 `{stale_checks['09']['raw_channel_enabled']['action']}/{stale_checks['09']['raw_channel_enabled']['reason']}`，来源 `{stale_checks['09']['raw_channel_enabled']['keys']}`",
        f"- Q14 保留旧摘要 + 启用原文通道：`pass={stale_checks['14']['raw_channel_enabled']['pass']}`，结果 `{stale_checks['14']['raw_channel_enabled']['action']}/{stale_checks['14']['raw_channel_enabled']['reason']}`，来源 `{stale_checks['14']['raw_channel_enabled']['keys']}`",
        "",
        "### 2.2 Q23/Q24 独立两阶段例外测试（不向系统喂标准答案）",
        "",
    ])
    for sc_name, sc_val in two_stage_q24.items():
        lines.append(f"- `{sc_name}`: `pass={sc_val['pass']}`, action=`{sc_val['action']}`, keys=`{sc_val['selected_keys']}`, exceptions=`{sc_val['exception_values']}`")

    with open(reports_dir / "eval_report.md", "w", encoding="utf-8") as mf:
        mf.write("\n".join(lines) + "\n")

    return full_summary


if __name__ == "__main__":
    summary = run_all_evaluations()
    c256 = summary["conditions"]["C_lexical_rules_verify_B256"]
    print("Evaluation complete.")
    print("C_B256 exact_pass:", c256["overall"]["exact_pass"])
    print("C_B256 cost_and_latency:", json.dumps(c256["cost_and_latency"], ensure_ascii=False))
    print("Stale summary check:", json.dumps(summary["stale_summary_raw_recovery"], ensure_ascii=False))
    print("Two-stage Q24 check:", json.dumps(summary["two_stage_q23_q24"], ensure_ascii=False))
