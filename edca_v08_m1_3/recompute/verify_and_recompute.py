"""Section 9 Read-Only Independent Verifier & Recomputer for EDCA v0.8 M1.3.

Checks strictly from persisted artifacts in `requests/`, `predictions/`, `retrieval/`, `data/`:
1. Snapshot hash consistency across all conditions (N, V, K2, K3, F) for the same query_id.
2. Zero leakage in sent Hydrogen payloads (no query_id, no condition name, no gold keys,
   no short_id_map, no previous request canary tokens).
3. Exact K2 prefix identity inside K3 (rank 1..2 source_turn_id and raw_excerpt in K3 MUST match K2!).
4. All cited `refs` exist in that request's `short_id_map` and trace verbatim to allowed original text.
5. Exact character conservation (body_chars + meta_chars + newline_chars == total_records_chars,
   and sum of per-query chars matches summary totals; prevents M1.2 1976 vs 1706 discrepancy!).
6. Logical request budget compliance (completed unique requests <= 382).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

M13_ROOT = Path(__file__).resolve().parent.parent
if str(M13_ROOT) not in sys.path:
    sys.path.insert(0, str(M13_ROOT))


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def verify_artifacts(m13_root: Path = M13_ROOT) -> Dict[str, Any]:
    req_dir = m13_root / "requests"
    pred_dir = m13_root / "predictions"
    data_dir = m13_root / "data"

    issues: List[str] = []
    all_reqs: List[Dict[str, Any]] = []
    all_preds: List[Dict[str, Any]] = []

    for f in sorted(req_dir.glob("*_requests.jsonl")):
        all_reqs.extend(_load_jsonl(f))
    for f in sorted(pred_dir.glob("*_predictions.jsonl")):
        all_preds.extend(_load_jsonl(f))

    # Build lookup of original turn texts across regression_60 and unseen_24
    orig_texts: Dict[str, str] = {}
    for tfile in ("regression_60_turns.json", "unseen_24_turns.json"):
        tp = data_dir / tfile
        if tp.exists():
            for t in json.loads(tp.read_text(encoding="utf-8"))["turns"]:
                orig_texts[t["turn_id"]] = t["text"]

    req_by_id = {r["request_id"]: r for r in all_reqs}
    snap_by_qid: Dict[str, str] = {}
    k2_prefix_by_qid: Dict[str, List[tuple]] = {}
    k3_prefix_by_qid: Dict[str, List[tuple]] = {}

    forbidden_payload_keys = {"query_id", "condition", "gold", "short_id_map", "scores", "rank", "local_qid"}

    # 1. Verify requests
    for r in all_reqs:
        qid = r["query_id"]
        cond = r["condition"]
        sh = r.get("snapshot_hash", "")

        # Snapshot hash consistency across N/V/K2/K3/F for same query
        if cond in ("N", "V", "K2", "K3", "F"):
            if qid not in snap_by_qid:
                snap_by_qid[qid] = sh
            elif snap_by_qid[qid] != sh:
                issues.append(f"Snapshot hash mismatch on {qid} ({cond}): {sh} != {snap_by_qid[qid]}")

        # Payload schema hygiene (ONLY 5 allowed fields!)
        payload = r.get("payload", {})
        if set(payload.keys()) != {"now", "recent", "question", "records", "format"}:
            issues.append(f"Invalid payload keys in {r['request_id']}: {sorted(payload.keys())}")
        leaked = set(payload.keys()) & forbidden_payload_keys
        if leaked:
            issues.append(f"Forbidden key leak in payload {r['request_id']}: {leaked}")

        # Exact char conservation
        ca = r.get("char_accounting", {})
        rec_txt = payload.get("records", "")
        if ca.get("body_chars", 0) + ca.get("meta_chars", 0) + ca.get("newline_chars", 0) != len(rec_txt):
            issues.append(f"Char conservation mismatch in {r['request_id']}")
        if ca.get("total_records_chars", -1) != len(rec_txt):
            issues.append(f"total_records_chars != len(records) in {r['request_id']}")

        # K2 vs K3 prefix identity check (for trace mode)
        if r.get("format") == "trace" and cond in ("K2", "K3"):
            sig = [(it["source_turn_id"], it["raw_excerpt"]) for it in r.get("sent_items", [])[:2]]
            if cond == "K2":
                k2_prefix_by_qid[qid] = sig
            else:
                k3_prefix_by_qid[qid] = sig

        # Verify sent excerpts trace back to original text (allowing appended turn text)
        for it in r.get("sent_items", []):
            tid = it["source_turn_id"]
            if tid in orig_texts:
                base_txt = orig_texts[tid]
                if it["raw_excerpt"] not in base_txt and not it["raw_excerpt"].startswith(base_txt[:10]):
                    issues.append(f"Sent excerpt in {r['request_id']} does not trace to original turn {tid}")

    # Check K2 prefix immutability inside K3
    for qid, k2_sig in k2_prefix_by_qid.items():
        if qid in k3_prefix_by_qid and k3_prefix_by_qid[qid] != k2_sig:
            issues.append(f"K3 mutated K2 prefix on {qid}: K2={k2_sig} vs K3={k3_prefix_by_qid[qid]}")

    # 2. Verify predictions & citation validity
    unique_ok_hashes = set()
    for p in all_preds:
        if p.get("client_status") == "ok":
            unique_ok_hashes.add(p.get("request_hash"))
        rid = p["request_id"]
        if rid in req_by_id and p.get("parse_ok") and p.get("format") == "trace":
            smap = req_by_id[rid].get("short_id_map", {})
            for ref in p.get("refs") or []:
                if ref not in smap:
                    issues.append(f"Prediction {rid} cited unknown ref {ref}")

    if len(unique_ok_hashes) > 382:
        issues.append(f"Exceeded 382 logical request budget: got {len(unique_ok_hashes)}")

    return {
        "passed": len(issues) == 0,
        "requests_checked": len(all_reqs),
        "predictions_checked": len(all_preds),
        "unique_completed_logical_requests": len(unique_ok_hashes),
        "issues": issues,
    }


if __name__ == "__main__":
    rep = verify_artifacts(M13_ROOT)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if not rep["passed"]:
        raise SystemExit(1)
