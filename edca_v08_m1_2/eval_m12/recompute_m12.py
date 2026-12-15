"""Independent Verifier & Recomputer for EDCA v0.8 M1.2 raw JSONL predictions."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

M12_ROOT = Path(__file__).resolve().parent.parent
if str(M12_ROOT) not in sys.path:
    sys.path.insert(0, str(M12_ROOT))

from eval_m12.scorer_m12 import score_m12_predictions


def verify_and_recompute_m12(pred_dir: Path, data_dir: Path, prefix: str = "reg_60_") -> Dict[str, Any]:
    gold = json.loads((data_dir / "challenge_gold.json").read_text(encoding="utf-8"))["gold"]
    turns = json.loads((data_dir / "challenge_turns.json").read_text(encoding="utf-8"))["turns"]
    turn_rec_map = {t["turn_id"]: t["recorded_at"] for t in turns}

    pred_files = sorted(pred_dir.glob(f"{prefix}*.jsonl"))
    issues: List[str] = []
    ref_snapshots: Dict[str, str] = {}
    ref_top3_cands: Dict[str, List[str]] = {}
    recomputed: Dict[str, Any] = {}

    for pf in pred_files:
        arm = pf.stem.replace(prefix, "")
        rows = [json.loads(line) for line in pf.read_text(encoding="utf-8").splitlines() if line.strip()]
        seen = set()
        for r in rows:
            qid = r["query_id"]
            if qid in seen:
                issues.append(f"{pf.name}: duplicate query_id {qid}")
            seen.add(qid)
            sh = r.get("snapshot_hash", "")
            if qid not in ref_snapshots:
                ref_snapshots[qid] = sh
            elif ref_snapshots[qid] != sh:
                issues.append(f"{pf.name}: snapshot_hash mismatch on {qid}")

            top3 = [c["source_turn_id"] for c in r.get("candidates", [])[:3]]
            if qid not in ref_top3_cands:
                ref_top3_cands[qid] = top3
            elif ref_top3_cands[qid] != top3:
                issues.append(f"{pf.name}: frozen top-3 candidate order mismatch on {qid} ({top3} != {ref_top3_cands[qid]})")

        sc = score_m12_predictions(rows, gold, turn_recorded_at_map=turn_rec_map)
        if sc["overall"]["temporal_violations"] > 0:
            issues.append(f"{pf.name}: {sc['overall']['temporal_violations']} temporal boundary violations!")
        recomputed[arm] = {k: v for k, v in sc.items() if k != "scored_rows"}

    return {"passed": len(issues) == 0, "files_checked": len(pred_files), "issues": issues, "recomputed": recomputed}


if __name__ == "__main__":
    rep = verify_and_recompute_m12(M12_ROOT / "predictions", M12_ROOT / "data")
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if not rep["passed"]:
        raise SystemExit(1)
