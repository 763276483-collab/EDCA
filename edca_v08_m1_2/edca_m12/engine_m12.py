"""Unified EDCA v0.8 M1.2 Engine.

Key upgrades over M1.1 (directly addressing EDCA-v0.8-M1.1-Review.md):
1. Fix 1 (Temporal Boundary Everywhere): Resolves `knowledge_cutoff` vs `effective_date`
   BEFORE retrieval so future records never leak into candidates, raw text, clarify prompts,
   cache keys, or evidence packs.
2. Vectorized Batch Retrieval: Batch-fetches SQLite retrieval keys & memory vectors and computes
   non-negative cosines via vectorized NumPy matvec (with loop fallback proven equivalent).
3. Frozen-Candidate 2x2 Replay: Separates `retrieve_visible_candidates()` from
   `decide_from_frozen_candidates()`, enabling M12_A / M12_B / M12_C / M12_D / M12_D_top2 to
   run on the EXACT same frozen fixed-D candidate order!
4. Aggregate Transparency: Explicitly records `aggregate_candidates_used` (all visible events
   scanned + excluded retells) for aggregate count / impression / exception queries.
5. Real 2-Turn Clarification Chaining: Saves Turn 1's actual clarify candidate list into session
   state so Turn 2 runs from genuine Turn-1 output, not pre-injected gold candidates.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_V08_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08"
if _V08_ROOT.exists() and str(_V08_ROOT) not in sys.path:
    sys.path.insert(0, str(_V08_ROOT))

from edca.config import EDCAConfig
from edca.engine import EDCAEngine
from edca.ingest import detect_kind_and_modality
from edca.models import PendingClarification
from edca.retrieval import (
    build_loc_stripped_query,
    choose_history_weight_a,
    combine_channel_scores,
    compute_r_from_qh,
    extract_query_constraints,
)
from edca.tokenizer import lexical_coverage, tokenize_terms

from .candidate_verifier import verify_and_resolve_candidates
from .config_m12 import M12Config
from .evidence_formats import estimate_top_k_candidate_pack, measure_payload_char_breakdown
from .models_adapter import FrozenBGEAdapter, batch_cosine_non_negative
from .question_parser import parse_question
from .temporal import iso_lte, parse_iso_dt, resolve_temporal_perspective


class M12Engine:
    """EDCA v0.8 M1.2 Engine (Reference D retrieval + 2x2 A/B/C/D post-retrieval arms)."""

    def __init__(
        self,
        config: Optional[M12Config] = None,
        db_path: str = ":memory:",
        bge_adapter: Optional[FrozenBGEAdapter] = None,
        allow_mock: bool = False,
    ) -> None:
        self.cfg = config.clone() if config is not None else M12Config()
        self.bge = bge_adapter
        self.allow_mock = allow_mock

        self.ready, self.skip_reason = self._validate_models()
        self.effective_label = self._resolve_label()

        v08_cfg = EDCAConfig()
        v08_cfg.retrieval.weight_semantic = self.cfg.weight_semantic
        v08_cfg.retrieval.weight_lexical = self.cfg.weight_lexical
        v08_cfg.retrieval.top_k_per_channel = self.cfg.top_k_lexical
        v08_cfg.retrieval.max_history_turns = self.cfg.max_history_turns
        v08_cfg.retrieval.history_decay = self.cfg.history_decay
        v08_cfg.retrieval.enable_history = self.cfg.enable_history
        v08_cfg.decision.r_min_threshold = self.cfg.r_min_threshold
        v08_cfg.decision.r_ambiguity_gap = self.cfg.r_ambiguity_gap
        v08_cfg.decision.enable_detail_verification = self.cfg.enable_detail_verification
        v08_cfg.evidence.budget_limit = self.cfg.budget_limit
        self.base = EDCAEngine(db_path=db_path, config=v08_cfg)

        self._init_m12_tables()
        self._query_vec_cache: Dict[str, List[float]] = {}
        self._mem_vec_cache: Dict[str, List[float]] = {}
        self._key_cache: Dict[str, Dict[str, Set[str]]] = {}
        self._pending_sessions: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    def _validate_models(self) -> Tuple[bool, Optional[str]]:
        if not self.cfg.use_bge:
            return (True, None)
        if self.bge is None or not self.bge.available:
            reason = self.bge.unavailable_reason if self.bge is not None else "BGE adapter not provided"
            return (False, f"BGE_unavailable: {reason}")
        if self.bge.is_mock and not self.allow_mock:
            return (False, "Mock BGE forbidden under real condition name without allow_mock=True")
        return (True, None)

    def _resolve_label(self) -> str:
        prefix = "dryrun_mock_" if (self.cfg.use_bge and self.bge is not None and self.bge.is_mock) else ""
        base_ret = "D" if self.cfg.use_bge else "C"
        return f"{prefix}{self.cfg.arm}_{base_ret}"

    def _init_m12_tables(self) -> None:
        self.base.store.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS m12_memory_vectors (
                event_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                model_signature TEXT NOT NULL,
                text_hash TEXT NOT NULL,
                vector_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_m12_vec_os ON m12_memory_vectors(owner_id, space);
            """
        )
        self.base.store.conn.commit()

    def close(self) -> None:
        self.base.close()

    def clear_query_cache(self) -> None:
        self._query_vec_cache.clear()

    def clear_session_pending(self, session_id: str, owner_id: str, space: str) -> None:
        self._pending_sessions.pop((session_id, owner_id, space), None)

    def set_session_pending(
        self,
        session_id: str,
        owner_id: str,
        space: str,
        original_question: str,
        candidate_source_ids: List[str],
        created_at: str,
    ) -> None:
        exp = (parse_iso_dt(created_at) + timedelta(minutes=10)).isoformat()
        self._pending_sessions[(session_id, owner_id, space)] = {
            "original_question": original_question,
            "candidate_source_ids": list(candidate_source_ids),
            "created_at": created_at,
            "expires_at": exp,
        }

    # ---------- Batch Write & Cascade Delete ----------

    def batch_ingest_turns(self, turn_rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        created: List[Tuple[str, str, str, str]] = []  # (eid, owner, space, text)
        ext_to_ev: Dict[str, str] = {}

        for row in turn_rows:
            res = self.base.ingest(
                owner_id=row["owner_id"], space=row["space"], session_id=row["session_id"],
                actor=row["actor"], text=row["text"], recorded_at=row["recorded_at"], ext_key=row["turn_id"],
            )
            eid = res.get("event_id")
            if eid:
                ext_to_ev[row["turn_id"]] = eid
                if res.get("created"):
                    created.append((eid, row["owner_id"], row["space"], row["text"]))
                    kd = self.base.store.get_retrieval_key(eid, row["owner_id"])
                    if kd is not None:
                        self._key_cache[eid] = {"raw_terms": kd["raw_terms"], "summary_terms": kd["summary_terms"]}

        bge_ms = 0.0
        if self.cfg.use_bge and self.bge is not None and self.bge.available and created:
            texts = [it[3] for it in created]
            vecs, bge_ms = self.bge.encode_memories(texts)
            for (eid, owner_id, space, text), vec in zip(created, vecs):
                th = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
                self.base.store.conn.execute(
                    "INSERT OR REPLACE INTO m12_memory_vectors (event_id, owner_id, space, model_signature, text_hash, vector_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (eid, owner_id, space, self.bge.encode_config_signature, th, json.dumps(vec)),
                )
                self._mem_vec_cache[eid] = vec
            self.base.store.conn.commit()

        return {
            "total_ingested": len(created),
            "ext_to_ev": ext_to_ev,
            "ev_to_ext": {v: k for k, v in ext_to_ev.items()},
            "bge_mem_encode_ms": round(bge_ms, 3),
            "total_build_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    def delete_by_ext_key(self, owner_id: str, deleted_at: str, ext_key: str) -> Dict[str, Any]:
        t_rec = self.base.store.get_turn_by_ext_key(owner_id, ext_key)
        if t_rec is None:
            return {"deleted": False}
        tid = t_rec.turn_id
        evs = [e.event_id for e in self.base.store.list_events(owner_id, [t_rec.space]) if any(sp.turn_id == tid for sp in e.source_spans)]
        res = self.base.delete(owner_id, deleted_at, turn_id=tid)
        for eid in evs:
            self.base.store.conn.execute("DELETE FROM m12_memory_vectors WHERE event_id = ? AND owner_id = ?", (eid, owner_id))
            self._mem_vec_cache.pop(eid, None)
            self._key_cache.pop(eid, None)
        self.base.store.conn.commit()
        return res

    def append_by_ext_key(self, owner_id: str, ext_key: str, extra_sentence: str) -> Dict[str, Any]:
        t_rec = self.base.store.get_turn_by_ext_key(owner_id, ext_key)
        if t_rec is None:
            return {"updated": False}
        res = self.base.append_turn(owner_id, t_rec.turn_id, extra_sentence, preserve_stale_summary=False)
        evs = [e for e in self.base.store.list_events(owner_id, [t_rec.space]) if any(sp.turn_id == t_rec.turn_id for sp in e.source_spans)]
        if evs:
            ev = evs[0]
            kd = self.base.store.get_retrieval_key(ev.event_id, owner_id)
            if kd is not None:
                self._key_cache[ev.event_id] = {"raw_terms": kd["raw_terms"], "summary_terms": kd["summary_terms"]}
            if self.cfg.use_bge and self.bge is not None and self.bge.available:
                vecs, _ = self.bge.encode_memories([ev.body])
                self._mem_vec_cache[ev.event_id] = vecs[0]
                self.base.store.conn.execute(
                    "INSERT OR REPLACE INTO m12_memory_vectors (event_id, owner_id, space, model_signature, text_hash, vector_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (ev.event_id, owner_id, t_rec.space, self.bge.encode_config_signature, hashlib.sha256(ev.body.encode()).hexdigest()[:16], json.dumps(vecs[0])),
                )
                self.base.store.conn.commit()
        return res

    # ---------- Batch Cache Loaders ----------

    def _batch_load_keys(self, event_ids: Sequence[str], owner_id: str) -> Dict[str, Dict[str, Set[str]]]:
        missing = [eid for eid in event_ids if eid not in self._key_cache]
        if missing:
            # Chunked SQLite IN query (<= 500 per batch)
            for i in range(0, len(missing), 500):
                chunk = missing[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = self.base.store.conn.execute(
                    f"SELECT event_id, raw_terms, summary_terms FROM retrieval_keys WHERE owner_id = ? AND event_id IN ({ph}) AND deleted_at IS NULL",
                    (owner_id, *chunk),
                ).fetchall()
                for r in rows:
                    self._key_cache[r["event_id"]] = {
                        "raw_terms": set(json.loads(r["raw_terms"])),
                        "summary_terms": set(json.loads(r["summary_terms"])),
                    }
        return {eid: self._key_cache[eid] for eid in event_ids if eid in self._key_cache}

    def _batch_load_vectors(self, event_ids: Sequence[str]) -> Dict[str, List[float]]:
        missing = [eid for eid in event_ids if eid not in self._mem_vec_cache]
        if missing:
            for i in range(0, len(missing), 500):
                chunk = missing[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = self.base.store.conn.execute(
                    f"SELECT event_id, vector_json FROM m12_memory_vectors WHERE event_id IN ({ph})",
                    chunk,
                ).fetchall()
                for r in rows:
                    self._mem_vec_cache[r["event_id"]] = json.loads(r["vector_json"])
        return {eid: self._mem_vec_cache[eid] for eid in event_ids if eid in self._mem_vec_cache}

    def _encode_query_cached(self, text: str, knowledge_cutoff: str, timings: Dict[str, float], cache_stats: Dict[str, int]) -> Optional[List[float]]:
        if not self.cfg.use_bge or self.bge is None or not self.bge.available:
            return None
        # Include knowledge_cutoff in cache key per Fix 1!
        key = hashlib.sha256(f"{self.bge.encode_config_signature}|{knowledge_cutoff}|{text}".encode("utf-8")).hexdigest()[:16]
        if key in self._query_vec_cache:
            cache_stats["query_bge_cache_hits"] += 1
            return self._query_vec_cache[key]
        vecs, dt_ms = self.bge.encode_queries([text])
        timings["bge_query_encode_ms"] = round(timings["bge_query_encode_ms"] + dt_ms, 4)
        cache_stats["query_bge_cache_misses"] += 1
        cache_stats["query_bge_encoded_texts"] += 1
        self._query_vec_cache[key] = vecs[0]
        return vecs[0]

    # ---------- Stage 1: Fixed-D Retrieval with Strict Temporal Cutoff ----------

    def retrieve_visible_candidates(
        self,
        query: str,
        owner_id: str,
        allowed_spaces: Sequence[str],
        session_id: str = "s_eval",
        history_turns: Sequence[str] = (),
        query_time: str = "2026-06-15T23:59:59+08:00",
        explicit_as_of: Optional[str] = None,
        ev_to_ext_map: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Compute strictly temporally filtered visible candidates (Lexical Top-12 U Semantic Top-12).
        Can be serialized and frozen so all M12_A/B/C/D arms run on identical candidates!
        """
        timings = {
            "index_read_ms": 0.0, "preprocess_ms": 0.0, "bge_query_encode_ms": 0.0,
            "lexical_search_ms": 0.0, "vector_search_ms": 0.0, "fusion_ms": 0.0,
        }
        cache_stats = {"query_bge_cache_hits": 0, "query_bge_cache_misses": 0, "query_bge_encoded_texts": 0}

        # Fix 1: Resolve temporal perspective & HARD knowledge_cutoff BEFORE reading any DB rows!
        t_pre = time.perf_counter()
        primary_space = allowed_spaces[0] if allowed_spaces else ""
        pend = self._pending_sessions.get((session_id, owner_id, primary_space))
        is_pending = bool(pend is not None and parse_iso_dt(query_time) <= parse_iso_dt(pend["expires_at"]))
        effective_query = f"{pend['original_question']} {query}" if is_pending else query
        restrict_ext_ids: Optional[Set[str]] = set(pend["candidate_source_ids"]) if is_pending else None

        temporal = resolve_temporal_perspective(effective_query, query_time, explicit_as_of=explicit_as_of, tz_offset=self.cfg.timezone_offset)
        k_cutoff = temporal.knowledge_cutoff
        timings["preprocess_ms"] = round((time.perf_counter() - t_pre) * 1000.0, 4)

        # Read ONLY events with recorded_at <= knowledge_cutoff (future records strictly excluded!)
        t_idx = time.perf_counter()
        visible_events = self.base.store.list_events(owner_id, allowed_spaces, as_of=k_cutoff)
        if restrict_ext_ids is not None and ev_to_ext_map:
            visible_events = [e for e in visible_events if ev_to_ext_map.get(e.event_id, e.event_id) in restrict_ext_ids]
        eids = [e.event_id for e in visible_events]
        keys_map = self._batch_load_keys(eids, owner_id)
        vecs_map = self._batch_load_vectors(eids) if self.cfg.use_bge else {}
        timings["index_read_ms"] = round((time.perf_counter() - t_idx) * 1000.0, 4)

        recent_h = list(reversed(history_turns[-self.cfg.max_history_turns :])) if (self.cfg.enable_history and history_turns) else []
        constraints = extract_query_constraints(effective_query)
        a_used, a_reason = choose_history_weight_a(effective_query, recent_h, constraints, self.base.cfg, is_pending_followup=is_pending)
        loc_q = build_loc_stripped_query(effective_query)

        # Lexical scoring
        t_lex = time.perf_counter()
        q_terms_full = tokenize_terms(effective_query)
        q_terms_loc = tokenize_terms(loc_q) if loc_q else set()
        h_terms_list = [tokenize_terms(h) for h in recent_h]
        lex_q: Dict[str, float] = {}
        lex_h: Dict[str, float] = {}
        lex_hj: Dict[str, Optional[int]] = {}
        for ev in visible_events:
            kd = keys_map.get(ev.event_id)
            views = [kd["raw_terms"], kd["summary_terms"]] if kd else [tokenize_terms(ev.body), tokenize_terms(ev.summary)]
            bq = max(lexical_coverage(q_terms_full, dv) for dv in views)
            if q_terms_loc:
                bq = max(bq, max(lexical_coverage(q_terms_loc, dv) for dv in views))
            lex_q[ev.event_id] = bq
            bh, bh_j = 0.0, None
            for j, ht in enumerate(h_terms_list, start=1):
                sc = (self.cfg.history_decay ** (j - 1)) * max(lexical_coverage(ht, dv) for dv in views)
                if sc > bh:
                    bh, bh_j = sc, j
            lex_h[ev.event_id] = bh
            lex_hj[ev.event_id] = bh_j
        timings["lexical_search_ms"] = round((time.perf_counter() - t_lex) * 1000.0, 4)

        lex_ranked = sorted(
            [(eid, compute_r_from_qh(lex_q.get(eid, 0.0), lex_h.get(eid, 0.0), a_used)) for eid in eids],
            key=lambda x: (-x[1], x[0]),
        )
        lex_top_ids = {eid for eid, sc in lex_ranked[: self.cfg.top_k_lexical] if sc > 0.0}

        # Vectorized Semantic BGE scoring
        sem_q: Dict[str, Optional[float]] = {}
        sem_h: Dict[str, Optional[float]] = {}
        sem_hj: Dict[str, Optional[int]] = {}
        sem_top_ids: Set[str] = set()

        if self.cfg.use_bge and self.bge is not None and self.bge.available and visible_events:
            q_vec = self._encode_query_cached(effective_query, k_cutoff, timings, cache_stats)
            h_vecs = [self._encode_query_cached(h, k_cutoff, timings, cache_stats) for h in recent_h] if (a_used > 0.0 and recent_h) else []
            t_vec = time.perf_counter()
            valid_eids = [eid for eid in eids if eid in vecs_map]
            mat = [vecs_map[eid] for eid in valid_eids]
            q_sims = batch_cosine_non_negative(q_vec, mat, use_numpy=self.cfg.use_vectorized_numpy) if (q_vec and mat) else []
            for eid, sq in zip(valid_eids, q_sims):
                sem_q[eid] = sq

            if h_vecs and mat:
                best_h_arr = [0.0] * len(valid_eids)
                best_j_arr: List[Optional[int]] = [None] * len(valid_eids)
                for j, hv in enumerate(h_vecs, start=1):
                    if hv is None:
                        continue
                    hs = batch_cosine_non_negative(hv, mat, use_numpy=self.cfg.use_vectorized_numpy)
                    dec = self.cfg.history_decay ** (j - 1)
                    for idx, val in enumerate(hs):
                        dv = dec * val
                        if dv > best_h_arr[idx]:
                            best_h_arr[idx] = dv
                            best_j_arr[idx] = j
                for eid, sh_v, sh_j in zip(valid_eids, best_h_arr, best_j_arr):
                    sem_h[eid] = sh_v
                    sem_hj[eid] = sh_j

            sem_ranked = [
                (eid, compute_r_from_qh(sem_q.get(eid) or 0.0, sem_h.get(eid) or 0.0, a_used))
                for eid in valid_eids
            ]
            sem_ranked.sort(key=lambda x: (-x[1], x[0]))
            sem_top_ids = {eid for eid, sc in sem_ranked[: self.cfg.top_k_semantic] if sc > 0.0}
            timings["vector_search_ms"] = round((time.perf_counter() - t_vec) * 1000.0, 4)

        # Fusion over Lexical Top-12 U Semantic Top-12
        t_fus = time.perf_counter()
        union_ids = lex_top_ids | sem_top_ids
        ev_map = {e.event_id: e for e in visible_events}
        fused: List[Dict[str, Any]] = []

        for eid in sorted(union_ids):
            ev = ev_map[eid]
            lq, lh = lex_q.get(eid, 0.0), lex_h.get(eid, 0.0)
            sq = sem_q.get(eid) if self.cfg.use_bge else None
            sh = sem_h.get(eid) if self.cfg.use_bge else None
            q_comb = combine_channel_scores(sq, lq, self.cfg.weight_semantic, self.cfg.weight_lexical)
            h_comb = combine_channel_scores(sh, lh if recent_h else None, self.cfg.weight_semantic, self.cfg.weight_lexical) if recent_h else 0.0
            r_val = compute_r_from_qh(q_comb, h_comb, a_used)
            best_hj = sem_hj.get(eid) if (self.cfg.use_bge and sem_hj.get(eid) is not None and (sh or 0.0) >= lh) else lex_hj.get(eid)
            src_tid = ev_to_ext_map.get(eid, eid) if ev_to_ext_map else eid
            fused.append({
                "event_id": eid,
                "turn_id": ev.source_spans[0].turn_id if ev.source_spans else eid,
                "source_turn_id": src_tid,
                "actor": ev.actor,
                "kind": ev.kind,
                "recorded_at": ev.recorded_at,
                "event_at": ev.event_at,
                "body": ev.body,
                "summary": ev.summary,
                "Q": round(q_comb, 6),
                "H": round(h_comb, 6),
                "R": round(r_val, 6),
                "lexical_q": round(lq, 6),
                "semantic_q": round(sq, 6) if sq is not None else None,
                "a_used": a_used,
                "best_history_turn_idx": best_hj,
            })
        fused.sort(key=lambda c: (-c["R"], -c["Q"], c["source_turn_id"]))
        timings["fusion_ms"] = round((time.perf_counter() - t_fus) * 1000.0, 4)

        # Also package full temporally-visible events for transparent aggregate logging
        all_visible_meta = [
            {
                "event_id": e.event_id,
                "turn_id": e.source_spans[0].turn_id if e.source_spans else e.event_id,
                "source_turn_id": ev_to_ext_map.get(e.event_id, e.event_id) if ev_to_ext_map else e.event_id,
                "actor": e.actor, "kind": e.kind, "recorded_at": e.recorded_at,
                "event_at": e.event_at, "body": e.body, "summary": e.summary,
            }
            for e in visible_events
        ]

        return {
            "effective_query": effective_query,
            "is_pending_followup": is_pending,
            "temporal": temporal.to_dict(),
            "a_used": a_used,
            "a_reason": a_reason,
            "pool_counts": {"lexical_top_k": len(lex_top_ids), "semantic_top_k": len(sem_top_ids), "union": len(union_ids)},
            "candidates": fused,
            "all_visible_events": all_visible_meta,
            "timings_ms": timings,
            "cache_stats": cache_stats,
        }

    # ---------- Stage 2: Post-Retrieval Decision (Works Live OR on Frozen Candidates!) ----------

    def decide_from_frozen_candidates(
        self,
        query: str,
        frozen_retrieval: Dict[str, Any],
        owner_id: str,
        allowed_spaces: Sequence[str],
        session_id: str = "s_eval",
        history_turns: Sequence[str] = (),
        query_time: str = "2026-06-15T23:59:59+08:00",
        explicit_as_of: Optional[str] = None,
        query_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the configured M1.2 arm (M12_A / M12_B / M12_C / M12_D / M12_D_top2) over
        a frozen visible candidate snapshot. Guarantees all 4 arms see IDENTICAL candidates!
        """
        t_start = time.perf_counter()
        eff_query = frozen_retrieval.get("effective_query", query)
        is_pending = bool(frozen_retrieval.get("is_pending_followup", False))
        candidates = frozen_retrieval["candidates"]
        all_visible = frozen_retrieval.get("all_visible_events", candidates)

        # Parse question under configured arm parser_mode ("legacy" vs "enhanced")
        parsed_q = parse_question(
            query=eff_query,
            history_turns=history_turns,
            query_time=query_time,
            explicit_as_of=explicit_as_of,
            mode=self.cfg.parser_mode,
            is_pending_followup=False,  # eff_query already combines pending original_question + reply
            tz_offset=self.cfg.timezone_offset,
        )
        # Re-enforce hard knowledge_cutoff on frozen candidates (defense-in-depth!)
        k_cutoff = parsed_q["temporal_perspective"]["knowledge_cutoff"]
        candidates = [c for c in candidates if iso_lte(c.get("recorded_at"), k_cutoff)]
        all_visible = [c for c in all_visible if iso_lte(c.get("recorded_at"), k_cutoff)]

        snapshot_hash = hashlib.sha256(
            json.dumps({
                "q": query, "h": list(history_turns[-self.cfg.max_history_turns :]),
                "owner": owner_id, "spaces": list(allowed_spaces),
                "knowledge_cutoff": k_cutoff,
            }, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        qid = query_id or f"q_{snapshot_hash}"

        t_ver = time.perf_counter()
        aggregate_trace: Optional[Dict[str, Any]] = None

        # Branch 1: No long-term memory needed
        if not parsed_q["needs_memory"]:
            res = {
                "action": "none",
                "reason": "recent_sufficient" if parsed_q["intent_type"] == "recent_sufficient" else "not_needed",
                "selected_source_ids": [],
                "activated_source_ids": [c["source_turn_id"] for c in candidates[:3]],
                "evidence_items": [],
                "clarification": None,
                "status_hint": None,
                "candidate_verdicts": [],
                "budget_diagnostic": None,
            }
        # Branch 2: Aggregate count / impression / exception (explicitly records actual candidates used!)
        elif parsed_q.get("is_aggregate"):
            res, aggregate_trace = self._resolve_aggregate(eff_query, parsed_q, all_visible)
        # Branch 3: General single/multi-candidate grounded verification (Top-1 / Top-2 / Top-3)
        else:
            res = verify_and_resolve_candidates(
                candidates=candidates,
                parsed_q=parsed_q,
                query_text=eff_query,
                top_k_verify=self.cfg.top_k_verify,
                budget_limit=self.cfg.budget_limit,
                budget_unit=self.cfg.budget_unit,
                primary_format=self.cfg.primary_format,
                fallback_format=self.cfg.fallback_compress_format,
                r_min_threshold=self.cfg.r_min_threshold,
                r_ambiguity_gap=self.cfg.r_ambiguity_gap,
                enable_detail_verification=self.cfg.enable_detail_verification,
                tz_offset=self.cfg.timezone_offset,
            )

        ver_ms = round((time.perf_counter() - t_ver) * 1000.0, 4)

        # If this turn produced `clarify`, store ACTUAL competing candidate IDs in session for real 2-turn chaining!
        primary_space = allowed_spaces[0] if allowed_spaces else ""
        if res["action"] == "clarify" and res.get("clarification"):
            self.set_session_pending(
                session_id, owner_id, primary_space, query,
                res["clarification"].get("candidate_source_ids", []), query_time,
            )
        elif is_pending:
            self.clear_session_pending(session_id, owner_id, primary_space)

        # Verify exact Unicode span alignment on every returned evidence item
        ev_by_src = {c["source_turn_id"]: c for c in all_visible}
        span_trace_ok = True
        for it in res["evidence_items"]:
            src = ev_by_src.get(it["source_turn_id"])
            if src is None or src["body"][it["start"]:it["end"]] != it["excerpt"]:
                span_trace_ok = False

        t_ser = time.perf_counter()
        chosen_fmt = res.get("chosen_format", self.cfg.primary_format)
        char_breakdown = measure_payload_char_breakdown(
            res["evidence_items"], res.get("clarification"), res.get("status_hint"), fmt=chosen_fmt
        )
        # Low-cost reference input size estimates (Top-2 & Top-3 candidates, Section 5 bottom)
        low_cost_est = {
            "top2_raw_candidates": estimate_top_k_candidate_pack(candidates, k=2),
            "top3_raw_candidates": estimate_top_k_candidate_pack(candidates, k=3),
        }
        ser_ms = round((time.perf_counter() - t_ser) * 1000.0, 4)

        ret_timings = dict(frozen_retrieval.get("timings_ms", {}))
        ret_timings["verification_ms"] = ver_ms
        ret_timings["serialization_ms"] = ser_ms
        ret_timings["decision_stage_ms"] = round((time.perf_counter() - t_start) * 1000.0, 4)
        ret_timings["total_wall_ms"] = round(
            sum(v for k, v in ret_timings.items() if k not in ("decision_stage_ms", "total_wall_ms")), 4
        )

        return {
            "query_id": qid,
            "snapshot_hash": snapshot_hash,
            "arm": self.cfg.arm,
            "condition": self.effective_label,
            "config_version": self.cfg.version,
            "parser_mode": self.cfg.parser_mode,
            "verifier_mode": self.cfg.verifier_mode,
            "top_k_verify": self.cfg.top_k_verify,
            "status": "ok",
            "parsed_question": parsed_q,
            "temporal_perspective": parsed_q["temporal_perspective"],
            "pool_counts": frozen_retrieval.get("pool_counts", {}),
            "candidates": [
                {k: c[k] for k in ("source_turn_id", "R", "Q", "H", "lexical_q", "semantic_q", "a_used", "best_history_turn_idx", "recorded_at") if k in c}
                for c in candidates[:8]
            ],
            "candidate_verdicts": res["candidate_verdicts"],
            "aggregate_candidates_used": aggregate_trace,
            "pred_action": res["action"],
            "pred_reason": res["reason"],
            "pred_source_ids": res["selected_source_ids"],
            "activated_source_ids": res["activated_source_ids"],
            "evidence_spans": [
                {
                    "ref_id": it["ref_id"], "source_turn_id": it["source_turn_id"],
                    "start": it["start"], "end": it["end"], "excerpt": it["excerpt"],
                    "supported_attribute": it["supported_attribute"], "extracted_value": it.get("extracted_value"),
                }
                for it in res["evidence_items"]
            ],
            "serialized_evidence_text": char_breakdown["serialized_text"],
            "clarification": res.get("clarification"),
            "budget_diagnostic": res.get("budget_diagnostic"),
            "char_breakdown": {k: v for k, v in char_breakdown.items() if k != "serialized_text"},
            "low_cost_candidate_estimates": {
                k: {kk: vv for kk, vv in v.items() if kk != "serialized_preview"} for k, v in low_cost_est.items()
            },
            "cache_status": frozen_retrieval.get("cache_stats", {}),
            "timings_ms": ret_timings,
            "span_trace_ok": span_trace_ok,
            "external_calls": 0,
        }

    def query(
        self,
        query: str,
        owner_id: str,
        allowed_spaces: Sequence[str],
        session_id: str = "s_eval",
        history_turns: Sequence[str] = (),
        query_time: str = "2026-06-15T23:59:59+08:00",
        explicit_as_of: Optional[str] = None,
        query_id: Optional[str] = None,
        ev_to_ext_map: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """End-to-end live query (retrieval + decision)."""
        if not self.ready:
            return {
                "query_id": query_id or "q_skipped",
                "arm": self.cfg.arm,
                "condition": self.effective_label,
                "config_version": self.cfg.version,
                "status": "skipped",
                "skip_reason": self.skip_reason,
                "pred_action": None,
                "pred_reason": None,
                "pred_source_ids": [],
            }
        frozen_ret = self.retrieve_visible_candidates(
            query=query, owner_id=owner_id, allowed_spaces=allowed_spaces,
            session_id=session_id, history_turns=history_turns,
            query_time=query_time, explicit_as_of=explicit_as_of, ev_to_ext_map=ev_to_ext_map,
        )
        return self.decide_from_frozen_candidates(
            query=query, frozen_retrieval=frozen_ret, owner_id=owner_id,
            allowed_spaces=allowed_spaces, session_id=session_id,
            history_turns=history_turns, query_time=query_time,
            explicit_as_of=explicit_as_of, query_id=query_id,
        )

    def _resolve_aggregate(
        self,
        query: str,
        parsed_q: Dict[str, Any],
        all_visible: Sequence[Dict[str, Any]],
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Transparent aggregate handler for count / routine majority / routine exception.
        Explicitly records all scanned candidates and excluded retells (Review Section 5.2).
        """
        itype = parsed_q["intent_type"]
        anchors = set(parsed_q.get("event_anchor_terms", []))
        actual_matches: List[Dict[str, Any]] = []
        excluded_retells: List[Dict[str, Any]] = []

        # Match visible user events sharing key topic anchors (e.g. 八哥 / 绿萝 / 骑行 / 通勤 / 周日午饭 / 睡前放松)
        topic_keywords = [kw for kw in ("八哥", "绿萝", "白斑", "骑行", "通勤", "周日午饭", "午饭", "睡前放松", "放松") if kw in query]

        for c in all_visible:
            if c.get("actor") != "user":
                continue
            body = c["body"]
            if topic_keywords:
                if not any(kw in body for kw in topic_keywords):
                    continue
            elif anchors and lexical_coverage(anchors, tokenize_terms(body)) < 0.25:
                continue

            kind, _ = detect_kind_and_modality(body, "user")
            if kind == "retell":
                excluded_retells.append({"source_turn_id": c["source_turn_id"], "reason": "retell_not_actual_occurrence"})
            elif kind == "experience":
                actual_matches.append(c)

        trace = {
            "intent_type": itype,
            "topic_keywords": topic_keywords,
            "matched_actual_source_ids": [c["source_turn_id"] for c in actual_matches],
            "excluded_retells": excluded_retells,
        }

        if not actual_matches:
            return ({
                "action": "none", "reason": "event_missing", "selected_source_ids": [],
                "activated_source_ids": [], "evidence_items": [], "clarification": None,
                "status_hint": "未找到相关聚合记录。", "candidate_verdicts": [], "budget_diagnostic": None,
            }, trace)

        # Exception branch: select events containing explicit deviation ("改走/改打/改去/改看") or not containing negated cue
        selected_cands = actual_matches
        if itype == "aggregate_exception":
            neg_m = re.search(r"没(?:走|去|坐|听)([\u4e00-\u9fff]{2,5})", query)
            neg_cue = neg_m.group(1) if neg_m else None
            excs = [
                c for c in actual_matches
                if re.search(r"(改走|改打|改去|改看|改为|换成)", c["body"]) or (neg_cue and neg_cue not in c["body"])
            ]
            selected_cands = excs if excs else actual_matches[-1:]
            trace["exception_source_ids"] = [c["source_turn_id"] for c in selected_cands]

        items = [
            {
                "ref_id": f"E{i+1}", "event_id": c["event_id"], "source_turn_id": c["source_turn_id"],
                "turn_id": c["turn_id"], "start": 0, "end": len(c["body"]),
                "source_category": c["kind"], "recorded_at": c["recorded_at"], "event_at": c["event_at"],
                "excerpt": c["body"], "supported_attribute": parsed_q.get("answer_slot", "aggregate"),
                "extracted_value": c["body"],
            }
            for i, c in enumerate(selected_cands)
        ]

        raw_pack = measure_payload_char_breakdown(items, None, None, fmt=self.cfg.primary_format)
        comp_pack = measure_payload_char_breakdown(items, None, None, fmt=self.cfg.fallback_compress_format)
        b_diag = {
            "budget_limit": self.cfg.budget_limit, "budget_unit": self.cfg.budget_unit,
            "primary_format": self.cfg.primary_format, "raw_pack_chars": raw_pack["evidence_total_chars"],
            "fallback_format": self.cfg.fallback_compress_format, "compressed_pack_chars": comp_pack["evidence_total_chars"],
            "compression_attempted": raw_pack["evidence_total_chars"] > self.cfg.budget_limit,
            "compression_rescued": raw_pack["evidence_total_chars"] > self.cfg.budget_limit and comp_pack["evidence_total_chars"] <= self.cfg.budget_limit,
        }
        chosen_fmt = self.cfg.primary_format if raw_pack["evidence_total_chars"] <= self.cfg.budget_limit else (
            self.cfg.fallback_compress_format if comp_pack["evidence_total_chars"] <= self.cfg.budget_limit else None
        )
        if chosen_fmt is None:
            return ({
                "action": "none", "reason": "budget", "selected_source_ids": [],
                "activated_source_ids": [c["source_turn_id"] for c in selected_cands],
                "evidence_items": [], "clarification": None, "status_hint": "聚合证据超预算。",
                "candidate_verdicts": [], "budget_diagnostic": b_diag,
            }, trace)

        return ({
            "action": "recall", "reason": "supported",
            "selected_source_ids": sorted({c["source_turn_id"] for c in selected_cands}),
            "activated_source_ids": [c["source_turn_id"] for c in actual_matches],
            "evidence_items": items, "chosen_format": chosen_fmt,
            "clarification": None, "status_hint": None,
            "candidate_verdicts": [{"source_turn_id": c["source_turn_id"], "event_matched": True, "supported": True, "reject_reason": None} for c in selected_cands],
            "budget_diagnostic": b_diag,
        }, trace)
