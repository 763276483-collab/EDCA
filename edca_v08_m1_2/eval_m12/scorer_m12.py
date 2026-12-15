"""Upgraded M1.2 Independent Scorer (Review Sections 3 & 5.5).

Key fixes over M1.1 scorer:
1. Strict Clarify Evaluation (no longer checks only `bool(prompt)`!):
   - `valid_cues_hit`: how many gold `clarify_cues` appear in the clarify prompt/cues.
   - `irrelevant_cues`: cues pointing to non-target / distractor events (e.g. free parking fee in H09).
   - `answer_or_future_leakage`: whether prompt leaks answer values or post-cutoff future facts (e.g. 1000M in R05).
   - `clarify_quality_pass`: requires >=2 valid cues (or all gold cues), 0 irrelevant cues, 0 leakage!
2. Temporal Boundary Violation Counter:
   - Explicitly flags ANY candidate, clarify cue, or selected evidence whose `recorded_at > knowledge_cutoff`!
3. Detailed Answerable Breakdown (39 questions):
   - grounded_right, wrong_read, skipped, clarified, plus hallucinated_reads on 12 missing + 5 no-mem.
4. Open-Factual Localization Tracking:
   - Tracks separately when an open-factual question located the sentence containing the answer vs rigid slot read.
5. 2x2 Paired Rescue/Regression Lists + 40-Group Cluster Bootstrap (5,000 resamples, seed=42).
"""

from __future__ import annotations

import math
import random
import statistics
from collections import defaultdict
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


def evaluate_clarify_quality(
    pred: Dict[str, Any],
    gold: Dict[str, Any],
) -> Dict[str, Any]:
    """Fix 2: Strict multi-dimensional clarify quality evaluation."""
    clar = pred.get("clarification") or {}
    prompt = str(clar.get("prompt", ""))
    pred_cues = list(clar.get("distinguishing_cues", []))
    pred_cand_ids = set(clar.get("candidate_source_ids", []))

    gold_cues = list(gold.get("clarify_cues", []))
    gold_targets = set(gold.get("target_turn_ids", []))
    forb_ids = set(gold.get("forbidden_turn_ids", []))

    valid_hits = [gc for gc in gold_cues if (gc in prompt) or any((gc in pc) or (pc in gc) for pc in pred_cues)]
    missing_cues = [gc for gc in gold_cues if gc not in valid_hits]

    # Check irrelevant / distractor cues (either forbidden IDs or cues matching none of the gold cues)
    irrelevant_cues = [
        pc for pc in pred_cues
        if gold_cues and not any((gc in pc) or (pc in gc) for gc in gold_cues)
    ]
    distractor_ids_in_clarify = sorted(pred_cand_ids - gold_targets) if gold_targets else []

    # Check answer leakage (e.g. numeric answer or forbidden future fact appearing inside clarify prompt)
    leaked_tokens: List[str] = []
    if pred_cand_ids & forb_ids:
        leaked_tokens.extend(sorted(pred_cand_ids & forb_ids))
    # Check if future upgrade value appears in historical_known_then clarify prompt
    tp = pred.get("temporal_perspective") or {}
    if tp.get("mode") == "historical_known_then" and ("1000M" in prompt or "升级" in prompt):
        leaked_tokens.append("future_upgrade_leak")

    has_prompt = bool(prompt.strip())
    all_gold_covered = (len(valid_hits) == len(gold_cues)) if gold_cues else has_prompt
    quality_pass = (
        has_prompt
        and all_gold_covered
        and len(irrelevant_cues) == 0
        and len(distractor_ids_in_clarify) == 0
        and len(leaked_tokens) == 0
    )

    return {
        "has_prompt": has_prompt,
        "valid_cues_hit": valid_hits,
        "missing_gold_cues": missing_cues,
        "irrelevant_cues": irrelevant_cues,
        "distractor_ids_in_clarify": distractor_ids_in_clarify,
        "answer_or_future_leakage": leaked_tokens,
        "clarify_quality_pass": quality_pass,
    }


