"""Real SQLite (WAL) local memory database for EDCA Desktop v0.9."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .privacy import redact_sensitive_text
from .semantic import (
    CURATION_STATUS_LABELS,
    assess_memory_relation,
    can_prove_merge_equivalence,
    compute_content_hash,
    has_merge_semantic_conflict,
    sanitize_semantic_tags,
    token_overlap_ratio,
)

TZ8 = timezone(timedelta(hours=8))

_AUTO_GENERATED_TURN_KEY_PREFIXES = (
    "ctx_", "trp_", "trp0_", "trp1_", "trf_", "trf1_", "trt_", "tr_", "rh_", "ord_", "mcp_", "hist_",
)


def synthetic_mcp_session_id(connection_id: str, space_id: str) -> str:
    return f"mcp_{connection_id}_{space_id}"


def internal_session_id(owner_id: str, space_id: str, connection_id: str, session_id: str) -> str:
    raw = f"{owner_id}\x1f{space_id}\x1f{connection_id}\x1f{session_id}"
    return "isess_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def is_cross_session_mcp_eligible_turn_key(turn_key: Optional[str]) -> bool:
    tk = (turn_key or "").strip()
    if not tk:
        return False
    return not tk.startswith(_AUTO_GENERATED_TURN_KEY_PREFIXES)


def turn_content_matches(
    text: str,
    entities: Optional[Sequence[str]],
    mem_quote: str,
    mem_summary: str,
    mem_entities: Optional[Sequence[str]],
) -> bool:
    """Require positively proven semantic equivalence before merging or skipping
    same-turn memories. Unprovable pairs fail closed and remain separate."""
    target_text = mem_quote or mem_summary or ""
    if not can_prove_merge_equivalence(text or "", target_text):
        return False
    return True


class LockBudgetExceeded(TimeoutError):
    """Raised when a retrieval request exhausts its remaining time budget waiting for a lock."""


def _is_sqlite_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


@contextmanager
def _acquire_lock_budget(lock: threading.RLock, deadline: Optional[float]):
    """Acquire an RLock honoring an optional monotonic deadline."""
    if deadline is None:
        lock.acquire()
        acquired = True
    else:
        rem = deadline - time.perf_counter()
        if rem <= 0.0:
            raise LockBudgetExceeded("db_lock_timeout")
        acquired = lock.acquire(timeout=rem)
        if not acquired:
            raise LockBudgetExceeded("db_lock_timeout")
    try:
        yield
    finally:
        if acquired:
            lock.release()


def now_iso() -> str:
    return datetime.now(TZ8).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:14]}"


def _canonical_json_field(raw: Any, empty_default: str) -> str:
    """Normalize JSON text or Python objects into a canonical compact representation."""
    if raw is None or raw == "":
        return empty_default
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except Exception:
            return raw
    else:
        obj = raw
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception:
        return str(raw)


def memory_version_sig(
    *,
    space_id: Any,
    status: Any,
    modality: Any,
    summary: Any,
    verbatim_quote: Any,
    keywords_json: Any,
    entities_json: Any,
    category: Any,
    recorded_at: Any,
    effective_at: Any,
    supersedes_id: Any,
    curation_json: Any,
) -> str:
    """Deterministic fingerprint of all retrieval-visible memory fields for race verification."""
    canon_keywords = _canonical_json_field(keywords_json, "[]")
    canon_entities = _canonical_json_field(entities_json, "[]")
    canon_curation = _canonical_json_field(curation_json, "")
    payload = "\x1f".join(
        "" if v is None else str(v)
        for v in (
            space_id,
            status,
            modality,
            summary,
            verbatim_quote,
            canon_keywords,
            canon_entities,
            category,
            recorded_at,
            effective_at,
            supersedes_id,
            canon_curation,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


class DesktopDB:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self.last_migration_backup_path: Optional[str] = None
        self._lock = threading.RLock()
        self._db_instance_id = uuid.uuid4().hex
        self._memory_generation = 0
        self._space_generations: Dict[str, int] = {}
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()
        self._ensure_defaults()
        self._expected_total_changes = self.conn.total_changes

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def is_in_transaction(self, *, deadline: Optional[float] = None) -> bool:
        with _acquire_lock_budget(self._lock, deadline):
            return bool(self.conn.in_transaction)

    def open_committed_readonly_view(self) -> Optional["_CommittedReadOnlyDBView"]:
        """Open a separate read-only SQLite connection showing only committed WAL state.

        Returns None for :memory: databases or non-existent files. Never executes DDL,
        never writes, and never commits or rolls back the caller's connection.
        """
        if self.db_path == ":memory:":
            return None
        p = Path(self.db_path)
        if not p.exists():
            return None
        ro_uri = f"{p.resolve().as_uri()}?mode=ro"
        ro_conn = sqlite3.connect(ro_uri, uri=True, timeout=0.2)
        ro_conn.row_factory = sqlite3.Row
        return _CommittedReadOnlyDBView(self.db_path, ro_conn)

    def _note_non_memory_commit(self, tc_before: int) -> None:
        """Advance expected_total_changes by ONLY the delta from a known non-memory write."""
        delta = self.conn.total_changes - tc_before
        if delta > 0:
            self._expected_total_changes += delta

    def mark_memories_dirty(self, space_ids: Optional[Sequence[str]] = None, tc_before: Optional[int] = None) -> None:
        """Bump memory index generations AFTER a committed mutation affecting memories or spaces.

        When tc_before is provided, checks whether expected_total_changes already diverged
        prior to this known write. If so, an untracked raw SQL mutation occurred earlier on
        this connection, so we escalate to full-DB invalidation instead of swallowing it.
        When tc_before is omitted, scope cannot be proven so the whole DB is invalidated.
        """
        with self._lock:
            if tc_before is not None:
                had_prior_mismatch = (tc_before != self._expected_total_changes)
                delta = self.conn.total_changes - tc_before
                if space_ids and not had_prior_mismatch:
                    for sid in space_ids:
                        if sid:
                            self._space_generations[sid] = self._space_generations.get(sid, 0) + 1
                else:
                    self._memory_generation += 1
                if had_prior_mismatch:
                    # Safe to sync only AFTER bumping _memory_generation (all spaces invalidated).
                    self._expected_total_changes = self.conn.total_changes
                elif delta > 0:
                    self._expected_total_changes += delta
            else:
                self._memory_generation += 1
                self._expected_total_changes = self.conn.total_changes

    def index_state_token(self, space_id: str, *, deadline: Optional[float] = None) -> Dict[str, Any]:
        """Return a thread-safe consistency token for MemoryIndexManager."""
        with _acquire_lock_budget(self._lock, deadline):
            in_tx = bool(self.conn.in_transaction)
            tc = self.conn.total_changes
            dv = int(self.conn.execute("PRAGMA data_version").fetchone()[0])
            return {
                "db_instance_id": self._db_instance_id,
                "db_path": self.db_path,
                "db_generation": self._memory_generation,
                "space_generation": self._space_generations.get(space_id, 0),
                "data_version": dv,
                "total_changes": tc,
                "total_changes_mismatch": (tc != self._expected_total_changes),
                "in_transaction": in_tx,
            }

    def acknowledge_synced_total_changes(self, observed_total_changes: int, *, deadline: Optional[float] = None) -> int:
        """Bump db_generation and sync expected_total_changes after rebuilding from raw SQL changes."""
        with _acquire_lock_budget(self._lock, deadline):
            if self.conn.total_changes == observed_total_changes and not self.conn.in_transaction:
                self._memory_generation += 1
                self._expected_total_changes = observed_total_changes
            return self._memory_generation

    @contextmanager
    def curation_transaction(self):
        # Other HTTP handlers commit on self.conn. Keep the entire review on
        # its own connection, including the final stale-source checks.
        tx = copy(self)
        tx._lock = threading.RLock()
        tx._space_generations = {}
        tx.conn = sqlite3.connect(self.db_path)
        tx.conn.row_factory = sqlite3.Row
        try:
            with tx.conn:
                tx.conn.execute("BEGIN IMMEDIATE")
                yield tx
        finally:
            tx.close()

    def _messages_needs_2c_migration(self) -> bool:
        has_messages = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
        ).fetchone()
        if not has_messages:
            return False
        required_msg_cols = (
            "event_key", "event_key_source", "content_hash",
            "operation_id", "identity_conflict", "weak_identity",
        )
        msg_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(messages)")}
        if not all(c in msg_cols for c in required_msg_cols):
            return True
        old_unique = ("owner_id", "connection_id", "session_id", "turn_key", "role", "msg_version")
        old_2c_unique = ("owner_id", "connection_id", "session_id", "source_channel", "role", "event_key", "msg_version", "content_hash")
        new_unique = ("owner_id", "space_id", "connection_id", "session_id", "source_channel", "role", "event_key", "msg_version", "content_hash")
        has_new_unique = False
        for idx_row in self.conn.execute("PRAGMA index_list(messages)").fetchall():
            if not idx_row["unique"]:
                continue
            cols = tuple(
                r["name"] for r in self.conn.execute(f"PRAGMA index_info('{idx_row['name']}')").fetchall()
            )
            if cols in (old_unique, old_2c_unique):
                return True
            if cols == new_unique:
                has_new_unique = True
        return not has_new_unique

    def _sessions_needs_r3_migration(self) -> bool:
        has_sessions = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone()
        if not has_sessions:
            return False
        scols = {row["name"] for row in self.conn.execute("PRAGMA table_info(sessions)")}
        if "internal_session_id" not in scols or "owner_id" not in scols:
            return True
        target_u = ("owner_id", "space_id", "connection_id", "session_id")
        for idx_row in self.conn.execute("PRAGMA index_list(sessions)").fetchall():
            if not idx_row["unique"]:
                continue
            cols = tuple(r["name"] for r in self.conn.execute(f"PRAGMA index_info('{idx_row['name']}')").fetchall())
            if cols == target_u:
                return False
        return True

    def _migrate_sessions_table_if_needed(self) -> None:
        if not self._sessions_needs_r3_migration():
            return
        scols = {row["name"] for row in self.conn.execute("PRAGMA table_info(sessions)")}
        has_src_path = "source_file_path" in scols
        has_owner = "owner_id" in scols
        has_messages = bool(self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DROP TABLE IF EXISTS sessions_r3_new")
            self.conn.execute(
                """
                CREATE TABLE sessions_r3_new (
                    internal_session_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL DEFAULT 'local_user',
                    session_id TEXT NOT NULL,
                    connection_id TEXT NOT NULL,
                    agent_type TEXT NOT NULL,
                    space_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    excluded INTEGER NOT NULL DEFAULT 0,
                    source_file_path TEXT,
                    deleted_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(owner_id, space_id, connection_id, session_id)
                )
                """
            )
            sel_src = "source_file_path" if has_src_path else "NULL"
            sel_own = "owner_id" if has_owner else "'local_user'"
            old_rows = self.conn.execute(
                f"SELECT {sel_own}, session_id, connection_id, agent_type, space_id, title, excluded, {sel_src}, deleted_at, created_at, updated_at FROM sessions"
            ).fetchall()
            legacy_meta: Dict[str, Tuple[Any, ...]] = {}
            ins_map: Dict[str, Tuple[Any, ...]] = {}
            for r in old_rows:
                own, sid, cid, at, sp, title, excl, spath, del_at, cat, uat = r
                own_s = str(own or "local_user")
                isid = internal_session_id(own_s, str(sp), str(cid), str(sid))
                ins_map[isid] = (isid, own_s, str(sid), str(cid), str(at), str(sp), str(title or ""), int(excl or 0), spath, del_at, cat, uat)
                legacy_meta.setdefault(str(sid), (str(at), str(title or ""), int(excl or 0), spath, del_at, cat, uat))
            if has_messages:
                msg_groups = self.conn.execute(
                    "SELECT owner_id, space_id, connection_id, session_id, MIN(recorded_at), MAX(recorded_at), "
                    "MAX(CASE WHEN deleted_at IS NULL THEN 0 ELSE 1 END), MIN(deleted_at) "
                    "FROM messages GROUP BY owner_id, space_id, connection_id, session_id"
                ).fetchall()
                for mg in msg_groups:
                    own_s, sp_s, cid_s, sid_s, min_ts, max_ts, all_del_flag, min_del = (
                        str(mg[0] or "local_user"), str(mg[1]), str(mg[2]), str(mg[3]), mg[4], mg[5], mg[6], mg[7]
                    )
                    isid = internal_session_id(own_s, sp_s, cid_s, sid_s)
                    if isid in ins_map:
                        continue
                    lm = legacy_meta.get(sid_s)
                    at_v = lm[0] if lm else "unknown"
                    title_v = lm[1] if lm else sid_s
                    excl_v = int(lm[2]) if lm else 0
                    # If the legacy session row itself was deleted, preserve deletion conservatively ONLY when no active message exists for this scope
                    has_live_msg = bool(self.conn.execute(
                        "SELECT 1 FROM messages WHERE owner_id=? AND space_id=? AND connection_id=? AND session_id=? AND deleted_at IS NULL LIMIT 1",
                        (own_s, sp_s, cid_s, sid_s),
                    ).fetchone())
                    del_v = lm[4] if (lm and not has_live_msg) else None
                    cat_v = min_ts or (lm[5] if lm else now_iso())
                    uat_v = max_ts or (lm[6] if lm else cat_v)
                    ins_map[isid] = (isid, own_s, sid_s, cid_s, at_v, sp_s, title_v, excl_v, None, del_v, cat_v, uat_v)
            if ins_map:
                self.conn.executemany(
                    "INSERT INTO sessions_r3_new (internal_session_id, owner_id, session_id, connection_id, agent_type, space_id, title, excluded, source_file_path, deleted_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    list(ins_map.values()),
                )
            self.conn.execute("DROP TABLE sessions")
            self.conn.execute("ALTER TABLE sessions_r3_new RENAME TO sessions")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_host_sid ON sessions(session_id, space_id, connection_id, deleted_at)")
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            raise

    def _backup_before_migration_if_needed(self, required_mem_cols: Sequence[str]) -> Optional[str]:
        if self.db_path == ":memory:":
            return None
        p = Path(self.db_path)
        if not p.exists() or p.stat().st_size == 0:
            return None
        needs_backup = False
        has_memories = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if has_memories:
            existing_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(memories)")}
            if not all(c in existing_cols for c in required_mem_cols):
                needs_backup = True
        if not needs_backup and self._messages_needs_2c_migration():
            needs_backup = True
        if not needs_backup and self._sessions_needs_r3_migration():
            needs_backup = True
        if not needs_backup:
            return None
        stamp = datetime.now(TZ8).strftime("%Y%m%d_%H%M%S")
        backup_path = p.with_name(f"{p.name}.bak.{stamp}")
        idx = 1
        while backup_path.exists():
            backup_path = p.with_name(f"{p.name}.bak.{stamp}_{idx}")
            idx += 1
        # Use SQLite online backup API for a transactionally consistent snapshot
        bak_conn = sqlite3.connect(str(backup_path))
        try:
            self.conn.backup(bak_conn)
            chk = bak_conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                raise RuntimeError(f"backup integrity check failed: {chk}")
        except Exception:
            bak_conn.close()
            try:
                backup_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise
        else:
            bak_conn.close()
        self.last_migration_backup_path = str(backup_path)
        return self.last_migration_backup_path

    def _migrate_messages_table_if_needed(self) -> None:
        if not self._messages_needs_2c_migration():
            return
        msg_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(messages)")}
        has_src_path = "source_file_path" in msg_cols
        has_src_line = "source_line_no" in msg_cols
        has_event_key = "event_key" in msg_cols
        has_event_src = "event_key_source" in msg_cols
        has_content_hash = "content_hash" in msg_cols
        has_op_id = "operation_id" in msg_cols
        has_id_conflict = "identity_conflict" in msg_cols
        has_weak_id = "weak_identity" in msg_cols

        # Ensure deterministic reading of existing rows preserving rowid order
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DROP TABLE IF EXISTS messages_2c_new")
            self.conn.execute(
                """
                CREATE TABLE messages_2c_new (
                    message_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'local_user',
                    connection_id TEXT NOT NULL, session_id TEXT NOT NULL, space_id TEXT NOT NULL,
                    turn_key TEXT NOT NULL, event_key TEXT NOT NULL DEFAULT '',
                    event_key_source TEXT NOT NULL DEFAULT 'legacy',
                    content_hash TEXT NOT NULL DEFAULT '',
                    operation_id TEXT,
                    identity_conflict INTEGER NOT NULL DEFAULT 0,
                    weak_identity INTEGER NOT NULL DEFAULT 0,
                    role TEXT NOT NULL, msg_version INTEGER NOT NULL DEFAULT 1,
                    text TEXT NOT NULL, redacted_types_json TEXT NOT NULL DEFAULT '[]',
                    source_channel TEXT NOT NULL DEFAULT 'hook', recorded_at TEXT NOT NULL,
                    source_file_path TEXT, source_line_no INTEGER,
                    tombstoned_no_regen INTEGER NOT NULL DEFAULT 0, deleted_at TEXT,
                    UNIQUE(owner_id, space_id, connection_id, session_id, source_channel, role, event_key, msg_version, content_hash)
                )
                """
            )
            sel_src_path = "source_file_path" if has_src_path else "NULL"
            sel_src_line = "source_line_no" if has_src_line else "NULL"
            sel_ev_key = "event_key" if has_event_key else "turn_key"
            sel_ev_src = "event_key_source" if has_event_src else "'legacy'"
            sel_ch = "content_hash" if has_content_hash else "''"
            sel_op = "operation_id" if has_op_id else "NULL"
            sel_ic = "identity_conflict" if has_id_conflict else "0"
            sel_wi = "weak_identity" if has_weak_id else "CASE WHEN turn_key LIKE 'mcp_%' THEN 1 ELSE 0 END"

            rows = self.conn.execute(
                f"SELECT rowid, message_id, owner_id, connection_id, session_id, space_id, "
                f"turn_key, {sel_ev_key}, {sel_ev_src}, {sel_ch}, {sel_op}, {sel_ic}, {sel_wi}, "
                f"role, msg_version, text, redacted_types_json, source_channel, recorded_at, "
                f"{sel_src_path}, {sel_src_line}, tombstoned_no_regen, deleted_at "
                f"FROM messages ORDER BY rowid ASC"
            ).fetchall()

            ins_rows = []
            for r in rows:
                rowid_val = int(r[0])
                txt = str(r[15] or "")
                ch_val = str(r[9] or "") or compute_content_hash(txt)
                ev_val = str(r[7] or "") or str(r[6] or "")
                ins_rows.append((
                    rowid_val, r[1], r[2], r[3], r[4], r[5],
                    r[6], ev_val, r[8] or "legacy", ch_val, r[10], int(r[11] or 0), int(r[12] or 0),
                    r[13], int(r[14] or 1), txt, r[16] or "[]", r[17] or "hook", r[18],
                    r[19], r[20], int(r[21] or 0), r[22],
                ))

            if ins_rows:
                self.conn.executemany(
                    """
                    INSERT INTO messages_2c_new (
                        rowid, message_id, owner_id, connection_id, session_id, space_id,
                        turn_key, event_key, event_key_source, content_hash, operation_id,
                        identity_conflict, weak_identity, role, msg_version, text,
                        redacted_types_json, source_channel, recorded_at,
                        source_file_path, source_line_no, tombstoned_no_regen, deleted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ins_rows,
                )
            self.conn.execute("DROP TABLE messages")
            self.conn.execute("ALTER TABLE messages_2c_new RENAME TO messages")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, deleted_at)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_turn_key ON messages(owner_id, space_id, connection_id, turn_key, deleted_at)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_event_lookup ON messages(owner_id, space_id, connection_id, session_id, source_channel, role, event_key, msg_version)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_operation_id ON messages(owner_id, space_id, connection_id, operation_id)")
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            raise

    def _init_schema(self) -> None:
        required_semantic_cols = (
            "curation_json", "category", "importance", "confidence",
            "entities_json", "curation_status", "turn_key", "session_id",
        )
        self._backup_before_migration_if_needed(required_semantic_cols)

        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS spaces (
                space_id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'project',
                description TEXT NOT NULL DEFAULT '', excluded INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS connections (
                connection_id TEXT PRIMARY KEY, agent_type TEXT NOT NULL, display_name TEXT NOT NULL,
                client_version TEXT NOT NULL DEFAULT 'unknown', status TEXT NOT NULL DEFAULT 'disconnected',
                authorized INTEGER NOT NULL DEFAULT 0, allowed_spaces_json TEXT NOT NULL DEFAULT '[]',
                perms_json TEXT NOT NULL DEFAULT '{}', capabilities_json TEXT NOT NULL DEFAULT '{}',
                config_backup_path TEXT, last_handshake_at TEXT, last_auto_record_at TEXT,
                last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                internal_session_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL DEFAULT 'local_user',
                session_id TEXT NOT NULL,
                connection_id TEXT NOT NULL,
                agent_type TEXT NOT NULL,
                space_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                excluded INTEGER NOT NULL DEFAULT 0,
                source_file_path TEXT,
                deleted_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(owner_id, space_id, connection_id, session_id)
            );
            CREATE TABLE IF NOT EXISTS messages (
                message_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'local_user',
                connection_id TEXT NOT NULL, session_id TEXT NOT NULL, space_id TEXT NOT NULL,
                turn_key TEXT NOT NULL, event_key TEXT NOT NULL DEFAULT '',
                event_key_source TEXT NOT NULL DEFAULT 'legacy',
                content_hash TEXT NOT NULL DEFAULT '',
                operation_id TEXT,
                identity_conflict INTEGER NOT NULL DEFAULT 0,
                weak_identity INTEGER NOT NULL DEFAULT 0,
                role TEXT NOT NULL, msg_version INTEGER NOT NULL DEFAULT 1,
                text TEXT NOT NULL, redacted_types_json TEXT NOT NULL DEFAULT '[]',
                source_channel TEXT NOT NULL DEFAULT 'hook', recorded_at TEXT NOT NULL,
                source_file_path TEXT, source_line_no INTEGER,
                tombstoned_no_regen INTEGER NOT NULL DEFAULT 0, deleted_at TEXT,
                UNIQUE(owner_id, space_id, connection_id, session_id, source_channel, role, event_key, msg_version, content_hash)
            );
            CREATE TABLE IF NOT EXISTS memories (
                memory_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'local_user',
                space_id TEXT NOT NULL, source_message_id TEXT, source_agent TEXT NOT NULL DEFAULT 'manual',
                speaker TEXT NOT NULL DEFAULT 'user', kind TEXT NOT NULL DEFAULT 'fact',
                modality TEXT NOT NULL DEFAULT 'actual', summary TEXT NOT NULL, verbatim_quote TEXT NOT NULL,
                span_start INTEGER NOT NULL DEFAULT 0, span_end INTEGER NOT NULL DEFAULT 0,
                keywords_json TEXT NOT NULL DEFAULT '[]', recorded_at TEXT NOT NULL,
                effective_at TEXT NOT NULL, valid_to TEXT, supersedes_id TEXT,
                status TEXT NOT NULL DEFAULT 'active', pinned INTEGER NOT NULL DEFAULT 0,
                vector_json TEXT, vector_model TEXT, deleted_at TEXT,
                curation_json TEXT,
                category TEXT NOT NULL DEFAULT '',
                importance REAL,
                confidence REAL,
                entities_json TEXT NOT NULL DEFAULT '[]',
                curation_status TEXT NOT NULL DEFAULT 'pending_semantic',
                turn_key TEXT,
                session_id TEXT
            );
            CREATE TABLE IF NOT EXISTS memory_deliveries (
                delivery_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, connection_id TEXT NOT NULL,
                agent_type TEXT NOT NULL, space_id TEXT NOT NULL, session_id TEXT NOT NULL,
                query_preview TEXT NOT NULL, delivered_snippet TEXT NOT NULL,
                delivery_status TEXT NOT NULL DEFAULT 'provided_to_agent',
                match_clues_json TEXT NOT NULL DEFAULT '[]', raw_score REAL, delivered_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS diagnostic_logs (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT NOT NULL, component TEXT NOT NULL,
                event TEXT NOT NULL, meta_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, deleted_at);
            CREATE INDEX IF NOT EXISTS idx_deliv_mem ON memory_deliveries(memory_id, delivered_at);
            CREATE TABLE IF NOT EXISTS curation_sources (
                memory_id TEXT NOT NULL, message_id TEXT NOT NULL,
                relation_type TEXT NOT NULL DEFAULT 'curation',
                PRIMARY KEY(memory_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_cur_source ON curation_sources(message_id);
            CREATE TABLE IF NOT EXISTS extraction_tasks (
                message_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL DEFAULT 'local_user',
                connection_id TEXT NOT NULL,
                agent_type TEXT NOT NULL,
                session_id TEXT NOT NULL,
                space_id TEXT NOT NULL,
                turn_key TEXT NOT NULL,
                role TEXT NOT NULL,
                source_channel TEXT NOT NULL,
                msg_version INTEGER NOT NULL DEFAULT 1,
                extract_required INTEGER NOT NULL DEFAULT 1,
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                next_retry_at TEXT,
                lease_owner TEXT,
                lease_until TEXT,
                permission_epoch INTEGER NOT NULL DEFAULT 0,
                scope_epochs_json TEXT NOT NULL DEFAULT '{}',
                result_memory_id TEXT,
                result_action TEXT,
                last_error_code TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ext_tasks_status ON extraction_tasks(status, next_retry_at);
            CREATE INDEX IF NOT EXISTS idx_ext_tasks_scope ON extraction_tasks(space_id, session_id, connection_id, status);
            CREATE TABLE IF NOT EXISTS scope_permission_epochs (
                scope_key TEXT PRIMARY KEY,
                epoch INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memory_conflicts (
                conflict_id TEXT PRIMARY KEY,
                space_id TEXT NOT NULL,
                conflict_group_id TEXT NOT NULL,
                memory_a_id TEXT NOT NULL,
                memory_b_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'unresolved',
                reason TEXT NOT NULL DEFAULT '',
                resolution_note TEXT NOT NULL DEFAULT '',
                resolved_by TEXT,
                winner_memory_id TEXT,
                prev_status_a TEXT NOT NULL DEFAULT 'active',
                prev_status_b TEXT NOT NULL DEFAULT 'active',
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                UNIQUE(memory_a_id, memory_b_id)
            );
            CREATE INDEX IF NOT EXISTS idx_mem_conflicts_space_status ON memory_conflicts(space_id, status);
            CREATE INDEX IF NOT EXISTS idx_mem_conflicts_a ON memory_conflicts(memory_a_id, status);
            CREATE INDEX IF NOT EXISTS idx_mem_conflicts_b ON memory_conflicts(memory_b_id, status);
            CREATE TABLE IF NOT EXISTS re_curation_jobs (
                job_id TEXT PRIMARY KEY,
                space_id TEXT NOT NULL DEFAULT 'all',
                filter_status TEXT NOT NULL DEFAULT 'all',
                batch_size INTEGER NOT NULL DEFAULT 20,
                status TEXT NOT NULL DEFAULT 'running',
                cursor_offset INTEGER NOT NULL DEFAULT 0,
                total_candidates INTEGER NOT NULL DEFAULT 0,
                processed_count INTEGER NOT NULL DEFAULT 0,
                applied_count INTEGER NOT NULL DEFAULT 0,
                memory_ids_json TEXT NOT NULL DEFAULT '[]',
                authorized_external INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS re_curation_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                batch_index INTEGER NOT NULL,
                memory_id TEXT NOT NULL,
                prev_summary TEXT NOT NULL,
                prev_verbatim_quote TEXT NOT NULL,
                prev_keywords_json TEXT NOT NULL DEFAULT '[]',
                prev_category TEXT NOT NULL DEFAULT '',
                prev_importance REAL,
                prev_confidence REAL,
                prev_entities_json TEXT NOT NULL DEFAULT '[]',
                prev_curation_status TEXT NOT NULL DEFAULT 'pending_semantic',
                prev_vector_json TEXT,
                prev_vector_model TEXT,
                prev_status TEXT NOT NULL DEFAULT 'active',
                prev_supersedes_id TEXT,
                created_at TEXT NOT NULL,
                rolled_back_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_recur_snap_job ON re_curation_snapshots(job_id, batch_index);
            CREATE TABLE IF NOT EXISTS agent_groups (
                group_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                workspace_dir TEXT NOT NULL DEFAULT '',
                space_id TEXT NOT NULL DEFAULT 'personal',
                access_mode TEXT NOT NULL DEFAULT 'workspace_write',
                max_rounds INTEGER NOT NULL DEFAULT 3,
                auto_save_memory INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'idle',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS group_members (
                member_id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                agent_type TEXT NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'worker',
                specialty TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                session_title TEXT NOT NULL DEFAULT '',
                model_override TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES agent_groups(group_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_group_members_gid ON group_members(group_id, sort_order);
            CREATE TABLE IF NOT EXISTS group_messages (
                message_id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                run_id TEXT NOT NULL DEFAULT '',
                sender_type TEXT NOT NULL,
                member_id TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL,
                agent_type TEXT NOT NULL DEFAULT '',
                role_badge TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES agent_groups(group_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_group_messages_gid ON group_messages(group_id, created_at);
            CREATE TABLE IF NOT EXISTS group_tasks (
                task_id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                round_index INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL,
                instruction TEXT NOT NULL,
                assignee_member_id TEXT NOT NULL,
                assignee_name TEXT NOT NULL DEFAULT '',
                created_by_member_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                result_text TEXT NOT NULL DEFAULT '',
                error_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES agent_groups(group_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_group_tasks_gid ON group_tasks(group_id, created_at);
            CREATE TABLE IF NOT EXISTS group_schedules (
                schedule_id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                target_member_id TEXT NOT NULL DEFAULT '',
                schedule_type TEXT NOT NULL DEFAULT 'interval',
                daily_time TEXT NOT NULL DEFAULT '09:00',
                interval_minutes INTEGER NOT NULL DEFAULT 180,
                enabled INTEGER NOT NULL DEFAULT 1,
                advance_goals INTEGER NOT NULL DEFAULT 0,
                next_run_at TEXT NOT NULL DEFAULT '',
                last_run_at TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                run_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES agent_groups(group_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_group_schedules_gid ON group_schedules(group_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_group_schedules_due ON group_schedules(enabled, next_run_at);
            CREATE TABLE IF NOT EXISTS group_goals (
                goal_id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL,
                title TEXT NOT NULL,
                acceptance TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'todo',
                progress_note TEXT NOT NULL DEFAULT '',
                assignee_member_id TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (group_id) REFERENCES agent_groups(group_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_group_goals_gid ON group_goals(group_id, sort_order, created_at);
            CREATE TABLE IF NOT EXISTS experience_runs (
                run_id TEXT PRIMARY KEY,
                trigger_type TEXT NOT NULL DEFAULT 'manual',
                agent_type TEXT NOT NULL DEFAULT 'codex',
                model_override TEXT NOT NULL DEFAULT '',
                space_id TEXT NOT NULL DEFAULT 'personal',
                save_mode TEXT NOT NULL DEFAULT 'preview',
                status TEXT NOT NULL DEFAULT 'running',
                sources_json TEXT NOT NULL DEFAULT '[]',
                scanned_sessions INTEGER NOT NULL DEFAULT 0,
                scanned_messages INTEGER NOT NULL DEFAULT 0,
                draft_items_json TEXT NOT NULL DEFAULT '[]',
                saved_memory_ids_json TEXT NOT NULL DEFAULT '[]',
                summary_note TEXT NOT NULL DEFAULT '',
                error_text TEXT NOT NULL DEFAULT '',
                watermark_to TEXT NOT NULL DEFAULT '',
                elapsed_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_exp_runs_created ON experience_runs(created_at DESC);
            """
        )
        sched_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(group_schedules)")}
        if "advance_goals" not in sched_cols:
            self.conn.execute("ALTER TABLE group_schedules ADD COLUMN advance_goals INTEGER NOT NULL DEFAULT 0")
        mem_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(memories)")}
        additive_mem_cols = [
            ("owner_id", "TEXT NOT NULL DEFAULT 'local_user'"),
            ("span_start", "INTEGER NOT NULL DEFAULT 0"),
            ("span_end", "INTEGER NOT NULL DEFAULT 0"),
            ("vector_model", "TEXT"),
            ("deleted_at", "TEXT"),
            ("curation_json", "TEXT"),
            ("category", "TEXT NOT NULL DEFAULT ''"),
            ("importance", "REAL"),
            ("confidence", "REAL"),
            ("entities_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("curation_status", "TEXT NOT NULL DEFAULT 'pending_semantic'"),
            ("turn_key", "TEXT"),
            ("session_id", "TEXT"),
        ]
        for col_name, col_def in additive_mem_cols:
            if col_name not in mem_cols:
                self.conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mem_space_status ON memories(space_id, status, deleted_at)"
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_turn_key ON memories(space_id, turn_key, deleted_at)")
        if "source_file_path" not in {row["name"] for row in self.conn.execute("PRAGMA table_info(sessions)")}:
            self.conn.execute("ALTER TABLE sessions ADD COLUMN source_file_path TEXT")
        msg_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(messages)")}
        if "source_file_path" not in msg_cols:
            self.conn.execute("ALTER TABLE messages ADD COLUMN source_file_path TEXT")
        if "source_line_no" not in msg_cols:
            self.conn.execute("ALTER TABLE messages ADD COLUMN source_line_no INTEGER")
        cur_src_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(curation_sources)")}
        if "relation_type" not in cur_src_cols:
            self.conn.execute("ALTER TABLE curation_sources ADD COLUMN relation_type TEXT NOT NULL DEFAULT 'curation'")
        et_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(extraction_tasks)")}
        if "scope_epochs_json" not in et_cols:
            self.conn.execute("ALTER TABLE extraction_tasks ADD COLUMN scope_epochs_json TEXT NOT NULL DEFAULT '{}'")
        self.conn.commit()
        self._migrate_sessions_table_if_needed()
        self._migrate_messages_table_if_needed()
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_host_sid ON sessions(session_id, space_id, connection_id, deleted_at)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_turn_key ON messages(owner_id, space_id, connection_id, turn_key, deleted_at)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_event_lookup ON messages(owner_id, space_id, connection_id, session_id, source_channel, role, event_key, msg_version)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_operation_id ON messages(owner_id, space_id, connection_id, operation_id)")
        self.conn.commit()

    def _ensure_defaults(self) -> None:
        ts = now_iso()
        self.conn.execute(
            "INSERT OR IGNORE INTO spaces (space_id, name, kind, description, excluded, created_at) VALUES (?, ?, ?, ?, 0, ?)",
            ("personal", "个人", "personal", "个人日常偏好与私有记忆空间", ts),
        )
        defaults = {
            "autostart_enabled": False, "close_to_tray": True, "first_close_tip_shown": False,
            "global_shortcut": "Alt+Space", "global_shortcut_enabled": True, "theme": "system",
            "retention_days": 0, "bge_model_dir": "", "experimental_k3_enabled": False,
            "hot_retrieval_timeout_ms": 800, "paused_manual": False, "paused_until": None,
            "private_mode": False, "onboarding_completed": False, "active_db_mode": "main",
        }
        for k, v in defaults.items():
            self.conn.execute("INSERT OR IGNORE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)", (k, json.dumps(v, ensure_ascii=False), ts))
        self.conn.commit()

    def get_settings(self, *, deadline: Optional[float] = None) -> Dict[str, Any]:
        with _acquire_lock_budget(self._lock, deadline):
            out = {r["key"]: json.loads(r["value_json"]) for r in self.conn.execute("SELECT key, value_json FROM settings").fetchall()}
            pu = out.get("paused_until")
            if pu:
                try:
                    if datetime.fromisoformat(pu) <= datetime.now(TZ8):
                        if deadline is None:
                            self.update_settings({"paused_until": None})
                        out["paused_until"] = None
                except Exception:
                    pass
            out["is_paused"] = bool(out.get("paused_manual") or out.get("paused_until"))
            return out

    def _get_permission_epoch_locked(self) -> int:
        r = self.conn.execute("SELECT value_json FROM settings WHERE key = 'permission_epoch'").fetchone()
        if not r:
            return 0
        try:
            return int(json.loads(r["value_json"]))
        except Exception:
            return 0

    def get_permission_epoch(self) -> int:
        with self._lock:
            return self._get_permission_epoch_locked()

    def _bump_permission_epoch_locked(self) -> int:
        nxt = self._get_permission_epoch_locked() + 1
        self.conn.execute(
            "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES ('permission_epoch', ?, ?)",
            (json.dumps(nxt), now_iso()),
        )
        return nxt

    def _get_scope_epochs_locked(self, space_id: str, session_id: str, connection_id: str, role: str) -> Dict[str, int]:
        isid = internal_session_id("local_user", space_id, connection_id, session_id)
        keys = [
            f"space:{space_id}",
            f"session_scope:{isid}",
            f"conn:{connection_id}",
            f"conn_role:{connection_id}:{role}",
            f"conn_space:{connection_id}:{space_id}",
        ]
        ph = ",".join("?" for _ in keys)
        rows = self.conn.execute(
            f"SELECT scope_key, epoch FROM scope_permission_epochs WHERE scope_key IN ({ph})",
            tuple(keys),
        ).fetchall()
        found = {str(r[0]): int(r[1] or 0) for r in rows}
        return {k: found.get(k, 0) for k in keys}

    def _bump_scope_epoch_locked(self, scope_key: str) -> int:
        row = self.conn.execute(
            "SELECT epoch FROM scope_permission_epochs WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        nxt = (int(row[0]) if row else 0) + 1
        self.conn.execute(
            "INSERT OR REPLACE INTO scope_permission_epochs (scope_key, epoch, updated_at) VALUES (?, ?, ?)",
            (scope_key, nxt, now_iso()),
        )
        return nxt

    def _cancel_active_tasks_locked(
        self,
        reason: str,
        *,
        space_id: Optional[str] = None,
        session_id: Optional[str] = None,
        connection_id: Optional[str] = None,
        role: Optional[str] = None,
        message_ids: Optional[Sequence[str]] = None,
        scrub_payload: bool = True,
    ) -> int:
        clauses = ["status IN ('pending', 'retry_wait', 'leased')"]
        params: List[Any] = []
        if space_id is not None:
            clauses.append("space_id = ?")
            params.append(space_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if connection_id is not None:
            clauses.append("connection_id = ?")
            params.append(connection_id)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if message_ids is not None:
            mids = [str(m) for m in message_ids if m]
            if not mids:
                return 0
            ph = ",".join("?" for _ in mids)
            clauses.append(f"message_id IN ({ph})")
            params.extend(mids)
        ts = now_iso()
        set_payload = ", payload_json = '{}'" if scrub_payload else ""
        cur = self.conn.execute(
            f"UPDATE extraction_tasks SET status = 'cancelled', extract_required = 0, "
            f"lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
            f"last_error_code = ?, updated_at = ?{set_payload} "
            f"WHERE {' AND '.join(clauses)}",
            [reason, ts, *params],
        )
        return int(cur.rowcount or 0)

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        ts = now_iso()
        with self._lock:
            tc_before = self.conn.total_changes
            for k, v in patch.items():
                self.conn.execute("INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)", (k, json.dumps(v, ensure_ascii=False), ts))
            restrictive = bool(patch.get("private_mode")) or bool(patch.get("paused_manual")) or bool(patch.get("paused_until"))
            if restrictive:
                self._bump_permission_epoch_locked()
                self._cancel_active_tasks_locked("paused_or_private_mode")
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return self.get_settings()

    def set_pause(self, mode: str) -> Dict[str, Any]:
        if mode == "15m":
            return self.update_settings({"paused_until": (datetime.now(TZ8) + timedelta(minutes=15)).isoformat(timespec="seconds"), "paused_manual": False})
        if mode == "manual":
            return self.update_settings({"paused_manual": True, "paused_until": None})
        if mode == "private":
            return self.update_settings({"private_mode": True, "paused_manual": True, "paused_until": None})
        return self.update_settings({"paused_manual": False, "paused_until": None, "private_mode": False})

    def list_spaces(self, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        with _acquire_lock_budget(self._lock, deadline):
            return [dict(r) for r in self.conn.execute("SELECT * FROM spaces ORDER BY kind='personal' DESC, created_at ASC").fetchall()]

    def create_space(self, name: str, kind: str = "project", description: str = "", space_id: Optional[str] = None) -> Dict[str, Any]:
        sid = space_id or new_id("sp")
        with self._lock:
            self.conn.execute("INSERT OR IGNORE INTO spaces (space_id, name, kind, description, excluded, created_at) VALUES (?, ?, ?, ?, 0, ?)", (sid, name.strip(), kind, description.strip(), now_iso()))
            self.conn.commit()
            self.mark_memories_dirty()
            return dict(self.conn.execute("SELECT * FROM spaces WHERE space_id = ?", (sid,)).fetchone())

    def set_space_excluded(self, space_id: str, excluded: bool) -> None:
        with self._lock:
            self.conn.execute("UPDATE spaces SET excluded = ? WHERE space_id = ?", (1 if excluded else 0, space_id))
            if excluded:
                self._bump_scope_epoch_locked(f"space:{space_id}")
                self._cancel_active_tasks_locked("space_excluded", space_id=space_id)
            self.conn.commit()
            self.mark_memories_dirty()

    def upsert_connection(
        self, connection_id: str, agent_type: str, display_name: str,
        client_version: str = "unknown", status: str = "connected", authorized: bool = True,
        allowed_spaces: Sequence[str] = ("personal",), perms: Optional[Dict[str, bool]] = None,
        capabilities: Optional[Dict[str, str]] = None, config_backup_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        ts = now_iso()
        dp = {"allow_read": True, "save_user": True, "save_assistant": True, "auto_extract": True, "auto_inject": True}
        if perms:
            dp.update(perms)
        with self._lock:
            ex = self.conn.execute("SELECT created_at, last_handshake_at, last_auto_record_at, capabilities_json FROM connections WHERE connection_id = ?", (connection_id,)).fetchone()
            merged_caps = dict(capabilities or {"search_memory": "待测试", "explicit_save": "待测试", "auto_record_user": "待测试", "auto_record_assistant": "待测试", "auto_inject_context": "待测试"})
            if ex and ex["capabilities_json"]:
                try:
                    prev_caps = json.loads(ex["capabilities_json"])
                    for k, v in prev_caps.items():
                        if v == "已验证" and merged_caps.get(k) != "当前不支持":
                            merged_caps[k] = "已验证"
                except Exception:
                    pass
            if authorized:
                for k, v in list(merged_caps.items()):
                    if v == "需授权":
                        merged_caps[k] = "已授权"
            caps = merged_caps
            tc_before = self.conn.total_changes
            self.conn.execute(
                """
                INSERT OR REPLACE INTO connections (
                    connection_id, agent_type, display_name, client_version, status, authorized,
                    allowed_spaces_json, perms_json, capabilities_json, config_backup_path,
                    last_handshake_at, last_auto_record_at, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    connection_id, agent_type, display_name, client_version, status, 1 if authorized else 0,
                    json.dumps(list(dict.fromkeys(allowed_spaces)), ensure_ascii=False),
                    json.dumps(dp, ensure_ascii=False), json.dumps(caps, ensure_ascii=False),
                    config_backup_path, ex["last_handshake_at"] if ex else None,
                    ex["last_auto_record_at"] if ex else None, ex["created_at"] if ex else ts, ts,
                ),
            )
            if (not authorized) or status in ("paused", "disconnected"):
                self._bump_scope_epoch_locked(f"conn:{connection_id}")
                self._cancel_active_tasks_locked("connection_not_authorized_or_paused", connection_id=connection_id)
            else:
                if not dp.get("save_user", True):
                    self._bump_scope_epoch_locked(f"conn_role:{connection_id}:user")
                    self._cancel_active_tasks_locked("save_user_disabled", connection_id=connection_id, role="user")
                if not dp.get("save_assistant", True):
                    self._bump_scope_epoch_locked(f"conn_role:{connection_id}:assistant")
                    self._cancel_active_tasks_locked("save_assistant_disabled", connection_id=connection_id, role="assistant")
                if not dp.get("auto_extract", True):
                    self._bump_scope_epoch_locked(f"conn:{connection_id}")
                    self.conn.execute(
                        "UPDATE extraction_tasks SET status = 'cancelled', extract_required = 0, "
                        "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                        "last_error_code = 'auto_extract_disabled', payload_json = '{}', updated_at = ? "
                        "WHERE connection_id = ? AND source_channel != 'mcp' AND status IN ('pending', 'retry_wait', 'leased')",
                        (ts, connection_id),
                    )
                allowed_set = set(allowed_spaces)
                if allowed_set:
                    ph = ",".join("?" for _ in allowed_set)
                    revoked_sp = [
                        str(r[0]) for r in self.conn.execute(
                            f"SELECT DISTINCT space_id FROM extraction_tasks WHERE connection_id = ? AND space_id NOT IN ({ph}) AND status IN ('pending', 'retry_wait', 'leased')",
                            [connection_id, *allowed_set],
                        ).fetchall()
                    ]
                    for rsp in revoked_sp:
                        self._bump_scope_epoch_locked(f"conn_space:{connection_id}:{rsp}")
                    self.conn.execute(
                        f"UPDATE extraction_tasks SET status = 'cancelled', extract_required = 0, "
                        f"lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                        f"last_error_code = 'space_not_authorized_for_connection', payload_json = '{{}}', updated_at = ? "
                        f"WHERE connection_id = ? AND space_id NOT IN ({ph}) AND status IN ('pending', 'retry_wait', 'leased')",
                        [ts, connection_id, *allowed_set],
                    )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return self.get_connection(connection_id)  # type: ignore

    def get_connection(self, connection_id: str, *, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
        with _acquire_lock_budget(self._lock, deadline):
            r = self.conn.execute("SELECT * FROM connections WHERE connection_id = ?", (connection_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["authorized"] = bool(d["authorized"])
            d["allowed_spaces"] = json.loads(d.pop("allowed_spaces_json"))
            d["perms"] = json.loads(d.pop("perms_json"))
            d["capabilities"] = json.loads(d.pop("capabilities_json"))
            return d

    def list_connections(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [c for r in self.conn.execute("SELECT connection_id FROM connections ORDER BY created_at ASC").fetchall() if (c := self.get_connection(r["connection_id"]))]

    def _handshake_connection_once_locked(
        self,
        connection_id: str,
        deadline: Optional[float],
    ) -> Tuple[str, Dict[str, Any]]:
        """Read connection, validate auth/pause/disconnect, and update last_handshake_at while self._lock is held.

        Returns (outcome, payload):
          - ("done", {"ok": True/False, "http_status": 200/403, ...})
          - ("sqlite_busy", {})
          - ("timeout", {})
        """
        if not connection_id:
            return ("done", {"ok": False, "http_status": 403, "reason": "unauthorized_connection"})
        if deadline is not None and time.perf_counter() >= deadline:
            return ("timeout", {})

        def _db_error() -> Tuple[str, Dict[str, Any]]:
            return ("done", {
                "ok": False,
                "http_status": 500,
                "status": "handshake_db_error",
                "reason": "handshake_db_error",
                "retryable": False,
            })

        def _fetch_conn_locked() -> Optional[Dict[str, Any]]:
            r = self.conn.execute("SELECT * FROM connections WHERE connection_id = ?", (connection_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["authorized"] = bool(d["authorized"])
            d["allowed_spaces"] = json.loads(d.pop("allowed_spaces_json"))
            d["perms"] = json.loads(d.pop("perms_json"))
            d["capabilities"] = json.loads(d.pop("capabilities_json"))
            return d

        try:
            conn = _fetch_conn_locked()
        except sqlite3.OperationalError as exc:
            if _is_sqlite_busy_error(exc):
                return ("sqlite_busy", {}) if deadline is not None else ("timeout", {})
            return _db_error()

        if not conn or not conn["authorized"]:
            return ("done", {"ok": False, "http_status": 403, "reason": "unauthorized_connection"})
        if conn["status"] == "paused":
            return ("done", {"ok": False, "http_status": 403, "reason": "connection_paused", "status": "paused"})
        if conn["status"] == "disconnected":
            return ("done", {"ok": False, "http_status": 403, "reason": "connection_disconnected", "status": "disconnected"})

        if self.conn.in_transaction:
            return ("timeout", {})
        if deadline is not None and time.perf_counter() >= deadline:
            return ("timeout", {})

        started_tx = False
        if deadline is None:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            except sqlite3.OperationalError as exc:
                if self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                if _is_sqlite_busy_error(exc):
                    return ("timeout", {})
                return _db_error()
        else:
            prev_busy: Optional[int] = None
            try:
                prev_busy = int(self.conn.execute("PRAGMA busy_timeout").fetchone()[0])
                self.conn.execute("PRAGMA busy_timeout = 0")
                self.conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            except sqlite3.OperationalError as exc:
                if self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                if _is_sqlite_busy_error(exc):
                    return ("sqlite_busy", {})
                return _db_error()
            finally:
                if prev_busy is not None:
                    try:
                        self.conn.execute(f"PRAGMA busy_timeout = {prev_busy}")
                    except Exception:
                        pass

        try:
            if deadline is not None and time.perf_counter() >= deadline:
                self.conn.rollback()
                started_tx = False
                return ("timeout", {})

            live = _fetch_conn_locked()
            if not live or not live["authorized"]:
                self.conn.rollback()
                started_tx = False
                return ("done", {"ok": False, "http_status": 403, "reason": "unauthorized_connection"})
            if live["status"] == "paused":
                self.conn.rollback()
                started_tx = False
                return ("done", {"ok": False, "http_status": 403, "reason": "connection_paused", "status": "paused"})
            if live["status"] == "disconnected":
                self.conn.rollback()
                started_tx = False
                return ("done", {"ok": False, "http_status": 403, "reason": "connection_disconnected", "status": "disconnected"})

            ts = now_iso()
            caps = dict(live["capabilities"])
            for k in ("search_memory", "explicit_save"):
                if caps.get(k) == "待测试":
                    caps[k] = "已验证"
            tc_before = self.conn.total_changes
            self.conn.execute(
                "UPDATE connections SET last_handshake_at = ?, capabilities_json = ?, updated_at = ? WHERE connection_id = ?",
                (ts, json.dumps(caps, ensure_ascii=False), ts, connection_id),
            )
            self.conn.commit()
            started_tx = False
            self._note_non_memory_commit(tc_before)
            return ("done", {
                "ok": True,
                "http_status": 200,
                "connection_id": connection_id,
                "allowed_spaces": live["allowed_spaces"],
                "perms": live["perms"],
            })
        except sqlite3.OperationalError as exc:
            if started_tx and self.conn.in_transaction:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            if _is_sqlite_busy_error(exc):
                return ("sqlite_busy", {}) if deadline is not None else ("timeout", {})
            return _db_error()
        except Exception:
            if started_tx and self.conn.in_transaction:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            raise

    def handshake_connection(self, connection_id: str, *, deadline: Optional[float] = None) -> Dict[str, Any]:
        """Atomically read connection, enforce auth/pause/disconnect, and update last_handshake_at
        under a single absolute deadline without double lock waiting."""
        while True:
            if deadline is not None and time.perf_counter() >= deadline:
                raise LockBudgetExceeded("handshake_budget_exceeded")
            with _acquire_lock_budget(self._lock, deadline):
                outcome, payload = self._handshake_connection_once_locked(connection_id, deadline)
            if outcome == "done":
                return payload
            if outcome == "timeout":
                raise LockBudgetExceeded("handshake_budget_exceeded")
            rem = (deadline - time.perf_counter()) if deadline is not None else 0.0
            if rem <= 0.0:
                raise LockBudgetExceeded("handshake_sqlite_busy_timeout")
            time.sleep(min(0.015, rem))

    def mark_connection_handshake(self, connection_id: str) -> None:
        ts = now_iso()
        with self._lock:
            c = self.get_connection(connection_id)
            if not c or not c["authorized"] or c["status"] in ("paused", "disconnected"):
                return
            caps = c["capabilities"]
            for k in ("search_memory", "explicit_save"):
                if caps.get(k) == "待测试":
                    caps[k] = "已验证"
            tc_before = self.conn.total_changes
            self.conn.execute(
                "UPDATE connections SET last_handshake_at = ?, capabilities_json = ?, updated_at = ? WHERE connection_id = ?",
                (ts, json.dumps(caps, ensure_ascii=False), ts, connection_id),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

    def mark_connection_auto_recorded(self, connection_id: str, role: str) -> None:
        ts = now_iso()
        with self._lock:
            c = self.get_connection(connection_id)
            if not c:
                return
            caps = c["capabilities"]
            if role == "user":
                caps["auto_record_user"] = "已验证"
            elif role == "assistant":
                caps["auto_record_assistant"] = "已验证"
            tc_before = self.conn.total_changes
            self.conn.execute("UPDATE connections SET last_auto_record_at = ?, capabilities_json = ?, updated_at = ? WHERE connection_id = ?", (ts, json.dumps(caps, ensure_ascii=False), ts, connection_id))
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

    def set_connection_status(self, connection_id: str, status: str, authorized: Optional[bool] = None) -> None:
        ts = now_iso()
        with self._lock:
            tc_before = self.conn.total_changes
            if authorized is None:
                self.conn.execute("UPDATE connections SET status = ?, updated_at = ? WHERE connection_id = ?", (status, ts, connection_id))
            else:
                self.conn.execute("UPDATE connections SET status = ?, authorized = ?, updated_at = ? WHERE connection_id = ?", (status, 1 if authorized else 0, ts, connection_id))
            if authorized is False or status in ("paused", "disconnected"):
                self._bump_scope_epoch_locked(f"conn:{connection_id}")
                self._cancel_active_tasks_locked("connection_not_authorized_or_paused", connection_id=connection_id)
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

    def resolve_session_scope(
        self,
        session_ref: str,
        *,
        space_id: Optional[str] = None,
        connection_id: Optional[str] = None,
        include_deleted: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], List[Dict[str, Any]]]:
        """Resolve an internal_session_id or host session_id unambiguously.

        Returns (row_dict, error_code, candidates). Never silently guesses when
        multiple spaces/connections share the same host session_id.
        """
        ref = str(session_ref or "").strip()
        if not ref:
            return (None, "session_not_found", [])
        with self._lock:
            by_internal = self.conn.execute(
                "SELECT * FROM sessions WHERE internal_session_id = ?"
                + ("" if include_deleted else " AND deleted_at IS NULL"),
                (ref,),
            ).fetchone()
            if by_internal is not None:
                d = dict(by_internal)
                if space_id and str(d["space_id"]) != str(space_id):
                    return (None, "session_scope_mismatch", [d])
                if connection_id and str(d["connection_id"]) != str(connection_id):
                    return (None, "session_scope_mismatch", [d])
                return (d, None, [d])

            clauses = ["owner_id = 'local_user'", "session_id = ?"]
            params: List[Any] = [ref]
            if not include_deleted:
                clauses.append("deleted_at IS NULL")
            if space_id:
                clauses.append("space_id = ?")
                params.append(space_id)
            if connection_id:
                clauses.append("connection_id = ?")
                params.append(connection_id)
            rows = [dict(r) for r in self.conn.execute(
                f"SELECT * FROM sessions WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC",
                tuple(params),
            ).fetchall()]
            if not rows:
                return (None, "session_not_found", [])
            if len(rows) > 1:
                return (None, "session_ambiguous", rows)
            return (rows[0], None, rows)

    def upsert_session(self, session_id: str, connection_id: str, agent_type: str, space_id: str, title: str = "", source_file_path: Optional[str] = None) -> Dict[str, Any]:
        ts = now_iso()
        isid = internal_session_id("local_user", space_id, connection_id, session_id)
        with self._lock:
            ex = self.conn.execute("SELECT * FROM sessions WHERE internal_session_id = ?", (isid,)).fetchone()
            tc_before = self.conn.total_changes
            if ex:
                if source_file_path and not ex["source_file_path"]:
                    self.conn.execute("UPDATE sessions SET updated_at = ?, source_file_path = ? WHERE internal_session_id = ?", (ts, source_file_path, isid))
                else:
                    self.conn.execute("UPDATE sessions SET updated_at = ? WHERE internal_session_id = ?", (ts, isid))
                self.conn.commit()
                self._note_non_memory_commit(tc_before)
                return dict(self.conn.execute("SELECT * FROM sessions WHERE internal_session_id = ?", (isid,)).fetchone())
            self.conn.execute(
                "INSERT INTO sessions (internal_session_id, owner_id, session_id, connection_id, agent_type, space_id, title, excluded, source_file_path, created_at, updated_at) "
                "VALUES (?, 'local_user', ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (isid, session_id, connection_id, agent_type, space_id, title or f"{agent_type} 会话", source_file_path, ts, ts),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return dict(self.conn.execute("SELECT * FROM sessions WHERE internal_session_id = ?", (isid,)).fetchone())

    def set_session_excluded(
        self,
        session_id: str,
        excluded: bool,
        *,
        space_id: Optional[str] = None,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            row, err, cands = self.resolve_session_scope(session_id, space_id=space_id, connection_id=connection_id, include_deleted=False)
            if err == "session_ambiguous":
                return {"ok": False, "error": "session_ambiguous", "candidates": cands}
            if err == "session_scope_mismatch":
                return {"ok": False, "error": "session_scope_mismatch"}
            if row is None:
                # Legacy fallback: no session row yet
                return {"ok": False, "error": "session_not_found"}
            isid = str(row["internal_session_id"])
            sp = str(row["space_id"])
            cid = str(row["connection_id"])
            hs = str(row["session_id"])
            tc_before = self.conn.total_changes
            self.conn.execute("UPDATE sessions SET excluded = ? WHERE internal_session_id = ?", (1 if excluded else 0, isid))
            if excluded:
                self._bump_scope_epoch_locked(f"session_scope:{isid}")
                self._cancel_active_tasks_locked("session_excluded", space_id=sp, session_id=hs, connection_id=cid)
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return {"ok": True, "internal_session_id": isid, "session_id": hs, "space_id": sp, "connection_id": cid, "excluded": bool(excluded)}

    def list_sessions(self, space_id: Optional[str] = None, agent_type: Optional[str] = None, search: str = "") -> List[Dict[str, Any]]:
        with self._lock:
            sql, params = "SELECT * FROM sessions WHERE deleted_at IS NULL", []
            if space_id:
                sql += " AND space_id = ?"
                params.append(space_id)
            if agent_type:
                sql += " AND agent_type = ?"
                params.append(agent_type)
            rows = [dict(r) for r in self.conn.execute(sql + " ORDER BY updated_at DESC", params).fetchall()]
            out = []
            for s in rows:
                msgs = self.get_session_messages(s["session_id"], space_id=s["space_id"], connection_id=s["connection_id"])
                if search and not any(search.lower() in m["text"].lower() for m in msgs) and search.lower() not in s["title"].lower():
                    continue
                s["message_count"] = len(msgs)
                s["preview"] = msgs[-1]["text"][:80] if msgs else ""
                out.append(s)
            return out

    def get_session_messages(
        self,
        session_id: str,
        *,
        space_id: Optional[str] = None,
        connection_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            row, err, _cands = self.resolve_session_scope(session_id, space_id=space_id, connection_id=connection_id, include_deleted=True)
            if err == "session_scope_mismatch":
                return []
            if err == "session_ambiguous":
                # HTTP API rejects ambiguous unscoped reads with 409 before calling here;
                # direct DB callers without scope keep backward-compatible host-session lookup.
                if space_id is not None or connection_id is not None:
                    return []
                eff_sid = str(session_id)
                eff_sp = space_id
                eff_cid = connection_id
            else:
                eff_sid = str(row["session_id"]) if row is not None else str(session_id)
                eff_sp = str(row["space_id"]) if row is not None else space_id
                eff_cid = str(row["connection_id"]) if row is not None else connection_id
            clauses = ["owner_id = 'local_user'", "session_id = ?", "deleted_at IS NULL"]
            params: List[Any] = [eff_sid]
            if eff_sp:
                clauses.append("space_id = ?")
                params.append(eff_sp)
            if eff_cid:
                clauses.append("connection_id = ?")
                params.append(eff_cid)
            rows = self.conn.execute(
                f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY recorded_at ASC, rowid ASC",
                tuple(params),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["redacted_types"] = json.loads(d.pop("redacted_types_json"))
                out.append(d)
            return out

    def insert_message_idempotent(
        self, connection_id: str, agent_type: str, session_id: str, space_id: str,
        turn_key: str, role: str, text: str, msg_version: int = 1,
        source_channel: str = "hook", recorded_at: Optional[str] = None,
        source_file_path: Optional[str] = None, source_line_no: Optional[int] = None,
        turn_key_source: str = "explicit",
        event_key: Optional[str] = None,
        event_key_source: Optional[str] = None,
        operation_id: Optional[str] = None,
        weak_identity: bool = False,
        task_spec: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], bool, Optional[str]]:
        raw_tk = "" if (turn_key is None or isinstance(turn_key, bool)) else str(turn_key).strip()
        raw_ek = "" if (event_key is None or isinstance(event_key, bool)) else str(event_key).strip()
        raw_op = "" if (operation_id is None or isinstance(operation_id, bool)) else str(operation_id).strip()
        use_context_chain = (
            (turn_key_source == "context_chain" and not raw_ek and not raw_op)
            or (not raw_tk and not raw_ek and not raw_op)
        )

        def _row_to_msg(r: sqlite3.Row) -> Dict[str, Any]:
            d = dict(r)
            d["redacted_types"] = json.loads(d.pop("redacted_types_json"))
            d["identity_conflict"] = bool(d.get("identity_conflict", 0))
            d["weak_identity"] = bool(d.get("weak_identity", 0))
            return d

        with self._lock:
            redacted_text, red_types = redact_sensitive_text(text)
            c_hash = compute_content_hash(redacted_text)
            ts = recorded_at or now_iso()
            manage_tx = not self.conn.in_transaction
            started_tx = False
            if manage_tx:
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    started_tx = True
                except sqlite3.OperationalError:
                    return (None, False, "db_busy")

            def _rollback_if_started() -> None:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass

            try:
                # Privacy / pause / exclusion checks inside the same transaction
                st_rows = {
                    str(r["key"]): json.loads(r["value_json"])
                    for r in self.conn.execute(
                        "SELECT key, value_json FROM settings WHERE key IN ('private_mode', 'paused_manual', 'paused_until', 'permission_epoch')"
                    ).fetchall()
                }
                pu = st_rows.get("paused_until")
                paused_until_active = False
                if pu:
                    try:
                        paused_until_active = datetime.fromisoformat(pu) > datetime.now(TZ8)
                    except Exception:
                        paused_until_active = False
                if st_rows.get("private_mode") or st_rows.get("paused_manual") or paused_until_active:
                    _rollback_if_started()
                    return (None, False, "paused_or_private_mode")
                sp_row = self.conn.execute("SELECT excluded FROM spaces WHERE space_id = ?", (space_id,)).fetchone()
                if sp_row and sp_row["excluded"]:
                    _rollback_if_started()
                    return (None, False, "space_excluded")
                isid = internal_session_id("local_user", space_id, connection_id, session_id)
                sess_row = self.conn.execute("SELECT excluded, deleted_at, source_file_path FROM sessions WHERE internal_session_id = ?", (isid,)).fetchone()
                if sess_row and (sess_row["excluded"] or sess_row["deleted_at"] is not None):
                    _rollback_if_started()
                    return (None, False, "session_excluded_or_deleted")

                perm_epoch = int(st_rows.get("permission_epoch", 0) or 0)
                scope_epochs = self._get_scope_epochs_locked(space_id, session_id, connection_id, role)
                dup: Optional[sqlite3.Row] = None
                eff_turn_key = raw_tk
                eff_event_key = raw_ek
                eff_event_src = (event_key_source or "").strip()
                eff_weak = bool(weak_identity)

                if use_context_chain:
                    last_any = self.conn.execute(
                        "SELECT * FROM messages WHERE owner_id = 'local_user' AND space_id = ? AND connection_id = ? AND session_id = ? ORDER BY rowid DESC LIMIT 1",
                        (space_id, connection_id, session_id),
                    ).fetchone()
                    if (
                        last_any is not None
                        and last_any["deleted_at"] is None
                        and str(last_any["turn_key"] or "").startswith("ctx_")
                        and str(last_any["role"]) == str(role)
                        and str(last_any["source_channel"]) == str(source_channel)
                        and int(last_any["msg_version"]) == int(msg_version)
                        and str(last_any["content_hash"] or "") == c_hash
                    ):
                        dup = last_any
                    else:
                        prev_anchor = str(last_any["message_id"]) if last_any is not None else "START"
                        chain_payload = f"{space_id}\x1f{connection_id}\x1f{session_id}\x1f{source_channel}\x1f{prev_anchor}\x1f{role}\x1f{msg_version}\x1f{c_hash}"
                        eff_turn_key = "ctx_" + hashlib.sha256(chain_payload.encode("utf-8")).hexdigest()[:20]
                        eff_event_key = eff_turn_key
                        eff_event_src = "context_chain"
                        eff_weak = True
                else:
                    if raw_op and not eff_event_key:
                        eff_event_key = f"op_{raw_op}"
                        eff_event_src = "operation_id"
                    elif not eff_event_key:
                        if turn_key_source == "explicit" and raw_tk:
                            eff_event_key = f"tk_exp_{raw_tk}"
                            eff_event_src = "turn_fallback"
                        else:
                            eff_event_key = raw_tk
                            eff_event_src = eff_event_src or turn_key_source or "legacy"
                    if not eff_turn_key:
                        eff_turn_key = eff_event_key
                    if not eff_event_src:
                        eff_event_src = "explicit" if raw_ek else (turn_key_source or "legacy")
                    if eff_event_src in ("turn_fallback", "content_hash_fallback", "context_chain"):
                        eff_weak = True

                    dup = self.conn.execute(
                        "SELECT * FROM messages WHERE owner_id = 'local_user' AND space_id = ? AND connection_id = ? "
                        "AND session_id = ? AND source_channel = ? AND role = ? AND event_key = ? "
                        "AND msg_version = ? AND content_hash = ?",
                        (space_id, connection_id, session_id, source_channel, role, eff_event_key, msg_version, c_hash),
                    ).fetchone()
                    # P0-1: Legacy pre-2C reconciliation across BOTH turn_fallback AND event_id callers!
                    # Pre-2C DBs only stored turn_key and wiped text on delete, so content_hash alone
                    # cannot match deleted legacy rows or active legacy rows replayed with an eventId.
                    if dup is None and raw_tk:
                        leg_row = self.conn.execute(
                            "SELECT * FROM messages WHERE owner_id = 'local_user' AND space_id = ? AND connection_id = ? "
                            "AND session_id = ? AND source_channel = ? AND role = ? AND turn_key = ? "
                            "AND msg_version = ? AND event_key_source = 'legacy' "
                            "ORDER BY (tombstoned_no_regen = 1 OR deleted_at IS NOT NULL) DESC, rowid DESC LIMIT 1",
                            (space_id, connection_id, session_id, source_channel, role, raw_tk, msg_version),
                        ).fetchone()
                        if leg_row is not None:
                            if bool(leg_row["tombstoned_no_regen"]) or leg_row["deleted_at"] is not None:
                                _rollback_if_started()
                                return (_row_to_msg(leg_row), False, "legacy_deleted_turn_blocked")
                            if str(leg_row["content_hash"] or "") == c_hash:
                                dup = leg_row
                    if dup is None and turn_key_source == "transcript_anchor" and (
                        eff_turn_key.startswith(("trp0_", "trp1_", "trf1_", "trt_"))
                    ):
                        last_any = self.conn.execute(
                            "SELECT * FROM messages WHERE owner_id = 'local_user' AND space_id = ? AND connection_id = ? AND session_id = ? ORDER BY rowid DESC LIMIT 1",
                            (space_id, connection_id, session_id),
                        ).fetchone()
                        if last_any is not None and last_any["deleted_at"] is None:
                            last_tk = str(last_any["turn_key"] or "")
                            valid_transition = (
                                (eff_turn_key.startswith(("trp0_", "trp1_", "trf1_")) and last_tk.startswith("ctx_"))
                                or (eff_turn_key.startswith("trt_") and (last_tk.startswith("trf_") or last_tk.startswith("trf1_")))
                            )
                            if (
                                valid_transition
                                and str(last_any["role"]) == str(role)
                                and str(last_any["source_channel"]) == str(source_channel)
                                and int(last_any["msg_version"]) == int(msg_version)
                                and str(last_any["content_hash"] or "") == c_hash
                            ):
                                dup = last_any

                if dup is not None:
                    if source_file_path and not dup["source_file_path"]:
                        tc_before = self.conn.total_changes
                        self.conn.execute(
                            "UPDATE messages SET source_file_path = ?, source_line_no = COALESCE(source_line_no, ?) WHERE message_id = ?",
                            (source_file_path, source_line_no, dup["message_id"]),
                        )
                        dup = self.conn.execute("SELECT * FROM messages WHERE message_id = ?", (dup["message_id"],)).fetchone()
                        if manage_tx:
                            self.conn.commit()
                            started_tx = False
                            self._note_non_memory_commit(tc_before)
                    else:
                        _rollback_if_started()
                    return (_row_to_msg(dup), False, "idempotent_duplicate")

                # Detect identity conflict: same scope + event_key + msg_version but DIFFERENT content_hash
                same_ek_other = self.conn.execute(
                    "SELECT message_id FROM messages WHERE owner_id = 'local_user' AND space_id = ? AND connection_id = ? "
                    "AND session_id = ? AND source_channel = ? AND role = ? AND event_key = ? "
                    "AND msg_version = ? AND content_hash != ? LIMIT 1",
                    (space_id, connection_id, session_id, source_channel, role, eff_event_key, msg_version, c_hash),
                ).fetchone()
                is_id_conflict = same_ek_other is not None

                # Inline session upsert so BEGIN IMMEDIATE stays single-commit and atomic
                tc_before = self.conn.total_changes
                if sess_row is not None:
                    if source_file_path and not sess_row["source_file_path"]:
                        self.conn.execute("UPDATE sessions SET updated_at = ?, source_file_path = ? WHERE internal_session_id = ?", (ts, source_file_path, isid))
                    else:
                        self.conn.execute("UPDATE sessions SET updated_at = ? WHERE internal_session_id = ?", (ts, isid))
                else:
                    title = redacted_text[:28] if role == "user" else ""
                    self.conn.execute(
                        "INSERT INTO sessions (internal_session_id, owner_id, session_id, connection_id, agent_type, space_id, title, excluded, source_file_path, created_at, updated_at) "
                        "VALUES (?, 'local_user', ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                        (isid, session_id, connection_id, agent_type, space_id, title or f"{agent_type} 会话", source_file_path, ts, ts),
                    )
                mid = new_id("msg")
                try:
                    self.conn.execute(
                        """
                        INSERT INTO messages (
                            message_id, owner_id, connection_id, session_id, space_id, turn_key,
                            event_key, event_key_source, content_hash, operation_id,
                            identity_conflict, weak_identity, role, msg_version, text,
                            redacted_types_json, source_channel, recorded_at,
                            source_file_path, source_line_no, tombstoned_no_regen, deleted_at
                        ) VALUES (?, 'local_user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)
                        """,
                        (
                            mid, connection_id, session_id, space_id, eff_turn_key,
                            eff_event_key, eff_event_src, c_hash, raw_op or None,
                            1 if is_id_conflict else 0, 1 if eff_weak else 0,
                            role, msg_version, redacted_text,
                            json.dumps(red_types, ensure_ascii=False), source_channel, ts,
                            source_file_path, source_line_no,
                        ),
                    )
                except sqlite3.IntegrityError:
                    _rollback_if_started()
                    existing = self.conn.execute(
                        "SELECT * FROM messages WHERE owner_id = 'local_user' AND space_id = ? AND connection_id = ? "
                        "AND session_id = ? AND source_channel = ? AND role = ? AND event_key = ? "
                        "AND msg_version = ? AND content_hash = ?",
                        (space_id, connection_id, session_id, source_channel, role, eff_event_key, msg_version, c_hash),
                    ).fetchone()
                    if existing is not None:
                        return (_row_to_msg(existing), False, "idempotent_duplicate")
                    raise
                if is_id_conflict:
                    self.conn.execute(
                        "UPDATE messages SET identity_conflict = 1 WHERE owner_id = 'local_user' "
                        "AND space_id = ? AND connection_id = ? AND session_id = ? AND source_channel = ? "
                        "AND role = ? AND event_key = ? AND msg_version = ?",
                        (space_id, connection_id, session_id, source_channel, role, eff_event_key, msg_version),
                    )
                if task_spec is not None:
                    ext_req = 1 if task_spec.get("extract_required", True) else 0
                    init_status = "pending" if ext_req else "skipped"
                    t_payload = task_spec.get("payload") or {}
                    self.conn.execute(
                        """
                        INSERT OR IGNORE INTO extraction_tasks (
                            message_id, owner_id, connection_id, agent_type, session_id, space_id,
                            turn_key, role, source_channel, msg_version, extract_required,
                            payload_json, status, attempt_count, max_attempts, next_retry_at,
                            lease_owner, lease_until, permission_epoch, scope_epochs_json,
                            result_memory_id, result_action, last_error_code, created_at, updated_at
                        ) VALUES (?, 'local_user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, NULL, NULL, ?, ?, NULL, NULL, ?, ?, ?)
                        """,
                        (
                            mid, connection_id, agent_type, session_id, space_id,
                            eff_turn_key, role, source_channel, msg_version, ext_req,
                            json.dumps(t_payload, ensure_ascii=False),
                            init_status, int(task_spec.get("max_attempts", 5)),
                            perm_epoch, json.dumps(scope_epochs, ensure_ascii=False),
                            task_spec.get("skip_reason") if not ext_req else None,
                            ts, ts,
                        ),
                    )
                if manage_tx:
                    self.conn.commit()
                    started_tx = False
                    self._note_non_memory_commit(tc_before)
                row = self.conn.execute("SELECT * FROM messages WHERE message_id = ?", (mid,)).fetchone()
                return (_row_to_msg(row), True, None)
            except Exception:
                _rollback_if_started()
                raise

    def get_message_source_and_context(self, message_id: str, window: int = 2) -> Dict[str, Any]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM messages WHERE message_id = ? AND deleted_at IS NULL", (message_id,)).fetchone()
            if not row:
                return {}
            sp_val = str(row["space_id"])
            cid_val = str(row["connection_id"])
            sid_val = str(row["session_id"])
            isid = internal_session_id(str(row["owner_id"] or "local_user"), sp_val, cid_val, sid_val)
            sess = self.conn.execute("SELECT source_file_path FROM sessions WHERE internal_session_id = ?", (isid,)).fetchone()
            src_path = row["source_file_path"] or (sess["source_file_path"] if sess else None)
            msgs = self.get_session_messages(sid_val, space_id=sp_val, connection_id=cid_val)
            idx = next((i for i, m in enumerate(msgs) if m["message_id"] == message_id), -1)
            ctx = []
            if idx >= 0 and window > 0:
                lo = max(0, idx - window)
                hi = min(len(msgs), idx + window + 1)
                ctx = [
                    {
                        "message_id": m["message_id"],
                        "role": m["role"],
                        "recorded_at": m["recorded_at"],
                        "text": m["text"],
                        "is_target": m["message_id"] == message_id,
                    }
                    for m in msgs[lo:hi]
                ]
            return {
                "internal_session_id": isid,
                "session_id": sid_val,
                "space_id": sp_val,
                "connection_id": cid_val,
                "source_file_path": src_path,
                "source_line_no": row["source_line_no"],
                "session_context": ctx,
            }

    def create_memory(
        self, space_id: str, summary: str, verbatim_quote: str,
        source_agent: str = "manual", speaker: str = "user", kind: str = "fact", modality: str = "actual",
        source_message_id: Optional[str] = None, span_start: int = 0, span_end: Optional[int] = None,
        keywords: Optional[Sequence[str]] = None, recorded_at: Optional[str] = None,
        effective_at: Optional[str] = None, supersedes_id: Optional[str] = None,
        status: str = "active", pinned: bool = False,
        vector: Optional[List[float]] = None, vector_model: Optional[str] = None,
        curation: Optional[Dict[str, Any]] = None, commit: bool = True,
        category: str = "", importance: Optional[float] = None,
        confidence: Optional[float] = None, entities: Optional[Sequence[str]] = None,
        curation_status: str = "pending_semantic",
        turn_key: Optional[str] = None, session_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            if source_message_id:
                mrow = self.conn.execute("SELECT tombstoned_no_regen, deleted_at FROM messages WHERE message_id = ?", (source_message_id,)).fetchone()
                if mrow and (mrow["tombstoned_no_regen"] or mrow["deleted_at"] is not None):
                    return None
            red_sum, _ = redact_sensitive_text(summary)
            red_quote, _ = redact_sensitive_text(verbatim_quote)
            ts = recorded_at or now_iso()
            eff = effective_at or ts
            mid = new_id("mem")
            s_end = span_end if span_end is not None else len(red_quote)
            eff_curation_status = curation_status
            if curation and eff_curation_status == "pending_semantic":
                eff_curation_status = "llm_curated"
            elif source_agent in ("manual", "user_revision") and eff_curation_status == "pending_semantic":
                eff_curation_status = "user_confirmed"
            tc_before = self.conn.total_changes
            if supersedes_id:
                self.conn.execute("UPDATE memories SET valid_to = ?, status = 'superseded' WHERE memory_id = ? AND deleted_at IS NULL", (eff, supersedes_id))
            self.conn.execute(
                """
                INSERT INTO memories (
                    memory_id, owner_id, space_id, source_message_id, source_agent, speaker,
                    kind, modality, summary, verbatim_quote, span_start, span_end, keywords_json,
                    recorded_at, effective_at, valid_to, supersedes_id, status, pinned,
                    vector_json, vector_model, deleted_at,
                    category, importance, confidence, entities_json, curation_status, turn_key, session_id
                ) VALUES (?, 'local_user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid, space_id, source_message_id, source_agent, speaker, kind, modality,
                    red_sum, red_quote, span_start, s_end, json.dumps(list(keywords or []), ensure_ascii=False),
                    ts, eff, supersedes_id, status, 1 if pinned else 0,
                    json.dumps(vector) if vector is not None else None, vector_model,
                    category or "", importance, confidence,
                    json.dumps(list(entities or []), ensure_ascii=False),
                    eff_curation_status, turn_key, session_id,
                ),
            )
            if curation:
                self.conn.execute("UPDATE memories SET curation_json = ? WHERE memory_id = ?",
                                  (json.dumps(curation, ensure_ascii=False), mid))
                self.conn.executemany(
                    "INSERT OR IGNORE INTO curation_sources(memory_id, message_id) VALUES (?, ?)",
                    [(mid, e["message_id"]) for e in curation["evidence"] if e.get("session_id")],
                )
            if commit:
                self.conn.commit()
                self.mark_memories_dirty(None if supersedes_id else (space_id,), tc_before=tc_before)
            return self.get_memory(mid)

    def get_memory(self, memory_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
            return self._row_to_memory(r) if r else None

    def get_previous_version_brief(self, supersedes_id: Optional[str], *, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not supersedes_id:
            return None
        with _acquire_lock_budget(self._lock, deadline):
            prev = self.conn.execute(
                "SELECT memory_id, summary, verbatim_quote, recorded_at, effective_at, valid_to FROM memories WHERE memory_id = ? AND deleted_at IS NULL",
                (supersedes_id,),
            ).fetchone()
            return dict(prev) if prev else None

    def list_memories_for_index_rows(self, space_id: str, include_superseded: bool = True, *, deadline: Optional[float] = None) -> List[Tuple[Any, ...]]:
        """Single-query lightweight reader for MemoryIndexManager (ZERO N+1, no deliveries)."""
        sql = (
            "SELECT m.memory_id, m.space_id, m.speaker, m.source_agent, m.kind, m.modality, "
            "m.summary, m.verbatim_quote, m.keywords_json, m.entities_json, m.category, "
            "m.recorded_at, m.effective_at, m.supersedes_id, m.status, "
            "m.vector_json, m.vector_model, m.curation_json, "
            "CASE WHEN pv.memory_id IS NOT NULL AND pv.deleted_at IS NULL THEN 1 ELSE 0 END AS has_previous_version "
            "FROM memories m "
            "LEFT JOIN memories pv ON pv.memory_id = m.supersedes_id "
            "WHERE m.deleted_at IS NULL AND m.space_id = ?"
        )
        params: List[Any] = [space_id]
        if not include_superseded:
            sql += " AND m.status != 'superseded'"
        sql += " ORDER BY m.recorded_at DESC"
        with _acquire_lock_budget(self._lock, deadline):
            cur = self.conn.cursor()
            cur.row_factory = None  # type: ignore[assignment]
            return cur.execute(sql, params).fetchall()

    def list_memories_for_index(self, space_id: str, include_superseded: bool = True) -> List[Dict[str, Any]]:
        """Dict wrapper around the single-query index reader (for diagnostics & benchmarks)."""
        cols = (
            "memory_id", "space_id", "speaker", "source_agent", "kind", "modality",
            "summary", "verbatim_quote", "keywords_json", "entities_json", "category",
            "recorded_at", "effective_at", "supersedes_id", "status",
            "vector_json", "vector_model", "curation_json", "has_previous_version",
        )
        return [dict(zip(cols, row)) for row in self.list_memories_for_index_rows(space_id=space_id, include_superseded=include_superseded)]

    def _row_to_memory(self, r: sqlite3.Row) -> Dict[str, Any]:
        d = dict(r)
        d["keywords"] = json.loads(d.pop("keywords_json") or "[]")
        d["entities"] = json.loads(d.pop("entities_json", "[]") or "[]")
        d["category"] = d.get("category") or ""
        cs = d.get("curation_status") or "pending_semantic"
        d["curation_status"] = cs
        d["curation_status_label"] = CURATION_STATUS_LABELS.get(cs, CURATION_STATUS_LABELS["pending_semantic"])
        raw = d.pop("curation_json", None)
        if raw:
            d["curation"] = json.loads(raw)
        d["pinned"] = bool(d["pinned"])
        vj = d.pop("vector_json")
        d["has_vector"] = vj is not None
        d["_vector"] = json.loads(vj) if vj else None
        delivs = self.conn.execute("SELECT * FROM memory_deliveries WHERE memory_id = ? ORDER BY delivered_at DESC LIMIT 10", (d["memory_id"],)).fetchall()
        d["deliveries"] = [{**dict(dr), "match_clues": json.loads(dr["match_clues_json"])} for dr in delivs]
        if d.get("supersedes_id"):
            prev = self.conn.execute("SELECT memory_id, summary, verbatim_quote, recorded_at, effective_at, valid_to FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (d["supersedes_id"],)).fetchone()
            d["previous_version"] = dict(prev) if prev else None
        else:
            d["previous_version"] = None
        return d

    def list_memories(self, space_id: Optional[str] = None, tab: str = "all", source_agent: Optional[str] = None, include_superseded: bool = False, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        sql, params = "SELECT * FROM memories WHERE deleted_at IS NULL", []
        if space_id and space_id != "all":
            sql += " AND space_id = ?"
            params.append(space_id)
        if not include_superseded:
            sql += " AND status != 'superseded'"
        if tab == "pinned":
            sql += " AND pinned = 1"
        elif tab == "pending_confirm":
            sql += " AND status = 'pending_confirm'"
        elif tab in ("llm_curated", "local_auto", "pending_semantic", "user_confirmed"):
            sql += " AND curation_status = ?"
            params.append(tab)
        if source_agent and source_agent != "all":
            sql += " AND source_agent = ?"
            params.append(source_agent)
        with _acquire_lock_budget(self._lock, deadline):
            rows = self.conn.execute(sql + " ORDER BY recorded_at DESC", params).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                if deadline is not None and time.perf_counter() >= deadline:
                    raise LockBudgetExceeded("list_memories_budget_exceeded")
                out.append(self._row_to_memory(r))
            return out

    def _real_sessions_for_turn_key_locked(
        self,
        connection_id: str,
        space_id: str,
        turn_key: str,
        syn_mcp_sid: str,
        source_agent: Optional[str] = None,
    ) -> set[str]:
        """Collect all distinct non-synthetic real session_ids referencing (conn, space, turn_key)
        across BOTH archived user messages (even non-extracted chitchat) and active memories."""
        msg_rows = self.conn.execute(
            "SELECT DISTINCT session_id FROM messages "
            "WHERE owner_id = 'local_user' AND connection_id = ? AND space_id = ? "
            "AND turn_key = ? AND role = 'user' AND deleted_at IS NULL "
            "AND session_id IS NOT NULL AND session_id != ?",
            (connection_id, space_id, turn_key, syn_mcp_sid),
        ).fetchall()
        real_sids = {str(r["session_id"]) for r in msg_rows if r["session_id"]}
        mem_sql = (
            "SELECT DISTINCT m.session_id FROM memories m "
            "LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
            "WHERE m.deleted_at IS NULL AND m.status != 'superseded' "
            "AND m.space_id = ? AND m.turn_key = ? AND sm.connection_id = ? "
            "AND m.session_id IS NOT NULL AND m.session_id != ?"
        )
        mem_params: List[Any] = [space_id, turn_key, connection_id, syn_mcp_sid]
        if source_agent:
            mem_sql += " AND m.source_agent = ?"
            mem_params.append(source_agent)
        mem_rows = self.conn.execute(mem_sql, tuple(mem_params)).fetchall()
        real_sids.update(str(r["session_id"]) for r in mem_rows if r["session_id"])
        return real_sids

    def find_turn_memory(
        self,
        space_id: str,
        turn_key: Optional[str] = None,
        source_agent: Optional[str] = None,
        session_id: Optional[str] = None,
        connection_id: Optional[str] = None,
        source_channel: Optional[str] = None,
        allow_synthetic_mcp_session: bool = False,
        candidate_text: Optional[str] = None,
        candidate_entities: Optional[Sequence[str]] = None,
        window_seconds: int = 180,
    ) -> List[Dict[str, Any]]:
        """Locate active memories strictly scoped for same-turn Hook + MCP coordination.

        Never merges across different connections, different agents, or different real
        sessions. Synthetic MCP session coordination (`mcp_<conn>_<space>`) requires:
          - explicit eligible turn_key
          - matching connection_id (from joined source message)
          - matching source_agent and space_id
          - unambiguous single source session match
          - content overlap when candidate_text is supplied
        """
        if not connection_id or not source_agent or not session_id:
            return []
        syn_mcp_sid = synthetic_mcp_session_id(connection_id, space_id)

        def _row_ents(row: sqlite3.Row) -> List[str]:
            try:
                parsed = json.loads(row["entities_json"] or "[]")
                return parsed if isinstance(parsed, list) else []
            except Exception:
                return []

        def _matches_origin(row: sqlite3.Row, *, require_exact_session: bool) -> bool:
            src_msg_id = row["source_message_id"]
            src_conn_id = row["src_connection_id"]
            row_sid = row["session_id"]
            if str(row["source_agent"] or "") != str(source_agent):
                return False
            if src_msg_id is not None:
                if src_conn_id is None or str(src_conn_id) != str(connection_id):
                    return False
            else:
                # Provenance-free memory (no source_message_id): allow ONLY strict same session & agent.
                if require_exact_session is False:
                    if not row_sid or str(row_sid) != str(session_id):
                        return False
            if not row_sid:
                return False
            if str(row_sid) == str(session_id):
                return True
            if require_exact_session or not allow_synthetic_mcp_session:
                return False
            if src_msg_id is None or str(src_conn_id) != str(connection_id):
                return False
            if not is_cross_session_mcp_eligible_turn_key(turn_key):
                return False
            if source_channel == "mcp" and str(session_id) == syn_mcp_sid:
                return str(row["curation_status"] or "") in ("local_auto", "pending_semantic")
            if source_channel == "hook" and str(row_sid) == syn_mcp_sid:
                return str(row["curation_status"] or "") == "llm_curated"
            return False

        def _matches_content(row: sqlite3.Row) -> bool:
            if candidate_text is None:
                return True
            return turn_content_matches(
                candidate_text,
                candidate_entities,
                str(row["verbatim_quote"] or ""),
                str(row["summary"] or ""),
                _row_ents(row),
            )

        with self._lock:
            if turn_key:
                rows = self.conn.execute(
                    "SELECT m.*, sm.connection_id AS src_connection_id "
                    "FROM memories m LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
                    "WHERE m.deleted_at IS NULL AND m.status != 'superseded' "
                    "AND m.space_id = ? AND m.turn_key = ? ORDER BY m.recorded_at DESC",
                    (space_id, turn_key),
                ).fetchall()
                exact_hits = [r for r in rows if _matches_origin(r, require_exact_session=True) and _matches_content(r)]
                if exact_hits:
                    return [self._row_to_memory(self.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (r["memory_id"],)).fetchone()) for r in exact_hits]
                if allow_synthetic_mcp_session and is_cross_session_mcp_eligible_turn_key(turn_key):
                    real_sids = self._real_sessions_for_turn_key_locked(
                        connection_id, space_id, turn_key, syn_mcp_sid, source_agent=source_agent
                    )
                    # Ambiguity guard across BOTH archived messages and active memories:
                    # - MCP synthetic caller: exactly 1 real session must exist and own the candidate memory.
                    # - Hook real caller: NO other real session besides caller's session_id may share this turn_key.
                    if source_channel == "mcp" and str(session_id) == syn_mcp_sid:
                        if len(real_sids) == 1:
                            only_sid = next(iter(real_sids))
                            cross_hits = [
                                r for r in rows
                                if _matches_origin(r, require_exact_session=False)
                                and str(r["session_id"]) == only_sid
                                and _matches_content(r)
                            ]
                            if cross_hits:
                                return [self._row_to_memory(self.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (r["memory_id"],)).fetchone()) for r in cross_hits]
                    elif source_channel == "hook" and str(session_id) != syn_mcp_sid:
                        if not (real_sids - {str(session_id)}):
                            cross_hits = [
                                r for r in rows
                                if _matches_origin(r, require_exact_session=False)
                                and _matches_content(r)
                            ]
                            if cross_hits:
                                return [self._row_to_memory(self.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (r["memory_id"],)).fetchone()) for r in cross_hits]
                return []

            # Secondary window fallback: strictly exact connection_id + source_agent + session_id (no NULL wildcard).
            cutoff = (datetime.now(TZ8) - timedelta(seconds=window_seconds)).isoformat(timespec="seconds")
            rows = self.conn.execute(
                "SELECT m.*, sm.connection_id AS src_connection_id "
                "FROM memories m LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
                "WHERE m.deleted_at IS NULL AND m.status != 'superseded' "
                "AND m.space_id = ? AND m.source_agent = ? AND m.session_id = ? AND m.recorded_at >= ? "
                "ORDER BY m.recorded_at DESC LIMIT 10",
                (space_id, source_agent, session_id, cutoff),
            ).fetchall()
            win_hits = [r for r in rows if _matches_origin(r, require_exact_session=True) and _matches_content(r)]
            return [self._row_to_memory(self.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (r["memory_id"],)).fetchone()) for r in win_hits]

    def update_memory_metadata(
        self,
        memory_id: str,
        *,
        summary: Optional[str] = None,
        keywords: Optional[Sequence[str]] = None,
        category: Optional[str] = None,
        importance: Optional[float] = None,
        confidence: Optional[float] = None,
        entities: Optional[Sequence[str]] = None,
        curation_status: Optional[str] = None,
        vector: Optional[List[float]] = None,
        vector_model: Optional[str] = None,
        commit: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Update memory tags/metadata in place while preserving memory_id, origin, and vector unless summary changes."""
        with self._lock:
            existing = self.get_memory(memory_id)
            if not existing:
                return None
            sets: List[str] = []
            params: List[Any] = []
            if summary is not None:
                red_sum, _ = redact_sensitive_text(summary.strip())
                sets.append("summary = ?")
                params.append(red_sum)
            if keywords is not None:
                clean_kw = sanitize_semantic_tags(keywords, max_count=8, max_len=40, drop_noise=False)
                sets.append("keywords_json = ?")
                params.append(json.dumps(clean_kw, ensure_ascii=False))
            if category is not None:
                sets.append("category = ?")
                params.append(category.strip()[:40])
            if importance is not None:
                sets.append("importance = ?")
                params.append(round(max(0.0, min(1.0, float(importance))), 4))
            if confidence is not None:
                sets.append("confidence = ?")
                params.append(round(max(0.0, min(1.0, float(confidence))), 4))
            if entities is not None:
                clean_ent = sanitize_semantic_tags(entities, max_count=16, max_len=60, drop_noise=False)
                sets.append("entities_json = ?")
                params.append(json.dumps(clean_ent, ensure_ascii=False))
            if curation_status is not None:
                sets.append("curation_status = ?")
                params.append(curation_status)
            if vector is not None:
                sets.append("vector_json = ?")
                params.append(json.dumps(vector))
                sets.append("vector_model = ?")
                params.append(vector_model)
            if not sets:
                return existing
            params.append(memory_id)
            tc_before = self.conn.total_changes
            self.conn.execute(
                f"UPDATE memories SET {', '.join(sets)} WHERE memory_id = ? AND deleted_at IS NULL",
                params,
            )
            if commit:
                self.conn.commit()
                self.mark_memories_dirty((existing["space_id"],), tc_before=tc_before)
            return self.get_memory(memory_id)

    def revise_memory(
        self,
        memory_id: str,
        new_summary: str,
        new_quote: Optional[str] = None,
        effective_at: Optional[str] = None,
        *,
        source_message_id: Optional[str] = None,
        resolve_conflicts: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Atomically supersede memory_id with a new revision.

        Explicitly distinguishes evidence-backed revisions (when `source_message_id`
        is supplied) from manual revisions (`source_message_id=None`, recorded with
        `source_agent='user_revision'` instead of silently reusing the old message ID).
        """
        with self._lock:
            if self.conn.in_transaction:
                return None
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                old_r = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
                if not old_r:
                    self.conn.rollback()
                    return None
                old = self._row_to_memory(old_r)
                if source_message_id:
                    sm = self.conn.execute("SELECT tombstoned_no_regen, deleted_at FROM messages WHERE message_id = ?", (source_message_id,)).fetchone()
                    if sm is None or sm["deleted_at"] is not None or bool(sm["tombstoned_no_regen"]):
                        self.conn.rollback()
                        return None
                eff_ts = effective_at or now_iso()
                red_sum, _ = redact_sensitive_text(new_summary)
                red_quote, _ = redact_sensitive_text(new_quote if new_quote is not None else new_summary)
                mid = new_id("mem")
                ts = now_iso()
                tc_before = self.conn.total_changes
                self.conn.execute(
                    "UPDATE memories SET valid_to = ?, status = 'superseded' WHERE memory_id = ? AND deleted_at IS NULL",
                    (eff_ts, memory_id),
                )
                self.conn.execute(
                    """
                    INSERT INTO memories (
                        memory_id, owner_id, space_id, source_message_id, source_agent, speaker,
                        kind, modality, summary, verbatim_quote, span_start, span_end, keywords_json,
                        recorded_at, effective_at, valid_to, supersedes_id, status, pinned,
                        vector_json, vector_model, deleted_at,
                        category, importance, confidence, entities_json, curation_status, turn_key, session_id
                    ) VALUES (?, 'local_user', ?, ?, 'user_revision', 'user', ?, 'actual', ?, ?, 0, ?, ?, ?, ?, NULL, ?, 'active', ?, NULL, NULL, NULL, ?, ?, ?, ?, 'user_confirmed', ?, ?)
                    """,
                    (
                        mid, old["space_id"], source_message_id, old["kind"],
                        red_sum, red_quote, len(red_quote),
                        json.dumps(old["keywords"], ensure_ascii=False),
                        ts, eff_ts, memory_id, 1 if old["pinned"] else 0,
                        old.get("category", ""), old.get("importance"), old.get("confidence"),
                        json.dumps(old.get("entities", []), ensure_ascii=False),
                        old.get("turn_key"), old.get("session_id"),
                    ),
                )
                if source_message_id:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO curation_sources(memory_id, message_id, relation_type) VALUES (?, ?, 'revision_evidence')",
                        (mid, source_message_id),
                    )
                if resolve_conflicts:
                    self._resolve_conflicts_for_revision_locked(memory_id, mid, ts, note="resolved_by_revision")
                self.conn.commit()
                self.mark_memories_dirty((old["space_id"],), tc_before=tc_before)
                return self.get_memory(mid)
            except Exception:
                if self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

    def get_memory_history(self, memory_id: str) -> List[Dict[str, Any]]:
        """Walk the supersedes_id version chain in chronological order (oldest -> newest)."""
        with self._lock:
            row = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
            if not row:
                return []
            # Walk backward to root
            chain_back: List[Dict[str, Any]] = []
            seen = set()
            cur = row
            while cur is not None:
                cid = str(cur["memory_id"])
                if cid in seen:
                    break
                seen.add(cid)
                d = self._row_to_memory(cur)
                d.pop("_vector", None)
                chain_back.append(d)
                sup = cur["supersedes_id"]
                if not sup:
                    break
                cur = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (sup,)).fetchone()
            chain_back.reverse()
            # Walk forward for any revisions that supersede the starting memory
            cur_id = str(row["memory_id"])
            while True:
                nxt = self.conn.execute(
                    "SELECT * FROM memories WHERE supersedes_id = ? AND deleted_at IS NULL ORDER BY effective_at ASC, recorded_at ASC LIMIT 1",
                    (cur_id,),
                ).fetchone()
                if nxt is None or str(nxt["memory_id"]) in seen:
                    break
                seen.add(str(nxt["memory_id"]))
                d = self._row_to_memory(nxt)
                d.pop("_vector", None)
                chain_back.append(d)
                cur_id = str(nxt["memory_id"])
            return chain_back

    def add_evidence_link(self, memory_id: str, message_id: str, relation_type: str = "corroborating") -> bool:
        with self._lock:
            mrow = self.conn.execute("SELECT space_id FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
            if not mrow:
                return False
            srow = self.conn.execute("SELECT tombstoned_no_regen, deleted_at FROM messages WHERE message_id = ?", (message_id,)).fetchone()
            if not srow or srow["deleted_at"] is not None or bool(srow["tombstoned_no_regen"]):
                return False
            tc_before = self.conn.total_changes
            self.conn.execute(
                "INSERT OR IGNORE INTO curation_sources(memory_id, message_id, relation_type) VALUES (?, ?, ?)",
                (memory_id, message_id, relation_type),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return True

    def get_evidence_sources(self, memory_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            mrow = self.conn.execute("SELECT source_message_id FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
            if not mrow:
                return []
            out: List[Dict[str, Any]] = []
            seen = set()
            if mrow["source_message_id"]:
                sm = self.conn.execute(
                    "SELECT message_id, session_id, source_channel, role, text, recorded_at, weak_identity, identity_conflict "
                    "FROM messages WHERE message_id = ? AND deleted_at IS NULL",
                    (mrow["source_message_id"],),
                ).fetchone()
                if sm:
                    seen.add(str(sm["message_id"]))
                    out.append({**dict(sm), "relation_type": "primary", "weak_identity": bool(sm["weak_identity"]), "identity_conflict": bool(sm["identity_conflict"])})
            rows = self.conn.execute(
                "SELECT m.message_id, m.session_id, m.source_channel, m.role, m.text, m.recorded_at, "
                "m.weak_identity, m.identity_conflict, cs.relation_type "
                "FROM curation_sources cs JOIN messages m ON m.message_id = cs.message_id "
                "WHERE cs.memory_id = ? AND m.deleted_at IS NULL ORDER BY m.recorded_at ASC",
                (memory_id,),
            ).fetchall()
            for r in rows:
                mid = str(r["message_id"])
                if mid in seen:
                    continue
                seen.add(mid)
                out.append({**dict(r), "weak_identity": bool(r["weak_identity"]), "identity_conflict": bool(r["identity_conflict"])})
            return out

    # --- 2C-C: Durable extraction task queue methods ---

    def get_extraction_task(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute("SELECT * FROM extraction_tasks WHERE message_id = ?", (message_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["extract_required"] = bool(d["extract_required"])
            try:
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
            except Exception:
                d["payload"] = {}
            try:
                d["scope_epochs"] = json.loads(d.pop("scope_epochs_json", "{}") or "{}")
            except Exception:
                d["scope_epochs"] = {}
            return d

    def claim_extraction_task(
        self,
        message_id: str,
        lease_owner: str,
        *,
        lease_seconds: float = 30.0,
        force_immediate: bool = False,
    ) -> Optional[Dict[str, Any]]:
        now_dt = datetime.now(TZ8)
        now_s = now_dt.isoformat(timespec="seconds")
        lease_until = (now_dt + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        with self._lock:
            tc_before = self.conn.total_changes
            if force_immediate:
                cur = self.conn.execute(
                    "UPDATE extraction_tasks SET status = 'leased', lease_owner = ?, lease_until = ?, "
                    "attempt_count = attempt_count + 1, updated_at = ? "
                    "WHERE message_id = ? AND extract_required = 1 AND attempt_count < max_attempts "
                    "AND (status IN ('pending', 'retry_wait') OR (status = 'leased' AND (lease_until IS NULL OR lease_until <= ?)))",
                    (lease_owner, lease_until, now_s, message_id, now_s),
                )
            else:
                cur = self.conn.execute(
                    "UPDATE extraction_tasks SET status = 'leased', lease_owner = ?, lease_until = ?, "
                    "attempt_count = attempt_count + 1, updated_at = ? "
                    "WHERE message_id = ? AND extract_required = 1 AND attempt_count < max_attempts "
                    "AND ((status IN ('pending', 'retry_wait') AND (next_retry_at IS NULL OR next_retry_at <= ?)) "
                    "     OR (status = 'leased' AND (lease_until IS NULL OR lease_until <= ?)))",
                    (lease_owner, lease_until, now_s, message_id, now_s, now_s),
                )
            if cur.rowcount == 1:
                self.conn.commit()
                self._note_non_memory_commit(tc_before)
                return self.get_extraction_task(message_id)
            self.conn.rollback()
            return None

    def mark_extraction_task_retry(
        self,
        message_id: str,
        lease_owner: str,
        error_code: str,
        *,
        backoff_seconds: float = 2.0,
    ) -> str:
        now_dt = datetime.now(TZ8)
        now_s = now_dt.isoformat(timespec="seconds")
        with self._lock:
            row = self.conn.execute(
                "SELECT attempt_count, max_attempts, lease_owner FROM extraction_tasks WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if not row or str(row["lease_owner"] or "") != str(lease_owner):
                return "lease_lost"
            tc_before = self.conn.total_changes
            if int(row["attempt_count"]) >= int(row["max_attempts"]):
                self.conn.execute(
                    "UPDATE extraction_tasks SET status = 'failed', lease_owner = NULL, lease_until = NULL, "
                    "next_retry_at = NULL, last_error_code = ?, updated_at = ? WHERE message_id = ? AND lease_owner = ?",
                    (error_code[:64], now_s, message_id, lease_owner),
                )
                self.conn.commit()
                self._note_non_memory_commit(tc_before)
                return "failed"
            nxt = (now_dt + timedelta(seconds=max(0.0, backoff_seconds * (2 ** max(0, int(row["attempt_count"]) - 1))))).isoformat(timespec="seconds")
            self.conn.execute(
                "UPDATE extraction_tasks SET status = 'retry_wait', lease_owner = NULL, lease_until = NULL, "
                "next_retry_at = ?, last_error_code = ?, updated_at = ? WHERE message_id = ? AND lease_owner = ?",
                (nxt, error_code[:64], now_s, message_id, lease_owner),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return "retry_wait"

    def mark_extraction_task_skipped(
        self,
        message_id: str,
        lease_owner: Optional[str] = None,
        reason: str = "not_extractable",
    ) -> None:
        ts = now_iso()
        with self._lock:
            tc_before = self.conn.total_changes
            if lease_owner:
                self.conn.execute(
                    "UPDATE extraction_tasks SET status = 'skipped', extract_required = 0, "
                    "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                    "last_error_code = ?, updated_at = ? WHERE message_id = ? AND lease_owner = ?",
                    (reason[:64], ts, message_id, lease_owner),
                )
            else:
                self.conn.execute(
                    "UPDATE extraction_tasks SET status = 'skipped', extract_required = 0, "
                    "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                    "last_error_code = ?, updated_at = ? WHERE message_id = ? AND status IN ('pending', 'retry_wait')",
                    (reason[:64], ts, message_id),
                )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

    def mark_extraction_task_failed(
        self,
        message_id: str,
        lease_owner: str,
        error_code: str,
    ) -> None:
        ts = now_iso()
        with self._lock:
            tc_before = self.conn.total_changes
            self.conn.execute(
                "UPDATE extraction_tasks SET status = 'failed', lease_owner = NULL, lease_until = NULL, "
                "next_retry_at = NULL, last_error_code = ?, updated_at = ? WHERE message_id = ? AND lease_owner = ?",
                (error_code[:64], ts, message_id, lease_owner),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

    def list_recoverable_extraction_tasks(self, limit: int = 32, *, include_future_backoff: bool = False) -> List[str]:
        now_s = datetime.now(TZ8).isoformat(timespec="seconds")
        with self._lock:
            if include_future_backoff:
                rows = self.conn.execute(
                    "SELECT message_id FROM extraction_tasks "
                    "WHERE extract_required = 1 AND attempt_count < max_attempts "
                    "AND (status IN ('pending', 'retry_wait') OR (status = 'leased' AND (lease_until IS NULL OR lease_until <= ?))) "
                    "ORDER BY created_at ASC LIMIT ?",
                    (now_s, int(limit)),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT message_id FROM extraction_tasks "
                    "WHERE extract_required = 1 AND attempt_count < max_attempts "
                    "AND ((status IN ('pending', 'retry_wait') AND (next_retry_at IS NULL OR next_retry_at <= ?)) "
                    "     OR (status = 'leased' AND (lease_until IS NULL OR lease_until <= ?))) "
                    "ORDER BY created_at ASC LIMIT ?",
                    (now_s, now_s, int(limit)),
                ).fetchall()
            return [str(r[0]) for r in rows]

    def next_extraction_wake_seconds(self, default_idle: float = 2.0, max_sleep: float = 5.0) -> float:
        """Return seconds until the next due retry/lease expiry (including final-attempt expired leases)."""
        now_dt = datetime.now(TZ8)
        with self._lock:
            rows = self.conn.execute(
                "SELECT status, attempt_count, max_attempts, next_retry_at, lease_until FROM extraction_tasks "
                "WHERE (extract_required = 1 AND attempt_count < max_attempts AND status IN ('pending', 'retry_wait', 'leased')) "
                "OR (status = 'leased' AND attempt_count >= max_attempts)"
            ).fetchall()
        if not rows:
            return default_idle
        best_sec = max_sleep
        for st, att, mx, nxt_s, lease_s in rows:
            if st == "pending":
                return 0.05
            target_s = lease_s if st == "leased" else nxt_s
            if not target_s:
                return 0.05
            try:
                diff = (datetime.fromisoformat(str(target_s)) - now_dt).total_seconds()
            except Exception:
                return 0.05
            if diff <= 0.0:
                return 0.05
            if diff < best_sec:
                best_sec = diff
        return max(0.05, min(max_sleep, best_sec))

    def finalize_expired_exhausted_leases(self, limit: int = 32) -> Dict[str, int]:
        """Terminate tasks stuck in 'leased' past lease_until after reaching max_attempts.

        Never touches live leases (lease_until > now). Never raises max_attempts.
        If a non-deleted memory already exists for source_message_id, marks completed;
        otherwise marks failed with non-sensitive code 'lease_expired_max_attempts'.
        """
        stats = {"scanned": 0, "completed": 0, "failed": 0}
        now_s = datetime.now(TZ8).isoformat(timespec="seconds")
        with self._lock:
            rows = self.conn.execute(
                "SELECT message_id, lease_owner FROM extraction_tasks "
                "WHERE status = 'leased' AND attempt_count >= max_attempts "
                "AND (lease_until IS NULL OR lease_until <= ?) "
                "ORDER BY updated_at ASC LIMIT ?",
                (now_s, int(limit)),
            ).fetchall()
            for mid, l_owner in rows:
                stats["scanned"] += 1
                mid_s = str(mid)
                if self.conn.in_transaction:
                    break
                self.conn.execute("BEGIN IMMEDIATE")
                try:
                    # Re-check lease & status atomically inside BEGIN IMMEDIATE
                    cur_r = self.conn.execute(
                        "SELECT status, lease_owner, lease_until, attempt_count, max_attempts FROM extraction_tasks WHERE message_id = ?",
                        (mid_s,),
                    ).fetchone()
                    if (
                        cur_r is None
                        or str(cur_r["status"]) != "leased"
                        or str(cur_r["lease_owner"] or "") != str(l_owner or "")
                        or int(cur_r["attempt_count"]) < int(cur_r["max_attempts"])
                    ):
                        self.conn.rollback()
                        continue
                    if cur_r["lease_until"] and str(cur_r["lease_until"]) > now_s:
                        self.conn.rollback()
                        continue
                    mem_r = self.conn.execute(
                        "SELECT memory_id FROM memories WHERE source_message_id = ? AND deleted_at IS NULL AND status != 'deleted' ORDER BY recorded_at DESC LIMIT 1",
                        (mid_s,),
                    ).fetchone()
                    tc_before = self.conn.total_changes
                    ts = now_iso()
                    if mem_r is not None:
                        self.conn.execute(
                            "UPDATE extraction_tasks SET status = 'completed', extract_required = 0, "
                            "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                            "result_memory_id = ?, result_action = 'finalized_existing', last_error_code = NULL, "
                            "payload_json = '{}', updated_at = ? WHERE message_id = ? AND status = 'leased'",
                            (str(mem_r[0]), ts, mid_s),
                        )
                        stats["completed"] += 1
                    else:
                        self.conn.execute(
                            "UPDATE extraction_tasks SET status = 'failed', extract_required = 0, "
                            "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                            "last_error_code = 'lease_expired_max_attempts', payload_json = '{}', updated_at = ? "
                            "WHERE message_id = ? AND status = 'leased'",
                            (ts, mid_s),
                        )
                        stats["failed"] += 1
                    self.conn.commit()
                    self._note_non_memory_commit(tc_before)
                except Exception:
                    if self.conn.in_transaction:
                        try:
                            self.conn.rollback()
                        except Exception:
                            pass
                    raise
        return stats

    # --- 2C-B / 2C-D: Conflict tracking & resolution methods ---

    def _link_conflict_locked(
        self,
        space_id: str,
        mem_1_id: str,
        mem_2_id: str,
        reason: str,
        prev_status_1: str = "active",
        prev_status_2: str = "active",
    ) -> str:
        a_id, b_id = (mem_1_id, mem_2_id) if mem_1_id < mem_2_id else (mem_2_id, mem_1_id)
        ps_a, ps_b = (prev_status_1, prev_status_2) if mem_1_id < mem_2_id else (prev_status_2, prev_status_1)
        # Never record 'pending_confirm' as prev_status if it was only pending due to an existing conflict
        existing = self.conn.execute(
            "SELECT conflict_id, status FROM memory_conflicts WHERE memory_a_id = ? AND memory_b_id = ?",
            (a_id, b_id),
        ).fetchone()
        ts = now_iso()
        if existing:
            cid = str(existing["conflict_id"])
            if existing["status"] != "unresolved":
                self.conn.execute(
                    "UPDATE memory_conflicts SET status = 'unresolved', reason = ?, version = version + 1, "
                    "resolved_at = NULL, winner_memory_id = NULL, updated_at = ? WHERE conflict_id = ?",
                    (reason, ts, cid),
                )
        else:
            # Join an existing unresolved conflict group if either member already belongs to one
            grp_row = self.conn.execute(
                "SELECT conflict_group_id FROM memory_conflicts WHERE status = 'unresolved' "
                "AND (memory_a_id IN (?, ?) OR memory_b_id IN (?, ?)) LIMIT 1",
                (a_id, b_id, a_id, b_id),
            ).fetchone()
            gid = str(grp_row["conflict_group_id"]) if grp_row else new_id("cgrp")
            cid = new_id("cflt")
            self.conn.execute(
                "INSERT INTO memory_conflicts ("
                "conflict_id, space_id, conflict_group_id, memory_a_id, memory_b_id, status, reason, "
                "resolution_note, resolved_by, winner_memory_id, prev_status_a, prev_status_b, "
                "version, created_at, updated_at, resolved_at"
                ") VALUES (?, ?, ?, ?, ?, 'unresolved', ?, '', NULL, NULL, ?, ?, 1, ?, ?, NULL)",
                (cid, space_id, gid, a_id, b_id, reason, ps_a if ps_a != "pending_confirm" else "active", ps_b if ps_b != "pending_confirm" else "active", ts, ts),
            )
        # Mark both members as pending_confirm so auto-inject immediately withholds both
        self.conn.execute(
            "UPDATE memories SET status = 'pending_confirm' WHERE memory_id IN (?, ?) AND deleted_at IS NULL AND status != 'superseded'",
            (a_id, b_id),
        )
        return cid

    def _expire_sibling_conflicts_for_superseded_locked(
        self,
        superseded_id: str,
        resolved_by_conflict_id: str,
        ts: str,
    ) -> List[Tuple[str, str]]:
        """Invalidate any other unresolved conflict edges referencing a newly superseded member.

        Returns list of (sibling_memory_id, sibling_prev_status) so callers can re-evaluate
        each affected sibling (either re-link against a new revision or reconcile its status).
        """
        rows = self.conn.execute(
            "SELECT conflict_id, memory_a_id, memory_b_id, prev_status_a, prev_status_b FROM memory_conflicts "
            "WHERE status = 'unresolved' AND conflict_id != ? "
            "AND (memory_a_id = ? OR memory_b_id = ?)",
            (resolved_by_conflict_id, superseded_id, superseded_id),
        ).fetchall()
        siblings: List[Tuple[str, str]] = []
        for r in rows:
            if str(r["memory_a_id"]) == superseded_id:
                siblings.append((str(r["memory_b_id"]), str(r["prev_status_b"] or "active")))
            else:
                siblings.append((str(r["memory_a_id"]), str(r["prev_status_a"] or "active")))
        self.conn.execute(
            "UPDATE memory_conflicts SET status = 'expired_by_other_resolution', "
            "resolution_note = ?, resolved_at = ?, updated_at = ?, version = version + 1 "
            "WHERE status = 'unresolved' AND conflict_id != ? "
            "AND (memory_a_id = ? OR memory_b_id = ?)",
            (
                f"member_{superseded_id}_superseded_by_{resolved_by_conflict_id}",
                ts, ts, resolved_by_conflict_id, superseded_id, superseded_id,
            ),
        )
        return siblings

    def _reconcile_conflict_members_locked(self, candidates: Sequence[Tuple[str, str]]) -> None:
        """Restore members whose conflict edges are all closed back to their recorded prev_status."""
        seen = set()
        for mid, prev_st in candidates:
            if not mid or mid in seen:
                continue
            seen.add(mid)
            other_open = self.conn.execute(
                "SELECT 1 FROM memory_conflicts WHERE status = 'unresolved' "
                "AND (memory_a_id = ? OR memory_b_id = ?) LIMIT 1",
                (mid, mid),
            ).fetchone()
            if other_open is not None:
                continue
            restore_st = prev_st if prev_st not in ("deleted", "superseded", "pending_confirm", "") else "active"
            self.conn.execute(
                "UPDATE memories SET status = ?, valid_to = NULL "
                "WHERE memory_id = ? AND deleted_at IS NULL AND status = 'pending_confirm'",
                (restore_st, mid),
            )

    def _resolve_conflicts_for_revision_locked(self, old_mid: str, new_mid: str, ts: str, note: str = "") -> None:
        rows = self.conn.execute(
            "SELECT conflict_id, memory_a_id, memory_b_id FROM memory_conflicts "
            "WHERE status = 'unresolved' AND (memory_a_id = ? OR memory_b_id = ?)",
            (old_mid, old_mid),
        ).fetchall()
        siblings: List[Tuple[str, str]] = []
        for r in rows:
            cid = str(r["conflict_id"])
            peer_id = str(r["memory_b_id"]) if str(r["memory_a_id"]) == old_mid else str(r["memory_a_id"])
            self.conn.execute(
                "UPDATE memory_conflicts SET status = 'resolved_revised', winner_memory_id = ?, "
                "resolution_note = ?, resolved_by = 'user_revision', resolved_at = ?, updated_at = ?, "
                "version = version + 1 WHERE conflict_id = ?",
                (new_mid, note, ts, ts, cid),
            )
            self.conn.execute(
                "UPDATE memories SET valid_to = COALESCE(valid_to, ?), status = 'superseded' "
                "WHERE memory_id = ? AND deleted_at IS NULL AND status != 'deleted'",
                (ts, peer_id),
            )
            siblings.extend(self._expire_sibling_conflicts_for_superseded_locked(peer_id, cid, ts))
        siblings.extend(self._expire_sibling_conflicts_for_superseded_locked(old_mid, "user_revision", ts))
        if siblings:
            new_row = self.conn.execute("SELECT space_id, summary, verbatim_quote, entities_json, status FROM memories WHERE memory_id = ?", (new_mid,)).fetchone()
            if new_row is not None:
                n_text = str(new_row["verbatim_quote"] or new_row["summary"] or "")
                try:
                    n_ents = json.loads(new_row["entities_json"] or "[]")
                except Exception:
                    n_ents = []
                to_reconcile: List[Tuple[str, str]] = []
                seen_s = set()
                for sid, s_prev in siblings:
                    if sid in seen_s or sid in (old_mid, new_mid):
                        continue
                    seen_s.add(sid)
                    s_row = self.conn.execute("SELECT verbatim_quote, summary, entities_json, status, deleted_at FROM memories WHERE memory_id = ?", (sid,)).fetchone()
                    if s_row is None or s_row["deleted_at"] is not None or str(s_row["status"]) in ("deleted", "superseded"):
                        continue
                    try:
                        s_ents = json.loads(s_row["entities_json"] or "[]")
                    except Exception:
                        s_ents = []
                    rel, rel_reason = assess_memory_relation(n_text, n_ents, str(s_row["verbatim_quote"] or s_row["summary"] or ""), s_ents)
                    if rel == "conflict":
                        self._link_conflict_locked(str(new_row["space_id"]), new_mid, sid, rel_reason, prev_status_1="active", prev_status_2=s_prev)
                    else:
                        to_reconcile.append((sid, s_prev))
                self._reconcile_conflict_members_locked(to_reconcile)

    def _release_conflicts_for_memory_locked(self, memory_id: str, ts: str, status_label: str = "peer_deleted") -> None:
        rows = self.conn.execute(
            "SELECT conflict_id, memory_a_id, memory_b_id, prev_status_a, prev_status_b FROM memory_conflicts "
            "WHERE (memory_a_id = ? OR memory_b_id = ?) AND status = 'unresolved'",
            (memory_id, memory_id),
        ).fetchall()
        affected_peers: List[Tuple[str, str]] = []
        for r in rows:
            if str(r["memory_a_id"]) == memory_id:
                affected_peers.append((str(r["memory_b_id"]), str(r["prev_status_b"] or "active")))
            else:
                affected_peers.append((str(r["memory_a_id"]), str(r["prev_status_a"] or "active")))
            self.conn.execute(
                "UPDATE memory_conflicts SET status = ?, version = version + 1, resolved_at = ?, updated_at = ? "
                "WHERE conflict_id = ?",
                (status_label, ts, ts, r["conflict_id"]),
            )
        for peer_id, restore_status in affected_peers:
            other_open = self.conn.execute(
                "SELECT 1 FROM memory_conflicts WHERE status = 'unresolved' AND (memory_a_id = ? OR memory_b_id = ?) LIMIT 1",
                (peer_id, peer_id),
            ).fetchone()
            if other_open is None:
                self.conn.execute(
                    "UPDATE memories SET status = ? WHERE memory_id = ? AND deleted_at IS NULL AND status = 'pending_confirm'",
                    (restore_status if restore_status != "deleted" else "active", peer_id),
                )

    def get_space_unresolved_conflict_map(self, space_id: str, *, deadline: Optional[float] = None) -> Dict[str, Tuple[str, ...]]:
        """Single fast query returning {memory_id: tuple_of_unresolved_peer_ids} for MemoryIndexManager."""
        with _acquire_lock_budget(self._lock, deadline):
            rows = self.conn.execute(
                "SELECT mc.memory_a_id, mc.memory_b_id FROM memory_conflicts mc "
                "JOIN memories ma ON ma.memory_id = mc.memory_a_id "
                "JOIN memories mb ON mb.memory_id = mc.memory_b_id "
                "WHERE mc.space_id = ? AND mc.status = 'unresolved' "
                "AND ma.deleted_at IS NULL AND ma.status NOT IN ('deleted', 'superseded') "
                "AND mb.deleted_at IS NULL AND mb.status NOT IN ('deleted', 'superseded')",
                (space_id,),
            ).fetchall()
            adj: Dict[str, set[str]] = {}
            for a_id, b_id in rows:
                a_s, b_s = str(a_id), str(b_id)
                adj.setdefault(a_s, set()).add(b_s)
                adj.setdefault(b_s, set()).add(a_s)
            return {k: tuple(sorted(v)) for k, v in adj.items()}

    def get_unresolved_conflict_peers(
        self,
        memory_ids: Sequence[str],
        *,
        allowed_spaces: Optional[Sequence[str]] = None,
        k_cutoff_iso: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> Dict[str, List[str]]:
        mids = [str(m) for m in memory_ids if m]
        if not mids:
            return {}
        from edca_m12.temporal import iso_lte
        ph = ",".join("?" for _ in mids)
        with _acquire_lock_budget(self._lock, deadline):
            rows = self.conn.execute(
                f"SELECT mc.memory_a_id, mc.memory_b_id, "
                f"ma.space_id AS sa, ma.recorded_at AS ra, ma.status AS sta, ma.deleted_at AS da, "
                f"mb.space_id AS sb, mb.recorded_at AS rb, mb.status AS stb, mb.deleted_at AS db "
                f"FROM memory_conflicts mc "
                f"JOIN memories ma ON ma.memory_id = mc.memory_a_id "
                f"JOIN memories mb ON mb.memory_id = mc.memory_b_id "
                f"WHERE mc.status = 'unresolved' AND (mc.memory_a_id IN ({ph}) OR mc.memory_b_id IN ({ph}))",
                tuple(mids) + tuple(mids),
            ).fetchall()
            sp_set = set(allowed_spaces) if allowed_spaces is not None else None
            out: Dict[str, set[str]] = {}
            for r in rows:
                if r["da"] is not None or r["db"] is not None or r["sta"] in ("deleted", "superseded") or r["stb"] in ("deleted", "superseded"):
                    continue
                if sp_set is not None and (str(r["sa"]) not in sp_set or str(r["sb"]) not in sp_set):
                    continue
                if k_cutoff_iso is not None and (not iso_lte(r["ra"], k_cutoff_iso) or not iso_lte(r["rb"], k_cutoff_iso)):
                    continue
                a_s, b_s = str(r["memory_a_id"]), str(r["memory_b_id"])
                out.setdefault(a_s, set()).add(b_s)
                out.setdefault(b_s, set()).add(a_s)
            return {k: sorted(v) for k, v in out.items()}

    def list_conflicts(self, space_id: Optional[str] = None, status: str = "unresolved") -> List[Dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM memory_conflicts WHERE 1=1"
            params: List[Any] = []
            if space_id and space_id != "all":
                sql += " AND space_id = ?"
                params.append(space_id)
            if status and status != "all":
                sql += " AND status = ?"
                params.append(status)
            rows = self.conn.execute(sql + " ORDER BY created_at DESC", params).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                ma = self.get_memory(d["memory_a_id"])
                mb = self.get_memory(d["memory_b_id"])
                if ma:
                    ma.pop("_vector", None)
                if mb:
                    mb.pop("_vector", None)
                d["memory_a"] = ma
                d["memory_b"] = mb
                out.append(d)
            return out

    def resolve_conflict(
        self,
        conflict_id: str,
        action: str,
        *,
        expected_version: int,
        winner_memory_id: Optional[str] = None,
        new_summary: Optional[str] = None,
        new_quote: Optional[str] = None,
        source_message_id: Optional[str] = None,
        note: str = "",
        resolved_by: str = "local_ui",
    ) -> Tuple[int, Dict[str, Any]]:
        """Local-only transactional conflict resolution with optimistic concurrency control."""
        if action not in ("select", "unlink", "revise"):
            return (400, {"ok": False, "error": "invalid_action"})
        with self._lock:
            if self.conn.in_transaction:
                return (409, {"ok": False, "error": "caller_transaction_active"})
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                crow = self.conn.execute("SELECT * FROM memory_conflicts WHERE conflict_id = ?", (conflict_id,)).fetchone()
                if not crow:
                    self.conn.rollback()
                    return (404, {"ok": False, "error": "conflict_not_found"})
                if int(crow["version"]) != int(expected_version):
                    self.conn.rollback()
                    return (409, {"ok": False, "error": "conflict_version_changed", "current_version": int(crow["version"])})
                if str(crow["status"]) != "unresolved":
                    self.conn.rollback()
                    return (409, {"ok": False, "error": "conflict_already_resolved", "status": str(crow["status"])})

                a_id = str(crow["memory_a_id"])
                b_id = str(crow["memory_b_id"])
                sp_id = str(crow["space_id"])
                ma = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (a_id,)).fetchone()
                mb = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (b_id,)).fetchone()
                if ma is None or mb is None:
                    self.conn.rollback()
                    return (409, {"ok": False, "error": "conflict_member_missing_or_deleted"})
                if str(ma["status"]) in ("deleted", "superseded") or str(mb["status"]) in ("deleted", "superseded"):
                    self.conn.rollback()
                    return (409, {"ok": False, "error": "conflict_member_already_superseded"})

                ts = now_iso()
                tc_before = self.conn.total_changes
                new_mem_id: Optional[str] = None

                if action == "select":
                    if winner_memory_id not in (a_id, b_id):
                        self.conn.rollback()
                        return (400, {"ok": False, "error": "invalid_winner_memory_id"})
                    loser_id = b_id if winner_memory_id == a_id else a_id
                    self.conn.execute(
                        "UPDATE memory_conflicts SET status = 'resolved_selected', winner_memory_id = ?, "
                        "resolution_note = ?, resolved_by = ?, resolved_at = ?, updated_at = ?, version = version + 1 "
                        "WHERE conflict_id = ?",
                        (winner_memory_id, note, resolved_by, ts, ts, conflict_id),
                    )
                    # Supersede loser while keeping its provenance/evidence intact
                    self.conn.execute(
                        "UPDATE memories SET valid_to = COALESCE(valid_to, ?), status = 'superseded' "
                        "WHERE memory_id = ? AND deleted_at IS NULL",
                        (ts, loser_id),
                    )
                    # P0-3: Transitively expire any other unresolved edges referencing the superseded loser
                    sibs = self._expire_sibling_conflicts_for_superseded_locked(loser_id, conflict_id, ts)
                    # Restore winner (and any sibling whose conflicts are all resolved/unlinked)
                    winner_prev = str(crow["prev_status_a"] if winner_memory_id == a_id else crow["prev_status_b"]) or "active"
                    other_open = self.conn.execute(
                        "SELECT 1 FROM memory_conflicts WHERE status = 'unresolved' "
                        "AND (memory_a_id = ? OR memory_b_id = ?) LIMIT 1",
                        (winner_memory_id, winner_memory_id),
                    ).fetchone()
                    if other_open is None:
                        self.conn.execute(
                            "UPDATE memories SET status = 'active', valid_to = NULL, curation_status = 'user_confirmed' "
                            "WHERE memory_id = ? AND deleted_at IS NULL",
                            (winner_memory_id,),
                        )
                    self._reconcile_conflict_members_locked(sibs)
                    new_mem_id = winner_memory_id

                elif action == "unlink":
                    self.conn.execute(
                        "UPDATE memory_conflicts SET status = 'resolved_unlinked', winner_memory_id = NULL, "
                        "resolution_note = ?, resolved_by = ?, resolved_at = ?, updated_at = ?, version = version + 1 "
                        "WHERE conflict_id = ?",
                        (note, resolved_by, ts, ts, conflict_id),
                    )
                    for mid, prev_st in ((a_id, str(crow["prev_status_a"] or "active")), (b_id, str(crow["prev_status_b"] or "active"))):
                        other_open = self.conn.execute(
                            "SELECT 1 FROM memory_conflicts WHERE status = 'unresolved' "
                            "AND (memory_a_id = ? OR memory_b_id = ?) LIMIT 1",
                            (mid, mid),
                        ).fetchone()
                        if other_open is None:
                            self.conn.execute(
                                "UPDATE memories SET status = ?, valid_to = NULL WHERE memory_id = ? AND deleted_at IS NULL AND status = 'pending_confirm'",
                                (prev_st if prev_st != "deleted" else "active", mid),
                            )

                elif action == "revise":
                    if not (new_summary or "").strip():
                        self.conn.rollback()
                        return (400, {"ok": False, "error": "new_summary_required"})
                    if source_message_id:
                        sm = self.conn.execute("SELECT tombstoned_no_regen, deleted_at FROM messages WHERE message_id = ?", (source_message_id,)).fetchone()
                        if sm is None or sm["deleted_at"] is not None or bool(sm["tombstoned_no_regen"]):
                            self.conn.rollback()
                            return (400, {"ok": False, "error": "source_message_invalid"})
                    base_row = ma
                    red_sum, _ = redact_sensitive_text(str(new_summary).strip())
                    red_quote, _ = redact_sensitive_text(str(new_quote if new_quote is not None else new_summary).strip())
                    new_mem_id = new_id("mem")
                    self.conn.execute(
                        "UPDATE memories SET valid_to = COALESCE(valid_to, ?), status = 'superseded' "
                        "WHERE memory_id IN (?, ?) AND deleted_at IS NULL",
                        (ts, a_id, b_id),
                    )
                    sibs_a = self._expire_sibling_conflicts_for_superseded_locked(a_id, conflict_id, ts)
                    sibs_b = self._expire_sibling_conflicts_for_superseded_locked(b_id, conflict_id, ts)
                    self.conn.execute(
                        """
                        INSERT INTO memories (
                            memory_id, owner_id, space_id, source_message_id, source_agent, speaker,
                            kind, modality, summary, verbatim_quote, span_start, span_end, keywords_json,
                            recorded_at, effective_at, valid_to, supersedes_id, status, pinned,
                            vector_json, vector_model, deleted_at,
                            category, importance, confidence, entities_json, curation_status, turn_key, session_id
                        ) VALUES (?, 'local_user', ?, ?, 'user_revision', 'user', ?, 'actual', ?, ?, 0, ?, ?, ?, ?, NULL, ?, 'active', 0, NULL, NULL, NULL, ?, ?, ?, ?, 'user_confirmed', ?, ?)
                        """,
                        (
                            new_mem_id, sp_id, source_message_id, str(base_row["kind"]),
                            red_sum, red_quote, len(red_quote), str(base_row["keywords_json"] or "[]"),
                            ts, ts, a_id, str(base_row["category"] or ""), base_row["importance"],
                            base_row["confidence"], str(base_row["entities_json"] or "[]"),
                            base_row["turn_key"], base_row["session_id"],
                        ),
                    )
                    if source_message_id:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO curation_sources(memory_id, message_id, relation_type) VALUES (?, ?, 'revision_evidence')",
                            (new_mem_id, source_message_id),
                        )
                    self.conn.execute(
                        "UPDATE memory_conflicts SET status = 'resolved_revised', winner_memory_id = ?, "
                        "resolution_note = ?, resolved_by = ?, resolved_at = ?, updated_at = ?, version = version + 1 "
                        "WHERE conflict_id = ?",
                        (new_mem_id, note, resolved_by, ts, ts, conflict_id),
                    )
                    # Re-evaluate any surviving sibling members from the expired edges against the new revision
                    to_reconcile: List[Tuple[str, str]] = []
                    seen_sibs = set()
                    try:
                        n_ents = json.loads(base_row["entities_json"] or "[]")
                    except Exception:
                        n_ents = []
                    for sid, s_prev in (*sibs_a, *sibs_b):
                        if sid in seen_sibs or sid in (a_id, b_id, new_mem_id):
                            continue
                        seen_sibs.add(sid)
                        s_row = self.conn.execute("SELECT verbatim_quote, summary, entities_json, status, deleted_at FROM memories WHERE memory_id = ?", (sid,)).fetchone()
                        if s_row is None or s_row["deleted_at"] is not None or str(s_row["status"]) in ("deleted", "superseded"):
                            continue
                        try:
                            s_ents = json.loads(s_row["entities_json"] or "[]")
                        except Exception:
                            s_ents = []
                        rel, rel_reason = assess_memory_relation(red_quote, n_ents, str(s_row["verbatim_quote"] or s_row["summary"] or ""), s_ents)
                        if rel == "conflict":
                            self._link_conflict_locked(sp_id, new_mem_id, sid, rel_reason, prev_status_1="active", prev_status_2=s_prev)
                        else:
                            to_reconcile.append((sid, s_prev))
                    self._reconcile_conflict_members_locked(to_reconcile)

                self.conn.commit()
                self.mark_memories_dirty((sp_id,), tc_before=tc_before)
                updated_c = dict(self.conn.execute("SELECT * FROM memory_conflicts WHERE conflict_id = ?", (conflict_id,)).fetchone())
                res_mem = self.get_memory(new_mem_id) if new_mem_id else None
                if res_mem:
                    res_mem.pop("_vector", None)
                return (200, {"ok": True, "conflict": updated_c, "memory": res_mem})
            except Exception:
                if self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

    def find_conflict_candidates(
        self,
        *,
        connection_id: str,
        space_id: str,
        session_id: str,
        source_agent: str,
        source_channel: str,
        turn_key: Optional[str] = None,
        window_seconds: int = 600,
    ) -> List[Dict[str, Any]]:
        """Bounded candidate lookup for conflict detection strictly within the same
        (owner_id, connection_id, space_id) scope.

        - Same real session: always eligible.
        - Same explicit eligible turn_key: cross synthetic/real session ONLY if unambiguous.
        - MCP without explicit turn_key: inspect recent memories from the single unambiguous
          real session in the same (connection_id, space_id) within `window_seconds`.
          Never merges or conflicts across ambiguous multiple real sessions!
        """
        if not connection_id or not space_id or not session_id:
            return []
        syn_mcp_sid = synthetic_mcp_session_id(connection_id, space_id)
        cutoff = (datetime.now(TZ8) - timedelta(seconds=window_seconds)).isoformat(timespec="seconds")
        with self._lock:
            rows = self.conn.execute(
                "SELECT m.*, sm.connection_id AS src_connection_id "
                "FROM memories m LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
                "WHERE m.deleted_at IS NULL AND m.status IN ('active', 'pending_confirm') "
                "AND m.space_id = ? AND m.recorded_at >= ? "
                "ORDER BY m.recorded_at DESC LIMIT 60",
                (space_id, cutoff),
            ).fetchall()

            def _row_ok(r: sqlite3.Row) -> bool:
                if str(r["source_agent"] or "") != str(source_agent):
                    return False
                if r["source_message_id"] is not None:
                    if r["src_connection_id"] is None or str(r["src_connection_id"]) != str(connection_id):
                        return False
                else:
                    return str(r["session_id"] or "") == str(session_id)
                return True

            eligible_rows = [r for r in rows if _row_ok(r)]
            same_session_hits = [r for r in eligible_rows if str(r["session_id"] or "") == str(session_id)]

            cross_hits: List[sqlite3.Row] = []
            if turn_key and is_cross_session_mcp_eligible_turn_key(turn_key):
                real_sids = self._real_sessions_for_turn_key_locked(
                    connection_id, space_id, turn_key, syn_mcp_sid, source_agent=source_agent
                )
                if source_channel == "mcp" and str(session_id) == syn_mcp_sid and len(real_sids) == 1:
                    only_sid = next(iter(real_sids))
                    cross_hits = [r for r in eligible_rows if str(r["turn_key"] or "") == str(turn_key) and str(r["session_id"] or "") == only_sid]
                elif source_channel == "hook" and str(session_id) != syn_mcp_sid and not (real_sids - {str(session_id)}):
                    cross_hits = [r for r in eligible_rows if str(r["turn_key"] or "") == str(turn_key) and str(r["session_id"] or "") == syn_mcp_sid]
            elif source_channel == "mcp" and str(session_id) == syn_mcp_sid:
                # MCP omitted explicit turn_key: check recent memories in the single unambiguous
                # real session for this (connection_id, space_id) inside window_seconds.
                real_sids = {
                    str(r["session_id"]) for r in eligible_rows
                    if r["session_id"] and str(r["session_id"]) != syn_mcp_sid
                }
                if len(real_sids) == 1:
                    only_sid = next(iter(real_sids))
                    cross_hits = [r for r in eligible_rows if str(r["session_id"] or "") == only_sid]
            elif source_channel == "hook" and str(session_id) != syn_mcp_sid:
                # Hook arrived after MCP without turn_key: check synthetic MCP memories only if
                # no other real session is active in this (connection_id, space_id) window.
                other_real = {
                    str(r["session_id"]) for r in eligible_rows
                    if r["session_id"] and str(r["session_id"]) not in (syn_mcp_sid, str(session_id))
                }
                if not other_real:
                    cross_hits = [r for r in eligible_rows if str(r["session_id"] or "") == syn_mcp_sid]

            seen_mids = set()
            out: List[Dict[str, Any]] = []
            for r in (*same_session_hits, *cross_hits):
                mid = str(r["memory_id"])
                if mid in seen_mids:
                    continue
                seen_mids.add(mid)
                out.append(self._row_to_memory(self.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()))
            return out

    def confirm_or_pin_memory(self, memory_id: str, pinned: Optional[bool] = None, confirm: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT space_id FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
            tc_before = self.conn.total_changes
            if pinned is not None:
                self.conn.execute("UPDATE memories SET pinned = ? WHERE memory_id = ? AND deleted_at IS NULL", (1 if pinned else 0, memory_id))
            if confirm:
                self.conn.execute("UPDATE memories SET status = 'active', curation_status = 'user_confirmed' WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,))
            self.conn.commit()
            if row:
                self.mark_memories_dirty((row["space_id"],), tc_before=tc_before)
            else:
                self.mark_memories_dirty()
            return self.get_memory(memory_id)

    def _erase_memory(self, memory_id: str, ts: str) -> None:
        self._release_conflicts_for_memory_locked(memory_id, ts, status_label="peer_deleted")
        self.conn.execute("UPDATE memories SET deleted_at = ?, status = 'deleted', summary = '', verbatim_quote = '', keywords_json = '[]', vector_json = NULL, curation_json = NULL WHERE memory_id = ?", (ts, memory_id))
        self.conn.execute("DELETE FROM memory_deliveries WHERE memory_id = ?", (memory_id,))
        self.conn.execute("DELETE FROM curation_sources WHERE memory_id = ?", (memory_id,))

    def _memories_for_source(self, message_id: str) -> List[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT memory_id FROM memories WHERE source_message_id = ? AND deleted_at IS NULL "
            "UNION SELECT memory_id FROM curation_sources WHERE message_id = ?", (message_id, message_id))]

    def delete_memory(self, memory_id: str, mode: str = "memory_and_source") -> Dict[str, Any]:
        with self._lock:
            r = self.conn.execute("SELECT source_message_id FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
            if not r:
                return {"deleted": False, "reason": "not_found"}
            ts = now_iso()
            src_msg_id = r["source_message_id"]
            sources = {r[0] for r in self.conn.execute("SELECT message_id FROM curation_sources WHERE memory_id = ?", (memory_id,))}
            if src_msg_id:
                sources.add(src_msg_id)
            self._erase_memory(memory_id, ts)
            if sources:
                self._cancel_active_tasks_locked("source_deleted", message_ids=list(sources), scrub_payload=True)
            for message_id in sources:
                if mode == "memory_only":
                    self.conn.execute("UPDATE messages SET tombstoned_no_regen = 1 WHERE message_id = ?", (message_id,))
                else:
                    self.conn.execute("UPDATE messages SET deleted_at = ?, tombstoned_no_regen = 1, text = '' WHERE message_id = ?", (ts, message_id))
                    for linked in self._memories_for_source(message_id):
                        self._erase_memory(linked, ts)
            self.conn.commit()
            self.mark_memories_dirty()
            return {"deleted": True, "mode": mode, "memory_id": memory_id, "source_message_affected": src_msg_id, "boundary_note": "已清除本机原文/记忆/向量与引用记录；本机删除无法撤回已发送到远端宿主的副本或用户另存备份。"}

    def delete_session_cascade(
        self,
        session_id: str,
        space_id: Optional[str] = None,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            # A retry must still identify the same session after a tombstone
            # is committed. Never widen an unresolved request to the host ID.
            zero = {"deleted_messages": 0, "deleted_memories": 0}
            if self.conn.in_transaction:
                return {"ok": False, "error": "caller_transaction_active", **zero}
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row, err, cands = self.resolve_session_scope(
                    session_id,
                    space_id=space_id,
                    connection_id=connection_id,
                    include_deleted=True,
                )
                if err:
                    self.conn.rollback()
                    if err == "session_ambiguous":
                        safe = [
                            {k: c[k] for k in ("internal_session_id", "space_id", "connection_id")}
                            for c in cands
                            if c["deleted_at"] is None
                        ]
                        return {"ok": False, "error": err, "candidates": safe, **zero}
                    return {"ok": False, "error": err, **zero}
                if row is None:
                    self.conn.rollback()
                    return {"ok": False, "error": "session_not_found", **zero}
                if row["deleted_at"] is not None:
                    # Idempotent replay: do not re-timestamp tombstones or recount old rows.
                    self.conn.rollback()
                    return {"ok": True, **zero}

                scope = (row["owner_id"], row["space_id"], row["connection_id"], row["session_id"])
                predicate = (
                    "owner_id = ? AND space_id = ? AND connection_id = ? "
                    "AND session_id = ? AND deleted_at IS NULL"
                )
                msg_ids = [
                    r["message_id"]
                    for r in self.conn.execute("SELECT message_id FROM messages WHERE " + predicate, scope)
                ]
                mem_ids = {mem for mid in msg_ids for mem in self._memories_for_source(mid)}
                ts = now_iso()
                for mem_id in mem_ids:
                    self._erase_memory(mem_id, ts)
                for start in range(0, len(msg_ids), 500):
                    self._cancel_active_tasks_locked(
                        "session_deleted", message_ids=msg_ids[start:start + 500], scrub_payload=True
                    )
                self.conn.execute(
                    "UPDATE messages SET deleted_at = ?, tombstoned_no_regen = 1, text = '' WHERE " + predicate,
                    (ts, *scope),
                )
                self.conn.execute(
                    "UPDATE sessions SET deleted_at = ?, title = '' WHERE internal_session_id = ?",
                    (ts, row["internal_session_id"]),
                )
                self.conn.commit()
            except Exception:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise
            self.mark_memories_dirty()
            return {"ok": True, "deleted_messages": len(msg_ids), "deleted_memories": len(mem_ids)}

    def record_delivery(self, memory_id: str, connection_id: str, agent_type: str, space_id: str, session_id: str, query_preview: str, delivered_snippet: str, match_clues: Sequence[str], raw_score: Optional[float] = None) -> str:
        did = new_id("dlv")
        red_q, _ = redact_sensitive_text(query_preview[:120])
        with self._lock:
            tc_before = self.conn.total_changes
            self.conn.execute(
                "INSERT INTO memory_deliveries (delivery_id, memory_id, connection_id, agent_type, space_id, session_id, query_preview, delivered_snippet, delivery_status, match_clues_json, raw_score, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'provided_to_agent', ?, ?, ?)",
                (did, memory_id, connection_id, agent_type, space_id, session_id, red_q, delivered_snippet, json.dumps(list(match_clues), ensure_ascii=False), raw_score, now_iso()),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
        return did

    def commit_ingested_memory_if_authorized(
        self,
        *,
        connection_id: str,
        space_id: str,
        session_id: str,
        role: str,
        source_channel: str,
        source_message_id: str,
        expected_msg_version: int,
        expected_msg_text: str,
        require_auto_extract: bool,
        mode: str,
        summary: Optional[str] = None,
        verbatim_quote: Optional[str] = None,
        source_agent: str = "manual",
        speaker: str = "user",
        kind: str = "fact",
        modality: str = "actual",
        keywords: Optional[Sequence[str]] = None,
        recorded_at: Optional[str] = None,
        effective_at: Optional[str] = None,
        status: str = "active",
        vector: Optional[List[float]] = None,
        vector_model: Optional[str] = None,
        category: str = "",
        importance: Optional[float] = None,
        confidence: Optional[float] = None,
        entities: Optional[Sequence[str]] = None,
        curation_status: str = "pending_semantic",
        turn_key: Optional[str] = None,
        target_memory_id: Optional[str] = None,
        expected_target_sig: Optional[str] = None,
        expected_target_curation_statuses: Optional[Sequence[str]] = None,
        task_message_id: Optional[str] = None,
        expected_lease_owner: Optional[str] = None,
        expected_permission_epoch: Optional[int] = None,
        expected_scope_epochs: Optional[Dict[str, int]] = None,
        candidate_conflict_memory_ids: Optional[Sequence[str]] = None,
        link_evidence_message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically re-verify privacy, pause, connection auth/perms, space/session/message
        status & version, optional task lease/permission epoch, and optional target memory
        version in ONE short BEGIN IMMEDIATE transaction before creating or updating a
        long-term memory and completing its extraction task.

        Never called while holding any DB write lock during UIE/BGE inference.
        """
        with self._lock:
            if self.conn.in_transaction:
                return {"committed": False, "reason": "caller_transaction_active", "memory": None}
            started_tx = False
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            except sqlite3.OperationalError as exc:
                reason = "db_busy" if _is_sqlite_busy_error(exc) else "db_error"
                return {"committed": False, "reason": reason, "memory": None}

            def _abort(reason: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                out: Dict[str, Any] = {"committed": False, "reason": reason, "memory": None}
                if extra:
                    out.update(extra)
                return out

            def _complete_task_locked(result_mem_id: Optional[str], action: str, ts_val: str) -> None:
                if not task_message_id:
                    return
                if expected_lease_owner:
                    self.conn.execute(
                        "UPDATE extraction_tasks SET status = 'completed', extract_required = 0, "
                        "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                        "result_memory_id = ?, result_action = ?, last_error_code = NULL, "
                        "payload_json = '{}', updated_at = ? "
                        "WHERE message_id = ? AND lease_owner = ?",
                        (result_mem_id, action, ts_val, task_message_id, expected_lease_owner),
                    )
                else:
                    self.conn.execute(
                        "UPDATE extraction_tasks SET status = 'completed', extract_required = 0, "
                        "lease_owner = NULL, lease_until = NULL, next_retry_at = NULL, "
                        "result_memory_id = ?, result_action = ?, last_error_code = NULL, "
                        "payload_json = '{}', updated_at = ? "
                        "WHERE message_id = ?",
                        (result_mem_id, action, ts_val, task_message_id),
                    )

            try:
                st_rows = {
                    str(r["key"]): json.loads(r["value_json"])
                    for r in self.conn.execute(
                        "SELECT key, value_json FROM settings WHERE key IN ('private_mode', 'paused_manual', 'paused_until', 'permission_epoch')"
                    ).fetchall()
                }
                if st_rows.get("private_mode"):
                    return _abort("blocked_private_mode")
                pu = st_rows.get("paused_until")
                paused_until_active = False
                if pu:
                    try:
                        paused_until_active = datetime.fromisoformat(pu) > datetime.now(TZ8)
                    except Exception:
                        paused_until_active = False
                if st_rows.get("paused_manual") or paused_until_active:
                    return _abort("paused_or_private_mode")

                live_epoch = int(st_rows.get("permission_epoch", 0) or 0)
                if expected_permission_epoch is not None and live_epoch != int(expected_permission_epoch):
                    return _abort("permission_epoch_changed")

                if expected_scope_epochs:
                    live_scope_epochs = self._get_scope_epochs_locked(space_id, session_id, connection_id, role)
                    for sk, exp_e in expected_scope_epochs.items():
                        if live_scope_epochs.get(sk, 0) != int(exp_e):
                            return _abort("permission_epoch_changed")

                if task_message_id and expected_lease_owner:
                    trow_l = self.conn.execute(
                        "SELECT status, lease_owner, lease_until, permission_epoch, scope_epochs_json FROM extraction_tasks WHERE message_id = ?",
                        (task_message_id,),
                    ).fetchone()
                    if trow_l is None:
                        return _abort("task_missing")
                    if str(trow_l["status"]) != "leased" or str(trow_l["lease_owner"] or "") != str(expected_lease_owner):
                        return _abort("task_lease_lost")
                    if trow_l["lease_until"]:
                        try:
                            if datetime.fromisoformat(str(trow_l["lease_until"])) <= datetime.now(TZ8):
                                return _abort("task_lease_expired")
                        except Exception:
                            pass
                    if expected_permission_epoch is not None and int(trow_l["permission_epoch"] or 0) != int(expected_permission_epoch):
                        return _abort("permission_epoch_changed")
                    if trow_l["scope_epochs_json"]:
                        try:
                            task_se = json.loads(trow_l["scope_epochs_json"] or "{}")
                        except Exception:
                            task_se = {}
                        if task_se:
                            live_se = self._get_scope_epochs_locked(space_id, session_id, connection_id, role)
                            for sk, exp_e in task_se.items():
                                if live_se.get(sk, 0) != int(exp_e):
                                    return _abort("permission_epoch_changed")

                crow = self.conn.execute(
                    "SELECT authorized, status, allowed_spaces_json, perms_json FROM connections WHERE connection_id = ?",
                    (connection_id,),
                ).fetchone()
                if crow is None or not bool(crow["authorized"]) or crow["status"] in ("paused", "disconnected"):
                    return _abort("connection_not_authorized_or_paused")
                allowed_spaces = json.loads(crow["allowed_spaces_json"] or "[]")
                if space_id not in allowed_spaces:
                    return _abort("space_not_authorized_for_connection")
                perms = json.loads(crow["perms_json"] or "{}")
                if role == "user" and not perms.get("save_user", True):
                    return _abort("save_user_disabled")
                if role == "assistant" and not perms.get("save_assistant", True):
                    return _abort("save_assistant_disabled")
                if require_auto_extract and not perms.get("auto_extract", True):
                    return _abort("auto_extract_disabled")

                sp_row = self.conn.execute("SELECT excluded FROM spaces WHERE space_id = ?", (space_id,)).fetchone()
                if sp_row is None or bool(sp_row["excluded"]):
                    return _abort("space_excluded")

                isid_c = internal_session_id("local_user", space_id, connection_id, session_id)
                sess_row = self.conn.execute(
                    "SELECT excluded, deleted_at FROM sessions WHERE internal_session_id = ?",
                    (isid_c,),
                ).fetchone()
                if sess_row is None or bool(sess_row["excluded"]) or sess_row["deleted_at"] is not None:
                    return _abort("session_excluded_or_deleted")

                mrow = self.conn.execute(
                    "SELECT connection_id, session_id, space_id, role, msg_version, text, tombstoned_no_regen, deleted_at "
                    "FROM messages WHERE message_id = ?",
                    (source_message_id,),
                ).fetchone()
                if mrow is None or mrow["deleted_at"] is not None or bool(mrow["tombstoned_no_regen"]):
                    return _abort("source_message_deleted_or_tombstoned")
                if (
                    str(mrow["connection_id"]) != str(connection_id)
                    or str(mrow["session_id"]) != str(session_id)
                    or str(mrow["space_id"]) != str(space_id)
                    or str(mrow["role"]) != str(role)
                    or int(mrow["msg_version"]) != int(expected_msg_version)
                    or str(mrow["text"]) != str(expected_msg_text)
                ):
                    return _abort("source_message_version_changed")

                if mode == "create":
                    if source_channel == "hook" and turn_key:
                        syn_mcp_sid = synthetic_mcp_session_id(connection_id, space_id)
                        dup_candidates = self.conn.execute(
                            "SELECT m.memory_id, m.source_message_id, m.source_agent, m.session_id, "
                            "m.verbatim_quote, m.summary, m.entities_json, sm.connection_id AS src_connection_id "
                            "FROM memories m LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
                            "WHERE m.deleted_at IS NULL AND m.status != 'superseded' "
                            "AND m.space_id = ? AND m.turn_key = ? AND m.curation_status = 'llm_curated' "
                            "ORDER BY m.recorded_at DESC",
                            (space_id, turn_key),
                        ).fetchall()
                        allow_syn = is_cross_session_mcp_eligible_turn_key(turn_key)
                        other_real_sids = (
                            self._real_sessions_for_turn_key_locked(
                                connection_id, space_id, turn_key, syn_mcp_sid, source_agent=source_agent
                            ) - {str(session_id)}
                            if allow_syn
                            else set()
                        )
                        matched_dup_id: Optional[str] = None
                        for dr in dup_candidates:
                            if str(dr["source_agent"] or "") != str(source_agent):
                                continue
                            d_sid = dr["session_id"]
                            if not d_sid:
                                continue
                            d_src_msg = dr["source_message_id"]
                            d_src_conn = dr["src_connection_id"]
                            if d_src_msg is not None:
                                if d_src_conn is None or str(d_src_conn) != str(connection_id):
                                    continue
                                sid_ok = (str(d_sid) == str(session_id)) or (
                                    allow_syn and str(d_sid) == syn_mcp_sid and not other_real_sids
                                )
                            else:
                                sid_ok = (str(d_sid) == str(session_id))
                            if not sid_ok:
                                continue
                            try:
                                d_ents = json.loads(dr["entities_json"] or "[]")
                            except Exception:
                                d_ents = []
                            if turn_content_matches(
                                verbatim_quote or summary or "",
                                entities,
                                str(dr["verbatim_quote"] or ""),
                                str(dr["summary"] or ""),
                                d_ents,
                            ):
                                matched_dup_id = str(dr["memory_id"])
                                break
                        if matched_dup_id is not None:
                            ts_dup = now_iso()
                            tc_before = self.conn.total_changes
                            if source_message_id:
                                self.conn.execute(
                                    "INSERT OR IGNORE INTO curation_sources(memory_id, message_id, relation_type) VALUES (?, ?, 'corroborating')",
                                    (matched_dup_id, source_message_id),
                                )
                            _complete_task_locked(matched_dup_id, "skipped_duplicate", ts_dup)
                            self.conn.commit()
                            started_tx = False
                            self._note_non_memory_commit(tc_before)
                            return {
                                "committed": False,
                                "reason": "skipped_duplicate_hook",
                                "skipped_duplicate_hook": True,
                                "existing_memory_id": matched_dup_id,
                                "memory": None,
                            }

                    red_sum, _ = redact_sensitive_text(summary or "")
                    red_quote, _ = redact_sensitive_text(verbatim_quote or "")
                    ts = recorded_at or now_iso()
                    eff = effective_at or ts

                    # Re-check conflicts atomically inside BEGIN IMMEDIATE against authorized scope
                    conflict_peers: List[Tuple[str, str, str]] = []
                    cand_ids = [str(c) for c in (candidate_conflict_memory_ids or ()) if c]
                    cand_text = red_quote or red_sum
                    # Always inspect recent memories in the authorized scope so concurrent writes cannot miss a conflict
                    syn_mcp_sid = synthetic_mcp_session_id(connection_id, space_id)
                    cutoff_c = (datetime.now(TZ8) - timedelta(seconds=600)).isoformat(timespec="seconds")
                    scope_rows = self.conn.execute(
                        "SELECT m.memory_id, m.source_message_id, m.source_agent, m.session_id, m.turn_key, "
                        "m.verbatim_quote, m.summary, m.entities_json, m.keywords_json, m.status, "
                        "sm.connection_id AS src_connection_id "
                        "FROM memories m LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
                        "WHERE m.deleted_at IS NULL AND m.status IN ('active', 'pending_confirm') "
                        "AND m.space_id = ? AND (m.recorded_at >= ? OR m.turn_key = ?)",
                        (space_id, cutoff_c, turn_key or ""),
                    ).fetchall()
                    allow_syn_c = bool(turn_key and is_cross_session_mcp_eligible_turn_key(turn_key))
                    if allow_syn_c:
                        tk_real_sids = self._real_sessions_for_turn_key_locked(
                            connection_id, space_id, turn_key or "", syn_mcp_sid, source_agent=source_agent
                        )
                    else:
                        tk_real_sids = set()
                    # For MCP without explicit turn_key, identify recent real sessions in this (connection_id, space_id)
                    recent_real_sids = {
                        str(r["session_id"]) for r in scope_rows
                        if r["source_message_id"] is not None
                        and r["src_connection_id"] is not None
                        and str(r["src_connection_id"]) == str(connection_id)
                        and str(r["source_agent"] or "") == str(source_agent)
                        and r["session_id"]
                        and str(r["session_id"]) != syn_mcp_sid
                    }
                    seen_cids = set()
                    for cr in scope_rows:
                        cmid = str(cr["memory_id"])
                        if cmid in seen_cids:
                            continue
                        if str(cr["source_agent"] or "") != str(source_agent):
                            continue
                        c_sid = str(cr["session_id"] or "")
                        if not c_sid:
                            continue
                        if cr["source_message_id"] is not None:
                            if cr["src_connection_id"] is None or str(cr["src_connection_id"]) != str(connection_id):
                                continue
                            if c_sid == str(session_id):
                                in_scope = True
                            elif allow_syn_c and str(cr["turn_key"] or "") == str(turn_key):
                                if source_channel == "mcp" and str(session_id) == syn_mcp_sid:
                                    in_scope = (len(tk_real_sids) == 1 and c_sid == next(iter(tk_real_sids)))
                                elif source_channel == "hook" and str(session_id) != syn_mcp_sid:
                                    in_scope = (c_sid == syn_mcp_sid and not (tk_real_sids - {str(session_id)}))
                                else:
                                    in_scope = False
                            elif source_channel == "mcp" and str(session_id) == syn_mcp_sid:
                                in_scope = (len(recent_real_sids) == 1 and c_sid == next(iter(recent_real_sids)))
                            elif source_channel == "hook" and str(session_id) != syn_mcp_sid:
                                in_scope = (c_sid == syn_mcp_sid and not (recent_real_sids - {str(session_id)}))
                            else:
                                in_scope = False
                        else:
                            in_scope = (c_sid == str(session_id))
                        if not in_scope and cmid not in cand_ids:
                            continue
                        if not in_scope:
                            continue
                        try:
                            c_ents = json.loads(cr["entities_json"] or "[]")
                        except Exception:
                            c_ents = []
                        try:
                            c_kws = json.loads(cr["keywords_json"] or "[]")
                        except Exception:
                            c_kws = []
                        rel, rel_reason = assess_memory_relation(
                            cand_text,
                            entities,
                            str(cr["verbatim_quote"] or cr["summary"] or ""),
                            c_ents,
                            keywords_a=keywords,
                            keywords_b=c_kws,
                        )
                        if rel == "conflict":
                            seen_cids.add(cmid)
                            conflict_peers.append((cmid, str(cr["status"] or "active"), rel_reason))

                    eff_status_mem = "pending_confirm" if conflict_peers else status
                    mid = new_id("mem")
                    tc_before = self.conn.total_changes
                    self.conn.execute(
                        """
                        INSERT INTO memories (
                            memory_id, owner_id, space_id, source_message_id, source_agent, speaker,
                            kind, modality, summary, verbatim_quote, span_start, span_end, keywords_json,
                            recorded_at, effective_at, valid_to, supersedes_id, status, pinned,
                            vector_json, vector_model, deleted_at,
                            category, importance, confidence, entities_json, curation_status, turn_key, session_id
                        ) VALUES (?, 'local_user', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, NULL, NULL, ?, 0, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mid, space_id, source_message_id, source_agent, speaker, kind, modality,
                            red_sum, red_quote, len(red_quote),
                            json.dumps(list(keywords or []), ensure_ascii=False),
                            ts, eff, eff_status_mem,
                            json.dumps(vector) if vector is not None else None, vector_model,
                            category or "", importance, confidence,
                            json.dumps(list(entities or []), ensure_ascii=False),
                            curation_status, turn_key, session_id,
                        ),
                    )
                    conflict_ids_out: List[str] = []
                    for peer_id, peer_prev_st, c_reason in conflict_peers:
                        self._link_conflict_locked(space_id, mid, peer_id, c_reason, prev_status_1=status, prev_status_2=peer_prev_st)
                        conflict_ids_out.append(peer_id)
                    _complete_task_locked(mid, "conflict_created" if conflict_peers else "created", now_iso())
                    self.conn.commit()
                    started_tx = False
                    self.mark_memories_dirty((space_id,), tc_before=tc_before)
                    return {
                        "committed": True,
                        "reason": None,
                        "memory": self.get_memory(mid),
                        "conflict_memory_ids": conflict_ids_out,
                    }

                if mode == "update_metadata":
                    if not target_memory_id:
                        return _abort("target_memory_missing")
                    trow = self.conn.execute(
                        "SELECT m.memory_id, m.space_id, m.source_message_id, m.source_agent, m.session_id, "
                        "m.turn_key, m.status, m.modality, m.deleted_at, "
                        "m.summary, m.verbatim_quote, m.keywords_json, m.entities_json, m.category, "
                        "m.recorded_at, m.effective_at, m.supersedes_id, m.curation_json, m.curation_status, "
                        "sm.connection_id AS src_connection_id "
                        "FROM memories m LEFT JOIN messages sm ON sm.message_id = m.source_message_id "
                        "WHERE m.memory_id = ?",
                        (target_memory_id,),
                    ).fetchone()
                    if trow is None or trow["deleted_at"] is not None or trow["status"] in ("deleted", "superseded"):
                        return _abort("target_memory_deleted_or_superseded")
                    if str(trow["space_id"]) != str(space_id):
                        return _abort("target_memory_space_changed")
                    if expected_target_curation_statuses is not None:
                        if str(trow["curation_status"] or "") not in set(expected_target_curation_statuses):
                            return _abort("target_memory_version_changed")
                    # Atomic origin check: prevent cross-connection, cross-agent, cross-session, or unrelated-text overwrites.
                    t_src = trow["source_message_id"]
                    t_src_conn = trow["src_connection_id"]
                    t_agent = str(trow["source_agent"] or "")
                    t_sid = str(trow["session_id"] or "")
                    t_tk = str(trow["turn_key"] or "")
                    syn_mcp_sid = synthetic_mcp_session_id(connection_id, space_id)
                    if source_agent and source_agent != "manual" and t_agent != str(source_agent):
                        return _abort("target_memory_origin_mismatch")
                    if not t_sid:
                        return _abort("target_memory_origin_mismatch")
                    if t_src is not None:
                        if t_src_conn is None or str(t_src_conn) != str(connection_id):
                            return _abort("target_memory_origin_mismatch")
                        if t_sid != str(session_id):
                            syn_ok = (
                                source_channel == "mcp"
                                and str(session_id) == syn_mcp_sid
                                and bool(turn_key)
                                and t_tk == str(turn_key)
                                and is_cross_session_mcp_eligible_turn_key(t_tk)
                            )
                            if not syn_ok:
                                return _abort("target_memory_origin_mismatch")
                            # Ambiguity guard inside BEGIN IMMEDIATE across BOTH messages and memories
                            real_sids = self._real_sessions_for_turn_key_locked(
                                connection_id, space_id, t_tk, syn_mcp_sid, source_agent=t_agent
                            )
                            if len(real_sids) != 1 or next(iter(real_sids)) != t_sid:
                                return _abort("target_memory_ambiguous")
                    else:
                        if t_sid != str(session_id):
                            return _abort("target_memory_origin_mismatch")
                    if verbatim_quote is not None:
                        try:
                            t_ents = json.loads(trow["entities_json"] or "[]")
                        except Exception:
                            t_ents = []
                        if not turn_content_matches(
                            verbatim_quote,
                            entities,
                            str(trow["verbatim_quote"] or ""),
                            str(trow["summary"] or ""),
                            t_ents,
                        ):
                            return _abort("target_memory_content_mismatch")
                    live_sig = memory_version_sig(
                        space_id=trow["space_id"],
                        status=trow["status"],
                        modality=trow["modality"],
                        summary=trow["summary"],
                        verbatim_quote=trow["verbatim_quote"],
                        keywords_json=trow["keywords_json"],
                        entities_json=trow["entities_json"],
                        category=trow["category"],
                        recorded_at=trow["recorded_at"],
                        effective_at=trow["effective_at"],
                        supersedes_id=trow["supersedes_id"],
                        curation_json=trow["curation_json"],
                    )
                    if expected_target_sig is not None and live_sig != expected_target_sig:
                        return _abort("target_memory_version_changed")
                    t_src = trow["source_message_id"]
                    if t_src and str(t_src) != str(source_message_id):
                        ts_row = self.conn.execute(
                            "SELECT tombstoned_no_regen, deleted_at FROM messages WHERE message_id = ?",
                            (t_src,),
                        ).fetchone()
                        if ts_row is not None and (bool(ts_row["tombstoned_no_regen"]) or ts_row["deleted_at"] is not None):
                            return _abort("target_source_message_deleted_or_tombstoned")

                    sets: List[str] = []
                    params: List[Any] = []
                    # Preserve original summary consistent with original verbatim_quote when merging
                    # a secondary corroborating message (never let summary contradict its quote!).
                    is_same_source = (t_src is not None and str(t_src) == str(source_message_id))
                    if summary is not None and is_same_source:
                        red_sum, _ = redact_sensitive_text(summary.strip())
                        sets.append("summary = ?")
                        params.append(red_sum)
                    if keywords is not None:
                        clean_kw = sanitize_semantic_tags(keywords, max_count=8, max_len=40, drop_noise=False)
                        sets.append("keywords_json = ?")
                        params.append(json.dumps(clean_kw, ensure_ascii=False))
                    if category is not None:
                        sets.append("category = ?")
                        params.append(category.strip()[:40])
                    if importance is not None:
                        sets.append("importance = ?")
                        params.append(round(max(0.0, min(1.0, float(importance))), 4))
                    if confidence is not None:
                        sets.append("confidence = ?")
                        params.append(round(max(0.0, min(1.0, float(confidence))), 4))
                    if entities is not None:
                        clean_ent = sanitize_semantic_tags(entities, max_count=16, max_len=60, drop_noise=False)
                        sets.append("entities_json = ?")
                        params.append(json.dumps(clean_ent, ensure_ascii=False))
                    if curation_status is not None:
                        sets.append("curation_status = ?")
                        params.append(curation_status)
                    if vector is not None and is_same_source:
                        sets.append("vector_json = ?")
                        params.append(json.dumps(vector))
                        sets.append("vector_model = ?")
                        params.append(vector_model)
                    tc_before = self.conn.total_changes
                    if sets:
                        params.append(target_memory_id)
                        self.conn.execute(
                            f"UPDATE memories SET {', '.join(sets)} WHERE memory_id = ? AND deleted_at IS NULL",
                            params,
                        )
                    ev_link_id = link_evidence_message_id or (source_message_id if not is_same_source else None)
                    if ev_link_id:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO curation_sources(memory_id, message_id, relation_type) VALUES (?, ?, 'corroborating')",
                            (target_memory_id, ev_link_id),
                        )
                    _complete_task_locked(target_memory_id, "updated", now_iso())
                    self.conn.commit()
                    started_tx = False
                    self.mark_memories_dirty((space_id,), tc_before=tc_before)
                    return {"committed": True, "reason": None, "memory": self.get_memory(target_memory_id)}

                return _abort("invalid_commit_mode")
            except sqlite3.OperationalError as exc:
                return _abort("db_busy" if _is_sqlite_busy_error(exc) else "db_error")
            except Exception:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

    def _filter_excluded_session_spaces_locked(
        self,
        session_refs: Sequence[str],
        spaces: Sequence[str],
        *,
        connection_id: Optional[str] = None,
        primary_session_ref: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        """Partition candidate spaces into (allowed_spaces, excluded_spaces)
        using strictly scoped session identity (owner_id, space_id, connection_id, session_id)
        or exact internal_session_id lookup."""
        refs = [str(s).strip() for s in session_refs if s and str(s).strip()]
        sp_list = [str(s).strip() for s in spaces if s and str(s).strip()]
        if not refs or not sp_list:
            return (list(sp_list), [])
        primary = str(primary_session_ref).strip() if primary_session_ref else None
        blocked_spaces: set[str] = set()
        for ref in refs:
            by_internal = self.conn.execute(
                "SELECT space_id, connection_id, excluded, deleted_at FROM sessions WHERE internal_session_id = ?",
                (ref,),
            ).fetchone()
            if by_internal is not None:
                if bool(by_internal["excluded"]) or by_internal["deleted_at"] is not None:
                    ref_sp = str(by_internal["space_id"])
                    ref_cid = str(by_internal["connection_id"])
                    if primary is not None and ref == primary and (connection_id is None or ref_cid == str(connection_id)):
                        return ([], list(sp_list))
                    if ref_sp in sp_list:
                        blocked_spaces.add(ref_sp)
                continue
            clauses = [
                "owner_id = 'local_user'",
                "session_id = ?",
                "(excluded = 1 OR deleted_at IS NOT NULL)",
            ]
            params: List[Any] = [ref]
            if connection_id is not None:
                clauses.append("connection_id = ?")
                params.append(str(connection_id))
            ph = ",".join("?" for _ in sp_list)
            clauses.append(f"space_id IN ({ph})")
            params.extend(sp_list)
            rows = self.conn.execute(
                f"SELECT DISTINCT space_id FROM sessions WHERE {' AND '.join(clauses)}",
                tuple(params),
            ).fetchall()
            for r in rows:
                blocked_spaces.add(str(r["space_id"]))
        allowed = [s for s in sp_list if s not in blocked_spaces]
        excluded = [s for s in sp_list if s in blocked_spaces]
        return (allowed, excluded)

    def filter_excluded_session_spaces(
        self,
        session_ids: Sequence[str],
        spaces: Sequence[str],
        *,
        connection_id: Optional[str] = None,
        primary_session_ref: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> Tuple[List[str], List[str]]:
        with _acquire_lock_budget(self._lock, deadline):
            return self._filter_excluded_session_spaces_locked(
                session_ids,
                spaces,
                connection_id=connection_id,
                primary_session_ref=primary_session_ref,
            )

    def has_excluded_session(
        self,
        session_ids: Sequence[str],
        *,
        space_id: Optional[str] = None,
        space_ids: Optional[Sequence[str]] = None,
        connection_id: Optional[str] = None,
        primary_session_ref: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        sids = [str(s).strip() for s in session_ids if s and str(s).strip()]
        if not sids:
            return False
        if space_id is not None:
            target_spaces = [str(space_id).strip()] if str(space_id).strip() else []
        elif space_ids is not None:
            target_spaces = [str(s).strip() for s in space_ids if s and str(s).strip()]
        else:
            target_spaces = []
        with _acquire_lock_budget(self._lock, deadline):
            if target_spaces:
                _allowed, excluded = self._filter_excluded_session_spaces_locked(
                    sids,
                    target_spaces,
                    connection_id=connection_id,
                    primary_session_ref=primary_session_ref,
                )
                return bool(excluded)
            for ref in sids:
                by_internal = self.conn.execute(
                    "SELECT connection_id, excluded, deleted_at FROM sessions WHERE internal_session_id = ?",
                    (ref,),
                ).fetchone()
                if by_internal is not None:
                    if (bool(by_internal["excluded"]) or by_internal["deleted_at"] is not None) and (
                        connection_id is None or str(by_internal["connection_id"]) == str(connection_id)
                    ):
                        return True
                    continue
                clauses = [
                    "owner_id = 'local_user'",
                    "session_id = ?",
                    "(excluded = 1 OR deleted_at IS NOT NULL)",
                ]
                params: List[Any] = [ref]
                if connection_id is not None:
                    clauses.append("connection_id = ?")
                    params.append(str(connection_id))
                row = self.conn.execute(
                    f"SELECT 1 FROM sessions WHERE {' AND '.join(clauses)} LIMIT 1",
                    tuple(params),
                ).fetchone()
                if row is not None:
                    return True
            return False

    def verify_and_record_deliveries(
        self,
        *,
        connection_id: Optional[str],
        agent_type: str,
        session_id: str,
        query: str,
        requested_spaces: Sequence[str],
        delivered_items: Sequence[Dict[str, Any]],
        expected_sigs: Dict[str, str],
        record_delivery: bool,
        k_cutoff_iso: str,
        hide_superseded_or_hist: bool,
        include_superseded_for_history: bool,
        require_auto_inject: bool = False,
        extra_session_ids: Sequence[str] = (),
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Atomically re-verify privacy, connection auth/perms, spaces, and candidate freshness
        immediately before returning results and recording deliveries.

        Must be called WITHOUT holding any model/encoding lock. Never runs during encode_queries.
        When deadline is provided, waits for external SQLite write locks without holding self._lock
        and without permanently modifying the connection's busy_timeout pragma.
        """
        from edca_m12.temporal import iso_lte

        need_tx = bool(record_delivery and connection_id is not None and delivered_items)
        red_q, _ = redact_sensitive_text(query[:120]) if need_tx else ("", [])

        def _verify_and_commit_locked(started_tx: bool) -> Dict[str, Any]:
            try:
                # 1. Re-check private_mode without mutating settings (side-effect free).
                if connection_id is not None:
                    pm_row = self.conn.execute("SELECT value_json FROM settings WHERE key = 'private_mode'").fetchone()
                    is_private = bool(json.loads(pm_row["value_json"])) if pm_row else False
                    if is_private:
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "blocked", "blocked_status": "blocked_private_mode", "delivery_recorded": False}

                # 2. Re-check connection authorization, status, allow_read, and allowed_spaces.
                explicit_spaces = [str(s).strip() for s in requested_spaces if s and str(s).strip()]
                req_spaces = list(explicit_spaces)
                if connection_id is not None:
                    crow = self.conn.execute(
                        "SELECT authorized, status, allowed_spaces_json, perms_json FROM connections WHERE connection_id = ?",
                        (connection_id,),
                    ).fetchone()
                    if crow is None:
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "blocked", "blocked_status": "unauthorized_or_paused", "delivery_recorded": False}
                    authorized = bool(crow["authorized"])
                    cstatus = crow["status"]
                    perms = json.loads(crow["perms_json"] or "{}")
                    if not authorized or cstatus in ("paused", "disconnected") or not perms.get("allow_read", True):
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "blocked", "blocked_status": "unauthorized_or_paused", "delivery_recorded": False}
                    if require_auto_inject and not perms.get("auto_inject", True):
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "blocked", "blocked_status": "auto_inject_disabled", "delivery_recorded": False}
                    granted = set(json.loads(crow["allowed_spaces_json"] or "[]"))
                    req_spaces = [s for s in req_spaces if s in granted] if explicit_spaces else list(granted)

                # 3. Re-check space exclusion status.
                sp_rows = self.conn.execute("SELECT space_id, excluded FROM spaces").fetchall()
                sp_map = {str(r["space_id"]): bool(r["excluded"]) for r in sp_rows}
                live_spaces_list = [s for s in req_spaces if s in sp_map and not sp_map[s]]
                if not live_spaces_list:
                    if started_tx:
                        self.conn.rollback()
                    bs = "space_not_authorized_or_unavailable" if explicit_spaces else "empty"
                    return {"outcome": "blocked", "blocked_status": bs, "delivery_recorded": False}

                # 3b. Re-check excluded/deleted sessions scoped to (connection_id, space_id).
                chk_sids = [str(s).strip() for s in (session_id, *extra_session_ids) if s and str(s).strip()]
                if chk_sids:
                    allowed_live, excluded_live = self._filter_excluded_session_spaces_locked(
                        chk_sids,
                        live_spaces_list,
                        connection_id=connection_id,
                        primary_session_ref=session_id,
                    )
                    if excluded_live and not allowed_live:
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "blocked", "blocked_status": "session_excluded", "delivery_recorded": False}
                    if excluded_live and any(str(it.get("space_id") or "") in excluded_live for it in delivered_items):
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "blocked", "blocked_status": "session_excluded", "delivery_recorded": False}
                    live_spaces_list = allowed_live
                live_spaces = set(live_spaces_list)

                # 4. Re-check every candidate memory row exists, is visible, and matches its ranked version.
                for item in delivered_items:
                    mid = item["memory_id"]
                    mrow = self.conn.execute(
                        "SELECT space_id, status, modality, deleted_at, summary, verbatim_quote, "
                        "keywords_json, entities_json, category, recorded_at, effective_at, "
                        "supersedes_id, curation_json FROM memories WHERE memory_id = ?",
                        (mid,),
                    ).fetchone()
                    if mrow is None or mrow["deleted_at"] is not None or mrow["status"] == "deleted":
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    if require_auto_inject and mrow["status"] == "pending_confirm":
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    if require_auto_inject:
                        open_cf = self.conn.execute(
                            "SELECT 1 FROM memory_conflicts WHERE status = 'unresolved' AND (memory_a_id = ? OR memory_b_id = ?) LIMIT 1",
                            (mid, mid),
                        ).fetchone()
                        if open_cf is not None:
                            if started_tx:
                                self.conn.rollback()
                            return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    if str(mrow["space_id"]) not in live_spaces:
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    if not include_superseded_for_history and mrow["status"] == "superseded":
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    if not iso_lte(mrow["recorded_at"], k_cutoff_iso):
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    if hide_superseded_or_hist and (mrow["status"] == "superseded" or mrow["modality"] == "historical"):
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    live_sig = memory_version_sig(
                        space_id=mrow["space_id"],
                        status=mrow["status"],
                        modality=mrow["modality"],
                        summary=mrow["summary"],
                        verbatim_quote=mrow["verbatim_quote"],
                        keywords_json=mrow["keywords_json"],
                        entities_json=mrow["entities_json"],
                        category=mrow["category"],
                        recorded_at=mrow["recorded_at"],
                        effective_at=mrow["effective_at"],
                        supersedes_id=mrow["supersedes_id"],
                        curation_json=mrow["curation_json"],
                    )
                    if expected_sigs.get(mid) != live_sig:
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    # Re-verify previous_version visibility inside the same consistency boundary
                    # so deleted, unauthorized, or future-dated superseded text never leaks.
                    sup_id = mrow["supersedes_id"]
                    fresh_prev: Optional[Dict[str, Any]] = None
                    if sup_id:
                        prow = self.conn.execute(
                            "SELECT memory_id, space_id, summary, verbatim_quote, recorded_at, effective_at, valid_to, status, deleted_at "
                            "FROM memories WHERE memory_id = ?",
                            (sup_id,),
                        ).fetchone()
                        if (
                            prow is not None
                            and prow["deleted_at"] is None
                            and prow["status"] != "deleted"
                            and str(prow["space_id"]) in live_spaces
                            and iso_lte(prow["recorded_at"], k_cutoff_iso)
                        ):
                            fresh_prev = {
                                "memory_id": prow["memory_id"],
                                "summary": prow["summary"],
                                "verbatim_quote": prow["verbatim_quote"],
                                "recorded_at": prow["recorded_at"],
                                "effective_at": prow["effective_at"],
                                "valid_to": prow["valid_to"],
                            }
                    if fresh_prev != item.get("previous_version"):
                        if started_tx:
                            self.conn.rollback()
                        return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}

                # 5. Record deliveries inside the same verified transaction only if budget remains.
                if started_tx:
                    if deadline is not None and time.perf_counter() >= deadline:
                        self.conn.rollback()
                        started_tx = False
                        return {"outcome": "timeout", "blocked_status": "timeout_busy", "delivery_recorded": False}
                    ts = now_iso()
                    tc_before = self.conn.total_changes
                    for item in delivered_items:
                        did = new_id("dlv")
                        self.conn.execute(
                            "INSERT INTO memory_deliveries (delivery_id, memory_id, connection_id, agent_type, space_id, session_id, query_preview, delivered_snippet, delivery_status, match_clues_json, raw_score, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'provided_to_agent', ?, ?, ?)",
                            (
                                did,
                                item["memory_id"],
                                connection_id,
                                agent_type,
                                item["space_id"],
                                session_id,
                                red_q,
                                item["line"],
                                json.dumps(list(item["match_clues"]), ensure_ascii=False),
                                item["raw_score"],
                                ts,
                            ),
                        )
                    self.conn.commit()
                    self._note_non_memory_commit(tc_before)
                    started_tx = False
                    return {"outcome": "ok", "blocked_status": None, "delivery_recorded": True}

                return {"outcome": "ok", "blocked_status": None, "delivery_recorded": False}
            except sqlite3.OperationalError:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
            except Exception:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

        if not need_tx:
            try:
                with _acquire_lock_budget(self._lock, deadline):
                    if self.conn.in_transaction:
                        return {"outcome": "caller_in_transaction", "blocked_status": None, "delivery_recorded": False}
                    return _verify_and_commit_locked(False)
            except LockBudgetExceeded:
                return {"outcome": "timeout", "blocked_status": "timeout_busy", "delivery_recorded": False}

        while True:
            if deadline is not None and time.perf_counter() >= deadline:
                return {"outcome": "timeout", "blocked_status": "timeout_busy", "delivery_recorded": False}
            try:
                with _acquire_lock_budget(self._lock, deadline):
                    if self.conn.in_transaction:
                        return {"outcome": "caller_in_transaction", "blocked_status": None, "delivery_recorded": False}
                    started_tx = False
                    if deadline is None:
                        try:
                            self.conn.execute("BEGIN IMMEDIATE")
                            started_tx = True
                        except sqlite3.OperationalError:
                            return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                        return _verify_and_commit_locked(started_tx)

                    # Probe BEGIN IMMEDIATE non-blockingly so global busy_timeout stays untouched
                    # and self._lock is released immediately between backoff retries.
                    prev_busy = int(self.conn.execute("PRAGMA busy_timeout").fetchone()[0])
                    try:
                        self.conn.execute("PRAGMA busy_timeout = 0")
                        self.conn.execute("BEGIN IMMEDIATE")
                        started_tx = True
                    except sqlite3.OperationalError as exc:
                        if not _is_sqlite_busy_error(exc):
                            return {"outcome": "retry", "blocked_status": None, "delivery_recorded": False}
                    finally:
                        try:
                            self.conn.execute(f"PRAGMA busy_timeout = {prev_busy}")
                        except Exception:
                            pass
                    if started_tx:
                        return _verify_and_commit_locked(True)
            except LockBudgetExceeded:
                return {"outcome": "timeout", "blocked_status": "timeout_busy", "delivery_recorded": False}

            rem = (deadline - time.perf_counter()) if deadline is not None else 0.0
            if rem <= 0.0:
                return {"outcome": "timeout", "blocked_status": "timeout_busy", "delivery_recorded": False}
            time.sleep(min(0.015, rem))

    def verify_and_record_group_delivery(
        self,
        *,
        connection_id: str,
        agent_type: str,
        group_id: str,
        space_id: str,
        member_id: str,
        session_id: str,
        real_session_id: str = "",
        query: str = "",
        memory_items: Sequence[Dict[str, Any]] = (),
        expected_sigs: Optional[Dict[str, str]] = None,
        record_delivery: bool = False,
        require_auto_inject: bool = True,
    ) -> Dict[str, Any]:
        """Atomically re-verify exact original group-chat retrieval objects before dispatch.

        Checks private_mode, pinned connection_id (never hops to another connection),
        original group_id & space_id unchanged & non-excluded, original member_id present
        & enabled, internal & bound real session_ids not excluded/deleted, and every
        captured (memory_id, version_sig) unchanged in space_id. Optionally records
        memory_deliveries in the same short BEGIN IMMEDIATE transaction.
        """
        exp_sigs = dict(expected_sigs or {})
        need_tx = bool(record_delivery and memory_items)
        red_q, _ = redact_sensitive_text((query or "")[:120]) if need_tx else ("", [])

        with self._lock:
            if self.conn.in_transaction:
                return {"ok": False, "reason": "caller_transaction_active", "delivery_recorded": False}
            started_tx = False
            try:
                if need_tx:
                    self.conn.execute("BEGIN IMMEDIATE")
                    started_tx = True

                def _abort(reason: str) -> Dict[str, Any]:
                    if started_tx and self.conn.in_transaction:
                        try:
                            self.conn.rollback()
                        except Exception:
                            pass
                    return {"ok": False, "reason": reason, "delivery_recorded": False}

                pm_row = self.conn.execute("SELECT value_json FROM settings WHERE key = 'private_mode'").fetchone()
                if pm_row and bool(json.loads(pm_row["value_json"])):
                    return _abort("blocked_private_mode")

                exp_sp = (space_id or "").strip()
                if not exp_sp or exp_sp == "all":
                    return _abort("invalid_or_excluded_space")
                sp_row = self.conn.execute("SELECT excluded FROM spaces WHERE space_id = ?", (exp_sp,)).fetchone()
                if sp_row is None or bool(sp_row["excluded"]):
                    return _abort("invalid_or_excluded_space")

                if group_id:
                    grow = self.conn.execute("SELECT space_id FROM agent_groups WHERE group_id = ?", (group_id,)).fetchone()
                    if grow is None:
                        return _abort("group_not_found")
                    if str(grow["space_id"] or "").strip() != exp_sp:
                        return _abort("group_space_changed")

                live_real_sid = ""
                if member_id:
                    mrow_m = self.conn.execute(
                        "SELECT group_id, enabled, session_id FROM group_members WHERE member_id = ?",
                        (member_id,),
                    ).fetchone()
                    if mrow_m is None or (group_id and str(mrow_m["group_id"]) != str(group_id)) or not bool(mrow_m["enabled"]):
                        return _abort("member_missing_or_disabled")
                    live_real_sid = str(mrow_m["session_id"] or "").strip()

                check_sids = [
                    s for s in (
                        (session_id or "").strip(),
                        f"group_{group_id}_{member_id}" if group_id and member_id else "",
                        (real_session_id or "").strip(),
                        live_real_sid,
                    )
                    if s
                ]
                if check_sids:
                    _allowed_g, excluded_g = self._filter_excluded_session_spaces_locked(
                        check_sids,
                        [exp_sp],
                        connection_id=connection_id or None,
                        primary_session_ref=session_id,
                    )
                    if excluded_g:
                        return _abort("session_excluded_or_deleted")

                if not connection_id:
                    return _abort("missing_connection")
                crow = self.conn.execute(
                    "SELECT authorized, status, allowed_spaces_json, perms_json FROM connections WHERE connection_id = ?",
                    (connection_id,),
                ).fetchone()
                if crow is None or not bool(crow["authorized"]) or crow["status"] in ("paused", "disconnected"):
                    return _abort("unauthorized_or_paused")
                allowed_sp = json.loads(crow["allowed_spaces_json"] or "[]")
                if exp_sp not in allowed_sp:
                    return _abort("space_not_authorized_for_connection")
                perms = json.loads(crow["perms_json"] or "{}")
                if not perms.get("allow_read", True):
                    return _abort("allow_read_disabled")
                if require_auto_inject and not perms.get("auto_inject", True):
                    return _abort("auto_inject_disabled")

                for item in memory_items:
                    mid = str(item.get("memory_id") or "")
                    if not mid:
                        return _abort("memory_missing")
                    mrow = self.conn.execute(
                        "SELECT space_id, status, modality, deleted_at, summary, verbatim_quote, "
                        "keywords_json, entities_json, category, recorded_at, effective_at, "
                        "supersedes_id, curation_json FROM memories WHERE memory_id = ?",
                        (mid,),
                    ).fetchone()
                    if mrow is None or mrow["deleted_at"] is not None or mrow["status"] == "deleted":
                        return _abort("memory_deleted")
                    if str(mrow["space_id"]) != exp_sp:
                        return _abort("memory_space_changed")
                    if mrow["status"] == "superseded" and str(item.get("status") or "") != "superseded":
                        return _abort("memory_version_changed")
                    live_sig = memory_version_sig(
                        space_id=mrow["space_id"],
                        status=mrow["status"],
                        modality=mrow["modality"],
                        summary=mrow["summary"],
                        verbatim_quote=mrow["verbatim_quote"],
                        keywords_json=mrow["keywords_json"],
                        entities_json=mrow["entities_json"],
                        category=mrow["category"],
                        recorded_at=mrow["recorded_at"],
                        effective_at=mrow["effective_at"],
                        supersedes_id=mrow["supersedes_id"],
                        curation_json=mrow["curation_json"],
                    )
                    exp_sig = exp_sigs.get(mid) or str(item.get("version_sig") or "")
                    if not exp_sig or live_sig != exp_sig:
                        return _abort("memory_version_changed")
                    if require_auto_inject and mrow["status"] == "pending_confirm":
                        return _abort("memory_pending_confirm")

                if started_tx:
                    ts = now_iso()
                    tc_before = self.conn.total_changes
                    for item in memory_items:
                        did = new_id("dlv")
                        self.conn.execute(
                            "INSERT INTO memory_deliveries (delivery_id, memory_id, connection_id, agent_type, space_id, session_id, query_preview, delivered_snippet, delivery_status, match_clues_json, raw_score, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'provided_to_agent', ?, ?, ?)",
                            (
                                did,
                                str(item["memory_id"]),
                                connection_id,
                                agent_type,
                                exp_sp,
                                session_id,
                                red_q,
                                str(item.get("line") or ""),
                                json.dumps(list(item.get("match_clues") or []), ensure_ascii=False),
                                item.get("raw_score"),
                                ts,
                            ),
                        )
                    self.conn.commit()
                    self._note_non_memory_commit(tc_before)
                    started_tx = False
                    return {"ok": True, "reason": "ok", "delivery_recorded": True}

                return {"ok": True, "reason": "ok", "delivery_recorded": False}
            except sqlite3.OperationalError:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                return {"ok": False, "reason": "db_busy", "delivery_recorded": False}
            except Exception:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

    def commit_group_memory_if_authorized(
        self,
        *,
        group_id: str,
        summary: str,
        verbatim_quote: str,
        expected_space_id: Optional[str] = None,
        member_id: Optional[str] = None,
        allowed_agent_types: Sequence[str] = (),
        connection_id: Optional[str] = None,
        bound_real_session_id: str = "",
        source_group_message_id: Optional[str] = None,
        source_goal_id: Optional[str] = None,
        msg_sender_type: str = "agent",
        is_auto: bool = True,
        require_group_auto_save_flag: bool = False,
        require_connection: Optional[bool] = None,
        source_agent: str = "group_chat",
        speaker: str = "assistant",
        kind: str = "decision",
        modality: str = "actual",
        keywords: Optional[Sequence[str]] = None,
        category: str = "项目进展",
        importance: Optional[float] = None,
        confidence: Optional[float] = None,
        entities: Optional[Sequence[str]] = None,
        curation_status: str = "local_auto",
        recorded_at: Optional[str] = None,
        effective_at: Optional[str] = None,
        status: str = "active",
        summary_template: Optional[str] = None,
        keyword_include_group_name: bool = False,
    ) -> Dict[str, Any]:
        """Atomically re-verify group privacy/pause/space/member/session/source/connection
        and create a memory row inside ONE short BEGIN IMMEDIATE transaction.

        For is_auto=True, NEVER bypasses missing member or missing matching authorized connection.
        Never held across any model call.
        """
        must_have_conn = bool(is_auto if require_connection is None else require_connection)
        with self._lock:
            if self.conn.in_transaction:
                return {"committed": False, "reason": "caller_transaction_active", "memory": None}
            started_tx = False
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            except sqlite3.OperationalError:
                return {"committed": False, "reason": "db_busy", "memory": None}

            def _abort(reason: str) -> Dict[str, Any]:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                return {"committed": False, "reason": reason, "memory": None}

            try:
                st_rows = {
                    str(r["key"]): json.loads(r["value_json"])
                    for r in self.conn.execute(
                        "SELECT key, value_json FROM settings WHERE key IN ('private_mode', 'paused_manual', 'paused_until')"
                    ).fetchall()
                }
                if st_rows.get("private_mode"):
                    return _abort("blocked_private_mode")
                if is_auto:
                    pu = st_rows.get("paused_until")
                    paused_until_active = False
                    if pu:
                        try:
                            paused_until_active = datetime.fromisoformat(pu) > datetime.now(TZ8)
                        except Exception:
                            paused_until_active = False
                    if st_rows.get("paused_manual") or paused_until_active:
                        return _abort("paused_or_private_mode")

                grow = self.conn.execute(
                    "SELECT name, space_id, auto_save_memory FROM agent_groups WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                if grow is None:
                    return _abort("group_not_found")
                gname = str(grow["name"] or "群聊")
                space_id = str(grow["space_id"] or "").strip()
                if expected_space_id is not None and space_id != str(expected_space_id).strip():
                    return _abort("group_space_changed")
                if require_group_auto_save_flag and not bool(grow["auto_save_memory"]):
                    return _abort("auto_save_disabled")
                if not space_id or space_id == "all":
                    return _abort("invalid_or_excluded_space")
                sp_row = self.conn.execute("SELECT excluded FROM spaces WHERE space_id = ?", (space_id,)).fetchone()
                if sp_row is None or bool(sp_row["excluded"]):
                    return _abort("invalid_or_excluded_space")

                eff_member_id = str(member_id or "").strip()
                if source_group_message_id:
                    gmsg = self.conn.execute(
                        "SELECT group_id, member_id FROM group_messages WHERE message_id = ?",
                        (source_group_message_id,),
                    ).fetchone()
                    if gmsg is None or str(gmsg["group_id"]) != str(group_id):
                        return _abort("source_message_missing")
                    if not eff_member_id:
                        eff_member_id = str(gmsg["member_id"] or "").strip()

                if source_goal_id:
                    ggoal = self.conn.execute(
                        "SELECT group_id FROM group_goals WHERE goal_id = ?",
                        (source_goal_id,),
                    ).fetchone()
                    if ggoal is None or str(ggoal["group_id"]) != str(group_id):
                        return _abort("source_goal_missing")

                live_real_sid = ""
                if is_auto:
                    if not eff_member_id:
                        return _abort("member_missing_or_disabled")
                    mrow_m = self.conn.execute(
                        "SELECT group_id, enabled, session_id FROM group_members WHERE member_id = ?",
                        (eff_member_id,),
                    ).fetchone()
                    if mrow_m is None or str(mrow_m["group_id"]) != str(group_id) or not bool(mrow_m["enabled"]):
                        return _abort("member_missing_or_disabled")
                    live_real_sid = str(mrow_m["session_id"] or "").strip()
                elif eff_member_id:
                    mrow_m = self.conn.execute(
                        "SELECT group_id, session_id FROM group_members WHERE member_id = ?",
                        (eff_member_id,),
                    ).fetchone()
                    if mrow_m is not None and str(mrow_m["group_id"]) == str(group_id):
                        live_real_sid = str(mrow_m["session_id"] or "").strip()

                internal_sid = f"group_{group_id}_{eff_member_id}" if eff_member_id else ""
                check_sids = [
                    s for s in (internal_sid, (bound_real_session_id or "").strip(), live_real_sid) if s
                ]
                if check_sids:
                    _allowed_m, excluded_m = self._filter_excluded_session_spaces_locked(
                        check_sids,
                        [space_id],
                        connection_id=connection_id or None,
                        primary_session_ref=internal_sid or None,
                    )
                    if excluded_m:
                        return _abort("session_excluded_or_deleted")

                if must_have_conn:
                    if connection_id:
                        crows = self.conn.execute(
                            "SELECT connection_id, agent_type, authorized, status, allowed_spaces_json, perms_json "
                            "FROM connections WHERE connection_id = ?",
                            (connection_id,),
                        ).fetchall()
                    else:
                        if not allowed_agent_types:
                            return _abort("unsupported_agent_type")
                        ph = ",".join("?" for _ in allowed_agent_types)
                        crows = self.conn.execute(
                            f"SELECT connection_id, agent_type, authorized, status, allowed_spaces_json, perms_json "
                            f"FROM connections WHERE agent_type IN ({ph})",
                            tuple(allowed_agent_types),
                        ).fetchall()
                    if not crows:
                        return _abort("no_matching_connection")
                    type_rank = {t: i for i, t in enumerate(allowed_agent_types)}
                    crows_sorted = sorted(
                        crows,
                        key=lambda r: (type_rank.get(str(r["agent_type"]), 99), str(r["connection_id"])),
                    )
                    need_perm = "save_assistant" if msg_sender_type == "agent" else "save_user"
                    matched_cid = ""
                    last_reason = "unauthorized_or_paused"
                    for crow in crows_sorted:
                        if not bool(crow["authorized"]) or crow["status"] in ("paused", "disconnected"):
                            last_reason = "unauthorized_or_paused"
                            continue
                        allowed_sp = json.loads(crow["allowed_spaces_json"] or "[]")
                        if space_id not in allowed_sp:
                            last_reason = "space_not_authorized_for_connection"
                            continue
                        perms = json.loads(crow["perms_json"] or "{}")
                        if not perms.get(need_perm, True):
                            last_reason = f"{need_perm}_disabled"
                            continue
                        matched_cid = str(crow["connection_id"])
                        break
                    if not matched_cid:
                        return _abort(last_reason)

                eff_summary = summary_template.format(group_name=gname) if summary_template else summary
                red_sum, _ = redact_sensitive_text(eff_summary or "")
                red_quote, _ = redact_sensitive_text(verbatim_quote or "")
                kw_list = list(keywords or [])
                if keyword_include_group_name and gname not in kw_list:
                    kw_list.insert(0, gname)
                ts = recorded_at or now_iso()
                eff = effective_at or ts
                mid = new_id("mem")
                tc_before = self.conn.total_changes
                self.conn.execute(
                    """
                    INSERT INTO memories (
                        memory_id, owner_id, space_id, source_message_id, source_agent, speaker,
                        kind, modality, summary, verbatim_quote, span_start, span_end, keywords_json,
                        recorded_at, effective_at, valid_to, supersedes_id, status, pinned,
                        vector_json, vector_model, deleted_at,
                        category, importance, confidence, entities_json, curation_status, turn_key, session_id
                    ) VALUES (?, 'local_user', ?, NULL, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, NULL, NULL, ?, 0, NULL, NULL, NULL, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        mid, space_id, source_agent, speaker, kind, modality,
                        red_sum, red_quote, len(red_quote),
                        json.dumps(kw_list, ensure_ascii=False),
                        ts, eff, status,
                        category or "", importance, confidence,
                        json.dumps(list(entities or []), ensure_ascii=False),
                        curation_status, internal_sid or None,
                    ),
                )
                self.conn.commit()
                started_tx = False
                self.mark_memories_dirty((space_id,), tc_before=tc_before)
                return {"committed": True, "reason": "ok", "memory": self.get_memory(mid)}
            except sqlite3.OperationalError:
                return _abort("db_busy")
            except Exception:
                if started_tx and self.conn.in_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

    def verify_injection_before_return(
        self,
        *,
        connection_id: str,
        agent_type: str,
        space_id: str,
        session_id: str,
        memory_sigs: Dict[str, str],
        delivered_items: Sequence[Dict[str, Any]] = (),
        query: str = "",
        extra_session_ids: Sequence[str] = (),
        record_delivery: bool = False,
        require_auto_inject: bool = True,
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Final pre-return check for Hook injections (post-ingest, pre-injectSteps).

        Verifies private_mode, connection auth/perms/auto_inject, space authorization
        & non-exclusion, session non-exclusion, and every matched memory's existence,
        space, and version_sig. Optionally records memory_deliveries inside the same
        short transaction only when verification succeeds.
        """
        need_tx = bool(record_delivery and delivered_items)
        red_q, _ = redact_sensitive_text((query or "")[:120]) if need_tx else ("", [])
        dl = deadline if deadline is not None else (time.perf_counter() + 0.5)
        try:
            with _acquire_lock_budget(self._lock, dl):
                if self.conn.in_transaction:
                    return {"ok": False, "status": "caller_transaction_active", "delivery_recorded": False}
                started_tx = False
                try:
                    if need_tx:
                        self.conn.execute("BEGIN IMMEDIATE")
                        started_tx = True

                    def _abort(status: str) -> Dict[str, Any]:
                        if started_tx and self.conn.in_transaction:
                            try:
                                self.conn.rollback()
                            except Exception:
                                pass
                        return {"ok": False, "status": status, "delivery_recorded": False}

                    pm_row = self.conn.execute("SELECT value_json FROM settings WHERE key = 'private_mode'").fetchone()
                    if pm_row and bool(json.loads(pm_row["value_json"])):
                        return _abort("blocked_private_mode")

                    crow = self.conn.execute(
                        "SELECT authorized, status, allowed_spaces_json, perms_json FROM connections WHERE connection_id = ?",
                        (connection_id,),
                    ).fetchone()
                    if crow is None or not bool(crow["authorized"]) or crow["status"] in ("paused", "disconnected"):
                        return _abort("unauthorized_or_paused")
                    perms = json.loads(crow["perms_json"] or "{}")
                    if not perms.get("allow_read", True):
                        return _abort("unauthorized_or_paused")
                    if require_auto_inject and not perms.get("auto_inject", True):
                        return _abort("auto_inject_disabled")
                    granted = set(json.loads(crow["allowed_spaces_json"] or "[]"))
                    sp = (space_id or "").strip()
                    if not sp or sp not in granted:
                        return _abort("space_not_authorized_or_unavailable")
                    sp_row = self.conn.execute("SELECT excluded FROM spaces WHERE space_id = ?", (sp,)).fetchone()
                    if sp_row is None or bool(sp_row["excluded"]):
                        return _abort("space_not_authorized_or_unavailable")

                    chk_sids = [str(s).strip() for s in (session_id, *extra_session_ids) if s and str(s).strip()]
                    if chk_sids:
                        _allowed_inj, excluded_inj = self._filter_excluded_session_spaces_locked(
                            chk_sids,
                            [sp],
                            connection_id=connection_id,
                            primary_session_ref=session_id,
                        )
                        if excluded_inj:
                            return _abort("session_excluded")

                    if not memory_sigs:
                        return _abort("missing_memory_sigs")
                    for mid, exp_sig in memory_sigs.items():
                        mrow = self.conn.execute(
                            "SELECT space_id, status, modality, deleted_at, summary, verbatim_quote, "
                            "keywords_json, entities_json, category, recorded_at, effective_at, "
                            "supersedes_id, curation_json FROM memories WHERE memory_id = ?",
                            (mid,),
                        ).fetchone()
                        if mrow is None or mrow["deleted_at"] is not None or mrow["status"] == "deleted":
                            return _abort("memory_deleted")
                        if str(mrow["space_id"]) != sp:
                            return _abort("memory_space_changed")
                        live_sig = memory_version_sig(
                            space_id=mrow["space_id"],
                            status=mrow["status"],
                            modality=mrow["modality"],
                            summary=mrow["summary"],
                            verbatim_quote=mrow["verbatim_quote"],
                            keywords_json=mrow["keywords_json"],
                            entities_json=mrow["entities_json"],
                            category=mrow["category"],
                            recorded_at=mrow["recorded_at"],
                            effective_at=mrow["effective_at"],
                            supersedes_id=mrow["supersedes_id"],
                            curation_json=mrow["curation_json"],
                        )
                        if not exp_sig or live_sig != exp_sig:
                            return _abort("memory_version_changed")
                        if require_auto_inject and mrow["status"] == "pending_confirm":
                            return _abort("memory_pending_confirm")
                        if require_auto_inject:
                            open_cf = self.conn.execute(
                                "SELECT 1 FROM memory_conflicts WHERE status = 'unresolved' AND (memory_a_id = ? OR memory_b_id = ?) LIMIT 1",
                                (mid, mid),
                            ).fetchone()
                            if open_cf is not None:
                                return _abort("memory_pending_confirm")

                    if started_tx:
                        ts = now_iso()
                        tc_before = self.conn.total_changes
                        for item in delivered_items:
                            did = new_id("dlv")
                            self.conn.execute(
                                "INSERT INTO memory_deliveries (delivery_id, memory_id, connection_id, agent_type, space_id, session_id, query_preview, delivered_snippet, delivery_status, match_clues_json, raw_score, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'provided_to_agent', ?, ?, ?)",
                                (
                                    did,
                                    str(item["memory_id"]),
                                    connection_id,
                                    agent_type,
                                    str(item.get("space_id") or sp),
                                    session_id,
                                    red_q,
                                    str(item.get("line") or ""),
                                    json.dumps(list(item.get("match_clues") or []), ensure_ascii=False),
                                    item.get("raw_score"),
                                    ts,
                                ),
                            )
                        self.conn.commit()
                        self._note_non_memory_commit(tc_before)
                        started_tx = False
                        return {"ok": True, "status": "ok", "delivery_recorded": True}

                    return {"ok": True, "status": "ok", "delivery_recorded": False}
                except sqlite3.OperationalError:
                    if started_tx and self.conn.in_transaction:
                        try:
                            self.conn.rollback()
                        except Exception:
                            pass
                    return {"ok": False, "status": "timeout_busy", "delivery_recorded": False}
        except LockBudgetExceeded:
            return {"ok": False, "status": "timeout_busy", "delivery_recorded": False}

    def export_snapshot(self, include_messages: bool = True) -> Dict[str, Any]:
        with self._lock:
            mems = []
            for m in self.list_memories(include_superseded=True):
                m.pop("_vector", None)
                mems.append(m)
            msgs = [dict(r) for r in self.conn.execute("SELECT * FROM messages WHERE deleted_at IS NULL ORDER BY recorded_at ASC").fetchall()] if include_messages else []
            return {
                "schema_version": "edca_desktop_v0.9", "exported_at": now_iso(),
                "scope_note": "包含当前未删除空间、记忆与可选原始消息；不含系统安全存储中的凭证和已删除项。",
                "spaces": self.list_spaces(), "memories": mems, "messages": msgs,
            }

    # ------------------------------------------------------------------
    # Multi-Agent Group Chat & Lead/Sub-Agent Orchestration persistence
    # ------------------------------------------------------------------

    def list_groups(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM agent_groups ORDER BY updated_at DESC").fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                g = dict(r)
                g["auto_save_memory"] = bool(g.get("auto_save_memory"))
                gid = g["group_id"]
                m_rows = self.conn.execute(
                    "SELECT member_id, agent_type, display_name, role, session_id, session_title, enabled FROM group_members WHERE group_id = ? ORDER BY sort_order ASC, created_at ASC",
                    (gid,),
                ).fetchall()
                g["members"] = [dict(m) for m in m_rows]
                g["member_count"] = len(m_rows)
                msg_cnt = self.conn.execute("SELECT COUNT(*) FROM group_messages WHERE group_id = ?", (gid,)).fetchone()[0]
                g["message_count"] = int(msg_cnt)
                out.append(g)
            return out

    def get_group(self, group_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute("SELECT * FROM agent_groups WHERE group_id = ?", (group_id,)).fetchone()
            if not r:
                return None
            g = dict(r)
            g["auto_save_memory"] = bool(g.get("auto_save_memory"))
            return g

    def create_group(
        self,
        name: str,
        description: str = "",
        workspace_dir: str = "",
        space_id: str = "personal",
        access_mode: str = "workspace_write",
        max_rounds: int = 3,
        auto_save_memory: bool = False,
    ) -> Dict[str, Any]:
        ts = now_iso()
        gid = new_id("grp")
        mode = access_mode if access_mode in ("read_only", "workspace_write", "full_access") else "workspace_write"
        rounds = max(1, min(6, int(max_rounds or 3)))
        with self._lock:
            self.conn.execute(
                "INSERT INTO agent_groups (group_id, name, description, workspace_dir, space_id, access_mode, max_rounds, auto_save_memory, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)",
                (gid, name.strip() or "未命名协作群", description.strip(), workspace_dir.strip(), space_id.strip() or "personal", mode, rounds, 1 if auto_save_memory else 0, ts, ts),
            )
            self.conn.commit()
        return self.get_group(gid) or {}

    def update_group(self, group_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self.get_group(group_id)
            if not cur:
                return None
            name = str(patch.get("name", cur["name"])).strip() or cur["name"]
            description = str(patch.get("description", cur["description"])).strip()
            workspace_dir = str(patch.get("workspace_dir", cur["workspace_dir"])).strip()
            space_id = str(patch.get("space_id", cur["space_id"])).strip() or "personal"
            raw_mode = str(patch.get("access_mode", cur["access_mode"]))
            access_mode = raw_mode if raw_mode in ("read_only", "workspace_write", "full_access") else "workspace_write"
            max_rounds = max(1, min(6, int(patch.get("max_rounds", cur["max_rounds"]) or 3)))
            auto_save = 1 if bool(patch.get("auto_save_memory", cur["auto_save_memory"])) else 0
            status = str(patch.get("status", cur["status"]))
            self.conn.execute(
                "UPDATE agent_groups SET name = ?, description = ?, workspace_dir = ?, space_id = ?, access_mode = ?, max_rounds = ?, auto_save_memory = ?, status = ?, updated_at = ? WHERE group_id = ?",
                (name, description, workspace_dir, space_id, access_mode, max_rounds, auto_save, status, now_iso(), group_id),
            )
            self.conn.commit()
            return self.get_group(group_id)

    def delete_group(self, group_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM agent_groups WHERE group_id = ?", (group_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def list_group_members(self, group_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM group_members WHERE group_id = ? ORDER BY CASE WHEN role = 'lead' THEN 0 ELSE 1 END, sort_order ASC, created_at ASC",
                (group_id,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d.get("enabled"))
                out.append(d)
            return out

    def get_group_member(self, member_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute("SELECT * FROM group_members WHERE member_id = ?", (member_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["enabled"] = bool(d.get("enabled"))
            return d

    def add_group_member(
        self,
        group_id: str,
        agent_type: str,
        display_name: str,
        role: str = "worker",
        specialty: str = "",
        session_id: str = "",
        session_title: str = "",
        model_override: str = "",
    ) -> Dict[str, Any]:
        ts = now_iso()
        mid = new_id("mem")
        clean_role = "lead" if role == "lead" else "worker"
        with self._lock:
            if clean_role == "lead":
                self.conn.execute("UPDATE group_members SET role = 'worker', updated_at = ? WHERE group_id = ? AND role = 'lead'", (ts, group_id))
            cnt = self.conn.execute("SELECT COUNT(*) FROM group_members WHERE group_id = ?", (group_id,)).fetchone()[0]
            self.conn.execute(
                "INSERT INTO group_members (member_id, group_id, agent_type, display_name, role, specialty, session_id, session_title, model_override, enabled, sort_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (mid, group_id, agent_type.strip(), display_name.strip() or agent_type, clean_role, specialty.strip(), session_id.strip(), session_title.strip(), model_override.strip(), int(cnt), ts, ts),
            )
            self.conn.execute("UPDATE agent_groups SET updated_at = ? WHERE group_id = ?", (ts, group_id))
            self.conn.commit()
        return self.get_group_member(mid) or {}

    def update_group_member(self, member_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        ts = now_iso()
        with self._lock:
            cur = self.get_group_member(member_id)
            if not cur:
                return None
            gid = cur["group_id"]
            new_role = "lead" if str(patch.get("role", cur["role"])) == "lead" else "worker"
            if new_role == "lead" and cur["role"] != "lead":
                self.conn.execute("UPDATE group_members SET role = 'worker', updated_at = ? WHERE group_id = ? AND role = 'lead' AND member_id != ?", (ts, gid, member_id))
            self.conn.execute(
                "UPDATE group_members SET display_name = ?, role = ?, specialty = ?, session_id = ?, session_title = ?, model_override = ?, enabled = ?, updated_at = ? WHERE member_id = ?",
                (
                    str(patch.get("display_name", cur["display_name"])).strip() or cur["display_name"],
                    new_role,
                    str(patch.get("specialty", cur["specialty"])).strip(),
                    str(patch.get("session_id", cur["session_id"])).strip(),
                    str(patch.get("session_title", cur["session_title"])).strip(),
                    str(patch.get("model_override", cur["model_override"])).strip(),
                    1 if bool(patch.get("enabled", cur["enabled"])) else 0,
                    ts,
                    member_id,
                ),
            )
            self.conn.execute("UPDATE agent_groups SET updated_at = ? WHERE group_id = ?", (ts, gid))
            self.conn.commit()
            return self.get_group_member(member_id)

    def delete_group_member(self, member_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM group_members WHERE member_id = ?", (member_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def list_group_messages(self, group_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM group_messages WHERE group_id = ? ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (group_id, max(1, int(limit))),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
                except Exception:
                    d["meta"] = {}
                out.append(d)
            return out

    def get_group_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute("SELECT * FROM group_messages WHERE message_id = ?", (message_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            try:
                d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            except Exception:
                d["meta"] = {}
            return d

    def add_group_message(
        self,
        group_id: str,
        sender_type: str,
        sender_name: str,
        content: str,
        run_id: str = "",
        member_id: str = "",
        agent_type: str = "",
        role_badge: str = "",
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ts = now_iso()
        mid = new_id("gmsg")
        with self._lock:
            self.conn.execute(
                "INSERT INTO group_messages (message_id, group_id, run_id, sender_type, member_id, sender_name, agent_type, role_badge, content, meta_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, group_id, run_id, sender_type, member_id, sender_name, agent_type, role_badge, content, json.dumps(meta or {}, ensure_ascii=False), ts),
            )
            self.conn.execute("UPDATE agent_groups SET updated_at = ? WHERE group_id = ?", (ts, group_id))
            self.conn.commit()
        return self.get_group_message(mid) or {}

    def list_group_tasks(self, group_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM group_tasks WHERE group_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (group_id, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_group_task(
        self,
        group_id: str,
        run_id: str,
        round_index: int,
        title: str,
        instruction: str,
        assignee_member_id: str,
        assignee_name: str,
        created_by_member_id: str = "",
    ) -> Dict[str, Any]:
        ts = now_iso()
        tid = new_id("gtask")
        with self._lock:
            self.conn.execute(
                "INSERT INTO group_tasks (task_id, group_id, run_id, round_index, title, instruction, assignee_member_id, assignee_name, created_by_member_id, status, result_text, error_text, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', ?, ?)",
                (tid, group_id, run_id, int(round_index), title.strip() or "子任务", instruction.strip(), assignee_member_id, assignee_name, created_by_member_id, ts, ts),
            )
            self.conn.commit()
            r = self.conn.execute("SELECT * FROM group_tasks WHERE task_id = ?", (tid,)).fetchone()
            return dict(r) if r else {}

    def update_group_task(
        self,
        task_id: str,
        status: str,
        result_text: Optional[str] = None,
        error_text: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        ts = now_iso()
        with self._lock:
            cur = self.conn.execute("SELECT * FROM group_tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not cur:
                return None
            res = cur["result_text"] if result_text is None else result_text
            err = cur["error_text"] if error_text is None else error_text
            self.conn.execute(
                "UPDATE group_tasks SET status = ?, result_text = ?, error_text = ?, updated_at = ? WHERE task_id = ?",
                (status, res, err, ts, task_id),
            )
            self.conn.commit()
            r = self.conn.execute("SELECT * FROM group_tasks WHERE task_id = ?", (task_id,)).fetchone()
            return dict(r) if r else None

    # ---- Multi-Agent Group Scheduled Tasks ----

    def _row_to_group_schedule(self, r: sqlite3.Row) -> Dict[str, Any]:
        d = dict(r)
        d["enabled"] = bool(d.get("enabled", 1))
        d["advance_goals"] = bool(d.get("advance_goals", 0))
        d["interval_minutes"] = int(d.get("interval_minutes") or 180)
        d["run_count"] = int(d.get("run_count") or 0)
        return d

    def list_group_schedules(self, group_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if group_id:
                rows = self.conn.execute(
                    "SELECT * FROM group_schedules WHERE group_id = ? ORDER BY created_at DESC, rowid DESC",
                    (group_id,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM group_schedules ORDER BY enabled DESC, next_run_at ASC",
                ).fetchall()
            return [self._row_to_group_schedule(r) for r in rows]

    def get_group_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute(
                "SELECT * FROM group_schedules WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            return self._row_to_group_schedule(r) if r else None

    def create_group_schedule(
        self,
        group_id: str,
        title: str,
        prompt: str,
        schedule_type: str = "interval",
        daily_time: str = "09:00",
        interval_minutes: int = 180,
        target_member_id: str = "",
        enabled: bool = True,
        advance_goals: bool = False,
        next_run_at: str = "",
    ) -> Dict[str, Any]:
        ts = now_iso()
        sid = new_id("gsched")
        with self._lock:
            self.conn.execute(
                """INSERT INTO group_schedules (
                    schedule_id, group_id, title, prompt, target_member_id,
                    schedule_type, daily_time, interval_minutes, enabled, advance_goals,
                    next_run_at, last_run_at, last_status, last_error, run_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', 0, ?, ?)""",
                (
                    sid,
                    group_id,
                    title.strip() or "定时任务",
                    prompt.strip(),
                    (target_member_id or "").strip(),
                    schedule_type,
                    daily_time,
                    int(interval_minutes),
                    1 if enabled else 0,
                    1 if advance_goals else 0,
                    next_run_at,
                    ts,
                    ts,
                ),
            )
            self.conn.commit()
            r = self.conn.execute(
                "SELECT * FROM group_schedules WHERE schedule_id = ?",
                (sid,),
            ).fetchone()
            return self._row_to_group_schedule(r) if r else {}

    def update_group_schedule(self, schedule_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {
            "title",
            "prompt",
            "target_member_id",
            "schedule_type",
            "daily_time",
            "interval_minutes",
            "enabled",
            "advance_goals",
            "next_run_at",
            "last_run_at",
            "last_status",
            "last_error",
            "run_count",
        }
        sets: List[str] = []
        vals: List[Any] = []
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k in ("enabled", "advance_goals"):
                v = 1 if bool(v) else 0
            elif k in ("interval_minutes", "run_count"):
                v = int(v)
            sets.append(f"{k} = ?")
            vals.append(v)
        if not sets:
            return self.get_group_schedule(schedule_id)
        sets.append("updated_at = ?")
        vals.append(now_iso())
        vals.append(schedule_id)
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE group_schedules SET {', '.join(sets)} WHERE schedule_id = ?",
                tuple(vals),
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
            r = self.conn.execute(
                "SELECT * FROM group_schedules WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            return self._row_to_group_schedule(r) if r else None

    def delete_group_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM group_schedules WHERE schedule_id = ?", (schedule_id,))
            self.conn.commit()
            return cur.rowcount > 0

    # ---- Multi-Agent Group Persistent Goals ----

    def list_group_goals(self, group_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM group_goals WHERE group_id = ? ORDER BY sort_order ASC, created_at ASC, rowid ASC",
                (group_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_group_goal(self, goal_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self.conn.execute("SELECT * FROM group_goals WHERE goal_id = ?", (goal_id,)).fetchone()
            return dict(r) if r else None

    def create_group_goal(
        self,
        group_id: str,
        title: str,
        acceptance: str = "",
        assignee_member_id: str = "",
        status: str = "todo",
    ) -> Dict[str, Any]:
        ts = now_iso()
        gid_id = new_id("ggoal")
        st = status if status in ("todo", "in_progress", "blocked", "done") else "todo"
        with self._lock:
            row_max = self.conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM group_goals WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            next_order = int(row_max[0]) + 1 if row_max else 0
            self.conn.execute(
                """INSERT INTO group_goals (
                    goal_id, group_id, title, acceptance, status, progress_note,
                    assignee_member_id, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?)""",
                (
                    gid_id,
                    group_id,
                    title.strip() or "新目标",
                    (acceptance or "").strip(),
                    st,
                    (assignee_member_id or "").strip(),
                    next_order,
                    ts,
                    ts,
                ),
            )
            self.conn.commit()
            r = self.conn.execute("SELECT * FROM group_goals WHERE goal_id = ?", (gid_id,)).fetchone()
            return dict(r) if r else {}

    def update_group_goal(self, goal_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {"title", "acceptance", "status", "progress_note", "assignee_member_id", "sort_order"}
        sets: List[str] = []
        vals: List[Any] = []
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k == "status" and v not in ("todo", "in_progress", "blocked", "done"):
                continue
            if k == "sort_order":
                v = int(v)
            sets.append(f"{k} = ?")
            vals.append(v)
        if not sets:
            return self.get_group_goal(goal_id)
        sets.append("updated_at = ?")
        vals.append(now_iso())
        vals.append(goal_id)
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE group_goals SET {', '.join(sets)} WHERE goal_id = ?",
                tuple(vals),
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
            r = self.conn.execute("SELECT * FROM group_goals WHERE goal_id = ?", (goal_id,)).fetchone()
            return dict(r) if r else None

    def delete_group_goal(self, goal_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM group_goals WHERE goal_id = ?", (goal_id,))
            self.conn.commit()
            return cur.rowcount > 0

    # ---- Cross-Project Experience Summarizer Runs ----

    @staticmethod
    def _row_to_experience_run(r: Any) -> Dict[str, Any]:
        d = dict(r)
        for jcol, out_key in (
            ("sources_json", "sources"),
            ("draft_items_json", "draft_items"),
            ("saved_memory_ids_json", "saved_memory_ids"),
        ):
            raw = d.pop(jcol, "[]")
            try:
                parsed = json.loads(raw) if raw else []
                d[out_key] = parsed if isinstance(parsed, list) else []
            except Exception:
                d[out_key] = []
        d["scanned_sessions"] = int(d.get("scanned_sessions") or 0)
        d["scanned_messages"] = int(d.get("scanned_messages") or 0)
        d["elapsed_ms"] = int(d.get("elapsed_ms") or 0)
        return d

    def create_experience_run(
        self,
        *,
        trigger_type: str = "manual",
        agent_type: str = "codex",
        model_override: str = "",
        space_id: str = "personal",
        save_mode: str = "preview",
        sources: Optional[List[str]] = None,
        status: str = "running",
    ) -> Dict[str, Any]:
        ts = now_iso()
        rid = new_id("exprun")
        with self._lock:
            self.conn.execute(
                """INSERT INTO experience_runs (
                    run_id, trigger_type, agent_type, model_override, space_id, save_mode,
                    status, sources_json, scanned_sessions, scanned_messages,
                    draft_items_json, saved_memory_ids_json, summary_note, error_text,
                    watermark_to, elapsed_ms, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '[]', '[]', '', '', '', 0, ?, ?)""",
                (
                    rid,
                    trigger_type,
                    agent_type,
                    model_override,
                    space_id or "personal",
                    save_mode if save_mode in ("preview", "auto_save") else "preview",
                    status,
                    json.dumps(sources or [], ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM experience_runs WHERE run_id = ?", (rid,)).fetchone()
            return self._row_to_experience_run(row) if row else {}

    def get_experience_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM experience_runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_experience_run(row) if row else None

    def list_experience_runs(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM experience_runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, min(100, int(limit or 30))),),
            ).fetchall()
            return [self._row_to_experience_run(r) for r in rows]

    def update_experience_run(self, run_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        col_map = {
            "status": "status",
            "scanned_sessions": "scanned_sessions",
            "scanned_messages": "scanned_messages",
            "summary_note": "summary_note",
            "error_text": "error_text",
            "watermark_to": "watermark_to",
            "elapsed_ms": "elapsed_ms",
            "save_mode": "save_mode",
            "sources": "sources_json",
            "draft_items": "draft_items_json",
            "saved_memory_ids": "saved_memory_ids_json",
        }
        sets: List[str] = []
        vals: List[Any] = []
        for k, v in patch.items():
            if k not in col_map:
                continue
            col = col_map[k]
            if col.endswith("_json"):
                v = json.dumps(v if isinstance(v, list) else [], ensure_ascii=False)
            elif col in ("scanned_sessions", "scanned_messages", "elapsed_ms"):
                v = int(v or 0)
            sets.append(f"{col} = ?")
            vals.append(v)
        if not sets:
            return self.get_experience_run(run_id)
        sets.append("updated_at = ?")
        vals.append(now_iso())
        vals.append(run_id)
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE experience_runs SET {', '.join(sets)} WHERE run_id = ?",
                tuple(vals),
            )
            self.conn.commit()
            if cur.rowcount == 0:
                return None
            row = self.conn.execute("SELECT * FROM experience_runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_experience_run(row) if row else None

    def delete_experience_run(self, run_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM experience_runs WHERE run_id = ?", (run_id,))
            self.conn.commit()
            return cur.rowcount > 0


class _CommittedReadOnlyDBView:
    """Isolated read-only connection view used when the caller's primary conn has an open transaction."""

    _is_readonly_view = True

    def __init__(self, db_path: str, conn: sqlite3.Connection) -> None:
        self.db_path = db_path
        self.conn = conn
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def is_in_transaction(self, *, deadline: Optional[float] = None) -> bool:
        return False

    def get_settings(self, *, deadline: Optional[float] = None) -> Dict[str, Any]:
        with _acquire_lock_budget(self._lock, deadline):
            out = {r["key"]: json.loads(r["value_json"]) for r in self.conn.execute("SELECT key, value_json FROM settings").fetchall()}
            pu = out.get("paused_until")
            if pu:
                try:
                    if datetime.fromisoformat(pu) <= datetime.now(TZ8):
                        out["paused_until"] = None
                except Exception:
                    pass
            out["is_paused"] = bool(out.get("paused_manual") or out.get("paused_until"))
            return out

    def get_connection(self, connection_id: str, *, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
        with _acquire_lock_budget(self._lock, deadline):
            r = self.conn.execute("SELECT * FROM connections WHERE connection_id = ?", (connection_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["authorized"] = bool(d["authorized"])
            d["allowed_spaces"] = json.loads(d.pop("allowed_spaces_json"))
            d["perms"] = json.loads(d.pop("perms_json"))
            d["capabilities"] = json.loads(d.pop("capabilities_json"))
            return d

    def list_spaces(self, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        with _acquire_lock_budget(self._lock, deadline):
            return [dict(r) for r in self.conn.execute("SELECT * FROM spaces ORDER BY kind='personal' DESC, created_at ASC").fetchall()]

    def _row_to_memory_ro(self, r: sqlite3.Row) -> Dict[str, Any]:
        d = dict(r)
        d["keywords"] = json.loads(d.pop("keywords_json") or "[]")
        d["entities"] = json.loads(d.pop("entities_json", "[]") or "[]")
        d["category"] = d.get("category") or ""
        cs = d.get("curation_status") or "pending_semantic"
        d["curation_status"] = cs
        d["curation_status_label"] = CURATION_STATUS_LABELS.get(cs, CURATION_STATUS_LABELS["pending_semantic"])
        raw = d.pop("curation_json", None)
        if raw:
            d["curation"] = json.loads(raw)
        d["pinned"] = bool(d["pinned"])
        vj = d.pop("vector_json")
        d["has_vector"] = vj is not None
        d["_vector"] = json.loads(vj) if vj else None
        d["deliveries"] = []
        if d.get("supersedes_id"):
            prev = self.conn.execute(
                "SELECT memory_id, summary, verbatim_quote, recorded_at, effective_at, valid_to FROM memories WHERE memory_id = ? AND deleted_at IS NULL",
                (d["supersedes_id"],),
            ).fetchone()
            d["previous_version"] = dict(prev) if prev else None
        else:
            d["previous_version"] = None
        return d

    def list_memories(self, space_id: Optional[str] = None, tab: str = "all", source_agent: Optional[str] = None, include_superseded: bool = False, *, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
        sql, params = "SELECT * FROM memories WHERE deleted_at IS NULL", []
        if space_id and space_id != "all":
            sql += " AND space_id = ?"
            params.append(space_id)
        if not include_superseded:
            sql += " AND status != 'superseded'"
        if tab == "pinned":
            sql += " AND pinned = 1"
        elif tab == "pending_confirm":
            sql += " AND status = 'pending_confirm'"
        elif tab in ("llm_curated", "local_auto", "pending_semantic", "user_confirmed"):
            sql += " AND curation_status = ?"
            params.append(tab)
        if source_agent and source_agent != "all":
            sql += " AND source_agent = ?"
            params.append(source_agent)
        with _acquire_lock_budget(self._lock, deadline):
            rows = self.conn.execute(sql + " ORDER BY recorded_at DESC", params).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                if deadline is not None and time.perf_counter() >= deadline:
                    raise LockBudgetExceeded("list_memories_budget_exceeded")
                out.append(self._row_to_memory_ro(r))
            return out

    def record_delivery(self, *_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("record_delivery is forbidden on _CommittedReadOnlyDBView")

    def _filter_excluded_session_spaces_locked(
        self,
        session_refs: Sequence[str],
        spaces: Sequence[str],
        *,
        connection_id: Optional[str] = None,
        primary_session_ref: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        return DesktopDB._filter_excluded_session_spaces_locked(
            self,  # type: ignore[arg-type]
            session_refs,
            spaces,
            connection_id=connection_id,
            primary_session_ref=primary_session_ref,
        )

    def filter_excluded_session_spaces(
        self,
        session_ids: Sequence[str],
        spaces: Sequence[str],
        *,
        connection_id: Optional[str] = None,
        primary_session_ref: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> Tuple[List[str], List[str]]:
        return DesktopDB.filter_excluded_session_spaces(
            self,  # type: ignore[arg-type]
            session_ids,
            spaces,
            connection_id=connection_id,
            primary_session_ref=primary_session_ref,
            deadline=deadline,
        )

    def has_excluded_session(
        self,
        session_ids: Sequence[str],
        *,
        space_id: Optional[str] = None,
        space_ids: Optional[Sequence[str]] = None,
        connection_id: Optional[str] = None,
        primary_session_ref: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        return DesktopDB.has_excluded_session(
            self,  # type: ignore[arg-type]
            session_ids,
            space_id=space_id,
            space_ids=space_ids,
            connection_id=connection_id,
            primary_session_ref=primary_session_ref,
            deadline=deadline,
        )

    def verify_and_record_deliveries(
        self,
        *,
        connection_id: Optional[str],
        agent_type: str,
        session_id: str,
        query: str,
        requested_spaces: Sequence[str],
        delivered_items: Sequence[Dict[str, Any]],
        expected_sigs: Dict[str, str],
        record_delivery: bool,
        k_cutoff_iso: str,
        hide_superseded_or_hist: bool,
        include_superseded_for_history: bool,
        require_auto_inject: bool = False,
        extra_session_ids: Sequence[str] = (),
        deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        # Re-use DesktopDB's verification logic strictly with record_delivery=False.
        return DesktopDB.verify_and_record_deliveries(
            self,  # type: ignore[arg-type]
            connection_id=connection_id,
            agent_type=agent_type,
            session_id=session_id,
            query=query,
            requested_spaces=requested_spaces,
            delivered_items=delivered_items,
            expected_sigs=expected_sigs,
            record_delivery=False,
            k_cutoff_iso=k_cutoff_iso,
            hide_superseded_or_hist=hide_superseded_or_hist,
            include_superseded_for_history=include_superseded_for_history,
            require_auto_inject=require_auto_inject,
            extra_session_ids=extra_session_ids,
            deadline=deadline,
        )
