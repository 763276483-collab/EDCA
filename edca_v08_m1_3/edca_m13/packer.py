"""Section 2.3 Budgeted Candidate Packer (B=256 Unicode chars), Common Trigger Gate,
Safe Contiguous Windowing, Escaping, and Parent-Side Opaque Short-ID Mapping.

Core invariants:
1. Common trigger closes memory injection ONLY on hard opt-out / empty visible store /
   unresolved historical cutoff / explicit ordinary (greeting, bare topic, general knowledge,
   recent_sufficient without pending clarify). Uncertain personal recall ALWAYS proceeds to K2/K3!
2. Shared prefix guarantee: K3 NEVER alters or shortens K2's first 2 records!
3. Budget B=256 Unicode chars counts the EXACT string sent in `records` (short ID + source + date + text + newlines).
4. If even rank-1 cannot safely fit inside B, sends empty string and marks `budget_blocked=True`
   (never pretends truncation means 'not in store').
5. Structured escaping strips/escapes newlines and bracket prefixes inside raw text so history
   records can NEVER spoof another `[rN|...]` record or system instruction!
"""

from __future__ import annotations

import hashlib
import random
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_M12_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08_m1_2"
_V08_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08"
for _p in (str(_M12_ROOT), str(_V08_ROOT)):
    if Path(_p).exists() and _p not in sys.path:
        sys.path.insert(0, _p)

from edca.ingest import detect_kind_and_modality
from edca.tokenizer import lexical_coverage, split_sentences_with_spans, tokenize_terms
from edca_m12.question_parser import parse_question


def escape_record_text(text: str) -> str:
    """Prevent raw historical text from spoofing record boundaries or injecting fake `[rN|...]` lines."""
    cleaned = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Neutralize any embedded pattern resembling our record header `[r12|...]`
    cleaned = re.sub(r"\[(r\d+\|)", r"［\1", cleaned)
    return cleaned


def source_label_zh(actor: str, text: str) -> str:
    """Concise, faithful Chinese source/modality label preserving actor, plan, guess, retell, test."""
    if actor == "assistant":
        return "助手推测"
    kind, modality = detect_kind_and_modality(text, actor)
    if kind == "test":
        return "测试文本"
    if kind == "retell":
        return "用户转述"
    if modality == "planned":
        return "用户计划"
    if modality == "speculated":
        return "用户猜测"
    if kind == "watched":
        return "观看视频"
    if kind == "discussion":
        return "讨论举例"
    return "用户"


def extract_safe_window(
    text: str,
    query: str,
    max_chars: int = 220,
) -> Tuple[str, int, int, bool]:
    """Extract full short text, or a contiguous query-relevant sentence window (+ adjacent sentence)
    on unnormalized text when longer than max_chars. Preserves exact [start, end) offsets!
    Returns (window_text, start_offset, end_offset, was_windowed).
    """
    if len(text) <= max_chars:
        return (text, 0, len(text), False)

    sents = split_sentences_with_spans(text)
    if not sents:
        return (text[:max_chars], 0, min(len(text), max_chars), True)

    q_terms = tokenize_terms(query)
    scored = []
    for idx, (seg, st, en) in enumerate(sents):
        ov = lexical_coverage(q_terms, tokenize_terms(seg)) if q_terms else 0.0
        scored.append((ov, idx, st, en))
    scored.sort(key=lambda x: (-x[0], x[1]))
    best_idx = scored[0][1]

    # Expand contiguously around best_idx while staying within max_chars
    lo, hi = best_idx, best_idx
    while True:
        cur_st, cur_en = sents[lo][1], sents[hi][2]
        expanded = False
        if hi + 1 < len(sents) and (sents[hi + 1][2] - cur_st) <= max_chars:
            hi += 1
            expanded = True
        elif lo - 1 >= 0 and (cur_en - sents[lo - 1][1]) <= max_chars:
            lo -= 1
            expanded = True
        if not expanded:
            break

    w_st, w_en = sents[lo][1], sents[hi][2]
    w_txt = text[w_st:w_en]
    if len(w_txt) > max_chars:
        w_txt = w_txt[:max_chars]
        w_en = w_st + len(w_txt)
    return (w_txt, w_st, w_en, True)


