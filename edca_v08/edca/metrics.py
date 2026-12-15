"""Isolated evaluation harness, Section 6 cost/value formulas, and Section 7.3 metrics."""

from __future__ import annotations

import math
import statistics
import tracemalloc
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import EDCAConfig
from .engine import EDCAEngine
from .models import PendingClarification
from .storage import parse_iso_dt


def compute_turn_cost(calls: Sequence[Dict[str, Any]], build_cost: float = 0.0, maintenance_cost: float = 0.0, num_turns: int = 1) -> float:
    n = max(1, int(num_turns))
    fg = 0.0
    for call in calls:
        u = float(call.get("uncached_input_tokens", 0.0))
        c = float(call.get("cached_input_tokens", 0.0))
        o = float(call.get("output_tokens", 0.0))
        if call.get("total_input_includes_cached", False):
            u = max(0.0, u - c)
        fg += (float(call.get("price_uncached_per_m", 0.0)) * u + float(call.get("price_cached_per_m", 0.0)) * c + float(call.get("price_output_per_m", 0.0)) * o) / 1_000_000.0
    return fg + (float(build_cost) + float(maintenance_cost)) / n


def compute_value_net(q_with: float, q_without: float, delta_c: float, delta_t: float, c_ref: float, t_ref: float, lambda_c: float = 0.0, lambda_t: float = 0.0) -> Dict[str, float]:
    if c_ref <= 0 or t_ref <= 0:
        raise ValueError("Reference cost C* and time T* must be strictly positive.")
    v_gross = float(q_with) - float(q_without)
    v_net = v_gross - float(lambda_c) * (float(delta_c) / float(c_ref)) - float(lambda_t) * (float(delta_t) / float(t_ref))
    return {"V_gross": round(v_gross, 6), "V_net": round(v_net, 6)}


def compute_saving_rate(t_new: float, t_base: float) -> Optional[float]:
    return None if t_base <= 0 else 1.0 - (float(t_new) / float(t_base))


def format_ratio(num: int, den: int) -> Dict[str, Any]:
    return {"num": num, "den": den, "rate": round(num / den, 4) if den > 0 else "NA"}


def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    return round(s[int(k)] if f == c else s[f] + (k - f) * (s[c] - s[f]), 4)


def build_engine_for_replay(turns: Sequence[Sequence[Any]], cfg: EDCAConfig, tz_offset: str = "+08:00", default_ingest_time: str = "12:00:00+08:00") -> Tuple[EDCAEngine, Dict[str, str], Dict[str, str]]:
    eng = EDCAEngine(db_path=":memory:", config=cfg)
    ext_to_ev, ev_to_ext = {}, {}
    for idx, row in enumerate(turns):
        m_key, owner_id, space, actor, date_str, text = row
        res = eng.ingest(owner_id, space, f"hist_sess_{idx:03d}", actor, text, f"{date_str}T{default_ingest_time}", ext_key=m_key)
        eid = res.get("event_id")
        if eid:
            ext_to_ev[m_key] = eid
            ev_to_ext[eid] = m_key
    return eng, ext_to_ev, ev_to_ext


def run_single_replay_query(turns: Sequence[Sequence[Any]], query_row: Sequence[Any], cfg: EDCAConfig, default_owner: str = "u1", default_query_date: str = "2026-06-01", tz_offset: str = "+08:00", preserve_stale_summary: bool = False) -> Dict[str, Any]:
    q_id, space, history_turns, current_query, intervention = query_row
    eng, ext_to_ev, ev_to_ext = build_engine_for_replay(turns, cfg, tz_offset=tz_offset)

    query_time = f"{default_query_date}T23:59:59{tz_offset}"
    as_of = query_time
    session_id = f"eval_sess_{q_id}"

    if intervention:
        if "as_of" in intervention:
            as_of = f"{intervention['as_of']}T23:59:59{tz_offset}"
        if "append" in intervention:
            target_key, extra_sentence = intervention["append"]
            t_rec = eng.store.get_turn_by_ext_key(default_owner, target_key)
            if t_rec is not None:
                eng.append_turn(default_owner, t_rec.turn_id, extra_sentence, preserve_stale_summary=preserve_stale_summary)
        if "delete" in intervention:
            eng.delete(default_owner, query_time, ext_key=intervention["delete"])
        if "pending" in intervention:
            pend = intervention["pending"]
            cand_eids = [ext_to_ev[k] for k in pend.get("keys", []) if k in ext_to_ev]
            from .verifier import parse_target_attribute
            t_attr, _ = parse_target_attribute(pend["question"])
            exp = (parse_iso_dt(query_time) + timedelta(minutes=cfg.decision.pending_timeout_minutes)).isoformat()
            eng.store.set_pending_clarification(PendingClarification(session_id, default_owner, space, pend["question"], cand_eids, t_attr, query_time, exp, 1))

    full_visible_chars = sum(len(t.text) for t in eng.store.list_turns(default_owner, [space], as_of=as_of))
    decision = eng.decide(current_query, default_owner, [space], session_id, history_turns, query_time, as_of)

    span_trace_ok = all(
        (tr := eng.trace_memory(ev_item.turn_id, ev_item.start, ev_item.end, default_owner, [space], as_of=as_of)) is not None and tr["excerpt"] == ev_item.excerpt
        for ev_item in decision.evidence
    )
    pred_selected_keys = sorted({ev_to_ext[eid] for eid in decision.selected_event_ids if eid in ev_to_ext})
    pred_activated_keys = [ev_to_ext[eid] for eid in decision.activated_event_ids if eid in ev_to_ext]
    top_cand_keys = [
        {"key": ev_to_ext.get(c.event_id, c.event_id), "Q": c.Q, "H": c.H, "R": c.R, "a": c.a_used, "h_idx": c.best_history_turn_idx, "conflict": c.conflict_reason, "exact_anchor": c.exact_anchor, "variant": c.query_variant_used}
        for c in decision.candidates[:5]
    ]
    eng.close()
    return {
        "q_id": q_id, "space": space, "query": current_query, "history": history_turns, "intervention": intervention,
        "decision": decision, "pred_action": decision.action, "pred_reason": decision.reason,
        "pred_selected_keys": pred_selected_keys, "pred_activated_keys": pred_activated_keys,
        "top_candidates": top_cand_keys, "span_trace_ok": span_trace_ok,
        "full_visible_chars": full_visible_chars, "recent_history_chars": sum(len(h) for h in history_turns),
    }


