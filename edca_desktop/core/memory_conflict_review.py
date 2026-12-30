"""Desktop-only comparison of one visible conflict edge at a time.

The typed decision uses the same conflict transaction as the existing local
editor. A one-step undo stores just the old flags in RAM for 90 seconds. Any
intervening memory edit, scope change, DB switch or restart invalidates it.
"""
import json
import secrets
import time

from .memory_clock import safe_parse_dt
from .memory_lineage import digest, mirror_revision

_MAX_TEXT = 65536
_UNDO_SECONDS = 90
_INVALID = (400, {"error": "核对请求无效。", "code": "invalid_review"})
_CHANGED = (409, {"error": "记录或关联已变化，请重新核对。", "code": "review_changed"})
_NO_UNDO = (409, {"error": "记忆库已变化或已超过撤回时间，请重新核对。", "code": "undo_unavailable"})
_REASONS = {
    "conflicting_value_same_subject": "同一项设置出现不同数值",
    "mutually_exclusive_assignment": "同一项设置出现不同取值",
    "swapped_binding_or_order": "对象和取值的对应关系可能相反",
    "reversed_or_swapped_values": "数值的先后顺序可能相反",
    "shared_exclusive_setting": "编号不同，但同一共享设置的取值相互冲突",
    "revised_member": "其中一条已修正，请核对两条记录现在是否仍然冲突",
    "opposite_polarity": "两条记录的要求可能相反",
    "antonym_attribute_conflict": "同一属性可能出现相反描述",
}
# Use actual visible endpoints, not the historical group ID. Edge insertions
# and removals can join or separate components without changing that ID.
_VISIBLE = """
 SELECT c.* FROM memory_conflicts c
 JOIN spaces s ON s.space_id=c.space_id AND s.excluded=0
 JOIN memories a ON a.memory_id=c.memory_a_id AND a.space_id=c.space_id
 JOIN memories b ON b.memory_id=c.memory_b_id AND b.space_id=c.space_id
 WHERE c.status='unresolved' AND a.deleted_at IS NULL AND b.deleted_at IS NULL
 AND a.kind<>'fused' AND b.kind<>'fused'
 AND a.status IN ('pending_confirm','active') AND b.status IN ('pending_confirm','active')
 AND a.memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)
 AND b.memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)
"""


def _current(row, now):
    r, e = (safe_parse_dt(row[key]) for key in ("recorded_at", "effective_at"))
    return bool(r and e and r <= now and e <= now and not row["valid_to"]
                and row["status"] in ("active", "pending_confirm") and not row["pending_before_revision"])


def _view(row):
    def labels(key):
        try:
            values = json.loads(row[key] or "[]")
        except (TypeError, ValueError):
            return []
        if not isinstance(values, list):
            return []
        return [v for v in values[:12] if isinstance(v, str) and 0 < len(v) <= 96]

    result = {k: row[k] for k in ("memory_id", "speaker", "source_agent", "recorded_at", "effective_at",
                                   "category", "curation_status", "kind", "modality", "pinned", "valid_to")}
    result["pinned"] = bool(result["pinned"])
    result["entities"], result["keywords"] = labels("entities_json"), labels("keywords_json")
    result["truncated"] = False
    for k in ("summary", "verbatim_quote"):
        value = row[k] or ""
        result[k] = value[:_MAX_TEXT]
        result["truncated"] |= len(value) > _MAX_TEXT
    return result


def _single_revision(db, edge, row):
    """A reviewed manual correction can replace a disputed leaf, never a fork."""
    if not row["supersedes_id"]:
        return True
    if edge["reason"] != "revised_member" or row["source_agent"] != "user_revision":
        return False
    from .memory_lineage import POINT_VISIBLE
    child = row
    for _ in range(64):
        key = child["supersedes_id"]
        if not key:
            return True
        parent = db.conn.execute(
            "SELECT supersedes_id,pending_before_revision FROM memories WHERE memory_id=? AND space_id=? "
            f"AND status='superseded' AND deleted_at IS NULL AND {POINT_VISIBLE}",
            (key, edge["space_id"])).fetchone()
        if not parent or not parent["pending_before_revision"]:
            return False
        if db.conn.execute("SELECT COUNT(*) FROM memories WHERE supersedes_id=?", (key,)).fetchone()[0] != 1:
            return False
        child = parent
    return False


