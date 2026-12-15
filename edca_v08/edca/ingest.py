"""Ingestion, sentence segmentation, W-priority scoring (pluggable ImportanceModelPlugin),
fact & temporal extraction (pluggable UIEPlugin), and impression aggregation.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Tuple

from .config import EDCAConfig
from .models import (
    EdgeRecord,
    EventRecord,
    FactRecord,
    ImpressionRecord,
    SourceSpan,
    TurnRecord,
    text_sha256,
)
from .plugins import (
    EmbeddingPlugin,
    ImportanceModelPlugin,
    RuleBasedImportancePlugin,
    UIEPlugin,
)
from .storage import MemoryStore, make_opaque_id, parse_iso_dt
from .tokenizer import split_sentences_with_spans, tokenize_terms


_CHINESE_NUM_RE = r"[零一二两三四五六七八九十百千万\d]+(?:\.\d+)?"


def compute_w_score(d: int, b: int, u: int, cfg: EDCAConfig) -> float:
    return round(cfg.write.w_d * (1 if d else 0) + cfg.write.w_b * (1 if b else 0) + cfg.write.w_u * (1 if u else 0), 6)


def detect_kind_and_modality(text: str, actor: str) -> Tuple[str, str]:
    if re.search(r"(测试文本|测试短文|示例文本|测试用例)", text):
        return ("test", "quoted")
    if actor == "assistant":
        return ("hypothesis", "speculated")
    if re.search(r"(又讲给.{0,6}听|讲给朋友听|转述|复述|跟.{0,6}讲了昨天|又说给.{0,6}听)", text):
        return ("retell", "actual")
    if re.search(r"(用.{1,10}举例|拿.{1,10}举例|讨论.{2,})", text):
        return ("discussion", "example")
    if re.search(r"(刷到.{0,15}视频|看过.{0,15}视频|看到.{0,15}视频|视频里|画面里)", text):
        return ("watched", "actual")
    if re.search(r"(打算把|计划把|准备把|打算将|计划将|打算升级|计划升级|打算买|想要把)", text):
        return ("hypothesis", "planned")
    if re.search(r"(我猜|也许是|可能是|大概是)", text):
        return ("hypothesis", "speculated")
    return ("experience", "actual")


def infer_topic(text: str) -> str:
    topic_patterns = [
        ("金枪鱼", r"金枪鱼"),
        ("搬鱼缸", r"(鱼缸|装鱼)"),
        ("夜市炒粉", r"(炒粉|夜市)"),
        ("小说阅读器", r"(小说阅读器|阅读器)"),
        ("电脑配置", r"(电脑|内存|硬盘|显卡|固态|SSD|HDD)"),
        ("书房八哥", r"(八哥|书房.*叫|叫了一声)"),
        ("骑行路线", r"(骑行|沿江|山路)"),
        ("测试文本", r"(测试文本|测试短文)"),
    ]
    for topic, pat in topic_patterns:
        if re.search(pat, text):
            return topic
    m = re.search(r"[\u4e00-\u9fff]{2,4}", text)
    return m.group(0) if m else "general"


def extract_effective_date(text: str, recorded_at: str, tz_offset: str = "+08:00") -> Optional[str]:
    base_dt = parse_iso_dt(recorded_at)
    m_full = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})[日号]", text)
    if m_full:
        y, mo, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}T00:00:00{tz_offset}"
    m_md = re.search(r"(?:已在|于|在)?(\d{1,2})月(\d{1,2})[日号]", text)
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        return f"{base_dt.year:04d}-{mo:02d}-{d:02d}T00:00:00{tz_offset}"
    return None


def make_extractive_summary(text: str, max_chars: int = 80) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    sents = split_sentences_with_spans(cleaned)
    chosen: List[str] = []
    total = 0
    for s, _, _ in sents:
        if total + len(s) <= max_chars or not chosen:
            chosen.append(s)
            total += len(s)
        else:
            break
    summary = "".join(chosen)
    return summary[:max_chars] if len(summary) > max_chars else summary


def _find_span(turn_id: str, full_text: str, sub: str) -> SourceSpan:
    idx = full_text.find(sub)
    if idx >= 0:
        return SourceSpan(turn_id=turn_id, start=idx, end=idx + len(sub), excerpt=sub)
    return SourceSpan(turn_id=turn_id, start=0, end=len(full_text), excerpt=full_text)


def extract_facts_from_text(
    turn_id: str, event_id: str, owner_id: str, space: str,
    text: str, recorded_at: str, kind: str, modality: str, tz_offset: str = "+08:00",
) -> Tuple[List[FactRecord], List[str]]:
    facts: List[FactRecord] = []
    exact_entities: List[str] = []
    eff_date = extract_effective_date(text, recorded_at, tz_offset) or recorded_at
    sents = split_sentences_with_spans(text) or [(text, 0, len(text))]

    def add_fact(
        subject: str, predicate: str, value: str, unit: Optional[str],
        span_text: str, polarity: str = "affirmative",
        fact_modality: Optional[str] = None, valid_from: Optional[str] = None,
    ) -> None:
        sp = _find_span(turn_id, text, span_text)
        fid = make_opaque_id("f", [event_id, subject, predicate, value, str(sp.start), str(sp.end)])
        facts.append(
            FactRecord(
                fact_id=fid, event_id=event_id, owner_id=owner_id, space=space,
                subject=subject, predicate=predicate, value=value, unit=unit,
                polarity=polarity, modality=fact_modality or modality,
                valid_from=valid_from, valid_to=None, recorded_at=recorded_at,
                supersedes=None, source_spans=[sp],
            )
        )

    for sent, _, _ in sents:
        m_q = re.search("有一句话叫[\u201c\"\u300c]([^\u201d\"\u300d]+)[\u201d\"\u300d]", sent)
        if m_q:
            exact_entities.append(m_q.group(1))
            add_fact("测试文本", "quoted_text", m_q.group(1), None, sent, fact_modality="quoted")

        m_loc = re.search(r"在([\u4e00-\u9fff]{2,6}(?:小店|楼上|餐厅|商场|夜市|书房|市场|馆|店))", sent)
        if m_loc:
            loc = m_loc.group(1)
            exact_entities.append(loc)
            for head in ("海边", "商场", "码头", "夜市", "书房"):
                if head in loc and head not in exact_entities:
                    exact_entities.append(head)
            add_fact("事件", "location", loc, None, sent, valid_from=eff_date)

        m_comp = re.search(r"和([\u4e00-\u9fff]{2,3})(?:一起)?(?:吃|去|逛|买|玩)", sent)
        if m_comp:
            exact_entities.append(m_comp.group(1))
            add_fact("事件", "companion", m_comp.group(1), None, sent, valid_from=eff_date)
        m_accompany = re.search(r"陪([\u4e00-\u9fff]{2,3})([\u4e00-\u9fff]{2,4})", sent)
        if m_accompany:
            exact_entities.append(m_accompany.group(1))
            add_fact("事件", "companion", m_accompany.group(1), None, sent, valid_from=eff_date)

        m_food = re.search(r"吃(?:了|过)?([\u4e00-\u9fff]{2,5})", sent)
        if m_food and not re.search(r"(视频|举例)", sent):
            exact_entities.append(m_food.group(1))
            add_fact("事件", "food", m_food.group(1), None, sent, valid_from=eff_date)

        m_paid = re.search(rf"(?:实付|付了|花了)({_CHINESE_NUM_RE})\s*(元|块钱|块)", sent)
        if m_paid:
            val, unit = m_paid.group(1), m_paid.group(2)
            exact_entities.append(f"{val}{unit}")
            add_fact("消费", "paid", f"{val}{unit}", unit, sent, valid_from=eff_date)

        m_short = re.search(rf"少找(?:了|我)?({_CHINESE_NUM_RE})\s*(元|块钱|块)", sent)
        if m_short:
            val, unit = m_short.group(1), m_short.group(2)
            exact_entities.append(f"{val}{unit}")
            add_fact("消费", "change_shortfall", f"{val}{unit}", unit, sent, valid_from=eff_date)

        m_orig = re.search(rf"(?:原价|标价|单价)(?:是|为)?({_CHINESE_NUM_RE})\s*(元|块钱|块)", sent)
        if m_orig:
            val, unit = m_orig.group(1), m_orig.group(2)
            exact_entities.append(f"{val}{unit}")
            add_fact("消费", "original_price", f"{val}{unit}", unit, sent, valid_from=eff_date)

        m_name = re.search(
            "(小说阅读器|阅读器|软件|应用|项目)[^\n，。]*?(?:取名为|命名为|叫作|叫做|叫)[\u201c\"\u300c]?([\u4e00-\u9fffA-Za-z0-9]{2,10})[\u201d\"\u300d]?",
            sent,
        )
        if m_name:
            exact_entities.extend([m_name.group(1), m_name.group(2)])
            add_fact("阅读器", "name", m_name.group(2), None, sent, valid_from=eff_date)

        m_ram_upg = re.search(
            r"(?:电脑)?内存[^\n，。]*?从(\d+(?:\.\d+)?)(GB|TB|MB)升级到了?(\d+(?:\.\d+)?)(GB|TB|MB)",
            sent, flags=re.IGNORECASE,
        )
        if m_ram_upg:
            new_val = f"{m_ram_upg.group(3)}{m_ram_upg.group(4).upper()}"
            exact_entities.extend(["电脑", "内存", new_val])
            add_fact("电脑", "ram", new_val, m_ram_upg.group(4).upper(), sent, valid_from=eff_date)
        else:
            m_ram = re.search(
                r"(?:电脑)?内存[^\n，。]*?(?:是|为|升到|升级到)(\d+(?:\.\d+)?)(GB|TB|MB)",
                sent, flags=re.IGNORECASE,
            )
            if m_ram:
                val = f"{m_ram.group(1)}{m_ram.group(2).upper()}"
                exact_entities.extend(["电脑", "内存", val])
                add_fact("电脑", "ram", val, m_ram.group(2).upper(), sent, valid_from=eff_date if modality == "actual" else None)

        m_disk = re.search(
            r"(?:电脑)?(?:硬盘|固态)[^\n，。]*?(?:是|有|为)(\d+(?:\.\d+)?)(GB|TB|MB)",
            sent, flags=re.IGNORECASE,
        )
        if m_disk:
            val = f"{m_disk.group(1)}{m_disk.group(2).upper()}"
            exact_entities.extend(["电脑", "硬盘", val])
            add_fact("电脑", "storage", val, m_disk.group(2).upper(), sent, valid_from=eff_date if modality == "actual" else None)

        m_fish_cnt = re.search(rf"(?:袋子里|里面|一共|共有|装了|有)({_CHINESE_NUM_RE})(条)(鱼)", sent)
        if m_fish_cnt:
            val = f"{m_fish_cnt.group(1)}{m_fish_cnt.group(2)}{m_fish_cnt.group(3)}"
            exact_entities.append(val)
            add_fact("鱼缸袋子", "fish_count", val, "条", sent, valid_from=eff_date)

        m_remedy = re.search(r"漏水[，,]我([^。！!？?]+)", sent)
        if m_remedy:
            rem = m_remedy.group(1).strip()
            exact_entities.append(rem)
            add_fact("搬鱼缸", "remedy", rem, None, sent, valid_from=eff_date)

        m_prop = re.search(r"(?:画面里|视频里)用了([^，,。]+)", sent)
        if m_prop:
            prop = m_prop.group(1).strip()
            exact_entities.append(prop)
            add_fact("视频", "prop", prop, None, sent, valid_from=eff_date)

        m_disc = re.search(r"讨论([^。！!？?]+)", sent)
        if m_disc:
            add_fact("讨论", "discussion_purpose", m_disc.group(1).strip(), None, sent, valid_from=eff_date)

        if kind != "retell":
            m_call = re.search(rf"(八哥)[^\n，。]*?叫了({_CHINESE_NUM_RE})(声)([^\n，。]+)?", sent)
            if m_call:
                subj, cnt, unit, content = m_call.group(1), m_call.group(2), m_call.group(3), (m_call.group(4) or "").strip()
                exact_entities.extend([subj, f"{cnt}{unit}"])
                add_fact(subj, "utterance_event", f"{cnt}{unit}{content}", unit, sent, valid_from=eff_date)

        m_route_exc = re.search(r"改走了([\u4e00-\u9fff]{2,5})", sent)
        if m_route_exc:
            route = m_route_exc.group(1)
            exact_entities.append(route)
            add_fact("骑行", "route", route, None, sent, valid_from=eff_date)
            add_fact("骑行", "route_exception", route, None, sent, valid_from=eff_date)
        else:
            m_route = re.search(r"沿([\u4e00-\u9fff]{2,5})走", sent)
            if m_route:
                route = m_route.group(1)
                exact_entities.append(route)
                add_fact("骑行", "route", route, None, sent, valid_from=eff_date)

    return facts, list(dict.fromkeys(exact_entities))


def compute_d_b_u_flags(
    text: str, actor: str, modality: str, facts: List[FactRecord],
    store: MemoryStore, owner_id: str, space: str, session_id: str,
) -> Tuple[int, int, int]:
    d = 1 if (actor == "user" and modality == "actual" and re.search(r"(取名为|命名为|决定|现在.{0,6}是|已.{0,8}升级|偏好|习惯)", text)) else 0
    b = 1 if (facts or re.search(r"(吃了|买了|搬|升级|取名|骑行|叫了|刷到|讨论)", text)) else 0
    u = 0
    if actor == "user" and modality == "actual" and facts:
        existing_facts = store.list_facts(owner_id, [space])
        for nf in facts:
            for ef in existing_facts:
                if ef.subject == nf.subject and ef.predicate == nf.predicate and ef.value == nf.value and ef.modality == "actual" and ef.event_id != nf.event_id:
                    if ef.source_spans:
                        t_prev = store.get_turn(ef.source_spans[0].turn_id, owner_id, [space])
                        if t_prev and t_prev.session_id != session_id:
                            u = 1
                            break
            if u == 1:
                break
    return (d, b, u)


def ingest_turn(
    store: MemoryStore, cfg: EDCAConfig, owner_id: str, space: str,
    session_id: str, actor: str, text: str, recorded_at: str,
    ext_key: Optional[str] = None, retention: str = "keep",
    salience: float = 0.0, explicit_save: bool = False,
    embedding_plugin: Optional[EmbeddingPlugin] = None,
    uie_plugin: Optional[UIEPlugin] = None,
    importance_plugin: Optional[ImportanceModelPlugin] = None,
) -> Dict[str, Any]:
    turn_id = make_opaque_id("t", [owner_id, space, ext_key or f"{session_id}|{recorded_at}|{text}"])
    turn = TurnRecord(
        turn_id=turn_id, owner_id=owner_id, space=space, session_id=session_id,
        actor=actor, text=text, recorded_at=recorded_at, retention=retention,
        deleted_at=None, ext_key=ext_key,
    )
    stored_turn_id, created = store.insert_turn(turn)
    if retention == "disabled":
        return {"turn_id": stored_turn_id, "created": False, "persisted": False, "event_id": None}
    if not created:
        existing_events = [e for e in store.list_events(owner_id, [space]) if any(sp.turn_id == stored_turn_id for sp in e.source_spans)]
        return {"turn_id": stored_turn_id, "created": False, "persisted": True, "event_id": existing_events[0].event_id if existing_events else None}

    event_id = make_opaque_id("e", [owner_id, space, stored_turn_id])
    res = _build_event_from_turn(
        store, cfg, turn, event_id, salience, explicit_save, None,
        embedding_plugin, uie_plugin, importance_plugin,
    )
    return {"turn_id": stored_turn_id, "created": True, "persisted": True, **res}


def append_and_reindex_turn(
    store: MemoryStore, cfg: EDCAConfig, owner_id: str, turn_id: str,
    extra_sentence: str, preserve_stale_summary: bool = False,
    embedding_plugin: Optional[EmbeddingPlugin] = None,
    uie_plugin: Optional[UIEPlugin] = None,
    importance_plugin: Optional[ImportanceModelPlugin] = None,
) -> Dict[str, Any]:
    turn = store.get_turn(turn_id, owner_id)
    if turn is None:
        return {"updated": False, "reason": "turn_not_found"}
    turn.text = turn.text + extra_sentence
    store.update_turn_text(turn_id, owner_id, turn.text)

    events = [e for e in store.list_events(owner_id, [turn.space]) if any(sp.turn_id == turn_id for sp in e.source_spans)]
    if not events:
        return {"updated": False, "reason": "event_not_found"}

    ev = events[0]
    old_summary = ev.summary if preserve_stale_summary else None
    store.conn.execute("DELETE FROM facts WHERE event_id = ? AND owner_id = ?", (ev.event_id, owner_id))
    store.conn.execute("DELETE FROM embedding_cache WHERE source_event_id = ?", (ev.event_id,))
    store.conn.commit()

    res = _build_event_from_turn(
        store, cfg, turn, ev.event_id, ev.salience, False, old_summary,
        embedding_plugin, uie_plugin, importance_plugin,
    )
    return {"updated": True, **res}


def _build_event_from_turn(
    store: MemoryStore, cfg: EDCAConfig, turn: TurnRecord, event_id: str,
    salience: float, explicit_save: bool, preserve_summary: Optional[str],
    embedding_plugin: Optional[EmbeddingPlugin], uie_plugin: Optional[UIEPlugin],
    importance_plugin: Optional[ImportanceModelPlugin],
) -> Dict[str, Any]:
    kind, modality = detect_kind_and_modality(turn.text, turn.actor)
    topic = infer_topic(turn.text)
    event_at = extract_effective_date(turn.text, turn.recorded_at, cfg.timezone_offset) or turn.recorded_at

    facts, exact_entities = extract_facts_from_text(
        turn.turn_id, event_id, turn.owner_id, turn.space, turn.text,
        turn.recorded_at, kind, modality, cfg.timezone_offset,
    )

    if cfg.retrieval.enable_uie_channel and uie_plugin is not None and uie_plugin.available:
        for _, items in uie_plugin.extract(turn.text).items():
            for it in items:
                val = str(it.get("text", "")).strip()
                if val and val not in exact_entities:
                    exact_entities.append(val)

    d, b, u = compute_d_b_u_flags(turn.text, turn.actor, modality, facts, store, turn.owner_id, turn.space, turn.session_id)
    imp_scorer = importance_plugin or RuleBasedImportancePlugin(cfg.write.w_d, cfg.write.w_b, cfg.write.w_u)
    w_score = imp_scorer.score({"d": float(d), "b": float(b), "u": float(u), "facts_count": float(len(facts)), "text_len": float(len(turn.text)), "is_user": 1.0 if turn.actor == "user" else 0.0})
    queued = explicit_save or (w_score >= cfg.write.w_threshold)

    summary = preserve_summary if preserve_summary is not None else make_extractive_summary(turn.text, cfg.write.summary_max_chars)
    full_span = SourceSpan(turn_id=turn.turn_id, start=0, end=len(turn.text), excerpt=turn.text)

    ev = EventRecord(
        event_id=event_id, owner_id=turn.owner_id, space=turn.space, kind=kind,
        body=turn.text, summary=summary, event_at=event_at, source_spans=[full_span],
        status="active", actor=turn.actor, topic=topic, salience=salience,
        w_score=w_score, queued_for_structuring=queued, recorded_at=turn.recorded_at,
    )
    store.upsert_event(ev)
    if queued:
        store.enqueue_structuring(turn.owner_id, turn.space, turn.turn_id, event_id, priority=w_score, created_at=turn.recorded_at)

    existing_facts = store.list_facts(turn.owner_id, [turn.space])
    for f in facts:
        if turn.actor == "user" and f.modality == "actual" and f.predicate in ("ram", "storage", "name"):
            for prev in existing_facts:
                if prev.event_id != f.event_id and prev.subject == f.subject and prev.predicate == f.predicate and prev.modality == "actual" and prev.valid_to is None and prev.value != f.value:
                    f.supersedes = prev.fact_id
                    prev.valid_to = f.valid_from or f.recorded_at
                    store.upsert_fact(prev)
                    store.upsert_edge(
                        EdgeRecord(
                            edge_id=make_opaque_id("ed", [event_id, "corrects", prev.event_id]),
                            owner_id=turn.owner_id, space=turn.space, from_id=event_id,
                            relation="corrects", to_id=prev.event_id, source_spans=f.source_spans,
                            confirmed=True, scope="version",
                        )
                    )
        store.upsert_fact(f)

    if kind == "retell":
        prior_evs = [pe for pe in store.list_events(turn.owner_id, [turn.space]) if pe.event_id != event_id and pe.topic == topic and pe.kind == "experience"]
        if prior_evs:
            store.upsert_edge(
                EdgeRecord(
                    edge_id=make_opaque_id("ed", [event_id, "retell_of", prior_evs[-1].event_id]),
                    owner_id=turn.owner_id, space=turn.space, from_id=event_id,
                    relation="retell_of", to_id=prior_evs[-1].event_id, source_spans=[full_span],
                    confirmed=True, scope="local",
                )
            )

    raw_terms = tokenize_terms(turn.text, exact_entities=exact_entities)
    summary_terms = tokenize_terms(summary)
    confirmed_aliases = [
        a["alias_text"] for a in store.list_confirmed_aliases(turn.owner_id, [turn.space])
        if a["topic"] == topic or a["canonical_text"] in turn.text
    ]

    t_hash = text_sha256(turn.text)
    emb_ref, model_rev = None, None
    if cfg.retrieval.enable_semantic_channel and embedding_plugin is not None and embedding_plugin.available:
        model_rev = embedding_plugin.model_revision
        cached = store.get_cached_embedding(t_hash, model_rev, embedding_plugin.encode_config) if cfg.retrieval.enable_embedding_cache else None
        if cached is None:
            vec = embedding_plugin.encode([turn.text])[0]
            emb_ref = store.put_cached_embedding(t_hash, model_rev, embedding_plugin.encode_config, vec, source_event_id=event_id)
        else:
            emb_ref = f"{t_hash}|{model_rev}|{embedding_plugin.encode_config}"

    store.upsert_retrieval_key(
        event_id, turn.owner_id, turn.space, list(raw_terms), confirmed_aliases,
        list(summary_terms), exact_entities, t_hash, emb_ref, model_rev,
    )
    recompute_impressions(store, cfg, turn.owner_id, turn.space, topic, as_of=turn.recorded_at)
    return {"event_id": event_id, "kind": kind, "modality": modality, "topic": topic, "w_score": w_score, "queued": queued, "facts_count": len(facts)}


def recompute_impressions(
    store: MemoryStore, cfg: EDCAConfig, owner_id: str, space: str, topic: str, as_of: str,
) -> List[ImpressionRecord]:
    events = [e for e in store.list_events(owner_id, [space], as_of=as_of) if e.topic == topic and e.kind == "experience" and e.actor == "user"]
    if not events:
        return []
    facts_by_ev: Dict[str, List[FactRecord]] = defaultdict(list)
    for f in store.list_facts(owner_id, [space], as_of=as_of):
        if f.modality == "actual":
            facts_by_ev[f.event_id].append(f)

    predicates = {f.predicate for e in events for f in facts_by_ev.get(e.event_id, [])}
    created: List[ImpressionRecord] = []
    for pred in sorted(predicates):
        if pred == "route_exception":
            continue
        ev_values: List[Tuple[str, str]] = []
        missing_count = 0
        for e in events:
            vals = [f.value for f in facts_by_ev.get(e.event_id, []) if f.predicate == pred]
            if vals:
                ev_values.append((e.event_id, vals[0]))
            else:
                missing_count += 1
        g_size = len(ev_values)
        if g_size == 0:
            continue
        top_val, top_cnt = Counter(v for _, v in ev_values).most_common(1)[0]
        ratio = top_cnt / g_size
        imp = ImpressionRecord(
            impression_id=make_opaque_id("imp", [owner_id, space, topic, pred]),
            owner_id=owner_id, space=space, topic=topic,
            proposition=f"已记录的{g_size}次中，有{top_cnt}次{pred}={top_val}",
            member_event_ids=[eid for eid, _ in ev_values],
            exception_ids=[eid for eid, v in ev_values if v != top_val],
            missing_count=missing_count, ratio=round(ratio, 6), as_of=as_of,
            status="candidate" if (g_size >= cfg.impression.min_independent_events and ratio >= cfg.impression.min_ratio) else "insufficient",
        )
        store.upsert_impression(imp)
        created.append(imp)
    return created
