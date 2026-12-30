"""A reviewed duplicate is a single statement with more than one source.

No text inference. Only the local transaction that accepts an unchanged,
verified equivalent summary records membership. On edits, the summary expires
but the prior membership can still prevent a duplicate reviving a retired value.
"""
from __future__ import annotations

from types import MappingProxyType
from typing import NamedTuple

from .memory_clock import safe_parse_dt
from .memory_time import _alternatives, _WITHDRAWALS, prepare_revisions, resolve_revisions


class Claim(NamedTuple):
    accepted: object
    members: tuple
    pending: frozenset
    resolved: tuple


def claims(db, space, *, deadline=None):
    """Read authorized IDs and approval times only. Never consult a stale summary's text."""
    from .db import _acquire_lock_budget
    if not hasattr(db, "conn"):
        return ()
    with _acquire_lock_budget(db._lock, deadline):
        if not db.conn.execute("SELECT 1 FROM memory_claim_members WHERE space_id=? LIMIT 1", (space,)).fetchone():
            return ()
        rows = db.conn.execute(
            "SELECT c.derived_id,c.source_id,c.accepted_at,s.status,CASE WHEN s.status='superseded' THEN "
            "(SELECT r.resolved_at FROM memory_conflicts r WHERE r.space_id=c.space_id "
            "AND r.status IN ('resolved_selected','resolved_revised') AND r.winner_memory_id<>s.memory_id "
            "AND (r.memory_a_id=s.memory_id OR r.memory_b_id=s.memory_id) ORDER BY r.updated_at DESC LIMIT 1) "
            "END FROM memory_claim_members c "
            "JOIN memory_fusion_links l ON l.derived_id=c.derived_id AND l.source_id=c.source_id AND l.space_id=c.space_id "
            "JOIN memories s ON s.memory_id=c.source_id AND s.space_id=c.space_id "
            "JOIN memories f ON f.memory_id=c.derived_id AND f.space_id=c.space_id "
            "JOIN spaces p ON p.space_id=c.space_id AND p.excluded=0 "
            "WHERE c.space_id=? AND f.deleted_at IS NULL AND f.kind='fused' AND f.source_agent='edca_fusion' "
            "AND f.status='active' AND f.memory_id NOT IN (SELECT memory_id FROM edca_withheld_sources) "
            "AND s.deleted_at IS NULL AND s.kind<>'fused' AND s.status<>'deleted' "
            "AND s.memory_id NOT IN (SELECT memory_id FROM edca_withheld_sources)", (space,)).fetchall()
    grouped = {}
    for group, mid, accepted, status, end in rows:
        grouped.setdefault((group, accepted), []).append((mid, status, end))
    return tuple(Claim(safe_parse_dt(stamp), tuple(mid for mid, _, _ in part),
                       frozenset(mid for mid, st, _ in part if st == "pending_confirm"),
                       tuple((mid, safe_parse_dt(end)) for mid, _, end in part if end))
                 for (_, stamp), part in grouped.items() if len(part) > 1)


def _roots(memberships, known):
    # Overlapping reviewed sets connect only via a still-visible common member.
    parent, size, pending = {}, {}, set()

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for group in memberships:
        if not group.accepted or group.accepted > known:
            continue
        pending.update(group.pending)
        anchor = None
        for mid in group.members:
            parent.setdefault(mid, mid)
            size.setdefault(mid, 1)
            node = root(mid)
            if anchor is None:
                anchor = node
            elif anchor != node:
                if size[node] > size[anchor]:
                    anchor, node = node, anchor
                parent[node] = anchor
                size[anchor] += size[node]
    return {m: root(m) for m in parent}, pending


