"""Durable provenance for reviewed summaries.

Only ID links are normalized. A summary is a derived fact, never a new
utterance or an additional independent vote. Hiding a source is a view
operation. No source status, expiry, quote or pinned bit is changed.
"""
from __future__ import annotations

import hashlib
import json

VERSION = 1
MAX_SOURCES = 32
_AGENT = "edca_fusion"
_MATERIAL = (
    "owner_id", "space_id", "source_message_id", "source_agent", "speaker", "kind",
    "modality", "summary", "verbatim_quote", "recorded_at", "effective_at", "valid_to",
    "supersedes_id", "status", "deleted_at", "curation_json", "confidence", "curation_status",
    "entities_json", "keywords_json", "turn_key", "session_id", "span_start", "span_end", "category",
)
_SOURCE_FIELDS = ("memory_id", "space_id", "source_message_id", "source_agent", "speaker", "kind",
                  "modality", "summary", "verbatim_quote", "recorded_at", "effective_at",
                  "valid_to", "supersedes_id", "status", "curation_status", "confidence",
                  "category", "turn_key", "session_id")
_REF = ("memory_id", "space_id", "summary", "verbatim_quote", "source_agent", "recorded_at", "kind")


_REVOKED_MESSAGE = """
(msg.deleted_at IS NOT NULL OR EXISTS (
    SELECT 1 FROM sessions se WHERE se.owner_id=msg.owner_id AND se.space_id=msg.space_id
    AND se.connection_id=msg.connection_id AND se.session_id=msg.session_id
    AND (se.excluded<>0 OR se.deleted_at IS NOT NULL)
))
"""

# For point lookups at the delivery barrier. Rebuilding the global withheld
# set for every selected ID makes a small K pay for the entire message store.
# Keep the exact same visibility test as the set views used by bulk scans.
POINT_VISIBLE = f"""
NOT EXISTS (SELECT 1 FROM memory_mirror_quarantine q WHERE q.memory_id=memories.memory_id)
AND NOT EXISTS (
    SELECT 1 FROM messages msg
    WHERE msg.message_id=memories.source_message_id AND {_REVOKED_MESSAGE}
)
AND NOT EXISTS (
    SELECT 1 FROM curation_sources cs JOIN messages msg ON msg.message_id=cs.message_id
    WHERE cs.memory_id=memories.memory_id AND {_REVOKED_MESSAGE}
)
AND (memories.kind<>'fused' OR NOT EXISTS (
    SELECT 1 FROM edca_stale_fusions sf WHERE sf.memory_id=memories.memory_id
))
"""


# A new summary is never a predecessor in a formal revision chain. Historic
# user-attributed summaries can still be present in old, linked databases.
PRIOR_VISIBLE = (
    "kind<>'fused' AND deleted_at IS NULL AND status IN ('active','superseded') "
    "AND pending_before_revision=0 "
    "AND space_id IN (SELECT space_id FROM spaces WHERE excluded=0) AND " + POINT_VISIBLE
)