def evaluate_common_trigger(
    query: str,
    history_turns: Sequence[str],
    query_time: str,
    snapshot: Dict[str, Any],
    has_pending_clarification: bool = False,
    explicit_as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Section 2.3 Common Trigger Rule:
    Closes memory injection ONLY on high-certainty non-memory cases or hard boundaries:
      - user_memory_opt_out
      - unresolved_historical_knowledge_cutoff
      - empty_visible_store
      - greeting / bare_topic / general_knowledge / recent_sufficient (ONLY when no pending clarification!)
    All uncertain personal recall, missing-slot, small-gap, or suspected detail-missing queries
    PROCEED into K2/K3!
    """
    if snapshot.get("user_memory_opt_out"):
        return {"allow_memory": False, "close_reason": "hard_user_opt_out"}
    if snapshot.get("unresolved_temporal_reason"):
        return {"allow_memory": False, "close_reason": snapshot["unresolved_temporal_reason"]}
    if snapshot.get("visible_count", 0) == 0:
        return {"allow_memory": False, "close_reason": "empty_visible_store"}

    if not has_pending_clarification:
        parsed = parse_question(
            query=query, history_turns=history_turns, query_time=query_time,
            explicit_as_of=explicit_as_of, mode="enhanced", is_pending_followup=False,
        )
        if not parsed.get("needs_memory", True):
            itype = parsed.get("intent_type", "not_needed")
            if itype in ("greeting", "bare_topic", "general_knowledge", "recent_sufficient"):
                return {"allow_memory": False, "close_reason": f"common_trigger_{itype}"}

    return {"allow_memory": True, "close_reason": None}


def assign_per_request_short_ids(
    source_turn_ids: Sequence[str],
    request_seed: str,
    prefix: str = "r",
) -> Tuple[List[str], Dict[str, str]]:
    """Assign opaque, per-request randomized short IDs (e.g. r7, r2, r5) so rank position is NOT
    leaked by sequential numbers and parent side retains exact `short_id -> source_turn_id` mapping.
    """
    n = len(source_turn_ids)
    if n == 0:
        return ([], {})
    h_int = int(hashlib.sha256(request_seed.encode("utf-8")).hexdigest()[:8], 16)
    rng = random.Random(h_int)
    pool = list(range(1, max(10, n + 6)))
    rng.shuffle(pool)
    chosen = pool[:n]
    short_ids = [f"{prefix}{num}" for num in chosen]
    mapping = {sid: tid for sid, tid in zip(short_ids, source_turn_ids)}
    return (short_ids, mapping)


def format_single_record_line(
    short_id: str,
    actor: str,
    recorded_at: str,
    raw_excerpt: str,
) -> Dict[str, Any]:
    """Format one compact record line: `[r7|用户|06-05] escaped_excerpt`.
    Returns exact char accounting: body_chars + meta_chars == total_chars!
    """
    src_lbl = source_label_zh(actor, raw_excerpt)
    mmdd = recorded_at[5:10] if len(recorded_at) >= 10 else recorded_at
    safe_body = escape_record_text(raw_excerpt)
    prefix = f"[{short_id}|{src_lbl}|{mmdd}] "
    line = prefix + safe_body
    return {
        "line": line,
        "prefix": prefix,
        "body": safe_body,
        "meta_chars": len(prefix),
        "body_chars": len(safe_body),
        "total_chars": len(line),
    }


def pack_candidates_shared_prefix(
    ranked_candidates: Sequence[Dict[str, Any]],
    query: str,
    max_k: int,
    budget_chars: int = 256,
    max_single_record_chars: int = 220,
    request_seed: str = "req",
) -> Dict[str, Any]:
    """Section 2.3 shared-prefix budget packer:
    1. Deduplicates identical original turn_ids while preserving distinct occurrences.
    2. Pre-extracts safe contiguous windows BEFORE grouping so K2 and K3 share IDENTICAL
       text for rank-1 and rank-2 (K3 NEVER shortens or mutates K2!).
    3. Finds largest j* <= min(max_k, |L_t|) such that len(pack(L_{t,1:j*})) <= B.
    4. If j* == 0 when |L_t| > 0, marks `budget_blocked=True` and returns empty string.
    """
    # Deduplicate by source_turn_id preserving rank order
    deduped: List[Dict[str, Any]] = []
    seen_tids = set()
    for c in ranked_candidates:
        tid = c["source_turn_id"]
        if tid not in seen_tids:
            seen_tids.add(tid)
            deduped.append(c)

    top_pool = deduped[:max_k]
    if not top_pool:
        return {
            "records_text": "",
            "sent_count": 0,
            "budget_blocked": False,
            "short_id_map": {},
            "sent_items": [],
            "pre_budget_candidates": [],
            "char_accounting": {"body_chars": 0, "meta_chars": 0, "newline_chars": 0, "total_records_chars": 0},
        }

    # Pre-assign deterministic per-request short IDs for the prefix (first 2 match in content!)
    # Note: we generate short IDs per request seed, while raw text & headers of rank 1..2 are identical!
    short_ids, _ = assign_per_request_short_ids([c["source_turn_id"] for c in top_pool], request_seed=request_seed)

    # Pre-build formatted lines using shared windowing rule (independent of max_k!)
    prepared: List[Dict[str, Any]] = []
    for idx, (c, sid) in enumerate(zip(top_pool, short_ids), start=1):
        full_body = c["body"]
        win_txt, w_st, w_en, was_win = extract_safe_window(full_body, query, max_chars=max_single_record_chars)
        fmt = format_single_record_line(sid, c.get("actor", "user"), c.get("recorded_at", ""), win_txt)
        prepared.append({
            "rank": idx,
            "short_id": sid,
            "source_turn_id": c["source_turn_id"],
            "recorded_at": c.get("recorded_at", ""),
            "actor": c.get("actor", "user"),
            "start": w_st,
            "end": w_en,
            "was_windowed": was_win,
            "raw_excerpt": win_txt,
            **fmt,
        })

    # Find largest prefix j* fitting within budget_chars (NEVER skips rank-2 to squeeze rank-3!)
    best_j = 0
    for j in range(1, len(prepared) + 1):
        joined = "\n".join(p["line"] for p in prepared[:j])
        if len(joined) <= budget_chars:
            best_j = j
        else:
            break

    sent = prepared[:best_j]
    records_text = "\n".join(p["line"] for p in sent)
    body_chars = sum(p["body_chars"] for p in sent)
    meta_chars = sum(p["meta_chars"] for p in sent)
    newline_chars = max(0, len(sent) - 1)
    assert body_chars + meta_chars + newline_chars == len(records_text), "Char conservation invariant violated!"

    return {
        "records_text": records_text,
        "sent_count": len(sent),
        "requested_k": max_k,
        "budget_chars": budget_chars,
        "budget_blocked": (len(prepared) > 0 and best_j == 0),
        "truncated_by_budget": (best_j < len(prepared)),
        "short_id_map": {p["short_id"]: p["source_turn_id"] for p in sent},
        "sent_items": [
            {
                "rank": p["rank"], "short_id": p["short_id"], "source_turn_id": p["source_turn_id"],
                "start": p["start"], "end": p["end"], "was_windowed": p["was_windowed"],
                "raw_excerpt": p["raw_excerpt"], "line": p["line"],
                "body_chars": p["body_chars"], "meta_chars": p["meta_chars"],
            }
            for p in sent
        ],
        "pre_budget_candidates": [
            {"rank": p["rank"], "source_turn_id": p["source_turn_id"], "line_chars": p["total_chars"]}
            for p in prepared
        ],
        "char_accounting": {
            "body_chars": body_chars,
            "meta_chars": meta_chars,
            "newline_chars": newline_chars,
            "total_records_chars": len(records_text),
        },
    }


def pack_full_visible_history(
    visible_turns: Sequence[Dict[str, Any]],
    recent_history: Sequence[str],
    max_context_chars: int = 24000,
    request_seed: str = "req_F",
) -> Dict[str, Any]:
    """Section 3 Condition F packer:
    - Packs ALL visible turns in chronological order (deduplicating exact texts already in recent_history).
    - Exempt from 256-char budget, checked against `max_context_chars`.
    - If it does NOT fit, marks `not_fit=True` (NEVER truncates into partial stories pretending to be F!).
    """
    recent_set = {h.strip() for h in recent_history if h.strip()}
    filtered = [t for t in visible_turns if t["text"].strip() not in recent_set]
    short_ids, _ = assign_per_request_short_ids([t["turn_id"] for t in filtered], request_seed=request_seed)

    prepared = []
    for idx, (t, sid) in enumerate(zip(filtered, short_ids), start=1):
        fmt = format_single_record_line(sid, t.get("actor", "user"), t.get("recorded_at", ""), t["text"])
        prepared.append({
            "rank": idx, "short_id": sid, "source_turn_id": t["turn_id"],
            "start": 0, "end": len(t["text"]), "was_windowed": False,
            "raw_excerpt": t["text"], **fmt,
        })

    records_text = "\n".join(p["line"] for p in prepared)
    if len(records_text) > max_context_chars:
        return {
            "status": "not_fit",
            "not_fit": True,
            "needed_chars": len(records_text),
            "max_context_chars": max_context_chars,
            "records_text": "",
            "sent_count": 0,
            "short_id_map": {},
            "sent_items": [],
            "char_accounting": {"body_chars": 0, "meta_chars": 0, "newline_chars": 0, "total_records_chars": 0},
        }

    body_chars = sum(p["body_chars"] for p in prepared)
    meta_chars = sum(p["meta_chars"] for p in prepared)
    newline_chars = max(0, len(prepared) - 1)
    assert body_chars + meta_chars + newline_chars == len(records_text)

    return {
        "status": "ok",
        "not_fit": False,
        "records_text": records_text,
        "sent_count": len(prepared),
        "short_id_map": {p["short_id"]: p["source_turn_id"] for p in prepared},
        "sent_items": [
            {
                "rank": p["rank"], "short_id": p["short_id"], "source_turn_id": p["source_turn_id"],
                "start": p["start"], "end": p["end"], "was_windowed": False,
                "raw_excerpt": p["raw_excerpt"], "line": p["line"],
                "body_chars": p["body_chars"], "meta_chars": p["meta_chars"],
            }
            for p in prepared
        ],
        "char_accounting": {
            "body_chars": body_chars,
            "meta_chars": meta_chars,
            "newline_chars": newline_chars,
            "total_records_chars": len(records_text),
        },
    }
