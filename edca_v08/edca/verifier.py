"""Intent classification, slot parsing, bi-temporal resolution, and E(q, e) fact verification."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import EDCAConfig
from .ingest import extract_facts_from_text
from .models import EventRecord, FactRecord, SourceSpan
from .storage import MemoryStore, iso_compare_lt, iso_compare_lte, parse_iso_dt


_GREETINGS = frozenset({"你好", "您好", "嗨", "哈喽", "早安", "晚安", "谢谢", "再见", "好的", "嗯", "ok", "hi", "hello"})


def parse_target_attribute(query: str) -> Tuple[Optional[str], Optional[str]]:
    if re.search(r"(跟谁一起|和谁去的|和谁一起|跟谁去的|陪谁)", query):
        return ("companion", "person")
    if re.search(r"(实付多少|付了多少|花了多少|多少钱)", query) and not re.search(r"(少找|原价|标价|单价)", query):
        return ("paid", "元")
    if re.search(r"少找.{0,4}(?:多少|几)", query):
        return ("change_shortfall", "元")
    if re.search(r"(?:原价|标价|单价).{0,4}(?:多少|几)", query):
        return ("original_price", "元")
    if re.search(r"(?:吃过什么|吃了什么)", query):
        return ("food", "food")
    if re.search(r"(?:为了说明什么|解释过什么|讨论了什么|解释什么)", query):
        return ("discussion_purpose", "text")
    if re.search(r"(?:用的什么盘子|什么盘子|用了什么器皿|画面里用了什么)", query):
        return ("prop", "object")
    if re.search(r"(?:我怎么办的|怎么处理的|怎么办的)", query):
        return ("remedy", "action")
    if re.search(r"(?:有几条鱼|几条鱼|装了几条鱼)", query):
        return ("fish_count", "条")
    if re.search(r"(?:叫什么|取名|名字是什么)", query):
        return ("name", "name")
    if re.search(r"(?:内存多大|内存是多少|多大内存|多少内存)", query):
        return ("ram", "GB")
    if re.search(r"(?:硬盘容量是多少|硬盘多大|硬盘是多少|固态多大)", query):
        return ("storage", "TB/GB")
    if re.search(r"(?:开口叫了几声|叫了几声|叫了多少声|几声你好)", query):
        return ("utterance_event", "声")
    if re.search(r"(?:通常走哪|一般走哪|平时走哪)", query):
        return ("route", "route")
    if re.search(r"(?:哪次.{0,8}没走|哪次例外|走了哪儿)", query):
        return ("route_exception", "route")
    if re.search(r"(?:写了什么指令|测试文本里写了什么|引用那一句)", query):
        return ("quoted_text", "quote")
    return (None, None)


def parse_temporal_scope(query: str, query_date: str, tz_offset: str = "+08:00") -> Dict[str, Any]:
    m_date = re.search(r"(?:(20\d{2})年)?(\d{1,2})月(\d{1,2})[日号]", query)
    if m_date:
        base_dt = parse_iso_dt(query_date)
        y = int(m_date.group(1)) if m_date.group(1) else base_dt.year
        mo, d = int(m_date.group(2)), int(m_date.group(3))
        target_end = f"{y:04d}-{mo:02d}-{d:02d}T23:59:59{tz_offset}"
        if re.search(r"(当时已知|当时知道|那时你知道|截止当时)", query):
            return {"mode": "historical_known_then", "target_date": target_end}
        return {"mode": "retrospective_known_now", "target_date": target_end}
    return {"mode": "current", "target_date": query_date}


def check_recent_sufficient(query: str, history_turns: Sequence[str], target_attr: Optional[str]) -> Tuple[bool, Optional[str]]:
    if not history_turns or not re.search(r"(我刚才说|刚才说|刚刚说|上一句说|刚才提到)", query):
        return (False, None)
    recent_text = " ".join(history_turns[-3:])
    if target_attr == "name":
        m = re.search("(?:取名为|命名为|叫)[\u201c\"\u300c]?([\u4e00-\u9fffA-Za-z0-9]{2,10})[\u201d\"\u300d]?", recent_text)
        if m:
            return (True, m.group(1))
    q_clean = re.sub(r"(我刚才说|刚才说|叫什么|是什么|多少|什么|[？?。，,])", "", query).strip()
    if q_clean and q_clean in recent_text:
        return (True, recent_text)
    return (False, None)


def _is_general_knowledge_question(q: str) -> bool:
    if re.search(r"(我|咱们|我们|那次|那回|那顿|上次|我的|按记录|记录的)", q):
        return False
    return bool(re.search(r"(一般生活在|生活在哪些|是什么动物|是什么植物|的原理|怎么定义|属于什么|海拔多少|首都是哪|有哪些海域|一般分布)", q))


def classify_intent(query: str, history_turns: Sequence[str], is_pending_followup: bool = False) -> Dict[str, Any]:
    q = query.strip()
    target_attr, expected_unit = parse_target_attribute(q)

    if is_pending_followup:
        if _is_general_knowledge_question(q):
            return {"intent_type": "general_knowledge", "needs_memory": False, "target_attr": None, "expected_unit": None, "is_aggregate": False, "clears_pending": True}
        return {"intent_type": "clarification_reply", "needs_memory": True, "target_attr": target_attr, "expected_unit": expected_unit, "is_aggregate": False, "clears_pending": False}

    if q.lower() in _GREETINGS:
        return {"intent_type": "greeting", "needs_memory": False, "target_attr": None, "expected_unit": None, "is_aggregate": False, "clears_pending": False}

    has_question = ("?" in q) or ("\uff1f" in q) or bool(re.search(r"(什么|哪|谁|几|多少|怎么|吗|多大|是否)", q))
    has_personal_cue = bool(re.search(r"(我|咱们|我们|那次|那回|那顿|上次|之前|按记录|记录的|刚才)", q))
    if not has_question and not has_personal_cue and target_attr is None and len(q) <= 12:
        return {"intent_type": "bare_topic", "needs_memory": False, "target_attr": None, "expected_unit": None, "is_aggregate": False, "clears_pending": False}

    if _is_general_knowledge_question(q) and not has_personal_cue:
        return {"intent_type": "general_knowledge", "needs_memory": False, "target_attr": None, "expected_unit": None, "is_aggregate": False, "clears_pending": True}

    recent_ok, recent_ans = check_recent_sufficient(q, history_turns, target_attr)
    if recent_ok:
        return {"intent_type": "recent_sufficient", "needs_memory": False, "target_attr": target_attr, "expected_unit": expected_unit, "recent_answer": recent_ans, "is_aggregate": False, "clears_pending": False}

    if target_attr == "utterance_event" or re.search(r"(总共|一共|实际.{0,6}几声|记录.{0,6}几次|哪几次)", q):
        return {"intent_type": "aggregate_count", "needs_memory": True, "target_attr": target_attr or "utterance_event", "expected_unit": expected_unit or "次", "is_aggregate": True, "clears_pending": False}
    if target_attr == "route" and re.search(r"(通常|一般|平时|大多)", q):
        return {"intent_type": "aggregate_impression", "needs_memory": True, "target_attr": "route", "expected_unit": "route", "is_aggregate": True, "clears_pending": False}
    if target_attr == "route_exception" or re.search(r"(哪次.{0,8}没走|哪次例外|有没有例外)", q):
        return {"intent_type": "aggregate_exception", "needs_memory": True, "target_attr": "route_exception", "expected_unit": "route", "is_aggregate": True, "clears_pending": False}

    if target_attr is not None or has_personal_cue:
        return {"intent_type": "single_fact_recall" if target_attr is not None else "unknown", "needs_memory": True, "target_attr": target_attr, "expected_unit": expected_unit, "is_aggregate": False, "clears_pending": False}

    return {"intent_type": "unknown", "needs_memory": True, "target_attr": None, "expected_unit": None, "is_aggregate": False, "clears_pending": False}


def verify_event_supports_attribute(
    event: EventRecord, target_attr: Optional[str], expected_unit: Optional[str],
    temporal_scope: Dict[str, Any], store: MemoryStore, cfg: EDCAConfig,
    owner_id: str, allowed_spaces: Sequence[str], as_of: str, allow_assistant: bool = False,
) -> Dict[str, Any]:
    conditions: Dict[str, Any] = {"source_valid": 1, "attribute_present": "?", "unit_compatible": "?", "temporal_valid": 1, "modality_valid": 1}

    if not allow_assistant and event.actor == "assistant":
        conditions["source_valid"] = 0
        return {"supported": False, "conditions": conditions, "reason": "assistant_unconfirmed"}
    if target_attr is None:
        return {"supported": False, "conditions": conditions, "reason": "uncertain"}

    if not cfg.decision.enable_detail_verification:
        span = event.source_spans[0] if event.source_spans else SourceSpan("", 0, len(event.body), event.body)
        return {"supported": True, "conditions": {"bypassed": True}, "value": event.body, "unit": expected_unit, "spans": [span], "matched_via": "verification_disabled_ablation"}

    allowed_modalities = {"actual"}
    if target_attr == "discussion_purpose":
        allowed_modalities.add("example")
    elif target_attr == "quoted_text":
        allowed_modalities.add("quoted")

    facts = store.list_facts(owner_id, allowed_spaces, as_of=as_of, event_id=event.event_id)
    matched_facts = [f for f in facts if f.predicate == target_attr and f.modality in allowed_modalities]

    t_mode = temporal_scope.get("mode", "current")
    t_date = temporal_scope.get("target_date", as_of)
    knowledge_cutoff = t_date if t_mode == "historical_known_then" else as_of
    if not iso_compare_lte(event.recorded_at, knowledge_cutoff):
        return {"supported": False, "conditions": {**conditions, "temporal_valid": 0}, "reason": "not_known_at_cutoff"}

    valid_facts: List[FactRecord] = []
    for f in matched_facts:
        if t_mode == "historical_known_then":
            if not iso_compare_lte(f.recorded_at, t_date):
                continue
        elif not iso_compare_lte(f.recorded_at, as_of):
            continue
        if f.valid_from is not None and not iso_compare_lte(f.valid_from, t_date):
            continue
        if f.valid_to is not None and not iso_compare_lt(t_date, f.valid_to):
            cutoff = t_date if t_mode == "historical_known_then" else as_of
            if any(af.supersedes == f.fact_id for af in store.list_facts(owner_id, allowed_spaces, as_of=cutoff)):
                continue
        valid_facts.append(f)

    if valid_facts:
        chosen = valid_facts[-1]
        conditions.update({"attribute_present": 1, "unit_compatible": 1})
        return {"supported": True, "conditions": conditions, "value": chosen.value, "unit": chosen.unit, "spans": chosen.source_spans or event.source_spans, "matched_via": "structured_fact"}

    # Raw-text fallback (never borrows from another event!)
    raw_texts: List[Tuple[str, str]] = []
    for sp in event.source_spans:
        t = store.get_turn(sp.turn_id, owner_id, allowed_spaces, as_of=knowledge_cutoff)
        if t is not None and t.text:
            raw_texts.append((t.turn_id, t.text))
            for adj in store.get_adjacent_turns(t.turn_id, owner_id, t.space, as_of=as_of):
                if any(e.event_id == event.event_id and any(asp.turn_id == adj.turn_id for asp in e.source_spans) for e in store.list_events(owner_id, allowed_spaces, as_of=as_of)):
                    raw_texts.append((adj.turn_id, adj.text))

    for tid, full_text in raw_texts:
        re_facts, _ = extract_facts_from_text(
            tid, event.event_id, owner_id, event.space, full_text, event.recorded_at, event.kind,
            "quoted" if event.kind == "test" else ("example" if event.kind == "discussion" else "actual"),
            cfg.timezone_offset,
        )
        for rf in re_facts:
            if rf.predicate == target_attr and rf.modality in allowed_modalities:
                conditions.update({"attribute_present": 1, "unit_compatible": 1})
                return {"supported": True, "conditions": conditions, "value": rf.value, "unit": rf.unit, "spans": rf.source_spans, "matched_via": "raw_text_fallback"}

    return {"supported": False, "conditions": conditions, "reason": "detail_missing"}