def install(conn):
    """Idempotent and additive. Never infer links for legacy fused records."""
    if conn.in_transaction:
        raise RuntimeError("lineage_schema_requires_idle_connection")
    # Previous installations may already have the first lineage projection.
    # Upgrade these views together in one transaction. Never drop a data table.
    existing = dict(conn.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='view' "
        "AND name IN ('edca_withheld_sources','edca_collapsed_sources')"))
    upgrade = (("edca_withheld_sources" in existing and
                "memory_mirror_quarantine" not in existing["edca_withheld_sources"])
               or ("edca_collapsed_sources" in existing and
                   "edca_withheld_memories" not in existing["edca_collapsed_sources"]))
    # A later revision changes the materialized status to "superseded".
    # Retain the old pending bit so restoring a prior version at (K,V)
    # can never manufacture approval. No existing statement is rewritten.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
    add_pending = "" if "pending_before_revision" in columns else (
        "ALTER TABLE memories ADD COLUMN pending_before_revision INTEGER NOT NULL "
        "DEFAULT 0 CHECK(pending_before_revision IN (0,1));\n")
    ddl = add_pending + ("""
    DROP VIEW IF EXISTS edca_collapsed_sources;
    DROP VIEW IF EXISTS edca_withheld_memories;
    DROP VIEW IF EXISTS edca_stale_fusions;
    DROP VIEW IF EXISTS edca_withheld_sources;
    """ if upgrade else "") + """
    CREATE TABLE IF NOT EXISTS memory_mirror_quarantine (
        memory_id TEXT PRIMARY KEY NOT NULL, reason TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS memory_mirror_origins (
        memory_id TEXT PRIMARY KEY
    );
    -- A receipt survives data erasure only as an opaque cancellation key.
    CREATE TABLE IF NOT EXISTS memory_mirror_receipts (
        binding TEXT PRIMARY KEY NOT NULL, memory_id TEXT UNIQUE,
        request_sig TEXT, revision TEXT,
        CHECK((memory_id IS NULL AND request_sig IS NULL AND revision IS NULL) OR
              (memory_id IS NOT NULL AND request_sig IS NOT NULL AND revision IS NOT NULL))
    ) WITHOUT ROWID;
    CREATE TRIGGER IF NOT EXISTS edca_receipt_forget
    AFTER UPDATE OF deleted_at ON memories WHEN NEW.deleted_at IS NOT NULL
    BEGIN UPDATE memory_mirror_receipts SET memory_id=NULL,request_sig=NULL,revision=NULL
          WHERE memory_id=OLD.memory_id; END;
    CREATE TRIGGER IF NOT EXISTS edca_receipt_purge
    AFTER DELETE ON memories
    BEGIN UPDATE memory_mirror_receipts SET memory_id=NULL,request_sig=NULL,revision=NULL
          WHERE memory_id=OLD.memory_id; END;
    CREATE TABLE IF NOT EXISTS memory_fusion_links (
        derived_id TEXT NOT NULL, source_id TEXT NOT NULL, space_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL, hide_source INTEGER NOT NULL DEFAULT 0,
        stale INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(derived_id,source_id), UNIQUE(derived_id,ordinal),
        CHECK(derived_id<>source_id), CHECK(ordinal BETWEEN 0 AND 31)
    );
    CREATE INDEX IF NOT EXISTS ix_fusion_by_source ON memory_fusion_links(source_id);
    -- Membership is a user-approved statement identity, not a new claim.
    -- The summary can be stale while this identity remains valid.
    CREATE TABLE IF NOT EXISTS memory_claim_members (
        derived_id TEXT NOT NULL, source_id TEXT NOT NULL, space_id TEXT NOT NULL,
        accepted_at TEXT NOT NULL, PRIMARY KEY(derived_id, source_id)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS ix_claim_space ON memory_claim_members(space_id);
    CREATE INDEX IF NOT EXISTS ix_claim_source ON memory_claim_members(source_id);
    CREATE TRIGGER IF NOT EXISTS edca_claim_unlink AFTER DELETE ON memory_fusion_links
    BEGIN
        DELETE FROM memory_claim_members WHERE derived_id=OLD.derived_id AND source_id=OLD.source_id;
    END;
    CREATE INDEX IF NOT EXISTS ix_memory_predecessor ON memories(supersedes_id) WHERE supersedes_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS ix_fusion_rows ON memories(space_id, memory_id)
        WHERE kind='fused' AND deleted_at IS NULL;
    CREATE INDEX IF NOT EXISTS ix_mem_from_message ON memories(source_message_id)
        WHERE source_message_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS ix_source_session ON messages(owner_id,space_id,connection_id,session_id);
    CREATE INDEX IF NOT EXISTS ix_hidden_sessions ON sessions(owner_id,space_id,connection_id,session_id)
        WHERE excluded<>0 OR deleted_at IS NOT NULL;
    CREATE TABLE IF NOT EXISTS memory_lineage_epoch (
        id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL
    );
    INSERT OR IGNORE INTO memory_lineage_epoch VALUES(1,0);

    CREATE TRIGGER IF NOT EXISTS edca_pending_revision
    AFTER UPDATE OF status ON memories
    WHEN OLD.status='pending_confirm' AND NEW.status='superseded' AND NEW.pending_before_revision<>1
    BEGIN
        UPDATE memories SET pending_before_revision=1 WHERE memory_id=NEW.memory_id;
    END;
    CREATE TRIGGER IF NOT EXISTS edca_pending_changed
    AFTER UPDATE OF pending_before_revision ON memories
    WHEN OLD.pending_before_revision IS NOT NEW.pending_before_revision
    BEGIN UPDATE memory_lineage_epoch SET value=value+1 WHERE id=1; END;

    CREATE VIEW IF NOT EXISTS edca_withheld_messages AS
        SELECT msg.message_id FROM sessions se JOIN messages msg
            ON msg.owner_id=se.owner_id AND msg.space_id=se.space_id
            AND msg.connection_id=se.connection_id AND msg.session_id=se.session_id
        WHERE se.excluded<>0 OR se.deleted_at IS NOT NULL
        UNION ALL SELECT message_id FROM messages WHERE deleted_at IS NOT NULL;
    CREATE INDEX IF NOT EXISTS ix_withheld_messages ON messages(message_id) WHERE deleted_at IS NOT NULL;
    CREATE VIEW IF NOT EXISTS edca_withheld_sources AS
        SELECT memory_id FROM memories WHERE source_message_id IS NOT NULL
            AND source_message_id IN (SELECT message_id FROM edca_withheld_messages)
        UNION SELECT memory_id FROM curation_sources
            WHERE message_id IN (SELECT message_id FROM edca_withheld_messages)
        UNION SELECT memory_id FROM memory_mirror_quarantine WHERE memory_id IS NOT NULL;
    CREATE VIEW IF NOT EXISTS edca_stale_fusions AS
        SELECT m.memory_id FROM memories m WHERE m.kind='fused' AND m.deleted_at IS NULL
          AND m.source_agent='edca_fusion' AND m.speaker='assistant'
          AND (NOT EXISTS(SELECT 1 FROM memory_fusion_links l WHERE l.derived_id=m.memory_id)
           OR EXISTS(
            SELECT 1 FROM memory_fusion_links l LEFT JOIN memories s ON s.memory_id=l.source_id
            WHERE l.derived_id=m.memory_id AND (
                l.stale<>0 OR l.space_id<>m.space_id OR s.memory_id IS NULL OR s.kind='fused'
                OR s.status<>'active' OR s.deleted_at IS NOT NULL OR s.space_id<>m.space_id
                OR s.memory_id IN (SELECT memory_id FROM edca_withheld_sources)
            )
          ));
    CREATE VIEW IF NOT EXISTS edca_withheld_memories AS
        SELECT memory_id FROM edca_withheld_sources
        UNION SELECT memory_id FROM edca_stale_fusions;
    CREATE VIEW IF NOT EXISTS edca_collapsed_sources AS
        SELECT l.source_id AS memory_id FROM memory_fusion_links l
        JOIN memories f ON f.memory_id=l.derived_id AND f.space_id=l.space_id
        JOIN memories s ON s.memory_id=l.source_id AND s.space_id=l.space_id
        WHERE l.hide_source=1 AND l.stale=0 AND f.status='active' AND s.pinned=0
          AND f.deleted_at IS NULL AND f.memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories);

    CREATE TRIGGER IF NOT EXISTS edca_fusion_attachment_change
    AFTER UPDATE OF summary, verbatim_quote, space_id, status, curation_json ON memories
    WHEN (OLD.summary IS NOT NEW.summary OR OLD.verbatim_quote IS NOT NEW.verbatim_quote
          OR OLD.space_id IS NOT NEW.space_id OR OLD.status IS NOT NEW.status
          OR OLD.curation_json IS NOT NEW.curation_json)
          AND EXISTS (SELECT 1 FROM memory_fusion_links WHERE derived_id=OLD.memory_id)
    BEGIN
        UPDATE memory_fusion_links SET stale=1 WHERE derived_id=OLD.memory_id;
    END;
    """
    # Formal revisions update the old row's status and valid_to, keeping
    # its identity. Changing the statement itself cancels that identity.
    basis = tuple(k for k in _MATERIAL if k not in ("valid_to", "status"))
    rewritten = " OR ".join(f"OLD.{f} IS NOT NEW.{f}" for f in basis)
    ddl += f"""
    CREATE TRIGGER IF NOT EXISTS edca_claim_edit
    AFTER UPDATE OF {','.join(basis)} ON memories
    WHEN ({rewritten}) AND (EXISTS(SELECT 1 FROM memory_claim_members WHERE source_id=OLD.memory_id)
                        OR EXISTS(SELECT 1 FROM memory_claim_members WHERE derived_id=OLD.memory_id))
    BEGIN
        DELETE FROM memory_claim_members WHERE source_id=OLD.memory_id OR derived_id=OLD.memory_id;
    END;
    """
    touched = " OR ".join(f"OLD.{f} IS NOT NEW.{f}" for f in _MATERIAL)
    ddl += f"""
    CREATE TRIGGER IF NOT EXISTS edca_fusion_source_change
    AFTER UPDATE OF {','.join(_MATERIAL)} ON memories
    WHEN ({touched}) AND EXISTS (SELECT 1 FROM memory_fusion_links WHERE source_id=OLD.memory_id)
    BEGIN
        UPDATE memory_fusion_links SET stale=1 WHERE source_id=OLD.memory_id;
    END;
    """
    # Evidence can be amended without touching the memory row. A previously
    # accepted overlay must not survive a change of source context.
    for event, ids in (("INSERT", "NEW.memory_id"), ("DELETE", "OLD.memory_id"),
                       ("UPDATE", "OLD.memory_id,NEW.memory_id")):
        ddl += f"""
        CREATE TRIGGER IF NOT EXISTS edca_attachment_{event.lower()}
        AFTER {event} ON curation_sources
        BEGIN
            UPDATE memory_fusion_links SET stale=1 WHERE source_id IN ({ids});
            DELETE FROM memory_claim_members WHERE source_id IN ({ids});
        END;
        """
    changed = ("text", "role", "space_id", "session_id", "turn_key", "tombstoned_no_regen")
    modified = " OR ".join(f"OLD.{k} IS NOT NEW.{k}" for k in changed)
    source_ids = ("SELECT memory_id FROM memories WHERE source_message_id=OLD.message_id "
                  "UNION SELECT memory_id FROM curation_sources WHERE message_id=OLD.message_id")
    ddl += f"""
    CREATE TRIGGER IF NOT EXISTS edca_attachment_rewrite
    AFTER UPDATE OF {','.join(changed)} ON messages
    WHEN ({modified}) AND EXISTS(SELECT 1 FROM memory_fusion_links)
    BEGIN
        UPDATE memory_fusion_links SET stale=1 WHERE source_id IN ({source_ids});
        DELETE FROM memory_claim_members WHERE source_id IN ({source_ids});
    END;
    """
    # Deleting a source must also erase derived content, including past delivery
    # snippets. Deleting a summary only drops the overlay, never a source.
    for action, condition in (("DELETE", "1"), ("UPDATE OF deleted_at", "NEW.deleted_at IS NOT NULL")):
        event = action.split()[0].lower()
        stamp = "strftime('%Y-%m-%dT%H:%M:%fZ','now')" if action == "DELETE" else "NEW.deleted_at"
        ddl += f"""
        CREATE TRIGGER IF NOT EXISTS edca_fusion_erase_{event}
        AFTER {action} ON memories WHEN {condition} AND (
            EXISTS(SELECT 1 FROM memory_fusion_links WHERE source_id=OLD.memory_id)
            OR EXISTS(SELECT 1 FROM memory_fusion_links WHERE derived_id=OLD.memory_id))
        BEGIN
            DELETE FROM memory_deliveries WHERE memory_id IN
              (SELECT derived_id FROM memory_fusion_links WHERE source_id=OLD.memory_id);
            UPDATE memories SET status='deleted', deleted_at={stamp}, summary='', verbatim_quote='',
                   keywords_json='[]', entities_json='[]', vector_json=NULL, curation_json=NULL
            WHERE kind='fused' AND source_agent='edca_fusion' AND speaker='assistant'
              AND memory_id IN (SELECT derived_id FROM memory_fusion_links WHERE source_id=OLD.memory_id);
            DELETE FROM memory_fusion_links WHERE derived_id=OLD.memory_id OR derived_id IN
              (SELECT derived_id FROM memory_fusion_links WHERE source_id=OLD.memory_id);
        END;
        """
    # Allow a generation bump even when SQLite triggers affect rows other than
    # the one explicitly marked dirty (including sparse sync and session changes).
    for action in ("INSERT", "UPDATE", "DELETE"):
        ddl += f"""
        CREATE TRIGGER IF NOT EXISTS edca_lineage_{action.lower()}
        AFTER {action} ON memory_fusion_links
        BEGIN UPDATE memory_lineage_epoch SET value=value+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS edca_claim_{action.lower()}
        AFTER {action} ON memory_claim_members
        BEGIN UPDATE memory_lineage_epoch SET value=value+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS edca_quarantine_{action.lower()}
        AFTER {action} ON memory_mirror_quarantine
        BEGIN UPDATE memory_lineage_epoch SET value=value+1 WHERE id=1; END;
        """
    for table, fields in (("sessions", ("excluded", "deleted_at")), ("messages", ("deleted_at",))):
        changed = " OR ".join(f"OLD.{f} IS NOT NEW.{f}" for f in fields)
        ddl += f"""
        CREATE TRIGGER IF NOT EXISTS edca_lineage_{table}
        AFTER UPDATE OF {','.join(fields)} ON {table}
        WHEN {changed}
        BEGIN UPDATE memory_lineage_epoch SET value=value+1 WHERE id=1; END;
        """
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + ddl + "\nCOMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def epoch(conn):
    return conn.execute("SELECT value FROM memory_lineage_epoch WHERE id=1").fetchone()[0]