def resolve(rows, memberships, *, knowledge_cutoff, effective_date, compare=False, include_superseded=True):
    index = prepare_revisions(rows)
    plan = resolve_revisions(index, knowledge_cutoff=knowledge_cutoff, effective_date=effective_date,
                             compare=compare, include_superseded=include_superseded)
    if not memberships:
        return plan
    known, valid = safe_parse_dt(knowledge_cutoff), safe_parse_dt(effective_date)
    if not known or not valid:
        return plan
    owners, pending = _roots(memberships, known)
    if not owners:
        return plan
    # Nodes are topologically ordered. Only an actual, dated descendant of a
    # member retires its copies. A stored end, pin, or a hidden child cannot.
    families = []
    retired = {owners[mid] for group in memberships if group.accepted and group.accepted <= known
               for mid, end in group.resolved if end and end <= min(known, valid)}
    candidates = {}
    for node in index.nodes:
        owner = families[node.parent] if node.parent >= 0 else owners.get(node.mid)
        families.append(owner)
        if not owner or node.mid in index.invalid:
            continue
        row = node.record
        if row.recorded > known or row.start > valid:
            continue
        if node.parent >= 0 or row.status in _WITHDRAWALS:
            retired.add(owner)
            if node.mid not in plan.hidden and node.mid not in plan.historical:
                candidates.setdefault(owner, []).append(node.mid)
    disputed = {owners[mid] for mid in pending}
    hide, historical = set(), set()
    for mid, owner in owners.items():
        if mid in plan.hidden or mid in plan.historical:
            continue
        if owner in retired:
            (historical if compare and include_superseded else hide).add(mid)
        elif owner in disputed and mid not in pending:
            # An older copy cannot stand in for one side of a pending pair.
            hide.add(mid)
    # Two formally divergent tips must travel together even if they began
    # at distinct copies. Never silently pick one by recency or embedding.
    extra = _alternatives(candidates)
    if not hide and not historical and not extra:
        return plan
    conflicts = dict(plan.conflicts)
    for mid, others in extra.items():
        conflicts[mid] = tuple(sorted(set(conflicts.get(mid, ())).union(others)))
    return plan._replace(hidden=plan.hidden.union(hide), historical=plan.historical.union(historical),
                         restored=plan.restored.difference(hide, historical),
                         conflicts=MappingProxyType(conflicts))


def family_plan(db, space, selected, *, memberships=None, **clock):
    """Small, live recheck for delivery or a direct read. Metadata only.

    The common case still visits only direct revision relatives. If the
    requested family touches reviewed copies, include their full families.
    """
    from .recall_rules import _family_rows
    members = claims(db, space) if memberships is None else memberships
    rows = list(_family_rows(db, space, selected))
    if members:
        wanted = {r["memory_id"] for r in rows}
        ids = {m for group in members for m in group.members}
        if not wanted.isdisjoint(ids):
            # Chunk to stay below SQLite host-parameter limits. Do not pass
            # duplicate IDs to the temporal compiler (it rejects collisions).
            others = sorted(ids - wanted)
            by_id = {r["memory_id"]: r for r in rows}
            for i in range(0, len(others), 512):
                for row in _family_rows(db, space, others[i:i+512]):
                    by_id[row["memory_id"]] = row
            rows = by_id.values()
        else:
            members = ()
    return resolve(rows, members, **clock)


def view_exclusions(db, space=None, *, deadline=None):
    """IDs to omit from the current gallery and the device manifest.

    A peer without the retired summary must not see an old duplicate as
    independent current evidence. Keep the host's actual rows untouched.
    """
    from .db import _acquire_lock_budget, now_iso
    if not hasattr(db, "conn"):
        return frozenset()
    with _acquire_lock_budget(db._lock, deadline):
        if not space or space == "all":
            spaces = [r[0] for r in db.conn.execute("SELECT DISTINCT space_id FROM memory_claim_members")]
        else:
            spaces = [space]
        masks = set()
        for sid in spaces:
            linked = claims(db, sid, deadline=deadline)
            if not linked:
                continue
            stamp = now_iso()
            plan = family_plan(db, sid, [linked[0].members[0]], knowledge_cutoff=stamp, effective_date=stamp,
                               memberships=linked)
            hidden = {m for group in linked for m in group.members if m in plan.hidden}
            if not hidden:
                continue
            # Full mirrors still need true historical predecessors, including
            # the retained first version of the corrected member.
            for mid, derived in db.conn.execute(
                    "SELECT s.memory_id,l.derived_id FROM memory_claim_members c "
                    "JOIN memories s ON s.memory_id=c.source_id AND s.space_id=c.space_id "
                    "JOIN memory_fusion_links l ON l.source_id=s.memory_id AND l.space_id=c.space_id "
                    "WHERE c.space_id=? AND s.status='active' AND s.deleted_at IS NULL", (sid,)):
                if mid in hidden:
                    masks.update((mid, derived))
        return frozenset(masks)