def _pair(db, edge, a, b):
    from .db import now_iso
    sid, cid = edge["space_id"], edge["conflict_id"]
    space = db.conn.execute("SELECT name FROM spaces WHERE space_id=? AND excluded=0", (sid,)).fetchone()
    if not space or any(r is None or r["space_id"] != sid or r["kind"] == "fused"
                        or r["status"] not in ("active", "pending_confirm") for r in (a,b)):
        return None
    ids = (a["memory_id"], b["memory_id"])
    siblings = [tuple(r) for r in db.conn.execute(
        "SELECT conflict_id,version FROM memory_conflicts WHERE status='unresolved' AND conflict_id<>? "
        "AND (memory_a_id IN (?,?) OR memory_b_id IN (?,?)) ORDER BY conflict_id", (cid,*ids,*ids))]
    now = safe_parse_dt(now_iso())
    cards = [_view(a), _view(b)]
    current = all(_current(r, now) for r in (a,b))
    movable = (current and not any(v["truncated"] for v in cards)
               and all(edge[k] in ("active", "pending_confirm") for k in ("prev_status_a", "prev_status_b")))
    # A choice may retire the other version. Never cascade that choice onto
    # another edge, pinned memory, plan, scheduled replacement or old branch.
    selectable = bool(movable and not siblings and all(
        not r["pinned"] and _single_revision(db, edge, r) and r["speaker"] == "user"
        and r["kind"] not in ("plan", "event") and r["modality"] in ("actual", "current")
        and (r["verbatim_quote"] or "").strip() for r in (a,b)))
    # Bind to broad visibility resets (including a briefly excluded space)
    # and external SQLite writes. Ordinary insertions use per-space counters
    # and do not invalidate an unrelated, otherwise identical comparison.
    db_id, generation, _, external, raw, permission, _ = db.graph_state()
    token = digest(["conflict-review-v1", db_id, generation, external, raw, permission,
                    getattr(db, "_comparison_epoch", 0),
                    space[0], dict(edge), mirror_revision(a), mirror_revision(b), siblings, movable, selectable])
    return dict(conflict_id=cid, version=int(edge["version"]), space_id=sid, space_name=space[0],
                reason=_REASONS.get(edge["reason"], "两条记录可能描述了不同的要求"),
                members=cards, related=bool(siblings), can_select=selectable, can_unlink=bool(movable),
                preview_token=token)


def _preview(db, body):
    if set(body) - {"space_id", "memory_id", "index"}:
        return _INVALID
    space, mid, pos = body.get("space_id", "all"), body.get("memory_id", ""), body.get("index", 0)
    if (not isinstance(space, str) or not space or len(space)>256 or not isinstance(mid, str)
            or len(mid)>256 or type(pos) is not int or pos<0):
        return _INVALID
    with db._lock:
        stamp = db.graph_state()
        if stamp[-1]:
            return _CHANGED
        sql, params = _VISIBLE, []
        if space != "all":
            sql += " AND c.space_id=?"
            params.append(space)
        if mid:
            sql += " AND (c.memory_a_id=? OR c.memory_b_id=?)"
            params.extend((mid,mid))
        n = db.conn.execute("SELECT COUNT(*) FROM (" + sql + ")", params).fetchone()[0]
        pos = max(0, min(pos, n-1))
        pair = None
        if n:
            edge = db.conn.execute(sql + " ORDER BY c.updated_at DESC,c.conflict_id LIMIT 1 OFFSET ?",
                                   (*params,pos)).fetchone()
            if not edge:
                return _CHANGED
            rows = [db.conn.execute("SELECT * FROM memories WHERE memory_id=?", (edge[k],)).fetchone()
                    for k in ("memory_a_id","memory_b_id")]
            pair = _pair(db, edge, *rows)
            if not pair:
                return _CHANGED
        if stamp != db.graph_state():
            return _CHANGED
        return 200, dict(index=pos, total=n, pair=pair)