def digest(value):
    packed = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(packed.encode("utf-8")).hexdigest()


def source_stamp(row):
    attrs = [row[k] for k in _SOURCE_FIELDS]
    for label in ("keywords", "entities"):
        attrs.append(row[label] if label in row.keys() else json.loads(row[label + "_json"] or "[]"))
    return digest(attrs)


# Only synchronized semantic fields participate. A locally rebuilt vector, read
# counters, UI labels, hydration of source cards and deliveries are not edits.
_MIRROR_KEYS = ("memory_id", "owner_id", "space_id", "source_message_id", "source_agent",
                "speaker", "kind", "modality", "summary", "verbatim_quote", "span_start", "span_end",
                "recorded_at", "effective_at", "valid_to", "supersedes_id", "status",
                "category", "importance", "confidence", "curation_status", "turn_key", "session_id")


def mirror_revision(row):
    """Opaque diff key for the same committed row read via either SQLite or JSON."""
    data = dict(row)
    attrs = [data.get(k) for k in _MIRROR_KEYS]
    attrs.append(bool(data.get("pinned")))
    for key in ("keywords", "entities", "curation"):
        raw = data.get(key + "_json")
        value = data.get(key)
        if raw and value is None:
            value = json.loads(raw)
        attrs.append(value if key == "curation" else (value or []))
    # Preserve compatibility for ordinary, legacy rows without the flag.
    if data.get("pending_before_revision"):
        attrs.append("pending_before_revision")
    return "v1." + digest(attrs)


