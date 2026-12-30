"""Bitemporal resolution of EDCA revision links, without reading any text.

Input is *already authorized*, from a single database snapshot. Supply the
complete metadata of each allowed version family, before filtering on time.
The service must still check visibility, grants and revision state on delivery.
An original plan is known when recorded. Its event may lie in the future.
A plan replacing another row must additionally wait for its effective date.

A replacement retires every ancestor iff it has been recorded by K and
becomes effective by V. Expiry of that replacement never revives ancestors.
EDCA overwrites status and valid_to when recording a revision, even if the
revision is backdated or starts in the future. A matching child link lets us
undo this denormalization for a snapshot. Without that evidence a superseded
row must not silently become current (e.g. a merge or a conflict loser).
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timezone
from operator import itemgetter
from types import MappingProxyType
from typing import FrozenSet, Iterable, Mapping, NamedTuple, Optional, Tuple, Union

from core.memory_clock import parse_iso_dt, safe_parse_dt


_WITHDRAWALS = frozenset(("withdrawn", "retracted", "revoked", "cancelled", "canceled"))
_STATUSES = frozenset(("active", "pending_confirm", "superseded")) | _WITHDRAWALS
_NO_EDGES = MappingProxyType({})


class RevisionPlan(NamedTuple):
    """Additional filters, never an independent authorization grant.

    hidden: withhold these rows even in an otherwise visible candidate set.
    restored: valid at (K,V) despite the materialized superseded flag.
    historical: show only as historical evidence after an explicit comparison.
    conflicts: competing tips to merge with the unresolved conflict graph.
    suppressed_previous: suppress previous_version including its label.
    """
    hidden: FrozenSet[str] = frozenset()
    restored: FrozenSet[str] = frozenset()
    historical: FrozenSet[str] = frozenset()
    conflicts: Mapping[str, Tuple[str, ...]] = _NO_EDGES
    suppressed_previous: FrozenSet[str] = frozenset()


_EMPTY = RevisionPlan()


class _Record(NamedTuple):
    space: str
    parent: str
    recorded: datetime
    start: datetime
    end: Optional[datetime]
    status: str
    visible_from: datetime


class _Node(NamedTuple):
    mid: str
    parent: int
    family: int
    record: _Record
    orphan: bool
    hard_end: Optional[datetime]
    previous_start: Optional[datetime]


class _Timeline(NamedTuple):
    times: Tuple[datetime, ...] = ()
    ids: Tuple[str, ...] = ()

    @classmethod
    def build(cls, points):
        points.sort(key=itemgetter(0))
        return cls(tuple(t for t, _ in points), tuple(mid for _, mid in points))

    def after(self, instant):
        return self.ids[bisect_right(self.times, instant):]


class RevisionIndex(NamedTuple):
    """Metadata only. Keep with the exact space snapshot that produced it."""
    nodes: Tuple[_Node, ...] = ()
    invalid: FrozenSet[str] = frozenset()
    # Unlinked records need ordered timestamps rather than graph traversal.
    # The common R = E case uses a single timeline queried at min(K,V).
    coincident: _Timeline = _Timeline()
    recorded: _Timeline = _Timeline()
    effective: _Timeline = _Timeline()


def _instant(value) -> Optional[datetime]:
    stamp = safe_parse_dt(value)
    return stamp.astimezone(timezone.utc) if stamp is not None else None


def _identifier(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _getter(row):
    get = getattr(row, "get", None)
    if callable(get):
        return get
    if hasattr(row, "keys"):
        # sqlite3.Row may include vectors and source text. Read only metadata.
        names = row.keys()
        return lambda k: row[k] if k in names else None
    return lambda k: getattr(row, k, None)


def predecessor_end(parent_row, child_starts, new_recorded_at, new_effective_at) -> str:
    """Validate one edge and choose the predecessor's persisted upper bound.

    Call inside the same write transaction as the INSERT. The caller verifies
    the parent's authorization and supplies only the effective_at values of
    existing visible direct children from that space, excluding the new row.
    An earlier effective date is legitimate. An earlier *recording* is not.

    A superseded parent with no visible successor may instead have lost a
    conflict or had its only successor removed. Attaching a new edge would
    accidentally make it restorable, so require an identifiable live chain.
    """
    get = _getter(parent_row)
    status = get("status")
    if (get("deleted_at") is not None or get("kind") == "fused"
            or status not in ("active", "pending_confirm", "superseded")):
        raise ValueError("原记录不可修订，请先核对其状态与来源")
    recorded = parse_iso_dt(get("recorded_at"))
    start = parse_iso_dt(get("effective_at"))
    new_recorded = parse_iso_dt(new_recorded_at)
    new_start = parse_iso_dt(new_effective_at)
    if recorded > new_recorded:
        raise ValueError("修订的记录时间不能早于原记录，补录请使用生效时间")

    end = get("valid_to")
    end = parse_iso_dt(end) if end is not None else None
    has_child = matching_end = False
    for value in child_starts:
        child_start = parse_iso_dt(value)
        has_child = True
        if child_start == end:
            matching_end = True
    if status == "superseded" and not has_child:
        raise ValueError("原记录已失效，缺少可核验的后续版本")
    if end is None or (status == "superseded" and matching_end):
        return new_start.isoformat()

    # An independent expiry survives *every* later amendment. If its instant
    # is also a child start, the legacy schema would interpret it as a derived
    # end and could silently revive an expired fact in an earlier snapshot.
    if end <= start:
        raise ValueError("原记录的有效期无效，请先核对起止时间")
    if end == new_start or matching_end:
        raise ValueError("修订生效时间与原记录的独立到期时间重合，无法可靠还原历史版本")
    return end.isoformat()


def prepare_revisions(rows: Iterable) -> RevisionIndex:
    """Compile at snapshot construction. O(n) graph work and space, plus
    sorting the unlinked facts (usually already in recording order).

    Accept dictionaries, SQLite rows or indexed entries. A sparse input needs
    rows with a parent, an end, a withdrawal or a superseded status and all
    their available parents. Never follow a link outside this input.
    """
    if isinstance(rows, RevisionIndex):
        return rows
    raw, referenced, invalid = {}, set(), set()
    for row in rows:
        get = _getter(row)
        mid = get("memory_id")
        if not _identifier(mid):
            if isinstance(mid, str):
                invalid.add(mid)
            continue
        if mid in raw or mid in invalid:
            invalid.add(mid)
            continue
        parent = get("supersedes_id")
        space, status = get("space_id"), get("status")
        if (get("deleted_at") is not None or not _identifier(space) or not isinstance(status, str)
                or status not in _STATUSES or (parent not in (None, "") and not _identifier(parent))):
            invalid.add(mid)
            continue
        if parent:
            referenced.add((space, parent))
        raw[mid] = (space, parent or "", get("recorded_at"), get("effective_at"),
                    get("valid_to"), status, get("modality"))

    if not raw:
        return RevisionIndex(invalid=frozenset(invalid))

    # EDCA stores identical ISO values in several columns (recorded_at,
    # effective_at and the predecessor's valid_to). Cache only in this compile.
    instants = {}

    def parse(value):
        if not isinstance(value, str):
            return _instant(value)
        if value not in instants:
            instants[value] = _instant(value)
        return instants[value]

    records, together, recorded, effective = {}, [], [], []
    for mid, (space, parent, rec, start, end, status, modality) in raw.items():
        if mid in invalid:
            continue
        isolated = (not parent and (space, mid) not in referenced and end is None
                    and status in ("active", "pending_confirm"))
        if isolated and modality is None:
            # A sparse version-only projection need not carry ordinary facts.
            continue
        rec_at = parse(rec)
        begins = rec_at if rec == start else parse(start)
        stops = None if end is None else parse(end)
        if rec_at is None or begins is None or (end is not None and stops is None):
            invalid.add(mid)
            continue
        if not isolated:
            # The date of a planned event does not delay knowledge of the
            # original plan, even after a future amendment turns it into a
            # graph root. A replacement is different: it cannot retire a
            # predecessor before its formal start or before the plan existed.
            # Keep begins unchanged to recognize the parent's stored endpoint.
            visible_from = begins
            if modality == "planned" and status not in _WITHDRAWALS:
                visible_from = max(rec_at, begins) if parent else rec_at
            records[mid] = _Record(space, parent, rec_at, begins, stops, status, visible_from)
        elif modality == "planned" or rec_at == begins:
            # The *plan* is visible once made, even for a future event. Do
            # not introduce it into a view of a day before it was recorded.
            together.append((rec_at, mid))
        else:
            recorded.append((rec_at, mid))
            effective.append((begins, mid))

    del raw, referenced, instants

    # A secondary PC may mirror only current rows. A missing predecessor
    # cannot supply text or dates, but two tips naming it in the same space
    # are still alternatives. A known foreign predecessor is never consulted.
    children, roots, root_group = {}, [], {}
    for mid, row in records.items():
        prev = records.get(row.parent)
        if prev is None or prev.space != row.space:
            key = (row.space, row.parent or mid)
            roots.append((mid, -1, root_group.setdefault(key, len(root_group))))
        elif prev.recorded <= row.recorded:
            children.setdefault(row.parent, []).append(mid)
        # A backwards recording edge, self-loop or cycle is unreachable from
        # the roots. Withhold the affected path rather than breaking ties by ID.

    # Most revision sets are linear. With no shared roots and no branching,
    # conflict grouping is unnecessary on every subsequent query.
    branched = len(roots) > len(root_group) or any(len(c) > 1 for c in children.values())
    nodes = []
    while roots:
        mid, parent, family = roots.pop()
        row = records[mid]
        later = children.get(mid, ())
        derived = (row.status == "superseded" and row.end is not None and
                   any(records[c].start == row.end for c in later))
        orphan = row.status == "superseded" and not later
        hard_end = None if derived else row.end
        # A retroactive replacement may legitimately predate its parent.
        # An independent expiry at/before its own start has no valid period.
        if hard_end is not None and hard_end <= row.start:
            invalid.add(mid)

        # Safe to inline only while the predecessor's materialized endpoint
        # belongs to this exact revision. Another branch may be unknown at K.
        # Record order already ensures prev.recorded <= row.recorded.
        previous_start = None
        if parent >= 0:
            prev = nodes[parent].record
            if (row.parent not in invalid and prev.status in ("active", "superseded")
                    and (prev.end is None or prev.end == row.start)):
                # Inline previous_version lacks a modality label. Do not show
                # a planned event as an earlier fact before either boundary.
                previous_start = max(prev.start, prev.visible_from)
        pos = len(nodes)
        nodes.append(_Node(mid, parent, family if branched else -1, row,
                           orphan, hard_end, previous_start))
        for cid in later:
            roots.append((cid, pos, family))
    if len(nodes) != len(records):
        omitted = set(records)
        omitted.difference_update(n.mid for n in nodes)
        invalid.update(omitted)
    return RevisionIndex(tuple(nodes), frozenset(invalid), _Timeline.build(together),
                         _Timeline.build(recorded), _Timeline.build(effective))


def _alternatives(groups):
    edges = {}
    for mids in groups.values():
        if len(mids) < 2:
            continue
        ordered = sorted(mids)
        if len(ordered) <= 16:
            for mid in ordered:
                edges[mid] = tuple(peer for peer in ordered if peer != mid)
        else:
            # Keep the whole component connected without a quadratic allocation
            # on corrupt imports with thousands of siblings. No selected winner.
            first = ordered[0]
            edges[first] = tuple(ordered[1:])
            for mid in ordered[1:]:
                edges[mid] = (first,)
    return MappingProxyType(edges) if edges else _NO_EDGES


def resolve_revisions(rows: Union[RevisionIndex, Iterable], *, knowledge_cutoff,
                      effective_date, compare: bool = False,
                      include_superseded: bool = True) -> RevisionPlan:
    """Evaluate formal version links at knowledge time K and validity time V.

    Validity windows are half-open. Equality at a transition belongs to the
    new version. Both ISO strings and datetimes are accepted. A malformed time
    cannot broaden the visible set. Sparse version-only callers are still
    responsible for ordinary unversioned rows omitted from the projection.
    """
    index = rows if isinstance(rows, RevisionIndex) else prepare_revisions(rows)
    nodes = index.nodes
    if not nodes and not index.coincident.ids and not index.recorded.ids:
        return RevisionPlan(hidden=index.invalid) if index.invalid else _EMPTY
    known = _instant(knowledge_cutoff)
    valid = known if effective_date == knowledge_cutoff else _instant(effective_date)
    if known is None or valid is None:
        return RevisionPlan(hidden=index.invalid.union(
            index.coincident.ids, index.recorded.ids, (n.mid for n in nodes)))

    # The common present-time case does no per-record work here. Only the
    # suffix after the requested instant contributes exclusions.
    late = index.coincident.after(min(known, valid))
    unknown = index.recorded.after(known)
    not_started = index.effective.after(valid)
    if not nodes:
        if not (late or unknown or not_started or index.invalid):
            return _EMPTY
        return RevisionPlan(hidden=index.invalid.union(late, unknown, not_started))

    hidden, restored, historical, suppress = set(index.invalid), set(), set(), set()
    hidden.update(late)
    hidden.update(unknown)
    hidden.update(not_started)
    groups = {}
    shadow = bytearray(len(nodes))
    # Reverse topological pass: any applicable descendant retires its
    # ancestors, including across an intermediate future-dated revision.
    for i in range(len(nodes) - 1, -1, -1):
        mid, parent, family, row, orphan, hard_end, previous_start = nodes[i]
        started = row.recorded <= known and row.visible_from <= valid
        if parent >= 0 and (shadow[i] or started):
            shadow[parent] = 1
        if (not started or mid in index.invalid or row.status in _WITHDRAWALS or
                (row.status == "superseded" and not include_superseded)):
            hidden.add(mid)
            continue

        expired = hard_end is not None and valid >= hard_end
        if shadow[i] or expired or orphan:
            if (compare and include_superseded and
                    (not orphan or hard_end is None or hard_end <= min(valid, known))):
                historical.add(mid)
            else:
                hidden.add(mid)
                continue
        else:
            if row.status == "superseded":
                restored.add(mid)
            if family >= 0:
                groups.setdefault(family, []).append(mid)

        if row.parent and (not include_superseded or previous_start is None or previous_start > valid):
            suppress.add(mid)

    return RevisionPlan(frozenset(hidden), frozenset(restored), frozenset(historical),
                        _alternatives(groups), frozenset(suppress))
