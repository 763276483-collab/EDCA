"""Section 2.1 Strict Visible Memory Snapshot Builder (V_t) & Unresolved Cutoff Guard.

Constructs:
  V_t = { m_i : u_i == u, s_i in S, r_i <= t_k, allowed(m_i, t_q) == 1, deleted(m_i, t_q) == 0 }
BEFORE any ranking, packing, caching, or clarification cue generation.
NEVER uses gold `forbidden_turn_ids` as an online filter!
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_M12_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08_m1_2"
_V08_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08"
for _p in (str(_M12_ROOT), str(_V08_ROOT)):
    if Path(_p).exists() and _p not in sys.path:
        sys.path.insert(0, _p)

from edca_m12.temporal import TemporalPerspective, iso_lte, resolve_temporal_perspective


def detect_unresolved_historical_cutoff(query: str, temporal: TemporalPerspective) -> Optional[str]:
    """Section 2.1: If user explicitly asks for a historical knowledge cutoff ('当时已知'/'那时你知道')
    yet NO concrete date could be resolved, flag unresolved cutoff so we NEVER leak post-cutoff facts!
    """
    has_known_then = bool(
        re.search(r"(当时已知|当时知道|那时已知|那时你知道|截止当时|在当时看|当时收到的消息)", query)
    )
    if has_known_then and temporal.parsed_date is None and temporal.explicit_as_of is None:
        return "unresolved_historical_knowledge_cutoff"
    return None


def build_visible_snapshot(
    all_turns: Sequence[Dict[str, Any]],
    owner_id: str,
    allowed_spaces: Sequence[str],
    query: str,
    query_time: str,
    explicit_as_of: Optional[str] = None,
    deleted_turn_ids: Optional[Sequence[str]] = None,
    denied_turn_ids: Optional[Sequence[str]] = None,
    append_ops: Optional[Dict[str, str]] = None,
    user_memory_opt_out: bool = False,
    tz_offset: str = "+08:00",
) -> Dict[str, Any]:
    """Construct the exact visible memory snapshot V_t and its deterministic SHA-256 hash."""
    temporal = resolve_temporal_perspective(query, query_time, explicit_as_of=explicit_as_of, tz_offset=tz_offset)
    unresolved_reason = detect_unresolved_historical_cutoff(query, temporal)

    del_set = set(deleted_turn_ids or [])
    deny_set = set(denied_turn_ids or [])
    space_set = set(allowed_spaces)
    app_map = append_ops or {}

    visible_turns: List[Dict[str, Any]] = []
    excluded_counts = {"wrong_owner": 0, "wrong_space": 0, "deleted": 0, "denied": 0, "after_cutoff": 0}

    if user_memory_opt_out or unresolved_reason is not None:
        # Hard deny or unresolved historical cutoff -> visible external memory set MUST be empty!
        visible_turns = []
    else:
        for t in all_turns:
            tid = t["turn_id"]
            if t.get("owner_id") != owner_id:
                excluded_counts["wrong_owner"] += 1
                continue
            if t.get("space") not in space_set:
                excluded_counts["wrong_space"] += 1
                continue
            if tid in del_set or t.get("deleted_at") is not None:
                excluded_counts["deleted"] += 1
                continue
            if tid in deny_set or t.get("retention") == "disabled" or t.get("allowed", 1) == 0:
                excluded_counts["denied"] += 1
                continue
            if not iso_lte(t.get("recorded_at"), temporal.knowledge_cutoff):
                excluded_counts["after_cutoff"] += 1
                continue

            rec = dict(t)
            if tid in app_map:
                rec["text"] = rec["text"] + app_map[tid]
            visible_turns.append(rec)

    visible_turns.sort(key=lambda x: (x.get("recorded_at", ""), x["turn_id"]))

    snapshot_fingerprint = {
        "owner_id": owner_id,
        "allowed_spaces": sorted(space_set),
        "knowledge_cutoff": temporal.knowledge_cutoff,
        "effective_date": temporal.effective_date,
        "temporal_mode": temporal.mode,
        "user_memory_opt_out": user_memory_opt_out,
        "unresolved_temporal": unresolved_reason,
        "visible_turns": [(t["turn_id"], t["recorded_at"], t["text"]) for t in visible_turns],
    }
    snapshot_hash = hashlib.sha256(
        json.dumps(snapshot_fingerprint, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "snapshot_hash": snapshot_hash,
        "temporal": temporal.to_dict(),
        "unresolved_temporal_reason": unresolved_reason,
        "user_memory_opt_out": user_memory_opt_out,
        "visible_turns": visible_turns,
        "visible_count": len(visible_turns),
        "excluded_counts": excluded_counts,
    }
