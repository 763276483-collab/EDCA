"""Build a fresh manifest while reusing only verified per-memory digests.

The caller owns visibility and ordering. A cache hit never supplies an ID,
summary, pin, origin flag, or authorization decision to the result.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from operator import itemgetter
from typing import NamedTuple

from . import memory_lineage


_MAX_IDS = 65_536
_MAX_SPACES = 2_048
_MAX_PATCH = 128
_PUBLIC = ("memory_id", "recorded_at", "pinned", "space_id")
_LOCAL = ("memory_id", "recorded_at", "pinned", "effective_at", "mirrored", "summary", "status")


class _Stamp(NamedTuple):
    connection: int
    data_version: int
    generation: int
    spaces: tuple
    total: int
    expected: int
    lineage: int
    schema: int
    temp_schema: int


class _Cache(NamedTuple):
    stamp: _Stamp
    revisions: dict  # private and immutable after publication under db._lock


def _stamp_locked(db):
    conn = db.conn
    if conn.in_transaction:
        db._manifest_cache = None
        # An empty list would be interpreted as a successful host-wide deletion.
        raise RuntimeError("manifest_uncommitted")
    return _Stamp(id(conn), conn.execute("PRAGMA data_version").fetchone()[0],
                  db._memory_generation, tuple(sorted(db._space_generations.items())),
                  conn.total_changes, db._expected_total_changes, memory_lineage.epoch(conn),
                  conn.execute("PRAGMA schema_version").fetchone()[0],
                  conn.execute("PRAGMA temp.schema_version").fetchone()[0])


def _changed_locked(db, cache, now):
    """Exact changed IDs, or None when a complete re-hash is required."""
    if not cache or now.total != now.expected:
        return None
    prev = cache.stamp
    if (prev.connection != now.connection or prev.data_version != now.data_version
            or prev.generation != now.generation or prev.lineage != now.lineage
            or prev.schema != now.schema or prev.temp_schema != now.temp_schema
            or prev.total > now.total or prev.total != prev.expected):
        return None
    if prev.spaces == now.spaces:
        return ()
    prior = dict(prev.spaces)
    dirty = set()
    for sid, generation in now.spaces:
        old = prior.pop(sid, 0)
        if generation == old:
            continue
        if generation < old:
            return None
        changed = db.get_dirty_memory_ids_since(sid, old, generation)
        if not changed:
            return None
        dirty.update(changed)
        if len(dirty) > _MAX_PATCH:
            return None
    return None if prior else dirty


@contextmanager
def _reader(db, stamp):
    # The live WAL database has its own committed connection for long scans.
    # In-memory tests and unavailable read-only views use the owner connection.
    view = None
    # TEMP views can shadow a persistent visibility rule. They exist only
    # on their defining connection, so never bypass it after temporary DDL.
    if not stamp.temp_schema and db.db_path != ":memory:" and hasattr(db, "open_committed_readonly_view"):
        try:
            view = db.open_committed_readonly_view()
        except (OSError, sqlite3.OperationalError):
            pass
    try:
        yield view or db
    finally:
        if view is not None:
            view.close()


def _rows(reader, sql, params):
    with reader._lock:
        if reader.conn.in_transaction:
            raise RuntimeError("manifest_uncommitted")
        cur = reader.conn.execute(sql, params)
        cur.row_factory = None  # unpack named columns once, outside the lock
        columns = tuple(col[0] for col in cur.description)
        rows = cur.fetchall()
    return columns, rows


def _public_item(row, revision):
    mid, recorded, pinned, space = row
    return {"memory_id": str(mid), "updated_at": str(recorded or ""),
            "pinned": bool(pinned), "revision": revision, "space_id": str(space)}


def _local_item(row, revision):
    mid, recorded, pinned, effective, mirrored, summary, status = row
    return {"memory_id": str(mid), "updated_at": str(recorded or effective or ""),
            "pinned": bool(pinned), "revision": revision, "mirrored": bool(mirrored),
            "summary": str(summary or ""), "status": str(status or "active")}


def _collect(reader, sql, params, local, previous, dirty):
    fields, item = (_LOCAL, _local_item) if local else (_PUBLIC, _public_item)
    if dirty is not None:
        # Subqueries retain every predicate, including session exclusions,
        # supersession, collapsed sources and any caller-specific scope.
        compact_sql = f"SELECT {','.join(fields)} FROM ({sql}) AS eligible"
        _, rows = _rows(reader, compact_sql, params)
        missing = [r[0] for r in rows if r[0] in dirty or r[0] not in previous]
        if len(missing) <= _MAX_PATCH:
            revisions = previous
            if dirty or missing:
                revisions = previous.copy()
                for mid in dirty:
                    revisions.pop(mid, None)
            if missing:
                marks = ",".join("?" for _ in missing)
                selected = f"SELECT * FROM ({sql}) AS eligible WHERE memory_id IN ({marks})"
                columns, changed = _rows(reader, selected, params + tuple(missing))
                if {r[0] for r in changed} != set(missing):
                    return None  # visibility changed between the two reads
                for raw in changed:
                    row = dict(zip(columns, raw))
                    revisions[row["memory_id"]] = memory_lineage.mirror_revision(row)
            return [item(r, revisions[r[0]]) for r in rows], revisions
        del rows

    # No trustworthy version map or a large change. Read exactly the caller's
    # full projection; release the DB lock before JSON decoding and hashing.
    columns, rows = _rows(reader, sql, params)
    compact = itemgetter(*(columns.index(name) for name in fields))
    items, revisions = [], {}
    for raw in rows:
        revision = memory_lineage.mirror_revision(dict(zip(columns, raw)))
        items.append(item(compact(raw), revision))
        if len(revisions) < _MAX_IDS:
            revisions[raw[0]] = revision
    return items, revisions


def fetch_manifest_rows(db, sql, params, *, local=False) -> list[dict]:
    """Validate a committed snapshot and return fresh, independently mutable rows.

    Call outside the caller's DB lock. This function never commits or rolls back
    a transaction. A changing or uncommitted DB raises instead of reporting a
    partial or spuriously empty manifest.
    """
    sql = sql.strip().removesuffix(";")
    params = tuple(params)
    for _ in range(3):
        with db._lock:
            before = _stamp_locked(db)
            cache = getattr(db, "_manifest_cache", None)
            dirty = _changed_locked(db, cache, before)
        previous = cache.revisions if cache else {}
        with _reader(db, before) as reader:
            try:
                result = _collect(reader, sql, params, local, previous, dirty)
            except sqlite3.OperationalError:
                if reader is db:
                    raise
                # A connection-local SQL function or an unavailable WAL reader
                # must not change the query. Repeat it on the owner connection.
                result = _collect(db, sql, params, local, previous, dirty)
        if result is None:
            continue
        items, revisions = result
        with db._lock:
            if before != _stamp_locked(db):
                continue
            if before.total != before.expected:
                # A raw write or rollback may have invalidated every other DB
                # snapshot. Follow the same acknowledgement as MemoryIndexManager.
                generation = db.acknowledge_synced_total_changes(before.total)
                before = before._replace(generation=generation, expected=before.total)
                if before != _stamp_locked(db):
                    continue
            if len(revisions) <= _MAX_IDS and len(before.spaces) <= _MAX_SPACES:
                db._manifest_cache = _Cache(before, revisions)
            else:
                db._manifest_cache = None
            if not local:
                # An omitted duplicate is not a new current claim on a peer
                # which did not mirror the (now stale) summary.
                from .memory_claims import view_exclusions
                masked = view_exclusions(db)
                if masked:
                    items = [row for row in items if row["memory_id"] not in masked]
                if before != _stamp_locked(db):
                    continue
            return items
    raise RuntimeError("manifest_changed")
