"""Read-only, single-space comparison of what was known and what was true.

Local UI only. The result is reconstructed from retained originals and formal
version links. It never un-deletes, un-excludes or rewrites an entry, and
never starts a model, issues a delivery or exposes a quoted message.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from .memory_clock import parse_iso_dt, safe_parse_dt
from .memory_time import prepare_revisions
from . import memory_claims
from .recall_rules import checked_focus, norm_tag, tag_set

_ZONE = timezone(timedelta(hours=8))
_PAGE = 24
_INVALIDATED = (409, {"error": "记忆范围发生了变化，请刷新后重试。", "code": "changed"})


def _parse(body, now):
    if not isinstance(body, dict):
        raise ValueError("请指定回看条件。")
    space = body.get("space_id")
    if not isinstance(space, str) or not space.strip() or len(space) > 128 or space == "all":
        raise ValueError("请先选择一个记忆空间。")
    day = body.get("date")
    minute = body.get("minute", "")
    if (not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day)
            or not isinstance(minute, str) or (minute and not re.fullmatch(r"[0-9]{2}:[0-9]{2}", minute))):
        raise ValueError("请选择日期和有效的时刻。")
    at = parse_iso_dt(day+"T"+(minute or "23:59")+":59.999999+08:00")
    now = now.astimezone(_ZONE)
    if at.date() > now.date() or (minute and at.replace(second=0, microsecond=0) > now):
        raise ValueError("回看的时间不能晚于现在。")
    at = min(now, at)
    view = body.get("view", "known")
    changes = body.get("changes_only", False)
    page, revision = body.get("page", 0), body.get("revision", "")
    if (view not in ("known", "review", "current") or type(changes) is not bool
            or (changes and view == "current") or type(page) is not int or not 0 <= page <= 1000000
            or not isinstance(revision, str) or len(revision) > 80 or (page > 0 and not revision)):
        raise ValueError("回看视图或页码无效。")
    q = body.get("q", "")
    if not isinstance(q, str) or len(q) > 128:
        raise ValueError("请输入不超过 128 字的筛选词。")
    if "focus_tags" in body and body["focus_tags"] is None:
        raise ValueError("范围标签无效。")
    return SimpleNamespace(space=space, at=at, now=now, view=view, changes=changes, page=page,
                           query=norm_tag(q), focus=checked_focus(body.get("focus_tags")), revision=revision)


def _projection(db, space, index, state, deadline):
    snap = index.peek_snapshot(space, state) if index is not None else None
    if snap is not None:
        return snap.entries, snap.revisions
    from .db import _acquire_lock_budget, decode_memory_labels
    # Do not pay for vector JSON, segmentation, raw quotes or delivery histories
    # to open the timeline while the warm-up is still building a snapshot.
    with _acquire_lock_budget(db._lock, deadline):
        rows = db.conn.execute(
            "SELECT memory_id,space_id,kind,modality,status,recorded_at,effective_at,"
            "valid_to,supersedes_id,summary,category,keywords_json,entities_json,speaker,pending_before_revision "
            "FROM memories WHERE space_id=? AND deleted_at IS NULL AND status!='deleted' "
            "AND memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)", (space,)).fetchall()
        peers = db.get_space_unresolved_conflict_map(space, deadline=deadline)
    entries = []
    for r in rows:
        e = SimpleNamespace(**dict(r))
        e.recorded_at_dt = safe_parse_dt(e.recorded_at)
        e.keywords, e.entities = decode_memory_labels(e.keywords_json), decode_memory_labels(e.entities_json)
        e.tags = tag_set(e.keywords, e.entities)
        e.unresolved_conflict_ids = peers.get(e.memory_id, ())
        entries.append(e)
    return entries, prepare_revisions(entries)


def _render(entries, clock, p, copies=()):
    # Resolve the entire version family before filtering by text or labels:
    # hiding the new wording must never bring a replaced value back.
    known = memory_claims.resolve(clock, copies, knowledge_cutoff=p.at, effective_date=p.at)
    review = memory_claims.resolve(clock, copies, knowledge_cutoff=p.now, effective_date=p.at)
    current = memory_claims.resolve(clock, copies, knowledge_cutoff=p.now, effective_date=p.now)
    active = {"known": known, "review": review, "current": current}[p.view]
    counts = {"known": 0, "review": 0, "current": 0, "later": 0, "replaced": 0}
    choices = []
    for e in entries:
        mid = e.memory_id
        if (e.kind == "fused" or e.status == "deleted" or e.recorded_at_dt is None
                or (p.focus and not p.focus.issubset(e.tags))):
            continue
        if p.query and p.query not in norm_tag(e.summary) and not any(p.query in t for t in e.tags):
            continue
        was = mid not in known.hidden
        seen = mid not in review.hidden
        live = mid not in current.hidden and e.modality != "historical"
        counts["known"] += was
        counts["review"] += seen
        counts["current"] += live
        counts["later"] += seen and not was
        counts["replaced"] += was and not seen
        if p.changes and was == seen:
            continue
        if (was if p.view == "known" else seen if p.view == "review" else live):
            choices.append((e.recorded_at_dt, mid, e, was, seen))

    # A scheduled change can take effect between pages without any DB write.
    # Bind pages to their projected membership, independently of iteration
    # order (a cold SQL pass may become a cached index on the next request).
    # In the known-then view a late correction can change the per-row
    # comparison and the counts without changing any selected ID.
    membership = hashlib.sha256(json.dumps(
        (counts, sorted((r[1], r[3], r[4]) for r in choices)), separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    offset = p.page * _PAGE
    top = heapq.nlargest(min(offset + _PAGE, len(choices)), choices, key=lambda r: r[:2])[offset:]
    # No opposite-side text or IDs outside the filter. An unresolved marker
    # still accompanies an in-scope record when its peer is outside the page.
    needed = {peer for _, _, e, _, _ in top for peer in e.unresolved_conflict_ids}
    recorded = {e.memory_id: e.recorded_at_dt for e in entries if e.memory_id in needed} if needed else {}
    cutoff = p.at if p.view == "known" else p.now
    items = []
    for stamp, mid, e, was, seen in top:
        conflict = mid in active.conflicts or any(
            recorded.get(peer) is None or recorded[peer] <= cutoff for peer in e.unresolved_conflict_ids)
        labels = list(dict.fromkeys(s.strip() for s in (*e.entities, *e.keywords)
                                    if isinstance(s, str) and 0 < len(s.strip()) <= 96))[:16]
        items.append({
            "memory_id": mid, "category": e.category or "", "modality": e.modality,
            "speaker": e.speaker, "summary": (e.summary or "")[:2400],
            "shortened": len(e.summary or "") > 2400,
            "recorded_at": stamp.isoformat(), "effective_at": parse_iso_dt(e.effective_at).isoformat(),
            "labels": labels,
            "pending": e.status == "pending_confirm" or bool(e.pending_before_revision), "disputed": conflict,
            "difference": ("later" if seen and not was else "replaced" if was and not seen else "")
                          if p.view != "current" else "",
        })
    return {"membership": membership, "view": p.view, "space_id": p.space, "through": p.at.isoformat(), "now": p.now.isoformat(),
            "page": p.page, "page_size": _PAGE, "total": len(choices), "counts": counts, "items": items}


def _signature(state):
    return (state["db_instance_id"], state["db_generation"], state["space_generation"],
            state["data_version"], state["total_changes"] if state["total_changes_mismatch"] else None)


def review_memories(db, index, body, *, now=None):
    from .db import LockBudgetExceeded
    try:
        p = _parse(body, parse_iso_dt(now) if now is not None else datetime.now(_ZONE))
    except (ValueError, OverflowError) as exc:
        return 400, {"error": str(exc) or "日期或时间无效。"}
    deadline = time.perf_counter() + 3
    try:
        guard = getattr(db, "failover_blocked", None)
        if guard and guard():
            return 403, {"error": "请先同步主电脑上的记忆范围。"}
        before = db.index_state_token(p.space, deadline=deadline)
        if before["in_transaction"]:
            return _INVALIDATED
        if not any(s["space_id"] == p.space and not s.get("excluded")
                   for s in db.list_spaces(deadline=deadline)):
            return 403, {"error": "所选空间不可用。"}
        epoch = _signature(before)
        entries, clock = _projection(db, p.space, index, before, deadline)
        result = _render(entries, clock, p, memory_claims.claims(db, p.space, deadline=deadline))
        window = (body["date"], body.get("minute") or "", p.view, p.changes, p.query, sorted(p.focus))
        key = (p.space, epoch, window, result.pop("membership"))
        version = hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:24]
        if p.revision and version != p.revision:
            return _INVALIDATED
        if guard and guard():
            return 403, {"error": "请先同步主电脑上的记忆范围。"}
        after = db.index_state_token(p.space, deadline=deadline)
        if after["in_transaction"] or _signature(after) != epoch:
            return _INVALIDATED
        return 200, {**result, "revision": version}
    except LockBudgetExceeded:
        return 503, {"error": "记忆库正忙，请稍后再试。"}