def insert_links(conn, derived_id, space_id, ids, hide_source):
    if not conn.in_transaction:
        raise RuntimeError("lineage_requires_transaction")
    conn.executemany(
        "INSERT INTO memory_fusion_links(derived_id,source_id,space_id,ordinal,hide_source) VALUES(?,?,?,?,?)",
        [(derived_id, mid, space_id, i, int(hide_source)) for i, mid in enumerate(ids)])


def is_overlay(row):
    return row.get("kind") == "fused" and row.get("source_agent") == _AGENT and row.get("speaker") == "assistant"


def shareable(row):
    """Historic summaries did not reliably identify *all* their sources."""
    return row.get("kind") != "fused" or (is_overlay(row) and bool(link_ids(
        (row.get("curation") or {}).get("fusion"))))


def auto_eligible(row):
    if row["kind"] != "fused":
        return True
    try:
        meta = json.loads(row["curation_json"])["fusion"]
        return bool(link_ids(meta) and meta.get("auto_eligible") is True
                    and meta.get("state") in ("equivalent", "complementary"))
    except (KeyError, TypeError, ValueError):
        return False


def link_ids(meta):
    if not isinstance(meta, dict) or meta.get("version") != VERSION:
        return ()
    ids = meta.get("source_ids")
    if (not isinstance(ids, list) or not 2 <= len(ids) <= MAX_SOURCES
            or not all(isinstance(mid, str) and mid and len(mid) <= 160 for mid in ids)
            or len(set(ids)) != len(ids)):
        return ()
    return tuple(ids)


