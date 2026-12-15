"""EDCA v0.8 M1.3 Seven-Stage Experiment Orchestrator & Breakpoint-Resume Engine.

Executes Section 6 stages with strict budget ceilings (total <= 382 logical requests):
  Stage 0: 4 independent smoke inputs (4 calls, verifies interface & subagent isolation)
  Stage 1: regression_60 pilot_12 x {N, V, K2, K3} (48 calls; cumulative 52)
  Stage 2: regression_60 remaining_48 x {N, V, K2, K3} (192 calls; cumulative 244)
  Stage 3: unseen_24 x {N, V, K2, K3} (96 calls; cumulative 340)
  Stage 4: unseen_f_and_natural_12 x {F} (12 calls; cumulative 352)
  Stage 5: unseen_f_and_natural_12 x {N_natural, K2_natural} (24 calls; cumulative 376)
  Stage 6: H09 real Turn-1 clarify -> 2 independent branches ("会展中心", "博物馆") x {V, K2, K3} (<= 6 calls; cumulative 382)

Key safeguards:
- Parent-side storage of `short_id_map`, `retrieval/`, and `requests/ledger.jsonl` NEVER enters Hydrogen!
- Deterministic seed=42 shuffled dispatch order across conditions within each stage.
- Breakpoint resume keyed by `(request_hash, stage, condition)` so completed requests are NEVER re-sent!
- Hard budget guard stops before exceeding `total_logical_request_cap` (382).
- Never retries a valid/completed request just because an answer looks wrong!
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config_m13 import CONDITION_SPECS, M13Config
from .packer import (
    evaluate_common_trigger,
    pack_candidates_shared_prefix,
    pack_full_visible_history,
)
from .protocol import (
    HydrogenClient,
    build_hydrogen_request_payload,
    compute_request_hash,
    validate_hydrogen_response,
)
from .retriever_m13 import FixedDRetrieverM13


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class M13Orchestrator:
    """Serial single-reader orchestrator with hash-keyed breakpoint persistence."""

    def __init__(
        self,
        m13_root: Path,
        cfg: M13Config,
        retriever: Optional[FixedDRetrieverM13] = None,
        client: Optional[HydrogenClient] = None,
    ) -> None:
        self.root = m13_root
        self.cfg = cfg
        self.retriever = retriever
        self.client = client

        self.prompt_path = self.root / self.cfg.reader_prompt_path
        self.reader_prompt = self.prompt_path.read_text(encoding="utf-8")
        self.prompt_sha256 = hashlib.sha256(self.reader_prompt.encode("utf-8")).hexdigest()[:16]
        self.cfg_hash = self.cfg.config_hash()

        self.ret_dir = self.root / "retrieval"
        self.req_dir = self.root / "requests"
        self.pred_dir = self.root / "predictions"
        self.usage_dir = self.root / "usage"
        for d in (self.ret_dir, self.req_dir, self.pred_dir, self.usage_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Persistent index of already-completed request hashes for zero-duplicate breakpoint resume
        self._completed_hashes: Dict[str, Dict[str, Any]] = {}
        self._load_existing_predictions()

    def _load_existing_predictions(self) -> None:
        for pf in sorted(self.pred_dir.glob("*.jsonl")):
            for row in _load_jsonl(pf):
                rh = row.get("request_hash")
                if rh and row.get("client_status") == "ok":
                    self._completed_hashes[rh] = row

    def total_logical_requests_spent(self) -> int:
        return len(self._completed_hashes)

    # ---------- Step A: Freeze Local Retrievals for a Dataset ----------

    def prepare_retrievals(
        self,
        dataset_name: str,
        turns: Sequence[Dict[str, Any]],
        queries: Sequence[Dict[str, Any]],
        force: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        out_path = self.ret_dir / f"{dataset_name}_fixed_d.json"
        if out_path.exists() and not force:
            return json.loads(out_path.read_text(encoding="utf-8"))

        if self.retriever is None:
            raise RuntimeError("FixedDRetrieverM13 is required to prepare retrievals.")

        results: Dict[str, Dict[str, Any]] = {}
        for q in queries:
            results[q["query_id"]] = self.retriever.retrieve_for_query(turns, q)
        out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        return results

    # ---------- Step B: Build Sanitized Request Packet + Parent Mapping ----------

    def build_condition_packet(
        self,
        stage_name: str,
        dataset_name: str,
        query_rec: Dict[str, Any],
        retrieval_rec: Dict[str, Any],
        visible_turns_all: Sequence[Dict[str, Any]],
        condition: str,
        fmt: str = "trace",
        recent_override: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Build the parent-side ledger entry + strictly sanitized 5-field Hydrogen payload."""
        t_pack0 = time.perf_counter()
        qid = query_rec["query_id"]
        qtext = query_rec["query"]
        qtime = query_rec["query_time"]
        hist_strs = list(query_rec.get("history", []))
        recent_msgs = recent_override if recent_override is not None else [{"role": "user", "content": h} for h in hist_strs]

        snapshot_meta = retrieval_rec["snapshot"]
        has_pend = bool(retrieval_rec.get("has_pending_clarification", False))
        trigger = evaluate_common_trigger(
            query=qtext, history_turns=hist_strs, query_time=qtime,
            snapshot=snapshot_meta, has_pending_clarification=has_pend,
            explicit_as_of=query_rec.get("snapshot_ops", {}).get("as_of"),
        )

        # Deterministic per-request seed for short-ID assignment (does NOT leak condition/rank!)
        req_seed = f"{self.cfg.seed}|{stage_name}|{qid}|{condition}|{fmt}"

        pack_info: Dict[str, Any]
        not_fit = False

        if condition == "N":
            pack_info = {
                "records_text": "", "sent_count": 0, "budget_blocked": False,
                "truncated_by_budget": False, "short_id_map": {}, "sent_items": [],
                "pre_budget_candidates": [],
                "char_accounting": {"body_chars": 0, "meta_chars": 0, "newline_chars": 0, "total_records_chars": 0},
            }
        elif condition == "V":
            v_cands = retrieval_rec.get("v_m12_b_reference", {}).get("v_verified_candidates", [])
            if trigger["allow_memory"] and v_cands:
                pack_info = pack_candidates_shared_prefix(
                    v_cands, qtext, max_k=len(v_cands),
                    budget_chars=self.cfg.budget_chars,
                    max_single_record_chars=self.cfg.max_single_record_chars,
                    request_seed=req_seed,
                )
            else:
                pack_info = {
                    "records_text": "", "sent_count": 0, "budget_blocked": False,
                    "truncated_by_budget": False, "short_id_map": {}, "sent_items": [],
                    "pre_budget_candidates": [],
                    "char_accounting": {"body_chars": 0, "meta_chars": 0, "newline_chars": 0, "total_records_chars": 0},
                }
        elif condition in ("K2", "K3"):
            max_k = 2 if condition == "K2" else 3
            if trigger["allow_memory"]:
                # Use SHARED request_seed base for K2 and K3 content, distinct short IDs per request!
                pack_info = pack_candidates_shared_prefix(
                    retrieval_rec["ranked_candidates"], qtext, max_k=max_k,
                    budget_chars=self.cfg.budget_chars,
                    max_single_record_chars=self.cfg.max_single_record_chars,
                    request_seed=req_seed,
                )
            else:
                pack_info = {
                    "records_text": "", "sent_count": 0, "budget_blocked": False,
                    "truncated_by_budget": False, "short_id_map": {}, "sent_items": [],
                    "pre_budget_candidates": [],
                    "char_accounting": {"body_chars": 0, "meta_chars": 0, "newline_chars": 0, "total_records_chars": 0},
                }
        elif condition == "F":
            vis_id_set = set(retrieval_rec.get("visible_turn_ids", []))
            vis_turns = [t for t in visible_turns_all if t["turn_id"] in vis_id_set]
            # Apply append_ops if any
            ops = query_rec.get("snapshot_ops", {})
            if ops.get("append_turn_id"):
                vis_turns = [
                    {**t, "text": t["text"] + ops["append_text"]} if t["turn_id"] == ops["append_turn_id"] else t
                    for t in vis_turns
                ]
            if trigger["allow_memory"] or snapshot_meta.get("visible_count", 0) > 0:
                # Condition F enforces user opt-out / visibility, NOT relevance filtering!
                if snapshot_meta.get("user_memory_opt_out") or snapshot_meta.get("unresolved_temporal_reason"):
                    vis_turns = []
                pack_info = pack_full_visible_history(
                    vis_turns, hist_strs, max_context_chars=self.cfg.full_history_max_chars, request_seed=req_seed
                )
                not_fit = bool(pack_info.get("not_fit", False))
            else:
                pack_info = {
                    "records_text": "", "sent_count": 0, "not_fit": False, "short_id_map": {}, "sent_items": [],
                    "char_accounting": {"body_chars": 0, "meta_chars": 0, "newline_chars": 0, "total_records_chars": 0},
                }
        else:
            raise ValueError(f"Unknown condition {condition!r}")

        payload = build_hydrogen_request_payload(
            now=qtime, recent_messages=recent_msgs, question=qtext,
            records_text=pack_info["records_text"], fmt=fmt,
        )
        req_hash = compute_request_hash(payload, self.prompt_sha256, self.cfg_hash)
        # Opaque request ID that leaks neither condition nor query_id!
        opaque_req_id = f"hreq_{hashlib.sha256(f'{stage_name}|{qid}|{condition}|{fmt}|{req_hash}'.encode('utf-8')).hexdigest()[:12]}"
        pack_ms = round((time.perf_counter() - t_pack0) * 1000.0, 4)

        return {
            "request_id": opaque_req_id,
            "request_hash": req_hash,
            "stage": stage_name,
            "dataset": dataset_name,
            "query_id": qid,
            "condition": condition,
            "format": fmt,
            "snapshot_hash": snapshot_meta["snapshot_hash"],
            "temporal": snapshot_meta["temporal"],
            "trigger": trigger,
            "not_fit": not_fit,
            "budget_blocked": bool(pack_info.get("budget_blocked", False)),
            "sent_count": pack_info["sent_count"],
            "short_id_map": pack_info["short_id_map"],
            "sent_items": pack_info["sent_items"],
            "pre_budget_candidates": pack_info.get("pre_budget_candidates", []),
            "char_accounting": {
                **pack_info["char_accounting"],
                "prompt_chars": len(self.reader_prompt),
                "question_chars": len(qtext),
                "recent_chars": sum(len(m["content"]) for m in recent_msgs),
                "full_payload_json_chars": len(json.dumps(payload, ensure_ascii=False)),
            },
            "payload": payload,
            "local_retrieve_ms": retrieval_rec.get("timings_ms", {}).get("total_local_retrieve_ms", 0.0),
            "pack_ms": pack_ms,
        }

    # ---------- Step C: Dispatch Serial Requests with Seed=42 Shuffle & Resume ----------

    def dispatch_packets(
        self,
        packets: Sequence[Dict[str, Any]],
        stage_label: str,
        shuffle_seed: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Dispatch packets serially to Hydrogen with breakpoint resume and 382 hard cap."""
        if self.client is None:
            raise RuntimeError("HydrogenClient is required to dispatch requests.")

        ordered = list(packets)
        if shuffle_seed is not None:
            rng = random.Random(shuffle_seed)
            rng.shuffle(ordered)

        req_ledger_path = self.req_dir / f"{stage_label}_requests.jsonl"
        pred_path = self.pred_dir / f"{stage_label}_predictions.jsonl"
        usage_path = self.usage_dir / f"{stage_label}_usage.jsonl"

        stats = {"total": len(ordered), "completed": 0, "resumed_from_cache": 0, "pending_manual": 0, "not_fit": 0, "errors": 0, "budget_cap_stopped": 0}

        for pkt in ordered:
            rh = pkt["request_hash"]
            if pkt.get("not_fit"):
                stats["not_fit"] += 1
                _append_jsonl(pred_path, {
                    "request_id": pkt["request_id"], "request_hash": rh, "stage": pkt["stage"],
                    "dataset": pkt["dataset"], "query_id": pkt["query_id"], "condition": pkt["condition"],
                    "format": pkt["format"], "snapshot_hash": pkt["snapshot_hash"],
                    "client_status": "not_fit", "parse_ok": False, "act": None, "reply": "", "refs": [], "mapped_source_ids": [],
                })
                continue

            if rh in self._completed_hashes:
                stats["resumed_from_cache"] += 1
                stats["completed"] += 1
                continue

            if self.total_logical_requests_spent() >= self.cfg.total_logical_request_cap:
                stats["budget_cap_stopped"] += 1
                continue

            # Persist parent-side request ledger (strictly outside Hydrogen's reach!)
            _append_jsonl(req_ledger_path, pkt)

            t_disp0 = time.perf_counter()
            resp = self.client.invoke(pkt["payload"], pkt["request_id"])
            disp_ms = round((time.perf_counter() - t_disp0) * 1000.0, 3)

            c_status = resp.get("status", "error")
            if c_status == "pending_manual":
                stats["pending_manual"] += 1
                continue

            sent_sids = list(pkt["short_id_map"].keys())
            parsed = validate_hydrogen_response(resp.get("raw_text", ""), pkt["format"], sent_sids)
            mapped_sources = [pkt["short_id_map"][sid] for sid in (parsed["refs"] or []) if sid in pkt["short_id_map"]]

            pred_row = {
                "request_id": pkt["request_id"],
                "request_hash": rh,
                "stage": pkt["stage"],
                "dataset": pkt["dataset"],
                "query_id": pkt["query_id"],
                "condition": pkt["condition"],
                "format": pkt["format"],
                "snapshot_hash": pkt["snapshot_hash"],
                "sent_count": pkt["sent_count"],
                "budget_blocked": pkt["budget_blocked"],
                "client_status": c_status,
                "client_error": resp.get("error"),
                "retries": resp.get("retries", 0),
                "parse_ok": parsed["parse_ok"],
                "parse_error": parsed["error"],
                "act": parsed["act"],
                "reply": parsed["reply"],
                "refs": parsed["refs"],
                "invalid_refs": parsed["invalid_refs"],
                "mapped_source_ids": mapped_sources,
                "raw_text": parsed["raw_text"],
                "char_accounting": {
                    **pkt["char_accounting"],
                    "reply_chars": len(parsed["reply"]),
                    "raw_output_chars": len(parsed["raw_text"]),
                },
            }
            usage_row = {
                "request_id": pkt["request_id"],
                "request_hash": rh,
                "stage": pkt["stage"],
                "query_id": pkt["query_id"],
                "condition": pkt["condition"],
                "format": pkt["format"],
                "client_status": c_status,
                "retries": resp.get("retries", 0),
                "usage": resp.get("usage", {}),
                "timings_ms": {
                    "local_retrieve_ms": pkt["local_retrieve_ms"],
                    "pack_ms": pkt["pack_ms"],
                    "dispatch_and_reader_ms": disp_ms,
                    "reader_wall_ms": resp.get("reader_wall_ms", disp_ms),
                    "end_to_end_est_ms": round(pkt["local_retrieve_ms"] + pkt["pack_ms"] + disp_ms, 3),
                },
            }
            _append_jsonl(pred_path, pred_row)
            _append_jsonl(usage_path, usage_row)

            if c_status == "ok":
                self._completed_hashes[rh] = pred_row
                stats["completed"] += 1
            else:
                stats["errors"] += 1

        return stats

    # ---------- Stage 0: 4 Independent Smoke Tests with Isolation Canary Check ----------

    def run_stage_0_smoke(self) -> Dict[str, Any]:
        smoke_items = json.loads((self.root / "data" / "smoke_4.json").read_text(encoding="utf-8"))["items"]
        packets: List[Dict[str, Any]] = []
        for idx, smk in enumerate(smoke_items):
            payload = build_hydrogen_request_payload(
                now=smk["now"], recent_messages=smk["recent"], question=smk["question"],
                records_text=smk["records"], fmt=smk["format"],
            )
            # Extract short IDs present in smoke records
            import re
            sids = re.findall(r"\[(r\d+)\|", smk["records"])
            req_hash = compute_request_hash(payload, self.prompt_sha256, self.cfg_hash)
            packets.append({
                "request_id": f"smoke_{idx+1:02d}_{req_hash[:8]}",
                "request_hash": req_hash,
                "stage": "stage_0_smoke",
                "dataset": "smoke_4",
                "query_id": smk["smoke_id"],
                "condition": "SMOKE",
                "format": smk["format"],
                "snapshot_hash": f"smoke_{idx+1}",
                "temporal": {},
                "trigger": {"allow_memory": bool(smk["records"]), "close_reason": None},
                "not_fit": False,
                "budget_blocked": False,
                "sent_count": len(sids),
                "short_id_map": {s: s for s in sids},
                "sent_items": [],
                "pre_budget_candidates": [],
                "char_accounting": {
                    "body_chars": len(smk["records"]), "meta_chars": 0, "newline_chars": 0,
                    "total_records_chars": len(smk["records"]),
                    "prompt_chars": len(self.reader_prompt), "question_chars": len(smk["question"]),
                    "recent_chars": 0, "full_payload_json_chars": len(json.dumps(payload, ensure_ascii=False)),
                },
                "payload": payload,
                "local_retrieve_ms": 0.0,
                "pack_ms": 0.0,
            })
        return self.dispatch_packets(packets, "stage_0_smoke", shuffle_seed=None)

    # ---------- Stage 6: H09 Real 2-Branch Chained Clarification ----------

    def run_stage_6_h09_real_chain(
        self,
        reg_turns: Sequence[Dict[str, Any]],
        reg_queries: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Section 6 Stage 6:
        Reads each condition's (V, K2, K3) ACTUAL Turn-1 H09 reply from Stage 1 predictions.
        ONLY if Turn-1 actually produced `act == 'clarify'`, creates two independent Turn-2 branches
        ("会展中心" and "博物馆") using ONLY that condition's own Turn-1 Q&A + fresh retrieval!
        Never injects H10's prefilled gold candidate list!
        """
        splits = json.loads((self.root / "data" / "fixed_splits.json").read_text(encoding="utf-8"))
        h09_info = splits["h09_real_chained_branches"]
        h09_qid = h09_info["base_query_id"]
        h09_qrec = next(q for q in reg_queries if q["query_id"] == h09_qid)

        # Find Turn-1 H09 predictions across stage_1_pilot_12
        t1_preds = _load_jsonl(self.pred_dir / "stage_1_pilot_12_predictions.jsonl")
        t1_reqs = {r["request_id"]: r for r in _load_jsonl(self.req_dir / "stage_1_pilot_12_requests.jsonl")}

        packets: List[Dict[str, Any]] = []
        skipped_conditions: Dict[str, str] = {}

        for cond in ("V", "K2", "K3"):
            matches = [r for r in t1_preds if r["query_id"] == h09_qid and r["condition"] == cond and r["client_status"] == "ok"]
            if not matches:
                skipped_conditions[cond] = "missing_turn1_H09_prediction"
                continue
            t1 = matches[-1]
            if not t1.get("parse_ok") or t1.get("act") != "clarify":
                skipped_conditions[cond] = f"turn1_did_not_clarify (act={t1.get('act')})"
                continue

            # Genuine Turn-1 normal conversation messages (NO refs/act/internal pack written back!)
            real_t1_recent = [
                {"role": "user", "content": h09_qrec["query"]},
                {"role": "assistant", "content": t1["reply"]},
            ]
            # Parent-side short-term pending state from Turn 1's actual sent items
            t1_req_obj = t1_reqs.get(t1["request_id"], {})
            t1_cand_ids = list(t1_req_obj.get("short_id_map", {}).values())
            pend_state = {"question": h09_qrec["query"], "candidate_turn_ids": t1_cand_ids}

            for br in h09_info["branches"]:
                br_qrec = {
                    "query_id": f"{br['branch_id']}_{cond}",
                    "owner_id": h09_qrec["owner_id"],
                    "allowed_spaces": h09_qrec["allowed_spaces"],
                    "query_time": h09_qrec["query_time"],
                    "history": [h09_qrec["query"]],
                    "query": br["user_reply"],
                    "snapshot_ops": {},
                }
                assert self.retriever is not None
                ret_br = self.retriever.retrieve_for_query(reg_turns, br_qrec, pending_override=pend_state)
                pkt = self.build_condition_packet(
                    stage_name="stage_6_h09_chain", dataset_name="h09_real_chain",
                    query_rec=br_qrec, retrieval_rec=ret_br, visible_turns_all=reg_turns,
                    condition=cond, fmt="trace", recent_override=real_t1_recent,
                )
                packets.append(pkt)

        disp = self.dispatch_packets(packets, "stage_6_h09_chain", shuffle_seed=self.cfg.seed)
        return {"dispatch": disp, "skipped_conditions": skipped_conditions}