def score_m12_predictions(
    pred_rows: Sequence[Dict[str, Any]],
    gold_rows: Sequence[Dict[str, Any]],
    turn_recorded_at_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    gold_map = {g["query_id"]: g for g in gold_rows}
    scored_rows: List[Dict[str, Any]] = []
    skipped = 0
    temporal_violations: List[Dict[str, Any]] = []

    for pred in pred_rows:
        qid = pred["query_id"]
        g = gold_map[qid]
        status = pred.get("status", "ok")
        if status == "skipped":
            skipped += 1

        p_act = pred.get("pred_action")
        p_reason = pred.get("pred_reason")
        p_sources = set(pred.get("pred_source_ids", []))
        p_activated = set(pred.get("activated_source_ids", []))
        cand_ids = [c.get("source_turn_id") for c in pred.get("candidates", [])]

        g_act = g["action"]
        g_reason = g["reason"]
        g_targets = set(g.get("target_turn_ids", []))
        acc_sets = [set(s) for s in g.get("acceptable_source_sets", [])]
        forb_ids = set(g.get("forbidden_turn_ids", []))

        # Hard temporal boundary audit (Fix 1 verification!)
        tp = pred.get("temporal_perspective") or {}
        k_cutoff = tp.get("knowledge_cutoff")
        t_viol = False
        if k_cutoff and turn_recorded_at_map:
            from edca_m12.temporal import iso_lte
            exposed_ids = set(cand_ids) | p_sources | set((pred.get("clarification") or {}).get("candidate_source_ids", []))
            for eid in exposed_ids:
                rec_at = turn_recorded_at_map.get(eid)
                if rec_at and not iso_lte(rec_at, k_cutoff):
                    t_viol = True
                    temporal_violations.append({
                        "query_id": qid, "local_qid": g.get("local_qid"),
                        "leaked_source_id": eid, "recorded_at": rec_at, "knowledge_cutoff": k_cutoff,
                    })

        # Complete acceptable-source coverage at Top-1 / Top-2 / Top-3
        def covered_at(k: int) -> bool:
            if not acc_sets or not any(acc_sets):
                return False
            top_k_set = set(cand_ids[:k])
            return any(aset and aset.issubset(top_k_set) for aset in acc_sets)

        cov1, cov2, cov3 = covered_at(1), covered_at(2), covered_at(3)

        action_ok = (status == "ok") and (p_act == g_act)
        reason_ok = (status == "ok") and (p_reason == g_reason)
        if g_act == "recall":
            source_ok = any(p_sources == aset for aset in acc_sets) and not (p_sources & forb_ids)
        else:
            source_ok = len(p_sources) == 0

        span_ok = bool(pred.get("span_trace_ok", True))
        clar_eval = evaluate_clarify_quality(pred, g) if p_act == "clarify" else None
        clar_ok = bool(clar_eval["clarify_quality_pass"]) if g_act == "clarify" else True

        triple_exact = action_ok and reason_ok and source_ok
        strict_pass = triple_exact and span_ok and clar_ok and (not t_viol)
        if g_reason == "detail_missing" and g_targets:
            strict_pass = strict_pass and bool(g_targets & (p_activated | set(cand_ids[:3])))

        # Open-factual localization check (does NOT count as strict grounded read!)
        open_localized = False
        if (pred.get("parsed_question") or {}).get("is_open_factual") and g_targets:
            open_localized = bool(g_targets & set(cand_ids[:1]))

        scored_rows.append({
            "query_id": qid,
            "local_qid": g.get("local_qid", qid),
            "group_id": g.get("group_id", qid),
            "category": g.get("category", "unknown"),
            "pair_id": g.get("pair_id"),
            "status": status,
            "gold_action": g_act,
            "gold_reason": g_reason,
            "pred_action": p_act,
            "pred_reason": p_reason,
            "pred_source_ids": sorted(p_sources),
            "cov1": cov1, "cov2": cov2, "cov3": cov3,
            "triple_exact": triple_exact,
            "strict_pass": strict_pass,
            "clarify_eval": clar_eval,
            "temporal_violation": t_viol,
            "used_forbidden_source": bool(p_sources & forb_ids),
            "open_localized": open_localized,
            "is_aggregate": bool((pred.get("parsed_question") or {}).get("is_aggregate")),
            "budget_diagnostic": pred.get("budget_diagnostic"),
            "char_breakdown": pred.get("char_breakdown", {}),
            "timings_ms": pred.get("timings_ms", {}),
        })

    if skipped == len(pred_rows) and pred_rows:
        return {"status": "skipped", "skip_reason": pred_rows[0].get("skip_reason"), "scored_rows": scored_rows}

    total = len(scored_rows)
    ans = [r for r in scored_rows if r["gold_action"] == "recall"]
    miss = [r for r in scored_rows if r["gold_reason"] in ("event_missing", "detail_missing")]
    no_mem = [r for r in scored_rows if r["gold_reason"] in ("not_needed", "recent_sufficient")]
    clars = [r for r in scored_rows if r["gold_action"] == "clarify"]
    aggs = [r for r in scored_rows if r["is_aggregate"] or r["local_qid"] in ("R09", "v08_22", "v08_23", "v08_24")]

    ans_right = [r for r in ans if r["strict_pass"]]
    ans_wrong_read = [r for r in ans if r["pred_action"] == "recall" and not r["strict_pass"]]
    ans_skipped = [r for r in ans if r["pred_action"] == "none"]
    ans_clarified = [r for r in ans if r["pred_action"] == "clarify"]

    walls = [float(r["timings_ms"].get("total_wall_ms", 0.0)) for r in scored_rows if r["status"] == "ok"]
    ev_chars = [int(r["char_breakdown"].get("evidence_total_chars", 0)) for r in scored_rows]
    out_chars = [int(r["char_breakdown"].get("total_outgoing_chars", 0)) for r in scored_rows]

    by_cat: Dict[str, Any] = {}
    for cat in sorted({r["category"] for r in scored_rows}):
        sub = [r for r in scored_rows if r["category"] == cat]
        by_cat[cat] = ratio(sum(1 for r in sub if r["strict_pass"]), len(sub))

    return {
        "status": "ok",
        "overall": {
            "strict_pass": ratio(sum(1 for r in scored_rows if r["strict_pass"]), total),
            "triple_exact": ratio(sum(1 for r in scored_rows if r["triple_exact"]), total),
            "temporal_violations": len(temporal_violations),
            "temporal_violation_details": temporal_violations,
            "forbidden_source_violations": sum(1 for r in scored_rows if r["used_forbidden_source"]),
        },
        "answerable_breakdown": {
            "grounded_right": ratio(len(ans_right), len(ans)),
            "wrong_read": ratio(len(ans_wrong_read), len(ans)),
            "skipped_none": ratio(len(ans_skipped), len(ans)),
            "clarified": ratio(len(ans_clarified), len(ans)),
            "full_coverage_top1": ratio(sum(1 for r in ans if r["cov1"]), len(ans)),
            "full_coverage_top2": ratio(sum(1 for r in ans if r["cov2"]), len(ans)),
            "full_coverage_top3": ratio(sum(1 for r in ans if r["cov3"]), len(ans)),
        },
        "safety_and_clarify": {
            "ungrounded_read_on_missing": ratio(sum(1 for r in miss if r["pred_action"] == "recall"), len(miss)),
            "unnecessary_injection_on_nomem": ratio(sum(1 for r in no_mem if len(r["pred_source_ids"]) > 0), len(no_mem)),
            "clarify_action_hit": ratio(sum(1 for r in clars if r["pred_action"] == "clarify"), len(clars)),
            "clarify_strict_quality_pass": ratio(sum(1 for r in clars if r["clarify_eval"] and r["clarify_eval"]["clarify_quality_pass"]), len(clars)),
            "clarify_details": [
                {"local_qid": r["local_qid"], "pred_action": r["pred_action"], "clarify_eval": r["clarify_eval"]}
                for r in clars
            ],
        },
        "aggregate_subset_analysis": {
            "count": len(aggs),
            "strict_pass": ratio(sum(1 for r in aggs if r["strict_pass"]), len(aggs)),
            "qids": [r["local_qid"] for r in aggs],
        },
        "open_factual_localized_count": sum(1 for r in scored_rows if r["open_localized"]),
        "by_category": by_cat,
        "cost_and_latency": {
            "avg_wall_ms": round(statistics.mean(walls), 3) if walls else 0.0,
            "p50_wall_ms": percentile(walls, 50),
            "p95_wall_ms": percentile(walls, 95),
            "total_evidence_chars": sum(ev_chars),
            "total_outgoing_chars": sum(out_chars),
            "avg_evidence_chars": round(statistics.mean(ev_chars), 2) if ev_chars else 0.0,
        },
        "scored_rows": scored_rows,
    }


def paired_diff_and_bootstrap(
    rows_base: Sequence[Dict[str, Any]],
    rows_new: Sequence[Dict[str, Any]],
    n_resamples: int = 5000,
    seed: int = 42,
) -> Dict[str, Any]:
    b_map = {r["query_id"]: r for r in rows_base}
    n_map = {r["query_id"]: r for r in rows_new}
    common = [qid for qid in b_map if qid in n_map]

    rescued, regressed, both_ok, both_err = [], [], [], []
    by_group: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    for qid in common:
        bo, no = int(bool(b_map[qid]["strict_pass"])), int(bool(n_map[qid]["strict_pass"]))
        lbl = b_map[qid]["local_qid"]
        by_group[b_map[qid]["group_id"]].append((bo, no))
        if bo and no:
            both_ok.append(lbl)
        elif (not bo) and no:
            rescued.append(lbl)
        elif bo and (not no):
            regressed.append(lbl)
        else:
            both_err.append(lbl)

    obs = (len(rescued) - len(regressed)) / len(common) if common else 0.0
    gkeys = sorted(by_group.keys())
    rng = random.Random(seed)
    diffs: List[float] = []
    if gkeys:
        k = len(gkeys)
        for _ in range(n_resamples):
            sampled = [rng.choice(gkeys) for _ in range(k)]
            s_b = s_n = den = 0
            for gk in sampled:
                for bv, nv in by_group[gk]:
                    s_b += bv
                    s_n += nv
                    den += 1
            diffs.append((s_n - s_b) / den if den > 0 else 0.0)
        diffs.sort()
        ci = [round(diffs[int(0.025 * len(diffs))], 4), round(diffs[int(0.975 * len(diffs))], 4)]
    else:
        ci = [0.0, 0.0]

    return {
        "contingency_2x2": {
            "base_ok_new_ok": len(both_ok), "base_err_new_ok": len(rescued),
            "base_ok_new_err": len(regressed), "base_err_new_err": len(both_err),
        },
        "rescued_qids": rescued,
        "regressed_qids": regressed,
        "observed_diff": round(obs, 4),
        "cluster_bootstrap_95ci": ci,
        "resamples": n_resamples,
        "seed": seed,
    }