def attach_sources(conn, records):
    """Batch-hydrate authorized sources; never read the vector or chat history."""
    composites = [m for m in records if is_overlay(m)]
    for start in range(0, len(composites), 200):
        chunk = composites[start:start + 200]
        parts = {m["memory_id"]: [] for m in chunk}
        ph = ",".join("?" for _ in parts)
        refs = conn.execute(
            "SELECT l.derived_id, " + ",".join("s." + k for k in _REF) +
            " FROM memory_fusion_links l JOIN memories s ON s.memory_id=l.source_id AND s.space_id=l.space_id "
            f"WHERE l.derived_id IN ({ph}) AND l.stale=0 AND s.deleted_at IS NULL "
            "AND s.status='active' AND s.memory_id NOT IN (SELECT memory_id FROM edca_withheld_sources) "
            "ORDER BY l.derived_id, l.ordinal", list(parts))
        for ref in refs:
            parts[ref["derived_id"]].append({k: ref[k] for k in _REF})
        for m in chunk:
            meta = (m.get("curation") or {}).get("fusion")
            sources = parts[m["memory_id"]]
            if (sources and all(s["space_id"] == m["space_id"] for s in sources)
                    and tuple(s["memory_id"] for s in sources) == link_ids(meta)):
                m["fusion"] = {k: meta[k] for k in ("topic", "strategy", "fused_at", "source_ids", "shared_clues",
                                               "auto_eligible", "state", "source_groups", "source_weights",
                                               "source_claims", "evidence_groups", "effective_support", "support_floor")
                               if k in meta}
                m["fusion"]["sources"] = sources
                m["is_fused"] = True


