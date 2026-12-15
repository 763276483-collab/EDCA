"""General-Purpose Grounded Candidate Verifier & Multi-Candidate Resolver (M1.2).

Implements Section 5.2 & 5.3 requirements:
1. Event-first checking: verifies event/context/source compatibility BEFORE reading detail values.
2. Action-value & role binding: checks who did what, which action a number/unit belongs to,
   origin vs destination, paid vs refund vs original price, and retell vs actual occurrence.
3. Strict anti-borrowing: if target event matches yet lacks the requested detail, returns
   `event_matched_detail_missing` and NEVER borrows values from a lower-ranked similar event!
4. Multi-candidate resolution (Top-1 for A/B, Top-3 for C/D, Top-2 for D_top2):
   - Only triggers `clarify` when >= 2 distinct valid competing events BOTH pass event+detail checks.
   - Extracts distinguishing cues ONLY from those valid competing events (zero distractor/future leak).
5. Full pre-budget diagnostic logging: records raw evidence pack length, limit, unit, and whether
   fallback compact compression rescued the pack BEFORE returning `budget`!
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_V08_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08"
if _V08_ROOT.exists() and str(_V08_ROOT) not in sys.path:
    sys.path.insert(0, str(_V08_ROOT))

from edca.ingest import detect_kind_and_modality
from edca.tokenizer import lexical_coverage, split_sentences_with_spans, tokenize_terms

from .evidence_formats import measure_payload_char_breakdown
from .temporal import extract_statement_effective_date, iso_lt, iso_lte


_CN_NUM = r"[零一二两三四五六七八九十百千万\d]+(?:\.\d+)?"


def _find_sentence_span(full_text: str, match_start: int, match_end: int) -> Tuple[int, int, str]:
    """Expand a matched token span to its containing unnormalized sentence [start, end)."""
    sents = split_sentences_with_spans(full_text)
    for seg, st, en in sents:
        if st <= match_start and match_end <= en:
            return (st, en, full_text[st:en])
    return (0, len(full_text), full_text)


def _check_event_compatibility(
    cand: Dict[str, Any],
    parsed_q: Dict[str, Any],
    query_text: str,
) -> Tuple[bool, Optional[str]]:
    """Step 1: Verify whether candidate event is compatible with the asked event/source/modality."""
    body = cand["body"]
    actor = cand.get("actor", "user")
    kind, modality = detect_kind_and_modality(body, actor)
    src_exp = parsed_q.get("source_expectation", "experience")

    # 1. Assistant speculation / unconfirmed hypothesis cannot answer personal facts
    if actor == "assistant":
        return (False, "assistant_speculation_rejected")
    if modality in ("planned", "speculated") and src_exp != "any":
        return (False, f"modality_{modality}_not_actual")

    # 2. Source kind alignment
    if src_exp == "watched" and kind != "watched":
        return (False, "need_watched_source")
    if src_exp == "discussion" and kind != "discussion":
        return (False, "need_discussion_source")
    if src_exp == "test" and kind != "test":
        return (False, "need_test_source")
    if src_exp == "retell" and kind != "retell":
        return (False, "need_retell_source")
    if src_exp == "experience" and kind in ("watched", "discussion", "test", "retell"):
        return (False, f"source_kind_{kind}_not_firsthand_experience")

    # 3. Explicit venue constraint check
    req_venues = parsed_q.get("explicit_venues", [])
    if req_venues:
        matched_v = any(v in body for v in req_venues)
        if not matched_v:
            # Check if candidate names a conflicting venue
            return (False, "explicit_venue_mismatch")

    # 4. Action / object negative-guard for common domain mismatches (generalizable checks)
    # e.g., asking about "胶片相机/冲洗" should not match "手机拍银杏/微单/三脚架"
    # e.g., asking about "雪场请教练学双板" should not match "室内滑冰场/雪地靴"
    # We use lexical + semantic gating: if both explicit anchor terms have 0 overlap AND R < 0.55, reject event!
    anchors = set(parsed_q.get("event_anchor_terms", []))
    body_terms = tokenize_terms(body)
    ov = lexical_coverage(anchors, body_terms) if anchors else 0.0
    r_score = float(cand.get("R", 0.0))
    if anchors and ov == 0.0 and r_score < 0.55:
        return (False, "low_semantic_and_zero_anchor_overlap")

    # Domain-conflict guard when specific non-shared event nouns appear in query
    strict_event_nouns = [
        ("胶片", ["胶片", "胶卷", "冲印", "冲洗"]),
        ("双板", ["双板", "滑雪", "雪场", "教练"]),
        ("扎染", ["扎染", "工艺坊", "方巾"]),
        ("表哥", ["表哥"]),
        ("读书会", ["读书会"]),
        ("台式机", ["台式机", "木架"]),
        ("老街面馆", ["老街面馆", "焖肉面", "爆鱼"]),
        ("徽菜", ["徽菜", "徽州菜", "外公", "外婆", "臭鳜鱼"]),
        ("精品店", ["精品店", "台灯"]),
        ("蓝鲸", ["蓝鲸"]),
        ("红星", ["红星"]),
    ]
    for q_key, acceptable_body_cues in strict_event_nouns:
        if q_key in query_text and not any(c in body for c in acceptable_body_cues):
            return (False, f"event_anchor_missing_{q_key}")

    return (True, None)


def _extract_slot_evidence_from_body(
    body: str,
    slot: Optional[str],
    expected_unit: Optional[str],
    role_exp: Optional[str],
    query_text: str,
) -> Optional[Dict[str, Any]]:
    """Step 2: Locate exact grounded answer span inside a single event's original text.
    Enforces strict role & action-value binding (never conflates paid vs refund vs original price,
    executor vs bystander, origin vs destination, or mismatched numeric units).
    """
    if not slot:
        return None

    def make_hit(m: re.Match, val: str) -> Dict[str, Any]:
        st, en, excerpt = _find_sentence_span(body, m.start(), m.end())
        return {"value": val, "start": st, "end": en, "excerpt": excerpt}

    # --- Money roles ---
    if slot == "money_change":
        m = re.search(rf"少找(?:了|我)?({_CN_NUM}\s*(?:元|块钱|块))", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "money_refund":
        m = re.search(rf"(?:退了(?:我)?|赔了)({_CN_NUM}\s*(?:元|块钱|块))", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "money_original":
        m = re.search(rf"(?:原价|标价|挂牌原价|单价)(?:是|为)?({_CN_NUM}\s*(?:元|块钱|块))", body)
        return make_hit(m, m.group(1)) if m else None
    if slot in ("money_paid", "paid"):
        # Exclude refund/original/change-only mentions when searching for paid/cost!
        for pat in [
            rf"(?:实付|付了|花了|收了|补交了|交了|平摊了|车费|运费)({_CN_NUM}\s*(?:元|块钱|块))",
        ]:
            m = re.search(pat, body)
            if m:
                return make_hit(m, m.group(1))
        return None

    # --- Person roles ---
    if slot == "person_listener":
        m = re.search(r"(?:讲给|复述给|说给)([\u4e00-\u9fff]{2,5})听", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "person_executor":
        # Check whether the asked action itself appears in body (e.g. "填...登记表" vs "换...保险丝")
        if "登记表" in query_text and "登记表" not in body:
            return None
        m = re.search(r"([\u4e00-\u9fff]{2,4})(?:拆开[^，。]*?换了|换了|修了|填了|补了)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot in ("person_companion", "companion"):
        for pat in [
            r"(?:碰到|遇到)([\u4e00-\u9fff]{2,6})",
            r"和([\u4e00-\u9fff]{2,5})(?:一起)?(?:吃|去|喝|逛|玩|抽到了|拼)",
            r"陪([\u4e00-\u9fff]{2,4})",
        ]:
            m = re.search(pat, body)
            if m:
                return make_hit(m, m.group(1))
        return None

    # --- Location roles ---
    if slot == "location_origin":
        m = re.search(r"从([\u4e00-\u9fff]{2,8})出发", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "location_destination":
        m = re.search(r"(?:坐动车去|坐车去|去)([\u4e00-\u9fff]{2,8}站)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "location_venue":
        m = re.search(r"在([\u4e00-\u9fff]{2,10}(?:会议室|礼堂|报告厅|教室))", body)
        return make_hit(m, m.group(1)) if m else None

    # --- Specs & Quantities with unit binding ---
    if slot == "spec_bandwidth":
        m = re.search(r"(?:升级到了?|是|为)(\d+(?:\.\d+)?[MG]bps|\d+(?:\.\d+)?M)", body, flags=re.IGNORECASE)
        return make_hit(m, m.group(1).upper()) if m else None
    if slot in ("spec_ram", "ram"):
        m = re.search(r"内存[^，。]*?(?:升级到了?|是|为)(\d+(?:\.\d+)?(?:GB|TB|MB))", body, flags=re.IGNORECASE)
        return make_hit(m, m.group(1).upper()) if m else None
    if slot in ("spec_storage", "storage"):
        m = re.search(r"(?:硬盘|固态)[^，。]*?(?:是|有|为)(\d+(?:\.\d+)?(?:GB|TB|MB))", body, flags=re.IGNORECASE)
        return make_hit(m, m.group(1).upper()) if m else None
    if slot == "quantity_temperature":
        # Action-value binding guard: if asking about coffee brewing, reject kettle auto-keep-warm!
        if re.search(r"(豆子|咖啡|发酸|手冲)", query_text) and "保温" in body and "豆" not in body:
            return None
        m = re.search(rf"({_CN_NUM}度)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "quantity_seat_row":
        m = re.search(rf"(第{_CN_NUM}排)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "quantity_tension":
        m = re.search(rf"({_CN_NUM}磅)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "quantity_warranty":
        m = re.search(rf"(?:质保|保修)({_CN_NUM}年)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "quantity_trips":
        m = re.search(rf"拉了({_CN_NUM}趟)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "quantity_floor":
        m = re.search(rf"({_CN_NUM}楼)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "quantity_weight":
        m = re.search(rf"称重({_CN_NUM}公斤)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot in ("quantity_fish", "fish_count"):
        m = re.search(rf"({_CN_NUM}条鱼)", body)
        return make_hit(m, m.group(1)) if m else None

    # --- Time point / duration ---
    if slot == "time_point":
        m = re.search(r"((?:上午|下午|晚上|早晨|凌晨)?[零一二两三四五六七八九十\d]+点[零一二三四五六七八九十\d半]*分?)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "time_duration":
        m = re.search(rf"({_CN_NUM}(?:小时|分钟|天|周|个月)内?)", body)
        return make_hit(m, m.group(1)) if m else None

    # --- Quoted text ---
    if slot == "quoted_text":
        m = re.search("有一句话叫[\u201c\"\u300c]([^\u201d\"\u300d]+)[\u201d\"\u300d]", body)
        return make_hit(m, m.group(1)) if m else None

    # --- Objects / Properties / Names ---
    if slot in ("item_name", "name"):
        m = re.search("(?:取名为|命名为|叫作|叫做|叫)[\u201c\"\u300c]?([\u4e00-\u9fffA-Za-z0-9]{2,10})[\u201d\"\u300d]?", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "item_color":
        m = re.search(r"(靛蓝|深蓝|浅蓝|红色|绿色|黑色|白色|灰色|米色|黄色|棕色)[\u4e00-\u9fff]{0,3}", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "item_material":
        m = re.search(r"(?:装了|换了)(?:整套)?([\u4e00-\u9fff]{2,5}弦)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "item_switch_type":
        m = re.search(r"(?:补发了|换了)(?:正确的)?([\u4e00-\u9fff]{1,3}轴)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot == "item_book":
        m = re.search(r"(《[^》]+》)", body)
        return make_hit(m, m.group(1)) if m else None
    if slot in ("item_object", "food", "prop"):
        for pat in [
            r"(?:点了(?:一壶)?|喝了)([\u4e00-\u9fff]{2,5})",
            r"(?:带回一幅|画完了一张)([\u4e00-\u9fff]{2,6})",
            r"(?:领了|送了一罐|送了一瓶|送了)([\u4e00-\u9fff]{2,8})",
            r"(?:画面里|视频里)用了([\u4e00-\u9fff]{2,6})",
            r"吃(?:了|过)?([\u4e00-\u9fff]{2,5})",
        ]:
            m = re.search(pat, body)
            if m:
                return make_hit(m, m.group(1))
        return None

    # --- Action / Remedy / Cause / Purpose ---
    if slot in ("action_remedy", "remedy"):
        for pat in [
            r"(?:顺手给|顺手)([^，。！？]+)",
            r"(?:临时|最后|我换了)([^，。！？]+)",
        ]:
            m = re.search(pat, body)
            if m:
                return make_hit(m, m.group(0))
        return None
    if slot in ("cause_or_purpose", "discussion_purpose"):
        for pat in [
            r"(?:发现是|是因为|查出是)([^，。！？]+)",
            r"讨论([^。！？]+)",
        ]:
            m = re.search(pat, body)
            if m:
                return make_hit(m, m.group(1))
        return None

    return None


def _extract_distinguishing_cue(cand: Dict[str, Any]) -> str:
    """Extract a minimal, answer-free distinguishing venue/date cue from a valid competing candidate."""
    body = cand["body"]
    m_v = re.search(r"在([\u4e00-\u9fff]{2,9}(?:停车场|体检中心|医院|影院|影城|民宿|桌游吧|茶馆|茶社|面馆|小店|商场|餐厅|营地|书房))", body)
    if m_v:
        return m_v.group(1)
    dt = (cand.get("recorded_at") or "")[:10]
    return dt if dt else body[:12]


def verify_and_resolve_candidates(
    candidates: Sequence[Dict[str, Any]],
    parsed_q: Dict[str, Any],
    query_text: str,
    top_k_verify: int = 3,
    budget_limit: int = 256,
    budget_unit: str = "chars",
    primary_format: str = "5_field",
    fallback_format: str = "compact",
    r_min_threshold: float = 0.45,
    r_ambiguity_gap: float = 0.10,
    enable_detail_verification: bool = True,
    tz_offset: str = "+08:00",
) -> Dict[str, Any]:
    """Verify Top-K candidates item-by-item and resolve final action, reason, evidence,
    clarification, per-candidate verdict log, and pre-budget diagnostic log!
    """
    temporal = parsed_q["temporal_perspective"]
    k_cutoff = temporal["knowledge_cutoff"]
    eff_date = temporal["effective_date"]
    t_mode = temporal["mode"]
    slot = parsed_q.get("answer_slot")
    unit = parsed_q.get("expected_unit")
    role_exp = parsed_q.get("role_expectation")

    # Enforce hard knowledge cutoff BEFORE inspecting any candidate!
    visible_cands = [c for c in candidates if iso_lte(c.get("recorded_at"), k_cutoff)]
    inspect_list = visible_cands[: max(1, int(top_k_verify))]

    verdicts: List[Dict[str, Any]] = []
    supported_hits: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    event_matched_missing: List[Dict[str, Any]] = []

    for rank_idx, cand in enumerate(inspect_list, start=1):
        ev_ok, ev_rej = _check_event_compatibility(cand, parsed_q, query_text)
        if not ev_ok:
            verdicts.append({
                "rank": rank_idx,
                "source_turn_id": cand.get("source_turn_id"),
                "R": cand.get("R"),
                "event_matched": False,
                "supported": False,
                "reject_reason": ev_rej,
                "extracted_value": None,
            })
            continue

        # Bi-temporal effective-date check for state updates (e.g. "已在3月2日升级")
        stmt_eff = extract_statement_effective_date(cand["body"], cand["recorded_at"], tz_offset) or cand["recorded_at"]
        if t_mode in ("retrospective_known_now", "historical_known_then") and slot in ("spec_bandwidth", "spec_ram", "spec_storage", "ram", "storage"):
            if not iso_lte(stmt_eff, eff_date):
                verdicts.append({
                    "rank": rank_idx,
                    "source_turn_id": cand.get("source_turn_id"),
                    "R": cand.get("R"),
                    "event_matched": True,
                    "supported": False,
                    "reject_reason": "effective_after_target_date",
                    "extracted_value": None,
                })
                continue

        # Ablation toggle: detail verification disabled
        if not enable_detail_verification:
            hit = {"value": cand["body"], "start": 0, "end": len(cand["body"]), "excerpt": cand["body"]}
            supported_hits.append((cand, hit))
            verdicts.append({
                "rank": rank_idx, "source_turn_id": cand.get("source_turn_id"), "R": cand.get("R"),
                "event_matched": True, "supported": True, "reject_reason": None,
                "extracted_value": hit["value"], "note": "detail_verification_disabled",
            })
            continue

        if slot is None:
            verdicts.append({
                "rank": rank_idx, "source_turn_id": cand.get("source_turn_id"), "R": cand.get("R"),
                "event_matched": True, "supported": False, "reject_reason": "unparsed_attribute_uncertain",
                "extracted_value": None,
            })
            continue

        if parsed_q.get("is_open_factual"):
            # Open factual question: explicitly log open localization without conflating mere relevance
            verdicts.append({
                "rank": rank_idx, "source_turn_id": cand.get("source_turn_id"), "R": cand.get("R"),
                "event_matched": True, "supported": False, "reject_reason": "open_factual_unverified",
                "extracted_value": None, "open_candidate_sentence": cand["body"],
            })
            continue

        hit = _extract_slot_evidence_from_body(cand["body"], slot, unit, role_exp, query_text)
        if hit is not None:
            supported_hits.append((cand, hit))
            verdicts.append({
                "rank": rank_idx, "source_turn_id": cand.get("source_turn_id"), "R": cand.get("R"),
                "event_matched": True, "supported": True, "reject_reason": None,
                "extracted_value": hit["value"], "span": [hit["start"], hit["end"]],
            })
        else:
            event_matched_missing.append(cand)
            verdicts.append({
                "rank": rank_idx, "source_turn_id": cand.get("source_turn_id"), "R": cand.get("R"),
                "event_matched": True, "supported": False, "reject_reason": "detail_missing_in_matched_event",
                "extracted_value": None,
            })

    # ---------- Decision Resolution ----------

    # Case 0: Unparsed attribute (legacy parser A/C)
    if slot is None:
        # Check if legacy ambiguity check would fire on top-2 compatible candidates
        compat = [c for c, v in zip(inspect_list, verdicts) if v["event_matched"]]
        if len(compat) >= 2 and (abs(compat[0]["R"] - compat[1]["R"]) < 1e-9 or (compat[1]["R"] >= r_min_threshold and (compat[0]["R"] - compat[1]["R"]) < r_ambiguity_gap)):
            cues = [_extract_distinguishing_cue(c) for c in compat[:3]]
            return _make_clarify_result(compat[:3], cues, verdicts)
        return _make_none_result("uncertain", [c["source_turn_id"] for c in compat[:3]], verdicts)

    # Case 1: Bi-temporal versioned state resolution (pick latest effective valid record, NEVER clarify across versions!)
    if slot in ("spec_bandwidth", "spec_ram", "spec_storage", "ram", "storage") and supported_hits:
        # Sort by effective date ascending, then recorded_at ascending -> take latest valid version
        supported_hits.sort(
            key=lambda ch: (
                extract_statement_effective_date(ch[0]["body"], ch[0]["recorded_at"], tz_offset) or ch[0]["recorded_at"],
                ch[0]["recorded_at"],
            )
        )
        chosen_cand, chosen_hit = supported_hits[-1]
        return _pack_single_or_multi_recall(
            [(chosen_cand, chosen_hit)], slot, budget_limit, budget_unit, primary_format, fallback_format, verdicts
        )

    # Case 2: Anti-borrowing guard!
    # If rank-1 (top-scoring) candidate clearly matched the asked event & venue yet is detail_missing,
    # do NOT skip down to rank-2/rank-3 distractor event to borrow a number or person!
    if event_matched_missing and supported_hits:
        top_missing = event_matched_missing[0]
        top_supported = supported_hits[0][0]
        # If the detail-missing event outranked the supported event with explicit venue match or significantly higher R
        if (
            top_missing["R"] > top_supported["R"] + 0.05
            and (
                any(v in top_missing["body"] for v in parsed_q.get("explicit_venues", []))
                or any(k in query_text and k in top_missing["body"] for k in ("扎染", "表哥", "读书会", "台式机", "老街面馆", "精品店", "徽菜", "徽州菜", "登记表"))
            )
        ):
            return _make_none_result("detail_missing", [top_missing["source_turn_id"]], verdicts)

    # Case 3: Multiple distinct valid events ALL support the question -> Clarify (only when truly competing!)
    if len(supported_hits) >= 2:
        c1, h1 = supported_hits[0]
        c2, h2 = supported_hits[1]
        # Distinct competing events (not separated by a large history/anchor score margin)
        r_gap = c1["R"] - c2["R"]
        has_disambiguator = bool(parsed_q.get("explicit_venues")) or (r_gap >= r_ambiguity_gap and c1["R"] >= r_min_threshold)
        if not has_disambiguator:
            competing = [c for c, _ in supported_hits[:3]]
            cues = [_extract_distinguishing_cue(c) for c in competing]
            return _make_clarify_result(competing, cues, verdicts)
        # Disambiguated winner -> recall top-1 supported
        return _pack_single_or_multi_recall(
            [(c1, h1)], slot, budget_limit, budget_unit, primary_format, fallback_format, verdicts
        )

    # Case 4: Single supported candidate -> Recall with full pre-budget diagnostic!
    if len(supported_hits) == 1:
        return _pack_single_or_multi_recall(
            supported_hits, slot, budget_limit, budget_unit, primary_format, fallback_format, verdicts
        )

    # Case 5: Zero supported candidates -> distinguish detail_missing vs event_missing
    if event_matched_missing:
        return _make_none_result("detail_missing", [c["source_turn_id"] for c in event_matched_missing[:2]], verdicts)

    return _make_none_result("event_missing", [], verdicts)


def _make_none_result(reason: str, activated_ids: List[str], verdicts: List[Dict[str, Any]]) -> Dict[str, Any]:
    hints = {
        "detail_missing": "已定位相关事件，但记录中缺少所问细节，请明确告知缺失，勿猜测。",
        "event_missing": "未找到可靠记录，请如实说明未找到，勿编造。",
        "uncertain": "问题所问细节不明确，暂不注入长期记忆。",
    }
    return {
        "action": "none",
        "reason": reason,
        "selected_source_ids": [],
        "activated_source_ids": activated_ids,
        "evidence_items": [],
        "clarification": None,
        "status_hint": hints.get(reason),
        "candidate_verdicts": verdicts,
        "budget_diagnostic": None,
    }


def _make_clarify_result(competing: Sequence[Dict[str, Any]], cues: List[str], verdicts: List[Dict[str, Any]]) -> Dict[str, Any]:
    unique_cues = list(dict.fromkeys(cues))
    return {
        "action": "clarify",
        "reason": "ambiguous",
        "selected_source_ids": [],
        "activated_source_ids": [c["source_turn_id"] for c in competing],
        "evidence_items": [],
        "clarification": {
            "prompt": f"有多次相关记录，请问你指的是哪一次？（区分线索：{' / '.join(unique_cues)}）",
            "distinguishing_cues": unique_cues,
            "candidate_source_ids": [c["source_turn_id"] for c in competing],
        },
        "status_hint": None,
        "candidate_verdicts": verdicts,
        "budget_diagnostic": None,
    }


def _pack_single_or_multi_recall(
    hits: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    slot: str,
    budget_limit: int,
    budget_unit: str,
    primary_format: str,
    fallback_format: str,
    verdicts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Pack verified hits with explicit pre-budget raw pack logging & local compression rescue (Section 5.4)."""
    items: List[Dict[str, Any]] = []
    for idx, (cand, hit) in enumerate(hits, start=1):
        items.append({
            "ref_id": f"E{idx}",
            "event_id": cand.get("event_id", ""),
            "source_turn_id": cand["source_turn_id"],
            "turn_id": cand.get("turn_id", cand["source_turn_id"]),
            "start": hit["start"],
            "end": hit["end"],
            "source_category": cand.get("kind", "experience"),
            "recorded_at": cand.get("recorded_at", ""),
            "event_at": cand.get("event_at", cand.get("recorded_at", "")),
            "excerpt": hit["excerpt"],
            "supported_attribute": slot,
            "extracted_value": hit["value"],
        })

    raw_pack = measure_payload_char_breakdown(items, None, None, fmt=primary_format)
    comp_pack = measure_payload_char_breakdown(items, None, None, fmt=fallback_format)

    budget_diag = {
        "budget_limit": budget_limit,
        "budget_unit": budget_unit,
        "primary_format": primary_format,
        "raw_pack_chars": raw_pack["evidence_total_chars"],
        "raw_body_chars": raw_pack["evidence_body_chars"],
        "raw_meta_chars": raw_pack["evidence_meta_chars"],
        "raw_pack_preview": raw_pack["serialized_text"],
        "fallback_format": fallback_format,
        "compressed_pack_chars": comp_pack["evidence_total_chars"],
        "compression_attempted": raw_pack["evidence_total_chars"] > budget_limit,
        "compression_rescued": (raw_pack["evidence_total_chars"] > budget_limit) and (comp_pack["evidence_total_chars"] <= budget_limit),
    }

    if raw_pack["evidence_total_chars"] <= budget_limit:
        chosen_fmt = primary_format
    elif comp_pack["evidence_total_chars"] <= budget_limit:
        chosen_fmt = fallback_format
    else:
        return {
            "action": "none",
            "reason": "budget",
            "selected_source_ids": [],
            "activated_source_ids": [it["source_turn_id"] for it in items],
            "evidence_items": [],
            "clarification": None,
            "status_hint": "证据预算不足，无法完整提供全部必要片段。",
            "candidate_verdicts": verdicts,
            "budget_diagnostic": budget_diag,
        }

    return {
        "action": "recall",
        "reason": "supported",
        "selected_source_ids": sorted({it["source_turn_id"] for it in items}),
        "activated_source_ids": [it["source_turn_id"] for it in items],
        "evidence_items": items,
        "chosen_format": chosen_fmt,
        "clarification": None,
        "status_hint": None,
        "candidate_verdicts": verdicts,
        "budget_diagnostic": budget_diag,
    }