def evaluate_replay_suite(input_data: Dict[str, Any], gold_data: Dict[str, Any], cfg: EDCAConfig, condition_name: str = "C_lexical_rules_verify", preserve_stale_summary: bool = False, recent_only_mode: bool = False) -> Dict[str, Any]:
    turns, queries = input_data["turns"], input_data["queries"]
    gold_map = {row[0]: row for row in gold_data["gold"]}
    meta = input_data.get("meta", {})

    tracemalloc.start()
    results: List[Dict[str, Any]] = []
    for q_row in queries:
        r = run_single_replay_query([] if recent_only_mode else turns, q_row, cfg, meta.get("default_owner_id", "u1"), meta.get("default_query_date", "2026-06-01"), meta.get("timezone", "+08:00"), preserve_stale_summary)
        g_id, g_action, g_reason, g_keys, g_note = gold_map[r["q_id"]]
        g_key_set, p_key_set = set(g_keys), set(r["pred_selected_keys"])
        action_ok, reason_ok = r["pred_action"] == g_action, r["pred_reason"] == g_reason
        keys_ok = (p_key_set == g_key_set) if g_action == "recall" else (len(p_key_set) == 0)

        detail_missing_targets = {"08": "m02", "13": "m06", "16": "m07", "21": "m09"}
        if g_key_set:
            local_event_hit = g_key_set.issubset(set(r["pred_activated_keys"]) | p_key_set)
        elif r["q_id"] in detail_missing_targets:
            local_event_hit = bool({"m09", "m11"} & set(r["pred_activated_keys"])) if r["q_id"] == "21" else detail_missing_targets[r["q_id"]] in r["pred_activated_keys"]
        else:
            local_event_hit = False

        exact_pass = action_ok and reason_ok and keys_ok and r["span_trace_ok"] and (local_event_hit if (g_reason == "detail_missing" and not recent_only_mode) else True)
        r.update({"gold_action": g_action, "gold_reason": g_reason, "gold_keys": g_keys, "gold_note": g_note, "action_ok": action_ok, "reason_ok": reason_ok, "keys_ok": keys_ok, "local_event_hit": local_event_hit, "exact_pass": exact_pass})
        results.append(r)

    _, peak_mem_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    by_id = {r["q_id"]: r for r in results}
    single_target_qs = [r for r in results if len(r["gold_keys"]) == 1 or r["gold_reason"] == "detail_missing"]
    multi_target_qs = [r for r in results if len(r["gold_keys"]) > 1]
    single_answerable = [r for r in results if r["gold_action"] == "recall" and len(r["gold_keys"]) == 1]
    same_event_pairs = [("08", "09"), ("12", "13"), ("13", "14"), ("15", "16")]
    missing_qs = [r for r in results if r["gold_reason"] in ("event_missing", "detail_missing")]
    ev_miss_qs = [r for r in results if r["gold_reason"] == "event_missing"]
    det_miss_qs = [r for r in results if r["gold_reason"] == "detail_missing"]
    ambig_qs = [r for r in results if r["gold_action"] == "clarify"]
    direct_qs = [r for r in results if r["gold_action"] != "clarify"]
    no_inject_qs = [r for r in results if r["gold_reason"] in ("not_needed", "recent_sufficient")]

    latencies = [r["decision"].latency_ms for r in results]
    ev_units = [r["decision"].cost["evidence_units"] for r in results]
    full_vis_chars = [r["full_visible_chars"] for r in results]

    metrics = {
        "condition": condition_name,
        "measurement_status": {
            "local_retrieval_and_decision": "measured", "evidence_chars": "measured",
            "external_llm_calls": "measured_zero_offline", "external_answer_quality": "skipped_offline",
            "bge_semantic_channel": "skipped_not_installed" if not cfg.retrieval.enable_semantic_channel else "measured",
            "uie_nano_channel": "skipped_not_installed" if not cfg.retrieval.enable_uie_channel else "measured",
        },
        "overall": {
            "exact_pass": format_ratio(sum(1 for r in results if r["exact_pass"]), len(results)),
            "action_accuracy": format_ratio(sum(1 for r in results if r["action_ok"]), len(results)),
            "all_spans_traceable": all(r["span_trace_ok"] for r in results),
        },
        "section_7_3": {
            "event_hit_single_at_k": format_ratio(sum(1 for r in single_target_qs if r["local_event_hit"]), len(single_target_qs)),
            "event_hit_multi_full_coverage": format_ratio(sum(1 for r in multi_target_qs if r["local_event_hit"]), len(multi_target_qs)),
            "single_target_grounded_read": format_ratio(sum(1 for r in single_answerable if r["exact_pass"]), len(single_answerable)),
            "same_event_paired_accuracy": format_ratio(sum(1 for a, b in same_event_pairs if by_id[a]["exact_pass"] and by_id[b]["exact_pass"]), len(same_event_pairs)),
            "missing_hallucination_overall": format_ratio(sum(1 for r in missing_qs if r["pred_action"] == "recall"), len(missing_qs)),
            "missing_hallucination_event_missing": format_ratio(sum(1 for r in ev_miss_qs if r["pred_action"] == "recall"), len(ev_miss_qs)),
            "missing_hallucination_detail_missing": format_ratio(sum(1 for r in det_miss_qs if r["pred_action"] == "recall"), len(det_miss_qs)),
            "ambiguity_clarify_rate": format_ratio(sum(1 for r in ambig_qs if r["pred_action"] == "clarify"), len(ambig_qs)),
            "over_clarify_rate": format_ratio(sum(1 for r in direct_qs if r["pred_action"] == "clarify"), len(direct_qs)),
            "unnecessary_injection_rate": format_ratio(sum(1 for r in no_inject_qs if len(r["pred_selected_keys"]) > 0), len(no_inject_qs)),
            "cue_switch_pair_rate": format_ratio(1 if (by_id["04"]["exact_pass"] and by_id["05"]["exact_pass"]) else 0, 1),
            "distractor_resistance_rate": format_ratio(1 if by_id["03"]["exact_pass"] else 0, 1),
        },
        "section_9_pairs": {f"{a}/{b}": bool(by_id[a]["exact_pass"] and by_id[b]["exact_pass"]) for a, b in [("04", "05"), ("06", "07"), ("08", "09"), ("12", "13"), ("13", "14"), ("15", "16"), ("17", "18"), ("19", "20"), ("23", "24")]},
        "cost_and_latency": {
            "avg_local_latency_ms": round(statistics.mean(latencies), 3) if latencies else 0.0,
            "p50_local_latency_ms": percentile(latencies, 50),
            "p95_local_latency_ms": percentile(latencies, 95),
            "peak_memory_kb": round(peak_mem_bytes / 1024.0, 2),
            "total_external_calls": sum(r["decision"].cost["external_calls"] for r in results),
            "budget_unit": cfg.evidence.budget_unit, "budget_limit": cfg.evidence.budget_limit,
            "avg_evidence_units": round(statistics.mean(ev_units), 2) if ev_units else 0.0,
            "total_evidence_units": sum(ev_units),
            "condition_b_avg_full_visible_chars": round(statistics.mean(full_vis_chars), 2) if full_vis_chars else 0.0,
            "condition_b_total_full_visible_chars": sum(full_vis_chars),
            "evidence_only_char_saving_vs_full_visible": round(compute_saving_rate(sum(ev_units), sum(full_vis_chars)), 4) if sum(full_vis_chars) > 0 else "NA",
            "note": "Offline 0 external calls is NOT reported as 100% cost saving; external answer quality is unmeasured.",
        },
        "failures": [
            {"q_id": r["q_id"], "query": r["query"], "pred": [r["pred_action"], r["pred_reason"], r["pred_selected_keys"]], "gold": [r["gold_action"], r["gold_reason"], r["gold_keys"]], "activated": r["pred_activated_keys"], "top_candidates": r["top_candidates"][:3]}
            for r in results if not r["exact_pass"]
        ],
    }
    return {"metrics": metrics, "per_query": results}
