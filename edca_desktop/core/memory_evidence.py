"""Check the evidence behind an apparent exact duplicate.

Compare inside SQLite. The source body is never returned, copied into the
index, hashed into a log, or presented to a caller from another space.
"""
from __future__ import annotations


def evidence_basis(conn, ids):
    """The caller holds db._lock. Only the selected, authorized IDs are inspected."""
    marks = ",".join("?" for _ in ids)
    # The version keys cover edits, even a change between two partial quotes.
    # A missing reference is never treated like a standalone manual note.
    rows = conn.execute(
        "WITH picked AS (SELECT memory_id,space_id,source_message_id,speaker,span_start,span_end,verbatim_quote "
        f"FROM memories WHERE memory_id IN ({marks}) AND deleted_at IS NULL "
        "AND memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)), "
        "refs AS (SELECT memory_id, source_message_id AS message_id,'original' AS relation_type FROM picked "
        "UNION ALL SELECT c.memory_id,c.message_id,c.relation_type FROM curation_sources c "
        "JOIN picked p ON c.memory_id=p.memory_id) "
        "SELECT p.memory_id,p.span_start,p.span_end,r.message_id,r.relation_type,"
        "m.msg_version,m.content_hash,m.session_id,m.turn_key,m.role,"
        "CASE WHEN r.message_id IS NULL THEN r.relation_type='original' "
        "ELSE m.message_id IS NOT NULL AND m.role=p.speaker AND m.tombstoned_no_regen=0 "
        "AND length(CAST(m.text AS BLOB))=length(CAST(p.verbatim_quote AS BLOB)) "
        "AND m.text=p.verbatim_quote AND p.span_start=0 AND p.span_end=length(p.verbatim_quote) END "
        "FROM picked p JOIN refs r ON r.memory_id=p.memory_id "
        "LEFT JOIN messages m ON m.message_id=r.message_id AND m.space_id=p.space_id "
        "AND m.message_id NOT IN (SELECT message_id FROM edca_withheld_messages) "
        "ORDER BY p.memory_id,r.message_id,r.relation_type", tuple(ids)).fetchall()
    basis = [tuple(r) for r in rows]
    complete = len({r[0] for r in rows}) == len(ids) and all(r[-1] for r in rows)
    return basis, complete


def fold_allowed(db, records, deadline):
    from .db import _acquire_lock_budget, LockBudgetExceeded
    if not hasattr(db, "conn"):
        return False
    try:
        with _acquire_lock_budget(db._lock, deadline):
            if db.conn.in_transaction:
                return False
            ids = tuple(row["memory_id"] for row in records)
            return evidence_basis(db.conn, ids)[1]
    except LockBudgetExceeded:
        return False
