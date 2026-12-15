"""Fix 2 (Review Section 3): Fixed Independent Fast-Path vs Escalated-Path Diagnostic.

BUG FIXED FROM M1.1:
- M1.1 line 175 defaulted missing `fast_path_strict_pass` to `False` for escalated rows,
  creating bogus "rescued 6 / damaged 0" statistics!
- M1.2 requires explicit independent scoring of the saved full fast-path output (`fast_path_scored`),
  or explicitly reports `"NA"` when independent fast-path scoring is absent.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence


def diagnose_cascade_vs_full_fixed(
    full_scored_rows: Sequence[Dict[str, Any]],
    cascade_scored_rows: Sequence[Dict[str, Any]],
    fast_path_scored_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Align full path (D/E) vs cascaded path (G0/G1) and INDEPENDENTLY scored fast path (C/E0 or
    each row's saved `fast_path_strict_pass`). Never fabricates False when fast-path score is missing!
    """
    full_map = {r["query_id"]: r for r in full_scored_rows}
    cas_map = {r["query_id"]: r for r in cascade_scored_rows}
    fast_map = {r["query_id"]: r for r in fast_path_scored_rows} if fast_path_scored_rows else {}
    common_ids = [qid for qid in full_map if qid in cas_map]

    total = len(common_ids)
    escalated_count = 0
    un_escalated_count = 0
    confident_errors: List[Dict[str, Any]] = []
    full_wrong_cascade_right: List[str] = []
    escalated_divergent: List[Dict[str, Any]] = []

    rescued_by_escalation: List[str] = []
    damaged_by_escalation: List[str] = []
    fast_score_missing_count = 0

    for qid in common_ids:
        fr = full_map[qid]
        cr = cas_map[qid]
        esc = bool(cr.get("escalated", False))
        label = cr.get("local_qid") or qid
        f_ok = bool(fr["strict_pass"])
        c_ok = bool(cr["strict_pass"])

        if esc:
            escalated_count += 1
            # Resolve fast-path strict pass STRICTLY from explicit independent score (never default False!)
            fast_ok: Optional[bool] = None
            if "fast_path_strict_pass" in cr and cr["fast_path_strict_pass"] is not None:
                fast_ok = bool(cr["fast_path_strict_pass"])
            elif qid in fast_map and fast_map[qid].get("strict_pass") is not None:
                fast_ok = bool(fast_map[qid]["strict_pass"])

            if fast_ok is None:
                fast_score_missing_count += 1
            else:
                if (not fast_ok) and c_ok:
                    rescued_by_escalation.append(label)
                elif fast_ok and (not c_ok):
                    damaged_by_escalation.append(label)

            if (cr["pred_action"], cr["pred_reason"], tuple(sorted(cr["pred_source_ids"]))) != (
                fr["pred_action"], fr["pred_reason"], tuple(sorted(fr["pred_source_ids"]))
            ):
                escalated_divergent.append({
                    "query_id": qid, "local_qid": label,
                    "cascade_pred": [cr["pred_action"], cr["pred_reason"], cr["pred_source_ids"]],
                    "full_pred": [fr["pred_action"], fr["pred_reason"], fr["pred_source_ids"]],
                })
        else:
            un_escalated_count += 1
            if f_ok and (not c_ok):
                c_act = cr["pred_action"]
                subtype = "wrong_direct_recall" if c_act == "recall" else ("wrong_clarify" if c_act == "clarify" else "wrong_skip")
                confident_errors.append({
                    "query_id": qid, "local_qid": label, "subtype": subtype,
                    "gate_reason": cr.get("gate_primary_reason"),
                    "fast_pred": [cr["pred_action"], cr["pred_reason"], cr["pred_source_ids"]],
                    "full_pred": [fr["pred_action"], fr["pred_reason"], fr["pred_source_ids"]],
                })

        if (not f_ok) and c_ok:
            full_wrong_cascade_right.append(label)

    # If any escalated row lacked an independent fast-path score, mark rescued/damaged summary as NA!
    has_complete_fast_scores = (fast_score_missing_count == 0)

    return {
        "total_aligned_queries": total,
        "escalated_count": escalated_count,
        "un_escalated_count": un_escalated_count,
        "escalation_rate": round(escalated_count / total, 4) if total > 0 else "NA",
        "missed_rescue_overall": {
            "num": len(confident_errors), "den": total,
            "rate": round(len(confident_errors) / total, 4) if total > 0 else "NA",
        },
        "missed_rescue_among_un_escalated": {
            "num": len(confident_errors), "den": un_escalated_count,
            "rate": round(len(confident_errors) / un_escalated_count, 4) if un_escalated_count > 0 else "NA",
        },
        "confident_fast_path_errors": confident_errors,
        "full_wrong_cascade_right": full_wrong_cascade_right,
        "escalation_net_gain_status": "measured_independent" if has_complete_fast_scores else "NA_missing_fast_path_score",
        "fast_score_missing_count": fast_score_missing_count,
        "rescued_by_escalation": rescued_by_escalation if has_complete_fast_scores else "NA",
        "damaged_by_escalation": damaged_by_escalation if has_complete_fast_scores else "NA",
        "net_escalation_delta": (len(rescued_by_escalation) - len(damaged_by_escalation)) if has_complete_fast_scores else "NA",
        "escalated_divergent_from_full": escalated_divergent,
    }
