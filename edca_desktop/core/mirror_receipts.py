"""Peer-scoped receipts for offline manual memory creation.

Only the verified peer on the same installation can retry or cancel an
operation.  Two deliberate saves, even of identical text, are independent.
A receipt holds no body. Deletion reduces it to a cancellation marker, so
a late packet cannot recreate a memory the user just removed.
"""

from __future__ import annotations

import math
import re
import sqlite3
import time

from .db import now_iso
from .memory_lineage import digest, mirror_revision
from .semantic import sanitize_semantic_tags

_FIELDS = frozenset(("space_id", "text", "summary", "keywords", "entities",
                     "kind", "pinned", "category", "importance", "confidence", "curation_status"))
_KEY = re.compile(r"[a-f0-9]{32}")
_CONFLICT = (409, {"error": "mirror_operation_conflict"})
_DENIED = (403, {"error": "memory_scope_missing"})
_RETRY = (503, {"error": "mirror_operation_unavailable"})
_INVALID = (400, {"error": "invalid_mirror_operation"})


def _validated(body):
    payload = {k: v for k, v in body.items()
               if k not in ("_mirror_host_id", "_mirror_operation", "_mirror_cancel")}
    if (payload.keys() - _FIELDS or not isinstance(payload.get("text"), str)
            or not payload["text"].strip()):
        raise ValueError()
    for key in ("space_id", "kind", "curation_status", "summary", "category"):
        if key in payload and not isinstance(payload[key], str):
            raise ValueError()
    if not payload.get("kind", "fact").strip() or payload.get("kind") == "fused":
        raise ValueError()
    for key in ("keywords", "entities"):
        tags = payload.get(key, [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ValueError()
    for key in ("importance", "confidence"):
        val = payload.get(key)
        if val is not None and (type(val) not in (int, float) or not math.isfinite(val) or not 0 <= val <= 1):
            raise ValueError()
    if type(payload.get("pinned", False)) is not bool:
        raise ValueError()
    return payload


def _create(db, payload):
    return db.create_memory(
        payload.get("space_id", "personal"),
        payload.get("summary") or payload["text"][:120], payload["text"],
        "manual", "user", payload.get("kind", "fact"),
        keywords=sanitize_semantic_tags(payload.get("keywords", []), max_count=8, drop_noise=False),
        entities=sanitize_semantic_tags(payload.get("entities", []), max_count=16, drop_noise=False),
        pinned=payload.get("pinned", False), category=payload.get("category", ""),
        importance=payload.get("importance"), confidence=payload.get("confidence"),
        curation_status=payload.get("curation_status") or "user_confirmed",
        commit=False)


def _can_cancel(conn, mid):
    # A cancellation only retracts an unchanged, unreferenced manual create.
    # It must never cascade through another person's changes or linked sources.
    return not conn.execute(
        "SELECT 1 FROM memory_fusion_links WHERE source_id=? OR derived_id=? "
        "UNION ALL SELECT 1 FROM memories WHERE supersedes_id=? "
        "UNION ALL SELECT 1 FROM curation_sources WHERE memory_id=? LIMIT 1",
        (mid, mid, mid, mid)).fetchone()


def apply_manual(app, peer, body):
    host = getattr(app, "mirror_host_id", "")
    op = body.get("_mirror_operation")
    cancel = body.get("_mirror_cancel", False)
    if (not isinstance(op, str) or not _KEY.fullmatch(op) or type(cancel) is not bool
            or (cancel and set(body) - {"_mirror_operation", "_mirror_host_id", "_mirror_cancel"})):
        return _INVALID
    if (not isinstance(host, str) or not _KEY.fullmatch(host) or body.get("_mirror_host_id") != host
            or app.device_link.is_client_mode()):
        return 409, {"error": "mirror_host_changed"}
    gateway = app.device_link.gateway
    grant = gateway.grants.get(peer)

    def permitted():
        return (bool(peer) and "memory" in (grant or ()) and gateway.grants.get(peer) is grant
                and not app.device_link.is_client_mode() and host == app.mirror_host_id)

    if not permitted():
        return _DENIED
    try:
        payload = {} if cancel else _validated(body)
        binding = digest(["manual-v1", host, peer, op])
        request_sig = digest([binding, payload])
    except (ValueError, OverflowError, TypeError):
        return _INVALID

    db = app.main_db
    with db._lock:
        conn = db.conn
        if conn.in_transaction:
            return _RETRY
        before = conn.total_changes
        changed = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Supplying a deadline keeps a settings read from clearing an
            # expired pause and committing this transaction as a side effect.
            cfg = db.get_settings(deadline=time.perf_counter() + 3)
            if cfg.get("private_mode") or cfg.get("active_db_mode") == "demo":
                return 403, {"error": "blocked_private_mode" if cfg.get("private_mode") else "demo_isolated"}
            if not permitted():
                return _DENIED
            old = conn.execute(
                "SELECT memory_id,request_sig,revision FROM memory_mirror_receipts WHERE binding=?",
                (binding,)).fetchone()
            row = None
            if old and old[0]:
                row = db.get_memory(old[0], include_vectors=False)
                if (not row or row.get("source_agent") != "manual" or row.get("source_message_id")
                        or row.get("status") != "active" or mirror_revision(row) != old[2]):
                    return _CONFLICT
            if cancel:
                if row:
                    if not _can_cancel(conn, old[0]):
                        return _CONFLICT
                    changed = (row["space_id"], old[0])
                    db._erase_memory(old[0], now_iso())  # also clears the receipt
                elif not old:
                    conn.execute("INSERT INTO memory_mirror_receipts(binding) VALUES(?)", (binding,))
                response = (200, {"cancelled": True, "mirror_operation": op,
                                  "replayed": old is not None and not old[0]})
            else:
                if old and (not row or request_sig != old[1]):
                    return _CONFLICT
                if not old:
                    row = _create(db, payload)
                    if not row:
                        return 403, {"error": "space_excluded"}
                    changed = (row["space_id"], row["memory_id"])
                    conn.execute("INSERT INTO memory_mirror_receipts(binding,memory_id,request_sig,revision) "
                                 "VALUES(?,?,?,?)", (binding, row["memory_id"], request_sig, mirror_revision(row)))
                row.pop("_vector", None)
                row.pop("deliveries", None)
                row["revision"] = mirror_revision(row)
                response = (200 if old else 201, {"memory": row, "mirror_operation": op,
                                                  "replayed": old is not None})
            if not permitted():
                return _DENIED
            conn.commit()
            if changed:
                db.mark_memories_dirty((changed[0],), tc_before=before, memory_ids=(changed[1],))
            elif conn.total_changes != before:
                db._note_non_memory_commit(before)
            return response if permitted() else _DENIED
        except sqlite3.Error:
            return _RETRY
        finally:
            if conn.in_transaction:
                conn.rollback()
