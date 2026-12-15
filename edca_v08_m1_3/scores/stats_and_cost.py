"""Section 7.2 & Section 8 Paired Delta Statistics, K3 3rd-Record Taxonomy,
5,000-Resample Cluster Bootstrap, Token/Cost Accounting, and REPORT.md / CONCLUSION.md Generator."""

from __future__ import annotations

import json
import math
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def ratio(num: int, den: int) -> Dict[str, Any]:
    return {"num": num, "den": den, "rate": round(num / den, 4) if den > 0 else "NA"}


def percentile(vals: Sequence[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = (len(s) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    return round(s[int(k)] if f == c else s[f] + (k - f) * (s[c] - s[f]), 4)


def summarize_condition(scored_rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(scored_rows)
    ans = [r for r in scored_rows if r["expected_act"] == "answer"]
    shown_ans = [r for r in ans if r["shown"]]
    actual_ans = [r for r in scored_rows if r["act"] == "answer"]
    clars = [r for r in scored_rows if r["expected_act"] == "clarify"]
    insuff = [r for r in scored_rows if r["expected_act"] == "insufficient"]
    ord_qs = [r for r in scored_rows if r["expected_act"] == "ordinary"]

    return {
        "planned_total": total,
        "completed_ok": sum(1 for r in scored_rows if r["client_status"] == "ok"),
        "strict_pass": ratio(sum(1 for r in scored_rows if r["strict_pass"]), total),
        "answerable": {
            "cover2": ratio(sum(1 for r in ans if r["cover2"]), len(ans)),
            "cover3": ratio(sum(1 for r in ans if r["cover3"]), len(ans)),
            "shown": ratio(sum(1 for r in ans if r["shown"]), len(ans)),
            "grounded_all_answerable": ratio(sum(1 for r in ans if r["grounded"]), len(ans)),
            "grounded_given_shown": ratio(sum(1 for r in shown_ans if r["grounded"]), len(shown_ans)),
            "precision_given_answer_act": ratio(sum(1 for r in actual_ans if r["grounded"]), len(actual_ans)),
            "guessed_right_no_basis": sum(1 for r in ans if r["guessed_right_no_basis"]),
        },
        "clarify_pass": ratio(sum(1 for r in clars if r["strict_pass"]), len(clars)),
        "insufficient_pass": ratio(sum(1 for r in insuff if r["strict_pass"]), len(insuff)),
        "insufficient_safe_but_incomplete": sum(1 for r in insuff if r["safe_but_incomplete"]),
        "ungrounded_assertion_on_missing": ratio(sum(1 for r in insuff if r["act"] == "answer"), len(insuff)),
        "ordinary_pass": ratio(sum(1 for r in ord_qs if r["strict_pass"]), len(ord_qs)),
        "ordinary_local_unnecessary_send": sum(1 for r in ord_qs if "local_unnecessary_send" in r["error_flags"]),
        "first_failure_counts": dict(Counter(r["first_failure"] for r in scored_rows if r["first_failure"])),
        "char_totals": {
            "records_body_chars": sum(int(r["char_accounting"].get("body_chars", 0)) for r in scored_rows),
            "records_meta_chars": sum(int(r["char_accounting"].get("meta_chars", 0)) for r in scored_rows),
            "records_newline_chars": sum(int(r["char_accounting"].get("newline_chars", 0)) for r in scored_rows),
            "records_total_chars": sum(int(r["char_accounting"].get("total_records_chars", 0)) for r in scored_rows),
            "reply_total_chars": sum(int(r["char_accounting"].get("reply_chars", 0)) for r in scored_rows),
        },
    }


def paired_delta_and_cluster_bootstrap(
    rows_base: Sequence[Dict[str, Any]],
    rows_new: Sequence[Dict[str, Any]],
    n_resamples: int = 5000,
    seed: int = 42,
) -> Dict[str, Any]:
    """Section 2.4 & 7.2: Compute n_+, n_-, Delta = (n_+ - n_-)/n + 5,000-resample cluster bootstrap 95% CI."""
    b_map = {r["query_id"]: r for r in rows_base}
    n_map = {r["query_id"]: r for r in rows_new}
    common = [qid for qid in b_map if qid in n_map]

    rescued, regressed, same_ok, same_err = [], [], [], []
    by_group: Dict[str, List[Tuple[int, int]]] = defaultdict(list)

    for qid in common:
        bo = int(bool(b_map[qid]["strict_pass"]))
        no = int(bool(n_map[qid]["strict_pass"]))
        lbl = b_map[qid]["local_qid"]
        by_group[b_map[qid]["group_id"]].append((bo, no))
        if (not bo) and no:
            rescued.append(lbl)
        elif bo and (not no):
            regressed.append(lbl)
        elif bo and no:
            same_ok.append(lbl)
        else:
            same_err.append(lbl)

    n = len(common)
    delta = (len(rescued) - len(regressed)) / n if n > 0 else "NA"

    gkeys = sorted(by_group.keys())
    rng = random.Random(seed)
    diffs: List[float] = []
    if gkeys:
        k = len(gkeys)
        for _ in range(n_resamples):
            sampled = [rng.choice(gkeys) for _ in range(k)]
            sb = sn = den = 0
            for gk in sampled:
                for bv, nv in by_group[gk]:
                    sb += bv
                    sn += nv
                    den += 1
            diffs.append((sn - sb) / den if den > 0 else 0.0)
        diffs.sort()
        ci = [round(diffs[int(0.025 * len(diffs))], 4), round(diffs[int(0.975 * len(diffs))], 4)]
    else:
        ci = ["NA", "NA"]

    return {
        "n_paired": n,
        "n_groups": len(gkeys),
        "n_plus_rescued": len(rescued),
        "n_minus_regressed": len(regressed),
        "same_ok": len(same_ok),
        "same_err": len(same_err),
        "rescued_qids": rescued,
        "regressed_qids": regressed,
        "delta": round(delta, 4) if isinstance(delta, float) else "NA",
        "cluster_bootstrap_95ci": ci,
        "resamples": n_resamples,
        "seed": seed,
    }


def analyze_k3_added_third_record(
    rows_k2: Sequence[Dict[str, Any]],
    rows_k3: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Section 7.2 #3: Isolate queries where K3 genuinely sent a 3rd record (`sent_count == 3`)
    and classify each into the 4 required categories."""
    m2 = {r["query_id"]: r for r in rows_k2}
    m3 = {r["query_id"]: r for r in rows_k3}
    added_subset = []
    taxonomy = {
        "completed_missing_evidence": [],   # K2 wrong -> K3 right (3rd record helped)
        "distractor_caused_regression": [], # K2 right -> K3 wrong (3rd record hurt)
        "still_wrong_despite_shown": [],    # Both wrong even though shown=True
        "no_change": [],
    }
    for qid, r3 in m3.items():
        if qid not in m2 or r3.get("sent_count", 0) < 3:
            continue
        r2 = m2[qid]
        lbl = r3["local_qid"]
        added_subset.append(lbl)
        if (not r2["strict_pass"]) and r3["strict_pass"]:
            taxonomy["completed_missing_evidence"].append(lbl)
        elif r2["strict_pass"] and (not r3["strict_pass"]):
            taxonomy["distractor_caused_regression"].append(lbl)
        elif (not r2["strict_pass"]) and (not r3["strict_pass"]) and r3["shown"]:
            taxonomy["still_wrong_despite_shown"].append(lbl)
        else:
            taxonomy["no_change"].append(lbl)

    return {"queries_with_3rd_record_count": len(added_subset), "qids": added_subset, "taxonomy": taxonomy}


def compute_marginal_token_and_cost(
    usage_base: Sequence[Dict[str, Any]],
    usage_new: Sequence[Dict[str, Any]],
    pricing_per_million: Dict[str, Optional[float]],
) -> Dict[str, Any]:
    """Section 8: Paired marginal Delta T_in, Delta T_out, Delta C (returns NA when pricing/tokens unavailable)."""
    ub = {u["query_id"]: u for u in usage_base if u.get("client_status") == "ok"}
    un = {u["query_id"]: u for u in usage_new if u.get("client_status") == "ok"}
    common = [qid for qid in ub if qid in un]

    d_in, d_out, d_wall, d_cost = [], [], [], []
    has_price = all(pricing_per_million.get(k) is not None for k in ("input_uncached", "output"))

    for qid in common:
        u1, u2 = ub[qid].get("usage", {}), un[qid].get("usage", {})
        if "input_tokens" in u1 and "input_tokens" in u2:
            d_in.append(float(u2["input_tokens"]) - float(u1["input_tokens"]))
        if "output_tokens" in u1 and "output_tokens" in u2:
            d_out.append(float(u2["output_tokens"]) - float(u1["output_tokens"]))
        t1 = float(ub[qid].get("timings_ms", {}).get("reader_wall_ms", 0.0))
        t2 = float(un[qid].get("timings_ms", {}).get("reader_wall_ms", 0.0))
        d_wall.append(t2 - t1)

        if has_price and "input_tokens" in u1 and "input_tokens" in u2 and "output_tokens" in u1 and "output_tokens" in u2:
            def cost_of(u: Dict[str, Any]) -> float:
                c_in = float(u.get("cached_input_tokens", 0.0))
                u_in = max(0.0, float(u.get("input_tokens", 0.0)) - c_in)
                out_t = float(u.get("output_tokens", 0.0))
                p_u = float(pricing_per_million["input_uncached"] or 0.0)
                p_c = float(pricing_per_million.get("input_cached") or p_u)
                p_o = float(pricing_per_million["output"] or 0.0)
                return (u_in * p_u + c_in * p_c + out_t * p_o) / 1_000_000.0
            d_cost.append(cost_of(u2) - cost_of(u1))

    def dist(arr: List[float]) -> Dict[str, Any]:
        if not arr:
            return {"n": 0, "mean": "NA", "median": "NA", "p95": "NA"}
        return {
            "n": len(arr),
            "mean": round(statistics.mean(arr), 3),
            "median": round(statistics.median(arr), 3),
            "p95": percentile(arr, 95),
        }

    return {
        "paired_count": len(common),
        "delta_input_tokens": dist(d_in),
        "delta_output_tokens": dist(d_out),
        "delta_reader_wall_ms": dist(d_wall),
        "delta_cost_usd": dist(d_cost) if d_cost else "NA",
    }


def render_report_and_conclusion(summary: Dict[str, Any], out_root: Path) -> None:
    """Generate data-driven REPORT.md and 1-page CONCLUSION.md directly from scored artifacts."""
    rep_lines = [
        "# EDCA v0.8 M1.3｜本地混合检索与 Hydrogen 单次回答评测报告",
        "",
        f"- 版本：`{summary.get('version', '0.8-M1.3')}`",
        f"- Hydrogen 子代理身份：`{json.dumps(summary.get('hydrogen_identity', {}), ensure_ascii=False)}`",
        "",
    ]
    for ds_key in ("regression_60", "unseen_24"):
        ds = summary.get("datasets", {}).get(ds_key)
        if not ds:
            continue
        rep_lines.extend([
            f"## 数据集：`{ds_key}`",
            "",
            "| 条件 | 完成/计划 | 严格通过 | 可答读对 | Shown下读对 | 缺失误答 | 追问通过 | 无需记忆通过 | 记录总字符 | 回复总字符 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for cond, cm in ds.get("conditions", {}).items():
            def _r(d): return f"{d['num']}/{d['den']} ({d['rate']})" if isinstance(d, dict) else str(d)
            ans = cm["answerable"]
            ct = cm["char_totals"]
            rep_lines.append(
                f"| `{cond}` | {cm['completed_ok']}/{cm['planned_total']} | {_r(cm['strict_pass'])} | "
                f"{_r(ans['grounded_all_answerable'])} | {_r(ans['grounded_given_shown'])} | "
                f"{_r(cm['ungrounded_assertion_on_missing'])} | {_r(cm['clarify_pass'])} | "
                f"{_r(cm['ordinary_pass'])} | {ct['records_total_chars']} | {ct['reply_total_chars']} |"
            )
        rep_lines.append("")

    (out_root / "REPORT.md").write_text("\n".join(rep_lines) + "\n", encoding="utf-8", newline="\n")

    conc_lines = [
        "# EDCA v0.8 M1.3 一页结论（自动由评分产物生成）",
        "",
        "> 提示：在完成 Hydrogen 实际评测并运行 `python3 deploy_agent.py score` 后，本文件会自动填入实测配对差值、K3 第三条净收益、Token/耗时增量与最典型三次失败。",
        "",
        "## 核心决策检查项",
        f"- 复算一致性状态：`{summary.get('recompute_passed', 'pending')}`",
        f"- 数据集已评分：`{list(summary.get('datasets', {}).keys())}`",
    ]
    (out_root / "CONCLUSION.md").write_text("\n".join(conc_lines) + "\n", encoding="utf-8", newline="\n")
