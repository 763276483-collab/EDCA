"""Unified EDCA v0.8 Engine implementing read/write/correct/delete/trace/replay interfaces."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .config import EDCAConfig
from .evidence import ExternalAnswerAdapter, build_evidence_item, pack_evidence_min_cost
from .ingest import append_and_reindex_turn, ingest_turn
from .models import CandidateScore, DecisionOutput, EventRecord, EvidenceItem, PendingClarification, SourceSpan
from .plugins import (
    CallValueModelPlugin, DisabledEmbeddingPlugin, DisabledUIEPlugin, EmbeddingPlugin,
    ImportanceModelPlugin, RuleBasedImportancePlugin, UIEPlugin,
)
from .retrieval import retrieve_candidates
from .storage import MemoryStore, make_opaque_id, parse_iso_dt
from .verifier import classify_intent, parse_temporal_scope, verify_event_supports_attribute


class EDCAEngine:
    def __init__(
        self, db_path: str = ":memory:", config: Optional[EDCAConfig] = None,
        embedding_plugin: Optional[EmbeddingPlugin] = None,
        uie_plugin: Optional[UIEPlugin] = None,
        importance_plugin: Optional[ImportanceModelPlugin] = None,
        call_value_plugin: Optional[CallValueModelPlugin] = None,
        tokenizer_fn: Optional[Callable[[str], int]] = None,
        llm_adapter: Optional[ExternalAnswerAdapter] = None,
    ) -> None:
        self.cfg = config.clone() if config is not None else EDCAConfig()
        self.store = MemoryStore(db_path=db_path)
        self.embedding_plugin = embedding_plugin or DisabledEmbeddingPlugin()
        self.uie_plugin = uie_plugin or DisabledUIEPlugin()
        self.importance_plugin = importance_plugin or RuleBasedImportancePlugin(self.cfg.write.w_d, self.cfg.write.w_b, self.cfg.write.w_u)
        self.call_value_plugin = call_value_plugin or CallValueModelPlugin()
        self.tokenizer_fn = tokenizer_fn
        self.llm_adapter = llm_adapter or ExternalAnswerAdapter(mode=self.cfg.evidence.llm_mode)

    def close(self) -> None:
        self.store.close()

    def ingest(self, owner_id: str, space: str, session_id: str, actor: str, text: str, recorded_at: str, ext_key: Optional[str] = None, retention: str = "keep", salience: float = 0.0, explicit_save: bool = False) -> Dict[str, Any]:
        return ingest_turn(self.store, self.cfg, owner_id, space, session_id, actor, text, recorded_at, ext_key, retention, salience, explicit_save, self.embedding_plugin, self.uie_plugin, self.importance_plugin)

    def correct(self, owner_id: str, space: str, session_id: str, text: str, recorded_at: str, ext_key: Optional[str] = None) -> Dict[str, Any]:
        return self.ingest(owner_id, space, session_id, "user", text, recorded_at, ext_key=ext_key, retention="keep", explicit_save=True)

    def append_turn(self, owner_id: str, turn_id: str, extra_sentence: str, preserve_stale_summary: bool = False) -> Dict[str, Any]:
        return append_and_reindex_turn(self.store, self.cfg, owner_id, turn_id, extra_sentence, preserve_stale_summary, self.embedding_plugin, self.uie_plugin, self.importance_plugin)

    def delete(self, owner_id: str, deleted_at: str, turn_id: Optional[str] = None, ext_key: Optional[str] = None) -> Dict[str, Any]:
        target_tid = turn_id
        if target_tid is None and ext_key is not None:
            t = self.store.get_turn_by_ext_key(owner_id, ext_key)
            if t is None:
                return {"deleted": False, "reason": "not_found"}
            target_tid = t.turn_id
        if target_tid is None:
            return {"deleted": False, "reason": "missing_identifier"}
        counts = self.store.delete_turn_cascade(target_tid, owner_id, deleted_at)
        return {"deleted": counts["turns"] > 0, "turn_id": target_tid, "counts": counts}

    def add_confirmed_alias(self, owner_id: str, space: str, topic: str, alias_text: str, canonical_text: str) -> str:
        aid = self.store.add_confirmed_alias(owner_id, space, topic, alias_text, canonical_text)
        for ev in self.store.list_events(owner_id, [space]):
            if ev.topic == topic or canonical_text in ev.body:
                k = self.store.get_retrieval_key(ev.event_id, owner_id)
                if k is not None:
                    self.store.upsert_retrieval_key(
                        ev.event_id, owner_id, space, list(k["raw_terms"]),
                        sorted(set(k["aliases"]) | {alias_text}), list(k["summary_terms"]),
                        list(k["exact_entities"]), k["text_hash"], k["embedding_ref"], k["model_revision"],
                    )
        return aid

    def search_memory(self, query: str, owner_id: str, allowed_spaces: Sequence[str], history_turns: Sequence[str] = (), as_of: Optional[str] = None) -> Dict[str, Any]:
        return retrieve_candidates(query, history_turns, self.store, self.cfg, owner_id, allowed_spaces, as_of=as_of, embedding_plugin=self.embedding_plugin)

    def read_memory(self, query: str, owner_id: str, allowed_spaces: Sequence[str], session_id: str = "default", history_turns: Sequence[str] = (), query_time: str = "2026-06-01T23:59:59+08:00", as_of: Optional[str] = None, budget_limit: Optional[int] = None) -> DecisionOutput:
        return self.decide(query, owner_id, allowed_spaces, session_id, history_turns, query_time, as_of, budget_limit)

    def trace_memory(self, turn_id: str, start: int, end: int, owner_id: str, allowed_spaces: Sequence[str], as_of: Optional[str] = None) -> Optional[Dict[str, Any]]:
        turn = self.store.get_turn(turn_id, owner_id, allowed_spaces=allowed_spaces, as_of=as_of)
        if turn is None:
            return None
        s = max(0, min(start, len(turn.text)))
        e = max(s, min(end, len(turn.text)))
        return {"turn_id": turn.turn_id, "space": turn.space, "actor": turn.actor, "recorded_at": turn.recorded_at, "start": s, "end": e, "excerpt": turn.text[s:e], "full_text": turn.text}

    def related_memory(self, event_id: str, owner_id: str, allowed_spaces: Sequence[str], confirmed_only: bool = True) -> List[Dict[str, Any]]:
        if self.store.get_event(event_id, owner_id, allowed_spaces) is None:
            return []
        out: List[Dict[str, Any]] = []
        for ed in self.store.list_edges(owner_id, allowed_spaces, node_id=event_id, confirmed_only=confirmed_only):
            other_id = ed.to_id if ed.from_id == event_id else ed.from_id
            other_ev = self.store.get_event(other_id, owner_id, allowed_spaces)
            if other_ev is not None:
                out.append({"edge_id": ed.edge_id, "relation": ed.relation, "from_id": ed.from_id, "to_id": ed.to_id, "confirmed": ed.confirmed, "target_summary": other_ev.summary})
        return out

    def export(self, owner_id: str, allowed_spaces: Sequence[str], as_of: Optional[str] = None) -> Dict[str, Any]:
        turns = self.store.list_turns(owner_id, allowed_spaces, as_of=as_of)
        events = self.store.list_events(owner_id, allowed_spaces, as_of=as_of)
        facts = self.store.list_facts(owner_id, allowed_spaces, as_of=as_of)
        edges = self.store.list_edges(owner_id, allowed_spaces, confirmed_only=False)
        impressions = self.store.list_impressions(owner_id, allowed_spaces)
        return {
            "version": self.cfg.version, "owner_id": owner_id, "allowed_spaces": list(allowed_spaces), "as_of": as_of,
            "counts": {"turns": len(turns), "events": len(events), "facts": len(facts), "edges": len(edges), "impressions": len(impressions)},
            "turns": [t.__dict__ for t in turns],
            "events": [{**e.__dict__, "source_spans": [s.to_dict() for s in e.source_spans]} for e in events],
            "facts": [{**f.__dict__, "source_spans": [s.to_dict() for s in f.source_spans]} for f in facts],
            "edges": [{**ed.__dict__, "source_spans": [s.to_dict() for s in ed.source_spans]} for ed in edges],
            "impressions": [imp.__dict__ for imp in impressions],
        }

    def decide(
        self, query: str, owner_id: str, allowed_spaces: Sequence[str],
        session_id: str = "default", history_turns: Sequence[str] = (),
        query_time: str = "2026-06-01T23:59:59+08:00", as_of: Optional[str] = None,
        budget_limit: Optional[int] = None, query_id: Optional[str] = None,
    ) -> DecisionOutput:
        t0 = time.perf_counter()
        eff_as_of = as_of or query_time
        eff_budget = budget_limit if budget_limit is not None else self.cfg.evidence.budget_limit
        budget_unit = "tokens" if self.tokenizer_fn is not None else self.cfg.evidence.budget_unit
        primary_space = allowed_spaces[0] if allowed_spaces else ""

        input_hash = hashlib.sha256(
            json.dumps({"q": query, "h": list(history_turns[-self.cfg.retrieval.max_history_turns :]), "spaces": list(allowed_spaces), "as_of": eff_as_of}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        qid = query_id or make_opaque_id("q", [input_hash, query_time])
        snapshot = {"input_hash": input_hash, "allowed_spaces": list(allowed_spaces), "query_time": query_time, "as_of": eff_as_of, "budget_limit": eff_budget, "budget_unit": budget_unit}

        pending = self.store.get_pending_clarification(session_id, owner_id, primary_space)
        is_pending_followup, effective_query, restrict_ids = False, query, None
        if pending is not None:
            if parse_iso_dt(query_time) > parse_iso_dt(pending.expires_at):
                self.store.clear_pending_clarification(session_id, owner_id, primary_space)
                pending = None
            else:
                prelim = classify_intent(query, history_turns, is_pending_followup=True)
                if prelim.get("clears_pending"):
                    self.store.clear_pending_clarification(session_id, owner_id, primary_space)
                    pending = None
                else:
                    is_pending_followup = True
                    effective_query = f"{pending.original_question} {query}"
                    restrict_ids = set(pending.candidate_event_ids)
                    self.store.clear_pending_clarification(session_id, owner_id, primary_space)

        intent = classify_intent(effective_query if is_pending_followup else query, history_turns, is_pending_followup=False)
        if is_pending_followup and pending is not None and pending.target_attribute and not intent.get("target_attr"):
            intent.update({"target_attr": pending.target_attribute, "intent_type": "single_fact_recall", "needs_memory": True})

        temporal_scope = parse_temporal_scope(effective_query, query_time, self.cfg.timezone_offset)
        intent["temporal_scope"] = temporal_scope
        intent["is_pending_followup"] = is_pending_followup

        ret = retrieve_candidates(effective_query, history_turns, self.store, self.cfg, owner_id, allowed_spaces, as_of=eff_as_of, is_pending_followup=is_pending_followup, restrict_event_ids=restrict_ids, embedding_plugin=self.embedding_plugin)
        candidates: List[CandidateScore] = ret["candidates"]
        all_scored: List[CandidateScore] = ret.get("all_scored", candidates)
        associations, constraints, mode, query_variants = ret["associations"], ret["constraints"], ret["mode"], ret["query_variants"]
        mode["importance_plugin"] = self.importance_plugin.name
        mode["call_value_plugin"] = self.call_value_plugin.name

        action, reason = "none", "uncertain"
        activated_ids: List[str] = [c.event_id for c in candidates[:5]]
        selected_ids: List[str] = []
        answer_slots: Dict[str, Any] = {}
        evidence_items: List[EvidenceItem] = []
        clarification: Optional[Dict[str, Any]] = None
        r_gap: Optional[float] = None
        pack_cost_units = 0

        if not intent["needs_memory"]:
            if intent["intent_type"] == "recent_sufficient":
                action, reason = "none", "recent_sufficient"
                answer_slots = {"recent_answer": intent.get("recent_answer")}
            else:
                action, reason = "none", "not_needed"
            activated_ids = [eid for g in associations for eid in g.event_ids][:5]
        elif self.cfg.decision.direct_top2_bypass:
            top2 = candidates[:2]
            if not top2:
                action, reason = "none", "event_missing"
            else:
                ev_objs = [e for c in top2 if (e := self.store.get_event(c.event_id, owner_id, allowed_spaces, as_of=eff_as_of)) is not None]
                raw_items = [build_evidence_item(f"E{i+1}", ev, ev.source_spans[0], intent.get("target_attr") or "raw_top2", [f"top_{i}"], self.tokenizer_fn) for i, ev in enumerate(ev_objs) if ev.source_spans]
                packed = pack_evidence_min_cost(raw_items, {f"top_{i}" for i in range(len(raw_items))}, eff_budget, budget_unit, self.tokenizer_fn)
                if packed["ok"]:
                    action, reason, evidence_items, selected_ids, pack_cost_units = "recall", "supported", packed["selected"], [it.event_id for it in packed["selected"]], packed["total_cost"]
                else:
                    action, reason = "none", packed["reason"]
        elif intent["is_aggregate"]:
            res = self._handle_aggregate_query(intent, effective_query, constraints, owner_id, allowed_spaces, eff_as_of, eff_budget, budget_unit)
            action, reason, activated_ids, selected_ids, answer_slots, evidence_items, pack_cost_units = res["action"], res["reason"], res["activated_ids"], res["selected_ids"], res["answer_slots"], res["evidence_items"], res["pack_cost_units"]
        elif intent.get("target_attr") in ("ram", "storage", "name"):
            res = self._handle_versioned_state_query(intent, constraints, temporal_scope, owner_id, allowed_spaces, eff_as_of, eff_budget, budget_unit)
            action, reason, activated_ids, selected_ids, answer_slots, evidence_items, pack_cost_units = res["action"], res["reason"], res["activated_ids"], res["selected_ids"], res["answer_slots"], res["evidence_items"], res["pack_cost_units"]
        else:
            res = self._handle_single_event_query(intent, effective_query, candidates, all_scored, constraints, temporal_scope, owner_id, allowed_spaces, session_id, query_time, eff_as_of, eff_budget, budget_unit, pending)
            action, reason, activated_ids, selected_ids, answer_slots, evidence_items, clarification, r_gap, pack_cost_units = res["action"], res["reason"], res["activated_ids"], res["selected_ids"], res["answer_slots"], res["evidence_items"], res["clarification"], res["r_gap"], res["pack_cost_units"]

        external_payload = self.llm_adapter.build_sanitized_payload(query, history_turns, action, reason, evidence_items, clarification, answer_slots)
        llm_resp = self.llm_adapter.invoke(external_payload)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        cost = {
            "evidence_units": pack_cost_units, "budget_limit": eff_budget, "budget_unit": budget_unit,
            "external_calls": llm_resp["external_calls"], "llm_mode": llm_resp["mode"],
            "answer_quality": llm_resp.get("answer_quality", "unmeasured_offline"),
            "external_latency_ms": llm_resp.get("latency_ms", 0.0), "local_latency_ms": round(dt_ms, 3),
        }

        decision = DecisionOutput(
            query_id=qid, snapshot=snapshot, intent=intent, action=action, reason=reason,
            activated_event_ids=activated_ids, selected_event_ids=selected_ids, answer_slots=answer_slots,
            evidence=evidence_items, clarification=clarification, associations=associations,
            candidates=candidates, cost=cost, mode=mode, external_payload=external_payload,
            query_variants=query_variants, r_gap=r_gap, latency_ms=dt_ms,
        )
        self.store.record_trace(
            qid, owner_id, primary_space, snapshot, mode,
            [{"event_id": c.event_id, "Q": c.Q, "H": c.H, "R": c.R, "h_idx": c.best_history_turn_idx, "conflict": c.conflict_reason} for c in candidates[:6]],
            action, reason, selected_ids, cost,
            self.cfg.version_manifest(
                self.embedding_plugin.model_name if self.embedding_plugin.available else "disabled",
                self.uie_plugin.model_name if self.uie_plugin.available else "disabled",
                self.importance_plugin.name, self.call_value_plugin.name,
            ),
            query_time,
        )
        return decision

    def _handle_aggregate_query(self, intent, query, constraints, owner_id, allowed_spaces, as_of, budget_limit, budget_unit):
        visible_events = self.store.list_events(owner_id, allowed_spaces, as_of=as_of)
        intent_type, target_attr = intent["intent_type"], intent["target_attr"]
        actual_user_events = [e for e in visible_events if e.actor == "user" and e.kind == "experience"]
        retell_events = [e for e in visible_events if e.actor == "user" and e.kind == "retell"]

        if intent_type == "aggregate_count":
            matched_evs = []
            for ev in actual_user_events:
                if constraints["locations"] and not any(loc in ev.body for loc in constraints["locations"]):
                    continue
                if constraints["subject_anchors"] and not any((s in ev.body) or (s in ev.topic) for s in constraints["subject_anchors"]):
                    continue
                ver = verify_event_supports_attribute(ev, target_attr, intent.get("expected_unit"), intent["temporal_scope"], self.store, self.cfg, owner_id, allowed_spaces, as_of)
                if ver["supported"]:
                    matched_evs.append((ev, ver))
            if not matched_evs:
                return self._empty_decision("none", "event_missing", [])
            cand_items = [build_evidence_item(f"E{i+1}", ev, ver["spans"][0] if ver.get("spans") else ev.source_spans[0], target_attr, [f"occ_{i}"], self.tokenizer_fn) for i, (ev, ver) in enumerate(matched_evs)]
            packed = pack_evidence_min_cost(cand_items, {f"occ_{i}" for i in range(len(matched_evs))}, budget_limit, budget_unit, self.tokenizer_fn)
            if not packed["ok"]:
                return self._empty_decision("none", packed["reason"], [e.event_id for e, _ in matched_evs])
            excluded_retells = [re_ev.event_id for re_ev in retell_events if not constraints["subject_anchors"] or any(s in re_ev.body or s in re_ev.topic for s in constraints["subject_anchors"])]
            return {"action": "recall", "reason": "supported", "activated_ids": [e.event_id for e, _ in matched_evs], "selected_ids": [it.event_id for it in packed["selected"]], "answer_slots": {"count": len(matched_evs), "unit": intent.get("expected_unit", "次"), "excluded_retells_count": len(excluded_retells), "qualifier": "按已记录的情况"}, "evidence_items": packed["selected"], "pack_cost_units": packed["total_cost"]}

        if intent_type in ("aggregate_impression", "aggregate_exception"):
            matched_routes = []
            for ev in actual_user_events:
                if constraints["subject_anchors"] and not any(s in ev.body or s in ev.topic for s in constraints["subject_anchors"]):
                    continue
                ver = verify_event_supports_attribute(ev, "route", "route", intent["temporal_scope"], self.store, self.cfg, owner_id, allowed_spaces, as_of)
                if ver["supported"]:
                    matched_routes.append((ev, str(ver["value"]), ver["spans"][0] if ver.get("spans") else ev.source_spans[0]))
            if not matched_routes:
                return self._empty_decision("none", "event_missing", [])
            top_val, top_cnt = Counter(val for _, val, _ in matched_routes).most_common(1)[0]
            total = len(matched_routes)
            if intent_type == "aggregate_impression":
                cand_items = [build_evidence_item(f"E{i+1}", ev, sp, "route", [f"member_{i}"], self.tokenizer_fn) for i, (ev, val, sp) in enumerate(matched_routes)]
                packed = pack_evidence_min_cost(cand_items, {f"member_{i}" for i in range(total)}, budget_limit, budget_unit, self.tokenizer_fn)
                if not packed["ok"]:
                    return self._empty_decision("none", packed["reason"], [e.event_id for e, _, _ in matched_routes])
                return {"action": "recall", "reason": "supported", "activated_ids": [e.event_id for e, _, _ in matched_routes], "selected_ids": [it.event_id for it in packed["selected"]], "answer_slots": {"total_recorded": total, "majority_value": top_val, "majority_count": top_cnt, "ratio": round(top_cnt / total, 4), "exceptions": [v for _, v, _ in matched_routes if v != top_val], "qualifier": "已记录的几次中"}, "evidence_items": packed["selected"], "pack_cost_units": packed["total_cost"]}

            neg_m = re.search(r"没走([\u4e00-\u9fff]{2,4})", query)
            neg_route = neg_m.group(1) if neg_m else None
            exc_list = [(ev, val, sp) for ev, val, sp in matched_routes if (neg_route and neg_route not in val) or (not neg_route and val != top_val)]
            if not exc_list:
                return self._empty_decision("none", "detail_missing", [e.event_id for e, _, _ in matched_routes])
            cand_items = [build_evidence_item(f"E{i+1}", ev, sp, "route_exception", [f"exc_{i}"], self.tokenizer_fn) for i, (ev, val, sp) in enumerate(exc_list)]
            packed = pack_evidence_min_cost(cand_items, {f"exc_{i}" for i in range(len(exc_list))}, budget_limit, budget_unit, self.tokenizer_fn)
            if not packed["ok"]:
                return self._empty_decision("none", packed["reason"], [e.event_id for e, _, _ in exc_list])
            return {"action": "recall", "reason": "supported", "activated_ids": [e.event_id for e, _, _ in matched_routes], "selected_ids": [it.event_id for it in packed["selected"]], "answer_slots": {"exception_values": [v for _, v, _ in exc_list], "majority_value": top_val}, "evidence_items": packed["selected"], "pack_cost_units": packed["total_cost"]}

        return self._empty_decision("none", "uncertain", [])

    def _handle_versioned_state_query(self, intent, constraints, temporal_scope, owner_id, allowed_spaces, as_of, budget_limit, budget_unit):
        target_attr = intent["target_attr"]
        target_subject = {"ram": "电脑", "storage": "电脑", "name": "阅读器"}.get(target_attr, "")
        visible_events = self.store.list_events(owner_id, allowed_spaces, as_of=as_of)
        subject_events = [
            e for e in visible_events
            if e.actor == "user" and ((target_subject == "电脑" and ("电脑" in e.body or "内存" in e.body or "硬盘" in e.body)) or (target_subject == "阅读器" and ("阅读器" in e.body)))
        ]
        if not subject_events:
            return self._empty_decision("none", "event_missing", [])
        valid_matches = []
        for ev in subject_events:
            if ev.kind == "hypothesis":
                continue
            ver = verify_event_supports_attribute(ev, target_attr, intent.get("expected_unit"), temporal_scope, self.store, self.cfg, owner_id, allowed_spaces, as_of, allow_assistant=constraints.get("assistant_query", False))
            if ver["supported"]:
                valid_matches.append((ev, ver))
        if not valid_matches:
            return self._empty_decision("none", "detail_missing", [e.event_id for e in subject_events])
        chosen_ev, chosen_ver = valid_matches[-1]
        sp = chosen_ver["spans"][0] if chosen_ver.get("spans") else chosen_ev.source_spans[0]
        packed = pack_evidence_min_cost([build_evidence_item("E1", chosen_ev, sp, target_attr, [target_attr], self.tokenizer_fn)], {target_attr}, budget_limit, budget_unit, self.tokenizer_fn)
        if not packed["ok"]:
            return self._empty_decision("none", packed["reason"], [chosen_ev.event_id])
        return {"action": "recall", "reason": "supported", "activated_ids": [e.event_id for e in subject_events], "selected_ids": [it.event_id for it in packed["selected"]], "answer_slots": {"subject": target_subject, "attribute": target_attr, "value": chosen_ver.get("value"), "unit": chosen_ver.get("unit"), "temporal_mode": temporal_scope["mode"], "target_date": temporal_scope["target_date"]}, "evidence_items": packed["selected"], "pack_cost_units": packed["total_cost"]}

    def _handle_single_event_query(self, intent, query, candidates, all_scored, constraints, temporal_scope, owner_id, allowed_spaces, session_id, query_time, as_of, budget_limit, budget_unit, prior_pending):
        eligible = [c for c in candidates if c.conflict_reason is None]
        if not eligible:
            return {**self._empty_decision("none", "event_missing", []), "clarification": None, "r_gap": None}
        anchored = [c for c in eligible if c.exact_anchor]
        locked_cand, r_gap = None, None
        if len(anchored) == 1:
            locked_cand = anchored[0]
        else:
            c1 = eligible[0]
            c2 = eligible[1] if len(eligible) >= 2 else None
            r_gap = round(c1.R - c2.R, 6) if c2 is not None else None
            is_ambiguous = bool(
                c2 is not None and (
                    abs(c1.R - c2.R) < 1e-9
                    or (c2.R >= self.cfg.decision.r_min_threshold and (c1.R - c2.R) < self.cfg.decision.r_ambiguity_gap)
                    or ((c1.R - c2.R) < self.cfg.decision.r_ambiguity_gap and c2.R > 0.0 and c1.topic == c2.topic)
                )
            )
            if is_ambiguous:
                if prior_pending is not None and prior_pending.rounds >= self.cfg.decision.max_clarify_rounds:
                    return {**self._empty_decision("none", "uncertain", [c.event_id for c in eligible[:3]]), "clarification": None, "r_gap": r_gap}
                competing = [c for c in eligible if (c1.R - c.R) < self.cfg.decision.r_ambiguity_gap or c.topic == c1.topic][:4]
                cues, cand_ids = [], []
                for c in competing:
                    ev = self.store.get_event(c.event_id, owner_id, allowed_spaces, as_of=as_of)
                    if ev is not None:
                        cand_ids.append(ev.event_id)
                        loc_facts = [f.value for f in self.store.list_facts(owner_id, allowed_spaces, as_of=as_of, event_id=ev.event_id) if f.predicate == "location"]
                        cues.append(loc_facts[0] if loc_facts else (ev.event_at or ev.kind)[:10])
                expires = (parse_iso_dt(query_time) + timedelta(minutes=self.cfg.decision.pending_timeout_minutes)).isoformat()
                self.store.set_pending_clarification(PendingClarification(session_id, owner_id, allowed_spaces[0] if allowed_spaces else "", query, cand_ids, intent.get("target_attr"), query_time, expires, 1))
                return {**self._empty_decision("clarify", "ambiguous", cand_ids), "clarification": {"prompt": f"有多次相关记录，请问你指的是哪一次？（区分线索：{' / '.join(cues)}）", "distinguishing_cues": cues, "candidate_count": len(cand_ids)}, "r_gap": r_gap}

            if c1.R >= self.cfg.decision.r_min_threshold or c1.R >= 0.15 or constraints["has_explicit_anchor"]:
                locked_cand = c1
            else:
                return {**self._empty_decision("none", "event_missing", [c1.event_id]), "clarification": None, "r_gap": r_gap}

        ev = self.store.get_event(locked_cand.event_id, owner_id, allowed_spaces, as_of=as_of)
        if ev is None:
            return {**self._empty_decision("none", "event_missing", []), "clarification": None, "r_gap": r_gap}
        target_attr = intent.get("target_attr")
        ver = verify_event_supports_attribute(ev, target_attr, intent.get("expected_unit"), temporal_scope, self.store, self.cfg, owner_id, allowed_spaces, as_of, allow_assistant=constraints.get("assistant_query", False))
        if not ver["supported"]:
            fail_reason = ver.get("reason", "detail_missing")
            return {**self._empty_decision("none", "detail_missing" if fail_reason == "assistant_unconfirmed" else fail_reason, [ev.event_id]), "clarification": None, "r_gap": r_gap}

        sp = ver["spans"][0] if ver.get("spans") else ev.source_spans[0]
        slot_name = target_attr or "fact"
        packed = pack_evidence_min_cost([build_evidence_item("E1", ev, sp, slot_name, [slot_name], self.tokenizer_fn)], {slot_name}, budget_limit, budget_unit, self.tokenizer_fn)
        if not packed["ok"]:
            return {**self._empty_decision("none", packed["reason"], [ev.event_id]), "clarification": None, "r_gap": r_gap}
        return {"action": "recall", "reason": "supported", "activated_ids": [ev.event_id], "selected_ids": [it.event_id for it in packed["selected"]], "answer_slots": {"attribute": slot_name, "value": ver.get("value"), "unit": ver.get("unit"), "matched_via": ver.get("matched_via"), "exact_anchor": locked_cand.exact_anchor}, "evidence_items": packed["selected"], "clarification": None, "r_gap": r_gap, "pack_cost_units": packed["total_cost"]}

    def _empty_decision(self, action: str, reason: str, activated_ids: List[str]) -> Dict[str, Any]:
        return {"action": action, "reason": reason, "activated_ids": activated_ids, "selected_ids": [], "answer_slots": {}, "evidence_items": [], "pack_cost_units": 0}
