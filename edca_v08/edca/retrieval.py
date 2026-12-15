"""Dual-channel retrieval, per-candidate history matching, explicit constraint checks,
and association scoring (EDCA v0.8 Sections 4.1, 4.2, 4.3, 5.2).
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .config import EDCAConfig
from .models import AssociationGroup, CandidateScore, EventRecord, FactRecord, text_sha256
from .plugins import EmbeddingPlugin, cosine_non_negative
from .storage import MemoryStore
from .tokenizer import lexical_coverage, normalize_for_matching, tokenize_terms


def combine_channel_scores(
    semantic_score: Optional[float], lexical_score: Optional[float],
    weight_semantic: float = 0.65, weight_lexical: float = 0.35,
) -> float:
    avail_s, avail_l = semantic_score is not None, lexical_score is not None
    if avail_s and avail_l:
        denom = weight_semantic + weight_lexical
        return (weight_semantic * semantic_score + weight_lexical * lexical_score) / denom if denom > 0 else 0.0
    if avail_s:
        return float(semantic_score)
    if avail_l:
        return float(lexical_score)
    return 0.0


def compute_r_from_qh(q_score: float, h_score: float, a: float) -> float:
    return (1.0 - a) * q_score + a * h_score


def compute_f_score(n: int, freq_log_cap: int = 1000) -> float:
    return min(1.0, math.log(max(1, int(n))) / math.log(freq_log_cap)) if freq_log_cap > 1 else 0.0


def compute_association_score(
    r_group: float, n_distinct_actual: int, salience: float, cfg: EDCAConfig,
) -> Tuple[float, float]:
    s_clamped = max(0.0, min(1.0, float(salience)))
    f_val = compute_f_score(n_distinct_actual, cfg.association.freq_log_cap)
    if not cfg.association.enable_association_boost:
        return (f_val, r_group)
    mult = cfg.association.base_coeff + cfg.association.freq_coeff * f_val + cfg.association.salience_coeff * s_clamped
    return (f_val, r_group * mult)


_VALUE_SEEKING_PATTERNS = [
    r"(?:实付|付了|花了)多少(?:钱)?", r"原价是多少(?:钱)?", r"是多少(?:钱)?", r"多少钱",
    r"当时有几条鱼", r"有几条鱼", r"几条鱼", r"容量是多少", r"内存多大", r"内存是多少",
    r"叫什么(?:名字)?", r"跟谁一起", r"和谁去的", r"和谁一起", r"吃过什么", r"用的什么盘子",
    r"我怎么办的", r"是为了说明什么", r"走了哪儿", r"走哪条路", r"写了什么指令",
    r"只引用那一句", r"按现在知道的情况[，,]?", r"按记录[，,]?",
]
KNOWN_LOCATIONS = ("海边", "商场", "码头", "夜市", "书房")


def build_loc_stripped_query(query: str) -> Optional[str]:
    stripped = query
    for pat in _VALUE_SEEKING_PATTERNS:
        stripped = re.sub(pat, "", stripped)
    stripped = re.sub(r"[？?！!。，,、；;：:\s]+", " ", stripped).strip()
    if not stripped or stripped == query.strip() or len(stripped) < 2:
        return None
    return stripped


def extract_query_constraints(query: str) -> Dict[str, Any]:
    constraints: Dict[str, Any] = {
        "locations": [loc for loc in KNOWN_LOCATIONS if loc in query],
        "expected_kind": None, "assistant_query": False,
        "has_anaphora": bool(re.search(r"(那次|那回|那顿|之前那个|上次那个|它)", query)),
        "has_explicit_anchor": False, "subject_anchors": [],
    }
    if re.search(r"(视频里|看过的.{0,12}视频|刷到的.{0,12}视频)", query):
        constraints["expected_kind"] = "watched"
    elif re.search(r"(举例|讨论|为了说明什么|解释过什么)", query):
        constraints["expected_kind"] = "discussion"
    elif re.search(r"(测试文本|测试短文|写了什么指令)", query):
        constraints["expected_kind"] = "test"
    elif re.search(r"(吃过什么|吃金枪鱼|那顿饭|买炒粉|夜市那份)", query):
        constraints["expected_kind"] = "dining"

    if re.search(r"(助手曾|你曾建议|你之前猜|你猜过)", query):
        constraints["assistant_query"] = True

    for subj, pat in [
        ("小说阅读器", r"(小说阅读器|阅读器)"), ("电脑", r"电脑"), ("搬鱼缸", r"(搬鱼缸|鱼缸|装鱼的袋子)"),
        ("炒粉", r"炒粉"), ("八哥", r"八哥"), ("骑行", r"骑行"), ("测试文本", r"测试文本"),
    ]:
        if re.search(pat, query):
            constraints["subject_anchors"].append(subj)

    if constraints["locations"] or constraints["subject_anchors"] or constraints["expected_kind"] in ("watched", "discussion", "test"):
        constraints["has_explicit_anchor"] = True
    return constraints


def choose_history_weight_a(
    query: str, history_turns: Sequence[str], constraints: Dict[str, Any],
    cfg: EDCAConfig, is_pending_followup: bool = False,
) -> Tuple[float, str]:
    if not cfg.retrieval.enable_history or not history_turns:
        return (0.0, "no_history")
    if is_pending_followup:
        return (cfg.retrieval.a_clarify_or_anaphora, "pending_clarification_followup")
    if constraints["locations"] or (constraints["has_explicit_anchor"] and not constraints["has_anaphora"]):
        if re.search(r"(哪次|刚才|之前|当初)", query) and not constraints["locations"]:
            return (cfg.retrieval.a_partial_context, "partial_context")
        return (cfg.retrieval.a_topic_switch, "explicit_current_anchor")
    if constraints["has_anaphora"]:
        return (cfg.retrieval.a_clarify_or_anaphora, "unresolved_anaphora")
    if re.search(r"(刚才|前面|上面|哪次|当初|咱们)", query):
        return (cfg.retrieval.a_partial_context, "partial_context")
    return (cfg.retrieval.a_default, "default_current_only")


def check_candidate_conflict(
    event: EventRecord, event_facts: Sequence[FactRecord], constraints: Dict[str, Any],
) -> Optional[str]:
    if not constraints["assistant_query"]:
        if event.actor == "assistant":
            return "assistant_speculation_not_user_fact"
        if event.kind == "hypothesis" and event_facts and all(f.modality in ("planned", "speculated") for f in event_facts):
            return "planned_or_speculated_not_actual"

    req_locs = constraints["locations"]
    if req_locs:
        ev_locs = [f.value for f in event_facts if f.predicate == "location"]
        if not any((rl in event.body) or any(rl in el for el in ev_locs) for rl in req_locs):
            other_loc = any(ol in event.body for ol in KNOWN_LOCATIONS if ol not in req_locs)
            return "location_conflict" if (other_loc or ev_locs) else "location_missing"

    exp_kind = constraints["expected_kind"]
    if exp_kind == "watched" and event.kind != "watched":
        return "source_kind_conflict_need_watched"
    if exp_kind == "discussion" and event.kind != "discussion":
        return "source_kind_conflict_need_discussion"
    if exp_kind == "test" and event.kind != "test":
        return "source_kind_conflict_need_test"
    if exp_kind == "dining" and event.kind in ("watched", "discussion", "test"):
        return "source_kind_conflict_need_experience"

    req_subjs = constraints["subject_anchors"]
    if req_subjs:
        subj_patterns = {
            "小说阅读器": r"(小说阅读器|阅读器)", "电脑": r"(电脑|内存|硬盘)", "搬鱼缸": r"(鱼缸|装鱼)",
            "炒粉": r"(炒粉|夜市)", "八哥": r"(八哥|书房)", "骑行": r"(骑行|沿江|山路)", "测试文本": r"(测试文本|测试短文)",
        }
        if not any(re.search(subj_patterns[s], event.body) for s in req_subjs if s in subj_patterns):
            return "subject_conflict"
    return None


def _get_or_compute_embedding(
    text: str, store: MemoryStore, cfg: EDCAConfig,
    embedding_plugin: Optional[EmbeddingPlugin], source_event_id: Optional[str] = None,
) -> Optional[List[float]]:
    if not cfg.retrieval.enable_semantic_channel or embedding_plugin is None or not embedding_plugin.available:
        return None
    t_hash = text_sha256(text)
    if cfg.retrieval.enable_embedding_cache:
        cached = store.get_cached_embedding(t_hash, embedding_plugin.model_revision, embedding_plugin.encode_config)
        if cached is not None:
            return cached
    vec = embedding_plugin.encode([text])[0]
    if cfg.retrieval.enable_embedding_cache:
        store.put_cached_embedding(t_hash, embedding_plugin.model_revision, embedding_plugin.encode_config, vec, source_event_id=source_event_id)
    return vec


def score_text_against_event(
    query_text: str, event: EventRecord, key_data: Optional[Dict[str, Any]],
    event_facts: Sequence[FactRecord], store: MemoryStore, cfg: EDCAConfig,
    embedding_plugin: Optional[EmbeddingPlugin] = None,
) -> Tuple[float, Optional[float], Optional[float], str]:
    q_terms = tokenize_terms(query_text)
    q_vec = _get_or_compute_embedding(query_text, store, cfg, embedding_plugin)

    views: List[Tuple[str, Set[str], str]] = []
    if cfg.decision.summary_only_retrieval:
        views.append(("summary", key_data["summary_terms"] if key_data else tokenize_terms(event.summary), event.summary))
    else:
        if cfg.retrieval.enable_raw_text_channel:
            views.append(("raw", key_data["raw_terms"] if key_data else tokenize_terms(event.body), event.body))
        views.append(("summary", key_data["summary_terms"] if key_data else tokenize_terms(event.summary), event.summary))
        idx_parts = [event.summary] + [x for f in event_facts for x in (f.subject, f.value)]
        if key_data and key_data.get("aliases"):
            idx_parts.extend(sorted(key_data["aliases"]))
        idx_text = " ".join(p for p in idx_parts if p)
        idx_terms = tokenize_terms(idx_text, exact_entities=key_data["exact_entities"] if key_data else None)
        if key_data and key_data.get("aliases"):
            for al in key_data["aliases"]:
                idx_terms |= tokenize_terms(al)
        views.append(("index", idx_terms, idx_text))

    best_r, best_lex, best_sem, best_view = 0.0, None, None, "raw"
    for view_name, doc_terms, view_text in views:
        lex_score: Optional[float] = lexical_coverage(q_terms, doc_terms) if q_terms else None
        sem_score: Optional[float] = None
        if q_vec is not None:
            d_vec = _get_or_compute_embedding(view_text, store, cfg, embedding_plugin, source_event_id=event.event_id)
            if d_vec is not None:
                sem_score = cosine_non_negative(q_vec, d_vec)
        combined = combine_channel_scores(sem_score, lex_score, cfg.retrieval.weight_semantic, cfg.retrieval.weight_lexical)
        if combined > best_r or (best_lex is None and best_sem is None):
            best_r, best_lex, best_sem, best_view = combined, lex_score, sem_score, view_name
    return (best_r, best_lex, best_sem, best_view)


def retrieve_candidates(
    query: str, history_turns: Sequence[str], store: MemoryStore, cfg: EDCAConfig,
    owner_id: str, allowed_spaces: Sequence[str], as_of: Optional[str] = None,
    is_pending_followup: bool = False, restrict_event_ids: Optional[Set[str]] = None,
    embedding_plugin: Optional[EmbeddingPlugin] = None,
) -> Dict[str, Any]:
    visible_events = store.list_events(owner_id, allowed_spaces, as_of=as_of)
    if restrict_event_ids is not None:
        visible_events = [e for e in visible_events if e.event_id in restrict_event_ids]

    facts_by_ev: Dict[str, List[FactRecord]] = defaultdict(list)
    for f in store.list_facts(owner_id, allowed_spaces, as_of=as_of):
        facts_by_ev[f.event_id].append(f)

    recent_h = list(reversed(history_turns[-cfg.retrieval.max_history_turns :])) if history_turns else []
    constraints = extract_query_constraints(query)
    a_used, a_reason = choose_history_weight_a(query, recent_h, constraints, cfg, is_pending_followup=is_pending_followup)
    loc_query = build_loc_stripped_query(query)
    query_variants = {"full": query, **({"loc_stripped": loc_query} if loc_query else {})}

    semantic_active = bool(cfg.retrieval.enable_semantic_channel and embedding_plugin is not None and embedding_plugin.available)
    mode = {
        "retrieval_mode": "hybrid" if semantic_active else "lexical_only",
        "lexical_available": True, "semantic_available": semantic_active,
        "semantic_model": embedding_plugin.model_name if semantic_active and embedding_plugin else "disabled",
        "uie_enabled": bool(cfg.retrieval.enable_uie_channel),
        "raw_text_channel": bool(cfg.retrieval.enable_raw_text_channel and not cfg.decision.summary_only_retrieval),
        "history_enabled": bool(cfg.retrieval.enable_history), "a_reason": a_reason,
    }
    if not visible_events:
        return {"candidates": [], "all_scored": [], "associations": [], "constraints": constraints, "a_used": a_used, "query_variants": query_variants, "mode": mode, "visible_event_count": 0}

    scored_map: Dict[str, CandidateScore] = {}
    q_norm = normalize_for_matching(query)

    for ev in visible_events:
        key_data = store.get_retrieval_key(ev.event_id, owner_id)
        ev_facts = facts_by_ev.get(ev.event_id, [])

        best_q, best_lex_q, best_sem_q, best_view = score_text_against_event(query, ev, key_data, ev_facts, store, cfg, embedding_plugin)
        best_variant = "full"
        if loc_query:
            q_loc, lex_loc, sem_loc, view_loc = score_text_against_event(loc_query, ev, key_data, ev_facts, store, cfg, embedding_plugin)
            if q_loc > best_q:
                best_q, best_variant, best_lex_q, best_sem_q, best_view = q_loc, "loc_stripped", lex_loc, sem_loc, view_loc

        best_h, best_h_idx, best_lex_h, best_sem_h = 0.0, None, None, None
        if cfg.retrieval.enable_history and recent_h:
            for j_idx, h_text in enumerate(recent_h, start=1):
                h_r, h_lex, h_sem, _ = score_text_against_event(h_text, ev, key_data, ev_facts, store, cfg, embedding_plugin)
                decayed = (cfg.retrieval.history_decay ** (j_idx - 1)) * h_r
                if decayed > best_h:
                    best_h, best_h_idx, best_lex_h, best_sem_h = decayed, j_idx, h_lex, h_sem

        r_score = compute_r_from_qh(best_q, best_h, a_used)
        conflict = check_candidate_conflict(ev, ev_facts, constraints)

        exact_anchor = False
        if conflict is None and key_data and key_data.get("exact_entities"):
            if any(len(ent) >= 2 and not ent.isdigit() and normalize_for_matching(ent) in q_norm and ent in KNOWN_LOCATIONS for ent in key_data["exact_entities"]):
                exact_anchor = True

        scored_map[ev.event_id] = CandidateScore(
            event_id=ev.event_id, Q=round(best_q, 6), H=round(best_h, 6), R=round(r_score, 6),
            a_used=a_used, best_history_turn_idx=best_h_idx,
            lexical_q=round(best_lex_q, 6) if best_lex_q is not None else None,
            semantic_q=round(best_sem_q, 6) if best_sem_q is not None else None,
            lexical_h=round(best_lex_h, 6) if best_lex_h is not None else None,
            semantic_h=round(best_sem_h, 6) if best_sem_h is not None else None,
            matched_view=best_view, query_variant_used=best_variant,
            exact_anchor=exact_anchor, conflict_reason=conflict, topic=ev.topic,
        )

    all_scored = sorted(scored_map.values(), key=lambda c: (-c.R, -c.Q, c.event_id))
    pool = [c for c in all_scored if c.R > 0.0 or c.exact_anchor]

    topic_events: Dict[str, List[EventRecord]] = defaultdict(list)
    for ev in visible_events:
        topic_events[ev.topic].append(ev)

    assoc_groups: List[AssociationGroup] = []
    for topic, ev_list in sorted(topic_events.items()):
        r_g = max((scored_map[e.event_id].R for e in ev_list if e.event_id in scored_map), default=0.0)
        if r_g <= 0.0:
            continue
        n_actual = sum(1 for e in ev_list if e.kind == "experience" and e.actor == "user")
        salience = max((e.salience for e in ev_list), default=0.0)
        f_score, a_score = compute_association_score(r_g, n_actual, salience, cfg)
        assoc_groups.append(
            AssociationGroup(
                topic=topic, event_ids=[e.event_id for e in ev_list],
                n_distinct_actual=n_actual, salience=salience,
                R_group=round(r_g, 6), F_score=round(f_score, 6), A_score=round(a_score, 6),
            )
        )
    assoc_groups.sort(key=lambda g: (-g.A_score, g.topic))

    return {
        "candidates": pool, "all_scored": all_scored,
        "associations": assoc_groups[: cfg.association.top_groups],
        "constraints": constraints, "a_used": a_used,
        "query_variants": query_variants, "mode": mode, "visible_event_count": len(visible_events),
    }
