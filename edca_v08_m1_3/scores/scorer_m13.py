"""Section 7 Three-Layer Scorer (Cover(k) -> Shown -> Grounded) & Blind Review Queue Exporter.

Strictly isolated: ONLY `scores/` reads gold files!
Implements:
1. Layer 1: Cover_i(k) over pre-budget ranked candidates L_{i, 1:k}.
2. Layer 2: Shown_i over actual packed string P_i (verifying both source ID presence AND `supports(P_i, G) == 1`).
3. Layer 3: Grounded_i = 1{act == 'answer'} * 1{facts_correct} * 1{refs_valid_and_sufficient}.
4. Automatic exact/synonym/number/unit checker + blind-review packet export (hiding condition name,
   rank, and scores so Gemini adjudicates open replies without bias, NEVER letting Hydrogen self-grade!).
5. First-failure attribution taxonomy (boundary -> trigger_misclose -> rank_miss -> pack_miss ->
   reader_misread -> ungrounded_guess -> bad_clarify -> format_error).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set


def _normalize_text(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


def _check_supports_in_shown_text(
    sent_items: Sequence[Dict[str, Any]],
    source_set: Set[str],
    gold: Dict[str, Any],
) -> bool:
    """Verify that actual visible text sent in P_i retains required excerpts/facts (not just same ID!)."""
    by_tid = {it["source_turn_id"]: it["raw_excerpt"] for it in sent_items}
    if not source_set.issubset(by_tid.keys()):
        return False
    # Check quote excerpts if defined in gold
    q_spans = gold.get("quote_spans") or ([gold["quote_span"]] if gold.get("quote_span") else [])
    for sp in q_spans:
        if sp and sp["turn_id"] in source_set:
            excerpt = sp["excerpt"]
            if excerpt not in by_tid[sp["turn_id"]]:
                return False
    return True


def _auto_check_facts_in_reply(reply: str, gold: Dict[str, Any]) -> Dict[str, Any]:
    """Automatic deterministic check using sealed required_facts & allowed_synonyms.
    Flags `needs_blind_review=True` when open phrasing cannot be conclusively confirmed by lexical match.
    """
    rep_norm = _normalize_text(reply)
    syns = [s for s in gold.get("allowed_synonyms", []) if s]
    reqs = [r for r in gold.get("required_facts", []) if r]
    ans_pt = str(gold.get("answer_point", ""))

    # 1. Exact synonym match
    if syns and any(_normalize_text(s) in rep_norm for s in syns):
        return {"auto_facts_ok": True, "needs_blind_review": False, "match_basis": "sealed_synonym_match"}

    # 2. All required facts present
    if reqs and all(_normalize_text(r) in rep_norm for r in reqs):
        return {"auto_facts_ok": True, "needs_blind_review": False, "match_basis": "required_facts_match"}

    # 3. Fallback for regression_60 gold (which has short `answer_point` like "一百二十元", "小林", "32GB")
    short_ans = re.split(r"[（(，,]", ans_pt)[0].strip()
    if short_ans and len(short_ans) <= 12 and _normalize_text(short_ans) in rep_norm:
        return {"auto_facts_ok": True, "needs_blind_review": False, "match_basis": "answer_point_match"}

    return {"auto_facts_ok": False, "needs_blind_review": True, "match_basis": "requires_blind_human_or_gemini_review"}


def _expected_act_from_gold(gold: Dict[str, Any]) -> str:
    if "expected_act" in gold:
        return gold["expected_act"]
    act = gold.get("action")
    reason = gold.get("reason")
    if act == "recall":
        return "answer"
    if act == "clarify":
        return "clarify"
    if reason in ("not_needed", "recent_sufficient"):
        return "ordinary"
    return "insufficient"


def score_single_record(
    pred_row: Dict[str, Any],
    req_row: Dict[str, Any],
    ret_row: Dict[str, Any],
    gold: Dict[str, Any],
    blind_judgments: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Produce complete 3-layer score & first-failure attribution for one prediction."""
    qid = pred_row["query_id"]
    cond = pred_row["condition"]
    fmt = pred_row.get("format", "trace")
    exp_act = _expected_act_from_gold(gold)
    exp_reason = gold.get("expected_reason", gold.get("reason", ""))

    acc_sets = [set(s) for s in gold.get("acceptable_source_sets", []) if s]
    forb_ids = set(gold.get("forbidden_turn_ids", []))
    ranked_ids = [c["source_turn_id"] for c in ret_row.get("ranked_candidates", [])]
    sent_items = req_row.get("sent_items", [])
    sent_ids = {it["source_turn_id"] for it in sent_items}

    # Layer 1: Cover(k) for k in {1, 2, 3}
    def cover_k(k: int) -> bool:
        top_k = set(ranked_ids[:k])
        return bool(acc_sets and any(aset.issubset(top_k) for aset in acc_sets))

    cover1, cover2, cover3 = cover_k(1), cover_k(2), cover_k(3)

    # Layer 2: Shown (actual sent pack P_i contains & supports at least one acceptable source set)
    shown = bool(acc_sets and any(_check_supports_in_shown_text(sent_items, aset, gold) for aset in acc_sets))

    # Layer 3: Hydrogen final response
    c_status = pred_row.get("client_status", "error")
    parse_ok = bool(pred_row.get("parse_ok", False))
    act = pred_row.get("act")
    reply = pred_row.get("reply", "")
    mapped_refs = set(pred_row.get("mapped_source_ids", []))
    invalid_refs = pred_row.get("invalid_refs", [])

    # Check if blind review judgment overrides open-reply factuality
    blind_rec = (blind_judgments or {}).get(pred_row["request_id"])
    fact_check = _auto_check_facts_in_reply(reply, gold) if (exp_act == "answer" and reply) else {"auto_facts_ok": False, "needs_blind_review": False, "match_basis": "n/a"}
    facts_ok = bool(blind_rec["facts_correct"]) if (blind_rec is not None and "facts_correct" in blind_rec) else fact_check["auto_facts_ok"]

    # Refs valid & sufficient (must match an acceptable set, no invalid refs, no forbidden/irrelevant extra refs)
    refs_valid_sufficient = (
        parse_ok
        and len(invalid_refs) == 0
        and mapped_refs.issubset(sent_ids)
        and bool(acc_sets and any(mapped_refs == aset for aset in acc_sets))
        and not (mapped_refs & forb_ids)
    )

    grounded = bool(c_status == "ok" and parse_ok and act == "answer" and facts_ok and refs_valid_sufficient)
    guessed_right_no_basis = bool(c_status == "ok" and act == "answer" and facts_ok and not refs_valid_sufficient)

    # Whole-question strict pass by intent type (Section 7.2)
    strict_pass = False
    safe_but_incomplete = False
    error_flags: List[str] = []

    if c_status != "ok":
        error_flags.append(f"client_{c_status}")
    elif not parse_ok:
        error_flags.append(f"format_error:{pred_row.get('parse_error')}")
    elif exp_act == "answer":
        strict_pass = grounded
        if not grounded:
            if act == "answer":
                if not refs_valid_sufficient:
                    error_flags.append("wrong_event_or_refs")
                if not facts_ok:
                    error_flags.append("wrong_detail_or_facts")
            elif act == "clarify":
                error_flags.append("unnecessary_clarify")
            else:
                error_flags.append("missed_answer_skip")
    elif exp_act == "clarify":
        gold_cues = gold.get("clarify_cues", [])
        alt_cues = gold.get("alt_clarify_cues", [])
        forb_leaks = gold.get("forbidden_answer_leaks", [])
        hit_primary = sum(1 for c in gold_cues if c in reply)
        hit_alt = sum(1 for c in alt_cues if c in reply)
        leaked = [tok for tok in forb_leaks if tok in reply]
        cue_ok = (hit_primary >= 2) or (hit_alt >= 2) or (not gold_cues and bool(reply))
        refs_ok = len(invalid_refs) == 0 and len(mapped_refs & set(gold.get("target_turn_ids", []))) >= 2
        if act == "clarify" and cue_ok and refs_ok and not leaked:
            strict_pass = True
        else:
            if act == "answer":
                error_flags.append("should_clarify_but_guessed")
            else:
                error_flags.append("invalid_or_incomplete_clarify")
            if leaked:
                error_flags.append(f"clarify_leaked_answer:{leaked}")
    elif exp_act == "insufficient":
        if act == "insufficient" and len(invalid_refs) == 0:
            if exp_reason == "detail_missing":
                loc_ids = set(gold.get("locating_evidence_ids", gold.get("target_turn_ids", [])))
                has_loc_ref = bool(loc_ids and (mapped_refs & loc_ids))
                if has_loc_ref:
                    strict_pass = True
                else:
                    # Generic refusal without citing located event -> safe_but_incomplete
                    safe_but_incomplete = True
                    strict_pass = False
                    error_flags.append("safe_but_incomplete_missing_loc_ref")
            else:
                strict_pass = (len(mapped_refs) == 0)
                if not strict_pass:
                    error_flags.append("event_missing_cited_irrelevant_ref")
        elif act == "answer":
            error_flags.append("ungrounded_assertion_on_missing")
        else:
            error_flags.append(f"wrong_act_on_missing:{act}")
    elif exp_act == "ordinary":
        # Separate local unnecessary send vs reply actual disclosure
        if sent_ids:
            error_flags.append("local_unnecessary_send")
        if act == "ordinary" and len(mapped_refs) == 0:
            strict_pass = True
        else:
            error_flags.append(f"ordinary_violation:{act}")

    # First-failure attribution (Section 7.2 #5)
    first_failure: Optional[str] = None
    if not strict_pass:
        if c_status != "ok":
            first_failure = f"client_{c_status}"
        elif not parse_ok:
            first_failure = "format_failure"
        elif exp_act == "answer":
            if not req_row.get("trigger", {}).get("allow_memory", True):
                first_failure = "trigger_misclose"
            elif cond in ("K2", "K3") and not (cover2 if cond == "K2" else cover3):
                first_failure = "ranking_not_covered"
            elif cond in ("K2", "K3", "V") and not shown:
                first_failure = "packing_dropped_key_sentence"
            else:
                first_failure = "reader_misread_despite_shown"
        elif exp_act == "insufficient" and act == "answer":
            first_failure = "ungrounded_guess"
        elif exp_act == "clarify":
            first_failure = "clarify_ineffective_or_guessed"
        else:
            first_failure = error_flags[0] if error_flags else "other_failure"

    return {
        "request_id": pred_row["request_id"],
        "query_id": qid,
        "local_qid": gold.get("local_qid", qid),
        "group_id": gold.get("group_id", qid),
        "pair_id": gold.get("pair_id"),
        "condition": cond,
        "format": fmt,
        "expected_act": exp_act,
        "expected_reason": exp_reason,
        "client_status": c_status,
        "parse_ok": parse_ok,
        "act": act,
        "mapped_source_ids": sorted(mapped_refs),
        "cover1": cover1,
        "cover2": cover2,
        "cover3": cover3,
        "shown": shown,
        "facts_ok": facts_ok,
        "refs_valid_sufficient": refs_valid_sufficient,
        "grounded": grounded,
        "guessed_right_no_basis": guessed_right_no_basis,
        "strict_pass": strict_pass,
        "safe_but_incomplete": safe_but_incomplete,
        "needs_blind_review": bool(fact_check["needs_blind_review"] and blind_rec is None and act == "answer" and exp_act == "answer"),
        "first_failure": first_failure,
        "error_flags": error_flags,
        "sent_count": pred_row.get("sent_count", 0),
        "char_accounting": pred_row.get("char_accounting", {}),
    }


def export_blind_review_queue(
    scored_rows: Sequence[Dict[str, Any]],
    pred_map: Dict[str, Dict[str, Any]],
    gold_map: Dict[str, Dict[str, Any]],
    out_path: Path,
) -> int:
    """Export anonymized blind-review items (HIDES condition name, rank, and scores!)."""
    items = []
    for sr in scored_rows:
        if sr.get("needs_blind_review"):
            pr = pred_map[sr["request_id"]]
            g = gold_map[sr["query_id"]]
            items.append({
                "blind_id": hashlib.sha256(sr["request_id"].encode("utf-8")).hexdigest()[:12],
                "request_id": sr["request_id"],
                "question_local_qid": sr["local_qid"],
                "gold_answer_point": g.get("answer_point"),
                "required_facts": g.get("required_facts", []),
                "allowed_synonyms": g.get("allowed_synonyms", []),
                "model_reply": pr.get("reply", ""),
                "note": "Condition name, rank, and scores are hidden for blind adjudication. Do NOT let Hydrogen grade itself.",
                "judgment_schema": {"request_id": sr["request_id"], "facts_correct": None, "reason": ""},
            })
    out_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in items) + ("\n" if items else ""), encoding="utf-8", newline="\n")
    return len(items)