def reconcile_mirror(conn):
    """Host and source may arrive in different batches. Do not expose a
    partially mirrored overlay. Match *all* same-space content digests first.
    Stale links are never reactivated by a replay.
    """
    pending = conn.execute(
        "SELECT m.memory_id,m.space_id,m.curation_json,m.summary FROM memories m "
        "WHERE m.kind='fused' AND m.deleted_at IS NULL AND m.speaker='assistant' "
        "AND m.source_agent='edca_fusion' AND m.status='active' "
        "AND NOT EXISTS(SELECT 1 FROM memory_fusion_links l WHERE l.derived_id=m.memory_id)").fetchall()
    for item in pending:
        try:
            meta = json.loads(item["curation_json"])["fusion"]
        except (KeyError, ValueError, TypeError):
            continue
        ids = link_ids(meta)
        if not ids or meta.get("summary_stamp") != digest(item["summary"]):
            continue
        ph = ",".join("?" for _ in ids)
        found = conn.execute(
            f"SELECT {','.join(_SOURCE_FIELDS)},keywords_json,entities_json FROM memories "
            f"WHERE space_id=? AND memory_id IN ({ph}) "
            "AND deleted_at IS NULL AND status='active' AND kind<>'fused' "
            "AND memory_id NOT IN (SELECT memory_id FROM edca_withheld_sources)",
            (item["space_id"], *ids)).fetchall()
        stamps = {r["memory_id"]: source_stamp(r) for r in found}
        if len(stamps) == len(ids) and [stamps[mid] for mid in ids] == meta.get("source_stamps"):
            insert_links(conn, item["memory_id"], item["space_id"], ids, meta.get("strategy") == "supersede_sources")
