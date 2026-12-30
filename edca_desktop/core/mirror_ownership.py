"""Host-scoped provenance for previously committed mirror rows.

A matching ID or a matching sentence does not grant write authority. Only a
copy first inserted by a checked pull is managed. Pre-upgrade rows without
reliable provenance stay intact and invisible, except while an authenticated
host exposes the same ID and exact semantic revision. Quarantine participates
in every normal memory visibility check (see memory_lineage).
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from typing import NamedTuple

from . import memory_lineage as lineage
from .mirror_consistency import MirrorError


def identified(origin):
    return isinstance(origin, str) and re.fullmatch("[0-9a-f]{32}", origin) is not None


def identity(payload, target):
    if "mirror_host_id" not in payload:
        # Old peers have no installation ID. Do not equate two ports or
        # transports just because the user entered the same hostname.
        return "legacy:" + lineage.digest(target)
    key = payload["mirror_host_id"]
    if not identified(key):
        raise MirrorError("invalid_host", "主电脑身份暂时无法核对，已暂停镜像回传。")
    return key


def conflict():
    return MirrorError("ownership_conflict", "主电脑与本机有同编号的不同记录，已保留本机原件并暂停覆盖。")


@contextmanager
def _write(db):
    """Visibility and the lineage epoch must commit or roll back together."""
    with db._lock:
        conn = db.conn
        if conn.in_transaction:
            raise RuntimeError("pending_transaction_before_mirror")
        before = conn.total_changes
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
        if conn.total_changes != before:
            db.mark_memories_dirty()


def _stamp(space):
    data = dict(space)
    return lineage.digest([str(data.get("name") or data["space_id"]), str(data.get("kind") or "project"),
                           str(data.get("description") or ""), bool(data.get("excluded"))])


def _hide_space(conn, sid):
    # Retain independently authored entries in a space originally introduced
    # by a peer. The old peer name and description must not travel with them.
    local = conn.execute(
        "SELECT 1 FROM memories m WHERE space_id=? AND deleted_at IS NULL "
        "AND NOT EXISTS(SELECT 1 FROM memory_mirror_bindings b WHERE b.memory_id=m.memory_id) "
        "AND NOT EXISTS(SELECT 1 FROM memory_mirror_quarantine q WHERE q.memory_id=m.memory_id) LIMIT 1",
        (sid,)).fetchone()
    return {"space_id": sid, "name": sid, "kind": "project", "description": "", "excluded": not local}


def _write_space(conn, space, origin, when):
    sid = space["space_id"]
    fields = {"name": str(space.get("name") or sid), "kind": str(space.get("kind") or "project"),
              "description": str(space.get("description") or ""), "excluded": bool(space.get("excluded"))}
    conn.execute("INSERT INTO spaces(space_id,name,kind,description,excluded,created_at) VALUES(?,?,?,?,?,?) "
                 "ON CONFLICT(space_id) DO UPDATE SET name=excluded.name,kind=excluded.kind,"
                 "description=excluded.description,excluded=excluded.excluded",
                 (sid, fields["name"], fields["kind"], fields["description"], fields["excluded"], when))
    conn.execute("INSERT OR REPLACE INTO memory_mirror_spaces VALUES(?,?,?)", (sid, origin, _stamp(fields)))


def _managed_spaces(conn):
    result = {}
    for row in conn.execute(
            "SELECT s.*,b.origin,b.stamp FROM memory_mirror_spaces b JOIN spaces s ON s.space_id=b.space_id"
            ).fetchall():
        if row["stamp"] != _stamp(row):
            # A subsequent local rename or exclusion belongs to the user.
            conn.execute("DELETE FROM memory_mirror_spaces WHERE space_id=?", (row["space_id"],))
        else:
            result[row["space_id"]] = row
    return result


def spaces(db, remote, staging, origin, when):
    """Mirror metadata only for spaces created by this mirror. Never rename
    or re-enable an existing local space on the strength of a matching ID.
    """
    with _write(db) as conn:
        managed = _managed_spaces(conn)
        existing = {sid for sid, in conn.execute("SELECT space_id FROM spaces")}
        for sid in set(remote) | set(managed):
            item = remote.get(sid)
            prior = managed.get(sid)
            if item is None or item.get("excluded"):
                if staging:
                    conn.execute(
                        "INSERT OR IGNORE INTO memory_mirror_quarantine "
                        "SELECT m.memory_id,'space_hidden' FROM memories m JOIN memory_mirror_bindings b "
                        "ON b.memory_id=m.memory_id WHERE b.origin=? AND m.space_id=? AND m.deleted_at IS NULL",
                        (origin, sid))
                item = _hide_space(conn, sid)
            elif staging:
                if sid in existing:
                    continue
                item = _hide_space(conn, sid)
            if sid in existing and not prior:
                continue
            if prior and prior["origin"] == origin and _stamp(prior) == _stamp(item):
                continue
            _write_space(conn, item, origin, item.get("created_at") or when)


def _isolate_others(conn, keep):
    for sid, space in _managed_spaces(conn).items():
        if space["origin"] != keep:
            blank = _hide_space(conn, sid)
            if _stamp(blank) != space["stamp"]:
                _write_space(conn, blank, space["origin"], space["created_at"])
    conn.execute(
        "INSERT OR IGNORE INTO memory_mirror_quarantine(memory_id,reason) "
        "SELECT memory_id,'inactive_host' FROM memory_mirror_bindings "
        "WHERE retired=0 AND origin<>?", (keep,))


def prepare(db, keep, legacy, protected):
    """Called before serving the database, including while in host mode.

    Bootstrap at most once. A later local manual entry without a source
    message must not suddenly become an old mirror on the next startup.
    Neither a sync counter nor the legacy marker identifies an owner.
    """
    with _write(db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS memory_mirror_bindings("
                     "memory_id TEXT PRIMARY KEY NOT NULL,origin TEXT NOT NULL,revision TEXT NOT NULL,"
                     "managed INTEGER NOT NULL,retired INTEGER NOT NULL DEFAULT 0)")
        conn.execute("CREATE TABLE IF NOT EXISTS memory_mirror_spaces("
                     "space_id TEXT PRIMARY KEY NOT NULL,origin TEXT NOT NULL,stamp TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS memory_mirror_bootstrap("
                     "id INTEGER PRIMARY KEY CHECK(id=1))")
        first = conn.execute("INSERT OR IGNORE INTO memory_mirror_bootstrap VALUES(1)").rowcount
        if first and legacy:
            candidates = conn.execute(
                "SELECT m.memory_id FROM memories m WHERE m.deleted_at IS NULL "
                "AND NOT EXISTS(SELECT 1 FROM memory_mirror_bindings b WHERE b.memory_id=m.memory_id) "
                "AND (m.kind='fused' OR ("
                "NOT EXISTS(SELECT 1 FROM messages x WHERE x.message_id=m.source_message_id "
                "           AND x.space_id=m.space_id AND x.owner_id=m.owner_id) "
                "AND NOT EXISTS(SELECT 1 FROM curation_sources c JOIN messages x ON x.message_id=c.message_id "
                "               WHERE c.memory_id=m.memory_id AND x.space_id=m.space_id AND x.owner_id=m.owner_id)))")
            conn.executemany(
                "INSERT OR IGNORE INTO memory_mirror_quarantine VALUES(?,'legacy_unbound')",
                [(mid,) for mid, in candidates if mid not in protected])
        conn.execute(
            "INSERT OR IGNORE INTO memory_mirror_quarantine(memory_id,reason) "
            "SELECT memory_id,'legacy_unbound' FROM memory_mirror_origins o "
            "WHERE NOT EXISTS(SELECT 1 FROM memory_mirror_bindings b WHERE b.memory_id=o.memory_id)")
        _isolate_others(conn, keep)


def isolate(db, ids=None):
    with _write(db) as conn:
        if ids is None:
            _isolate_others(conn, "")
        else:
            conn.executemany("INSERT OR IGNORE INTO memory_mirror_quarantine VALUES(?,'not_confirmed')",
                             ((mid,) for mid in ids))


def count(db):
    with db._lock:
        # DRIVE from the usually empty quarantine. Some bundled SQLite builds
        # otherwise turn EXISTS into a full scan of all memory bodies.
        return db.conn.execute(
            "SELECT count(*) FROM memory_mirror_quarantine q CROSS JOIN memories m "
            "WHERE m.memory_id=q.memory_id AND m.deleted_at IS NULL").fetchone()[0]


class Inventory(NamedTuple):
    owned: dict
    shared: dict
    foreign: set
    hidden: set
    stale: set


def inventory(db, origin):
    owned, shared, foreign = {}, {}, set()
    with db._lock:
        if db.conn.in_transaction:
            raise RuntimeError("pending_transaction_before_mirror")
        token = snapshot_token(db)
        temporary = db.conn.execute("PRAGMA temp.schema_version").fetchone()[0]
    # Large ledgers can be read from a committed WAL snapshot without
    # occupying the main retrieval lock. TEMP objects stay connection-local.
    view = None
    if not temporary:
        try:
            view = db.open_committed_readonly_view()
        except (OSError, sqlite3.OperationalError):
            pass
    try:
        reader = view or db
        with reader._lock:
            conn = reader.conn
            rows = conn.execute(
                "SELECT memory_id,origin=?,revision,managed FROM memory_mirror_bindings WHERE retired=0", (origin,))
            rows.row_factory = None
            for mid, same, rev, managed in rows:
                if same:
                    (owned if managed else shared)[mid] = rev
                else:
                    foreign.add(mid)
            hidden = {row[0] for row in conn.execute("SELECT memory_id FROM memory_mirror_quarantine")}
            stale = {row[0] for row in conn.execute("SELECT DISTINCT derived_id FROM memory_fusion_links WHERE stale<>0")}
    finally:
        if view is not None:
            view.close()
    require_unchanged(db, token)
    return Inventory(owned, shared, foreign, hidden, stale)


def _row(db, mid):
    return db.conn.execute(
        f"SELECT {db._MEMORY_COLS_NO_VEC} FROM memories WHERE memory_id=?", (mid,)).fetchone()


def _binding(conn, mid):
    return conn.execute(
        "SELECT * FROM memory_mirror_bindings WHERE memory_id=?", (mid,)).fetchone()


def authorize_pull(db, item, origin):
    """Inside the same BEGIN IMMEDIATE transaction as the row overwrite.

    Return False for a byte-equivalent pre-existing local row. Its content,
    curation and deletion rights do not change. A trusted retirement of a
    managed mirror is the only tombstone we can undo on reauthorization.
    """
    conn, mid = db.conn, item["memory_id"]
    if not conn.in_transaction or not origin:
        raise conflict()
    binding = _binding(conn, mid)
    if binding and binding["origin"] != origin:
        raise conflict()
    previous = _row(db, mid)
    if previous is None:
        if binding:
            raise conflict()
        return True
    if previous["deleted_at"] is not None:
        if binding and binding["managed"] and binding["retired"]:
            return True
        raise conflict()
    current = lineage.mirror_revision(previous)
    if binding and binding["managed"] and not binding["retired"]:
        if binding["revision"] == current or current == lineage.mirror_revision(item):
            return True
        raise conflict()
    if current != lineage.mirror_revision(item):
        raise conflict()
    if not binding and conn.execute(
            "SELECT 1 FROM memory_mirror_quarantine WHERE memory_id=? "
            "UNION ALL SELECT 1 FROM memory_mirror_origins WHERE memory_id=?", (mid, mid)).fetchone():
        # A read-only exact match. It can be withdrawn, never overwritten or
        # destroyed by this host. No conversion of arbitrary local records.
        conn.execute("INSERT INTO memory_mirror_bindings(memory_id,origin,revision,managed) VALUES(?,?,?,0)",
                     (mid, origin, current))
    return False


def remember_pull(db, mid, origin):
    # Read after normalization. Old peers can omit defaults such as span_end.
    revision = lineage.mirror_revision(_row(db, mid))
    db.conn.execute(
        "INSERT INTO memory_mirror_bindings(memory_id,origin,revision,managed) VALUES(?,?,?,1) "
        "ON CONFLICT(memory_id) DO UPDATE SET revision=excluded.revision,retired=0", (mid, origin, revision))


def authorize_retirements(db, ids, origin, expected, replacements):
    """Preflight all IDs *before* any erasure or cascading source trigger."""
    conn = db.conn
    if not conn.in_transaction or not origin or expected is None:
        raise conflict()
    managed = []
    for mid in ids:
        row = _row(db, mid)
        if not row or row["deleted_at"] is not None:
            raise conflict()
        rev = lineage.mirror_revision(row)
        if rev != expected.get(mid, {}).get("revision"):
            raise conflict()
        binding = _binding(conn, mid)
        if mid in replacements:
            # The caller also compared quote, speaker and scope. A remote
            # collision with an independently authored local ID is not a copy.
            dest = _binding(conn, replacements[mid])
            if binding or not dest or dest["origin"] != origin or not dest["managed"] or dest["retired"]:
                raise conflict()
            copy = _row(db, replacements[mid])
            if not copy or lineage.mirror_revision(copy) != dest["revision"]:
                raise conflict()
        else:
            if (not binding or binding["origin"] != origin or not binding["managed"]
                    or binding["retired"] or rev != binding["revision"]):
                raise conflict()
            managed.append((mid,))
    conn.executemany("UPDATE memory_mirror_bindings SET retired=1 WHERE memory_id=?", managed)
    conn.executemany("DELETE FROM memory_mirror_quarantine WHERE memory_id=?", ((mid,) for mid in ids))


def _valid_lineage(conn, versions):
    if versions and any(row[0] in versions for row in conn.execute("SELECT memory_id FROM edca_stale_fusions")):
        raise MirrorError("invalid_lineage", "融合摘要与来源不一致，已暂停本轮镜像清理。")


def snapshot_token(db):
    with db._lock:
        conn = db.conn
        return id(conn), conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0]


def require_unchanged(db, token):
    if token != snapshot_token(db):
        raise MirrorError("local_changed", "本机记忆正在更新，已暂停恢复镜像。")


def finish(db, origin, versions, release, refresh, saved, token):
    """Release only confirmed revisions. A stale local summary cannot revive
    merely because text happens to match again. A managed stale overlay must
    have been fetched afresh, passed batch validation, and re-attested by a
    second complete host snapshot. Then reconcile all source stamps atomically.
    """
    if not release and not refresh:
        with db._lock:
            _valid_lineage(db.conn, versions)
        return
    with _write(db) as conn:
        # The complete local manifest was verified outside the writer lock.
        # Re-check both this connection and external commits after BEGIN
        # IMMEDIATE before relying on its revisions. No repeated body reads.
        require_unchanged(db, token)
        ids = sorted(release)
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            ph = ",".join("?" for _ in chunk)
            verified = conn.execute(
                "SELECT memory_id, revision FROM memory_mirror_bindings "
                f"WHERE origin=? AND retired=0 AND memory_id IN ({ph})", (origin, *chunk)).fetchall()
            if len(verified) != len(chunk) or any(rev != saved[mid]["revision"] for mid, rev in verified):
                raise conflict()
            if conn.execute(f"DELETE FROM memory_mirror_quarantine WHERE memory_id IN ({ph})",
                            chunk).rowcount != len(chunk):
                raise conflict()
        for mid in refresh:
            binding = _binding(conn, mid)
            row = _row(db, mid)
            if (not binding or binding["origin"] != origin or binding["retired"] or not binding["managed"]
                    or not row or row["kind"] != "fused" or row["deleted_at"] is not None
                    or not versions[mid].revision or versions[mid].revision != binding["revision"]
                    or binding["revision"] != lineage.mirror_revision(row)):
                raise conflict()
            conn.execute("DELETE FROM memory_fusion_links WHERE derived_id=?", (mid,))
        lineage.reconcile_mirror(conn)
        _valid_lineage(conn, versions)