def check_decision(db, edge, left, right, token, action):
    """Inside BEGIN IMMEDIATE, reread the whole comparison, including neighbors."""
    pair = _pair(db, edge, left, right)
    if (action not in ("unlink", "select") or not pair or not pair["can_" + action]
            or pair["preview_token"] != token):
        return None
    flags = [(r["status"], r["curation_status"], r["valid_to"], r["pending_before_revision"], r["memory_id"]) for r in (left,right)]
    return (db.graph_state()[3], edge["conflict_id"], edge["version"]+1, edge["space_id"], flags)


def after_commit(db, previous):
    """Called under the writer lock, after generation counters have advanced."""
    undo = secrets.token_hex(16)
    stamp = db.graph_state()
    if stamp[3] != previous[0]:
        db._review_undo = None
        return 200, dict(ok=True, undo=None, seconds=0)
    db._review_undo = (undo, time.monotonic()+_UNDO_SECONDS, stamp, previous[1:])
    return 200, dict(ok=True, undo=undo, seconds=_UNDO_SECONDS)


def _undo(db, key):
    from .db import now_iso
    with db._lock:
        saved = getattr(db, "_review_undo", None)
        if not saved or key != saved[0] or db.conn.in_transaction:
            return _NO_UNDO
        _, until, stamp, (cid, version, space, flags) = saved
        db._review_undo = None
        if time.monotonic() > until or stamp != db.graph_state():
            return _NO_UNDO
        before = db.conn.total_changes
        db.conn.execute("BEGIN IMMEDIATE")
        try:
            if db.graph_state()[:-1] != stamp[:-1] or time.monotonic() > until:
                return _NO_UNDO
            changed = db.conn.execute(
                "UPDATE memory_conflicts SET status='unresolved', winner_memory_id=NULL, resolution_note='', "
                "resolved_at=NULL,resolved_by=NULL,updated_at=?,version=version+1 WHERE conflict_id=? AND version=? "
                "AND status IN ('resolved_selected','resolved_unlinked')", (now_iso(), cid, version))
            if changed.rowcount != 1:
                return _NO_UNDO
            for record in flags:
                changed = db.conn.execute(
                    "UPDATE memories SET status=?, curation_status=?, valid_to=?, pending_before_revision=? WHERE memory_id=? "
                    "AND space_id=? AND deleted_at IS NULL", (*record,space))
                if changed.rowcount != 1:
                    return _NO_UNDO
            db.conn.commit()
            db.mark_memories_dirty((space,), tc_before=before)
            return 200, {"ok": True}
        finally:
            if db.conn.in_transaction:
                db.conn.rollback()


def handle(db, body):
    if not isinstance(body,dict):
        return _INVALID
    if "undo" in body:
        return _undo(db, body["undo"]) if set(body)=={"undo"} and isinstance(body["undo"], str) else _INVALID
    if "action" not in body:
        return _preview(db, body)
    permitted = {"action","conflict_id","version","preview_token","winner_memory_id"}
    action, winner = body.get("action"), body.get("winner_memory_id")
    if (set(body)-permitted or type(body.get("version")) is not int
            or not all(isinstance(body.get(k),str) and 1<=len(body[k])<=256 for k in ("conflict_id","preview_token"))
            or action not in ("select","unlink") or (action=="select" and not isinstance(winner,str))
            or (action=="unlink" and winner is not None)):
        return _INVALID
    code, result = db.resolve_conflict(body["conflict_id"],action,expected_version=body["version"],
        winner_memory_id=winner,review_token=body["preview_token"],resolved_by="local_comparison")
    if code==409 or code==404:
        return _CHANGED
    return (code,result) if code==200 else _INVALID
