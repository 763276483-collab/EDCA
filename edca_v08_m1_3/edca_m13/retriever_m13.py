"""Section 2.2 Frozen Fixed-D Retriever & M12_B Verified Reference Adapter for M1.3.

Strict guarantees:
1. Reuses sibling `edca_v08_m1_2` Fixed-D vectorized BGE+lexical retrieval (`0.65 * D + 0.35 * L`,
   Top-12 lexical U Top-12 semantic, history decay 0.80, max 6 turns) without modifying M1.2 code.
2. NEVER mixes M12_D's terminal recall/skip gate into K2/K3!
3. Condition V reuses M12_B's actual verified excerpt on the identical snapshot (empty if M12_B
   did not recall, never telling Hydrogen what M12_B decided).
4. Missing BGE adapter produces explicit `status='skipped'` (NEVER silently falls back to lexical!).
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_M12_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08_m1_2"
_V08_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08"
for _p in (str(_M12_ROOT), str(_V08_ROOT)):
    if Path(_p).exists() and _p not in sys.path:
        sys.path.insert(0, _p)

from edca_m12.config_m12 import M12Config
from edca_m12.engine_m12 import M12Engine
from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter

from .config_m13 import M13Config
from .snapshot import build_visible_snapshot


def compute_retriever_code_hash() -> Dict[str, str]:
    """Export SHA-256 hashes of frozen M1.2 retrieval source files for Section 2.2 auditability."""
    out: Dict[str, str] = {}
    for rel in ("edca_m12/engine_m12.py", "edca_m12/temporal.py", "edca_m12/models_adapter.py"):
        p = _M12_ROOT / rel
        if p.exists():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return out


class FixedDRetrieverM13:
    """Frozen Fixed-D retrieval & M12_B verified-pack generator operating on identical snapshots V_t."""

    def __init__(
        self,
        cfg: M13Config,
        bge_adapter: Optional[FrozenBGEAdapter] = None,
        allow_mock: bool = False,
        lexical_only_override: bool = False,
    ) -> None:
        self.cfg = cfg.clone()
        self.lexical_only_override = lexical_only_override
        self.allow_mock = allow_mock

        if lexical_only_override:
            self.bge: Optional[FrozenBGEAdapter] = None
            self.ready, self.skip_reason = True, None
        else:
            self.bge = bge_adapter
            if self.bge is None or not self.bge.available:
                reason = self.bge.unavailable_reason if self.bge is not None else "BGE adapter not provided"
                self.ready, self.skip_reason = False, f"BGE_unavailable: {reason}"
            elif self.bge.is_mock and not allow_mock:
                self.ready, self.skip_reason = False, "Mock BGE forbidden without allow_mock=True"
            else:
                self.ready, self.skip_reason = True, None

        self._m12_cfg = self._make_m12_cfg()

    def _make_m12_cfg(self) -> M12Config:
        c = M12Config().with_arm("M12_B")
        c.use_bge = not self.lexical_only_override
        c.weight_semantic = self.cfg.weight_semantic
        c.weight_lexical = self.cfg.weight_lexical
        c.top_k_lexical = self.cfg.top_k_lexical
        c.top_k_semantic = self.cfg.top_k_semantic
        c.max_history_turns = self.cfg.max_history_turns
        c.history_decay = self.cfg.history_decay
        c.use_vectorized_numpy = self.cfg.use_vectorized_numpy
        c.budget_limit = self.cfg.budget_chars
        c.bge_model_name = self.cfg.bge_model_name
        c.bge_query_prefix = self.cfg.bge_query_prefix
        c.bge_pooling = self.cfg.bge_pooling
        c.bge_normalize = self.cfg.bge_normalize
        c.bge_max_length = self.cfg.bge_max_length
        c.bge_batch_size = self.cfg.bge_batch_size
        c.bge_num_threads = self.cfg.bge_num_threads
        c.bge_device = self.cfg.bge_device
        return c

    def retrieve_for_query(
        self,
        all_turns: Sequence[Dict[str, Any]],
        query_rec: Dict[str, Any],
        pending_override: Optional[Dict[str, Any]] = None,
        user_memory_opt_out: bool = False,
        denied_turn_ids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Build visible snapshot V_t, run Frozen Fixed-D ranking L_t, and run M12_B reference
        verification for Condition V — all on the EXACT same snapshot V_t!
        """
        t0 = time.perf_counter()
        qid = query_rec["query_id"]
        owner_id = query_rec["owner_id"]
        allowed_spaces = query_rec["allowed_spaces"]
        query_time = query_rec["query_time"]
        history_turns = list(query_rec.get("history", []))
        query_text = query_rec["query"]
        ops = query_rec.get("snapshot_ops", {})

        del_ids = [ops["delete_turn_id"]] if ops.get("delete_turn_id") else []
        app_ops = {ops["append_turn_id"]: ops["append_text"]} if ops.get("append_turn_id") else {}
        explicit_as_of = ops.get("as_of")

        # Pending clarification state (from real turn-1 override or explicit H10 compatibility fixture)
        pend = pending_override if pending_override is not None else ops.get("pending")
        eff_query_for_temporal = f"{pend['question']} {query_text}" if pend else query_text

        # Step 1: Build hard-filtered visible snapshot V_t BEFORE retrieval!
        snapshot = build_visible_snapshot(
            all_turns=all_turns,
            owner_id=owner_id,
            allowed_spaces=allowed_spaces,
            query=eff_query_for_temporal,
            query_time=query_time,
            explicit_as_of=explicit_as_of,
            deleted_turn_ids=del_ids,
            denied_turn_ids=denied_turn_ids,
            append_ops=app_ops,
            user_memory_opt_out=user_memory_opt_out,
            tz_offset=self.cfg.timezone_offset,
        )

        if not self.ready:
            return {
                "query_id": qid,
                "status": "skipped",
                "skip_reason": self.skip_reason,
                "snapshot": snapshot,
                "ranked_candidates": [],
                "v_verified_candidates": [],
            }

        # Step 2: Run Fixed-D vectorized retrieval strictly over snapshot["visible_turns"]
        eng = M12Engine(config=self._m12_cfg, bge_adapter=self.bge, allow_mock=self.allow_mock)
        b_info = eng.batch_ingest_turns(snapshot["visible_turns"])
        ev_to_ext = b_info["ev_to_ext"]

        sess = f"m13_ret_{qid}"
        if pend is not None:
            # Re-verify pending candidate IDs against current visible snapshot V_t!
            vis_id_set = {t["turn_id"] for t in snapshot["visible_turns"]}
            valid_pend_ids = [cid for cid in pend.get("candidate_turn_ids", []) if cid in vis_id_set]
            eng.set_session_pending(sess, owner_id, allowed_spaces[0], pend["question"], valid_pend_ids, query_time)

        frozen_ret = eng.retrieve_visible_candidates(
            query=query_text,
            owner_id=owner_id,
            allowed_spaces=allowed_spaces,
            session_id=sess,
            history_turns=history_turns,
            query_time=query_time,
            explicit_as_of=snapshot["temporal"]["knowledge_cutoff"],
            ev_to_ext_map=ev_to_ext,
        )

        # Step 3: Run M12_B verifier on the identical frozen_ret to supply Condition V's verified excerpt!
        m12_b_dec = eng.decide_from_frozen_candidates(
            query=query_text,
            frozen_retrieval=frozen_ret,
            owner_id=owner_id,
            allowed_spaces=allowed_spaces,
            session_id=sess,
            history_turns=history_turns,
            query_time=query_time,
            explicit_as_of=snapshot["temporal"]["knowledge_cutoff"],
            query_id=qid,
        )
        eng.close()

        # Extract V condition candidates ONLY if M12_B actually produced recall + verified spans
        v_candidates: List[Dict[str, Any]] = []
        vis_map = {t["turn_id"]: t for t in snapshot["visible_turns"]}
        if m12_b_dec["pred_action"] == "recall" and m12_b_dec.get("evidence_spans"):
            for sp in m12_b_dec["evidence_spans"]:
                tid = sp["source_turn_id"]
                src = vis_map.get(tid)
                if src is not None:
                    v_candidates.append({
                        "source_turn_id": tid,
                        "actor": src.get("actor", "user"),
                        "recorded_at": src.get("recorded_at", ""),
                        "body": sp["excerpt"],  # Keeps M12_B's actual verified excerpt (Section 3 Fairness #1)
                        "full_body": src["text"],
                        "start": sp["start"],
                        "end": sp["end"],
                    })

        dt_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "query_id": qid,
            "status": "ok",
            "retriever_mode": "lexical_only_override" if self.lexical_only_override else ("mock_bge" if (self.bge and self.bge.is_mock) else "fixed_d_frozen_bge"),
            "retriever_code_hashes": compute_retriever_code_hash(),
            "snapshot": {k: v for k, v in snapshot.items() if k != "visible_turns"},
            "visible_turn_ids": [t["turn_id"] for t in snapshot["visible_turns"]],
            "has_pending_clarification": pend is not None,
            "pool_counts": frozen_ret["pool_counts"],
            "a_used": frozen_ret["a_used"],
            "ranked_candidates": frozen_ret["candidates"],
            "v_m12_b_reference": {
                "pred_action": m12_b_dec["pred_action"],
                "pred_reason": m12_b_dec["pred_reason"],
                "pred_source_ids": m12_b_dec["pred_source_ids"],
                "v_verified_candidates": v_candidates,
            },
            "timings_ms": {
                **frozen_ret["timings_ms"],
                "m12_b_verify_ms": m12_b_dec["timings_ms"].get("verification_ms", 0.0),
                "total_local_retrieve_ms": dt_ms,
            },
        }
