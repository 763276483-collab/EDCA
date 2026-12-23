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
from .semantic import CURATION_STATUS_LABELS, sanitize_semantic_tags

TZ8 = timezone(timedelta(hours=8))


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

    def _backup_before_migration_if_needed(self, required_mem_cols: Sequence[str]) -> Optional[str]:
        if self.db_path == ":memory:":
            return None
        p = Path(self.db_path)
        if not p.exists() or p.stat().st_size == 0:
            return None
        has_memories = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if not has_memories:
            return None
        existing_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(memories)")}
        if all(c in existing_cols for c in required_mem_cols):
            return None
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            pass
        stamp = datetime.now(TZ8).strftime("%Y%m%d_%H%M%S")
        backup_path = p.with_name(f"{p.name}.bak.{stamp}")
        idx = 1
        while backup_path.exists():
            backup_path = p.with_name(f"{p.name}.bak.{stamp}_{idx}")
            idx += 1
        shutil.copy2(p, backup_path)
        self.last_migration_backup_path = str(backup_path)
        return self.last_migration_backup_path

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
                session_id TEXT PRIMARY KEY, connection_id TEXT NOT NULL, agent_type TEXT NOT NULL,
                space_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', excluded INTEGER NOT NULL DEFAULT 0,
                deleted_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                message_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'local_user',
                connection_id TEXT NOT NULL, session_id TEXT NOT NULL, space_id TEXT NOT NULL,
                turn_key TEXT NOT NULL, role TEXT NOT NULL, msg_version INTEGER NOT NULL DEFAULT 1,
                text TEXT NOT NULL, redacted_types_json TEXT NOT NULL DEFAULT '[]',
                source_channel TEXT NOT NULL DEFAULT 'hook', recorded_at TEXT NOT NULL,
                tombstoned_no_regen INTEGER NOT NULL DEFAULT 0, deleted_at TEXT,
                UNIQUE(owner_id, connection_id, session_id, turn_key, role, msg_version)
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
                PRIMARY KEY(memory_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_cur_source ON curation_sources(message_id);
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

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        ts = now_iso()
        with self._lock:
            tc_before = self.conn.total_changes
            for k, v in patch.items():
                self.conn.execute("INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)", (k, json.dumps(v, ensure_ascii=False), ts))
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
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

    def upsert_session(self, session_id: str, connection_id: str, agent_type: str, space_id: str, title: str = "", source_file_path: Optional[str] = None) -> Dict[str, Any]:
        ts = now_iso()
        with self._lock:
            ex = self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            tc_before = self.conn.total_changes
            if ex:
                if source_file_path and not ex["source_file_path"]:
                    self.conn.execute("UPDATE sessions SET updated_at = ?, source_file_path = ? WHERE session_id = ?", (ts, source_file_path, session_id))
                else:
                    self.conn.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (ts, session_id))
                self.conn.commit()
                self._note_non_memory_commit(tc_before)
                return dict(self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())
            self.conn.execute("INSERT INTO sessions (session_id, connection_id, agent_type, space_id, title, excluded, source_file_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)", (session_id, connection_id, agent_type, space_id, title or f"{agent_type} 会话", source_file_path, ts, ts))
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            return dict(self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())

    def set_session_excluded(self, session_id: str, excluded: bool) -> None:
        with self._lock:
            tc_before = self.conn.total_changes
            self.conn.execute("UPDATE sessions SET excluded = ? WHERE session_id = ?", (1 if excluded else 0, session_id))
            self.conn.commit()
            self._note_non_memory_commit(tc_before)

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
                msgs = self.get_session_messages(s["session_id"])
                if search and not any(search.lower() in m["text"].lower() for m in msgs) and search.lower() not in s["title"].lower():
                    continue
                s["message_count"] = len(msgs)
                s["preview"] = msgs[-1]["text"][:80] if msgs else ""
                out.append(s)
            return out

    def get_session_messages(self, session_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM messages WHERE session_id = ? AND deleted_at IS NULL ORDER BY recorded_at ASC, rowid ASC", (session_id,)).fetchall()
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
    ) -> Tuple[Optional[Dict[str, Any]], bool, Optional[str]]:
        with self._lock:
            st = self.get_settings()
            if st.get("is_paused") or st.get("private_mode"):
                return (None, False, "paused_or_private_mode")
            sp_row = self.conn.execute("SELECT excluded FROM spaces WHERE space_id = ?", (space_id,)).fetchone()
            if sp_row and sp_row["excluded"]:
                return (None, False, "space_excluded")
            sess_row = self.conn.execute("SELECT excluded, deleted_at FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if sess_row and (sess_row["excluded"] or sess_row["deleted_at"] is not None):
                return (None, False, "session_excluded_or_deleted")

            redacted_text, red_types = redact_sensitive_text(text)
            ts = recorded_at or now_iso()

            dup = self.conn.execute(
                "SELECT * FROM messages WHERE owner_id = 'local_user' AND connection_id = ? AND session_id = ? AND turn_key = ? AND role = ? AND msg_version = ?",
                (connection_id, session_id, turn_key, role, msg_version),
            ).fetchone()
            if dup is not None:
                if source_file_path and not dup["source_file_path"]:
                    tc_before = self.conn.total_changes
                    self.conn.execute("UPDATE messages SET source_file_path = ?, source_line_no = COALESCE(source_line_no, ?) WHERE message_id = ?", (source_file_path, source_line_no, dup["message_id"]))
                    self.conn.commit()
                    self._note_non_memory_commit(tc_before)
                    dup = self.conn.execute("SELECT * FROM messages WHERE message_id = ?", (dup["message_id"],)).fetchone()
                d = dict(dup)
                d["redacted_types"] = json.loads(d.pop("redacted_types_json"))
                return (d, False, "idempotent_duplicate")

            self.upsert_session(session_id, connection_id, agent_type, space_id, title=redacted_text[:28] if role == "user" else "", source_file_path=source_file_path)
            mid = new_id("msg")
            tc_before = self.conn.total_changes
            self.conn.execute(
                """
                INSERT INTO messages (
                    message_id, owner_id, connection_id, session_id, space_id, turn_key,
                    role, msg_version, text, redacted_types_json, source_channel, recorded_at,
                    source_file_path, source_line_no, tombstoned_no_regen, deleted_at
                ) VALUES (?, 'local_user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)
                """,
                (mid, connection_id, session_id, space_id, turn_key, role, msg_version, redacted_text, json.dumps(red_types, ensure_ascii=False), source_channel, ts, source_file_path, source_line_no),
            )
            self.conn.commit()
            self._note_non_memory_commit(tc_before)
            row = dict(self.conn.execute("SELECT * FROM messages WHERE message_id = ?", (mid,)).fetchone())
            row["redacted_types"] = json.loads(row.pop("redacted_types_json"))
            return (row, True, None)

    def get_message_source_and_context(self, message_id: str, window: int = 2) -> Dict[str, Any]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM messages WHERE message_id = ? AND deleted_at IS NULL", (message_id,)).fetchone()
            if not row:
                return {}
            sess = self.conn.execute("SELECT source_file_path FROM sessions WHERE session_id = ?", (row["session_id"],)).fetchone()
            src_path = row["source_file_path"] or (sess["source_file_path"] if sess else None)
            msgs = self.get_session_messages(row["session_id"])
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
                "session_id": row["session_id"],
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

    def get_previous_version_brief(self, supersedes_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not supersedes_id:
            return None
        with self._lock:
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

    def list_memories(self, space_id: Optional[str] = None, tab: str = "all", source_agent: Optional[str] = None, include_superseded: bool = False) -> List[Dict[str, Any]]:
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
        with self._lock:
            return [self._row_to_memory(r) for r in self.conn.execute(sql + " ORDER BY recorded_at DESC", params).fetchall()]

    def find_turn_memory(
        self,
        space_id: str,
        turn_key: Optional[str] = None,
        source_agent: Optional[str] = None,
        session_id: Optional[str] = None,
        window_seconds: int = 180,
    ) -> List[Dict[str, Any]]:
        """Locate recent active memories for same-turn Hook + MCP coordination."""
        with self._lock:
            if turn_key:
                rows = self.conn.execute(
                    "SELECT * FROM memories WHERE deleted_at IS NULL AND status != 'superseded' AND space_id = ? AND turn_key = ? ORDER BY recorded_at DESC",
                    (space_id, turn_key),
                ).fetchall()
                if rows:
                    return [self._row_to_memory(r) for r in rows]
            if source_agent:
                cutoff = (datetime.now(TZ8) - timedelta(seconds=window_seconds)).isoformat(timespec="seconds")
                sql = "SELECT * FROM memories WHERE deleted_at IS NULL AND status != 'superseded' AND space_id = ? AND source_agent = ? AND recorded_at >= ?"
                params: List[Any] = [space_id, source_agent, cutoff]
                if session_id:
                    sql += " AND (session_id = ? OR session_id IS NULL)"
                    params.append(session_id)
                rows = self.conn.execute(sql + " ORDER BY recorded_at DESC LIMIT 10", params).fetchall()
                return [self._row_to_memory(r) for r in rows]
            return []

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

    def revise_memory(self, memory_id: str, new_summary: str, new_quote: Optional[str] = None, effective_at: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            old = self.get_memory(memory_id)
            if not old:
                return None
            return self.create_memory(
                space_id=old["space_id"], summary=new_summary, verbatim_quote=new_quote or new_summary,
                source_agent="user_revision", speaker="user", kind=old["kind"], modality="actual",
                source_message_id=old.get("source_message_id"), keywords=old["keywords"],
                effective_at=effective_at or now_iso(), supersedes_id=memory_id, status="active", pinned=old["pinned"],
                category=old.get("category", ""), importance=old.get("importance"),
                confidence=old.get("confidence"), entities=old.get("entities", []),
                curation_status="user_confirmed", turn_key=old.get("turn_key"), session_id=old.get("session_id"),
            )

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

    def delete_session_cascade(self, session_id: str) -> Dict[str, int]:
        with self._lock:
            ts = now_iso()
            msg_ids = [r["message_id"] for r in self.conn.execute("SELECT message_id FROM messages WHERE session_id = ?", (session_id,)).fetchall()]
            mem_ids = {mem for mid in msg_ids for mem in self._memories_for_source(mid)}
            for mem_id in mem_ids:
                self._erase_memory(mem_id, ts)
            self.conn.execute("UPDATE messages SET deleted_at = ?, tombstoned_no_regen = 1, text = '' WHERE session_id = ?", (ts, session_id))
            self.conn.execute("UPDATE sessions SET deleted_at = ?, title = '' WHERE session_id = ?", (ts, session_id))
            self.conn.commit()
            self.mark_memories_dirty()
            return {"deleted_messages": len(msg_ids), "deleted_memories": len(mem_ids)}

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
                req_spaces = list(requested_spaces)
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
                    granted = set(json.loads(crow["allowed_spaces_json"] or "[]"))
                    req_spaces = [s for s in req_spaces if s in granted] if req_spaces else list(granted)

                # 3. Re-check space exclusion status.
                sp_rows = self.conn.execute("SELECT space_id, excluded FROM spaces").fetchall()
                sp_map = {str(r["space_id"]): bool(r["excluded"]) for r in sp_rows}
                live_spaces = {s for s in req_spaces if s in sp_map and not sp_map[s]}
                if not live_spaces:
                    if started_tx:
                        self.conn.rollback()
                    return {"outcome": "blocked", "blocked_status": "empty", "delivery_recorded": False}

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

    def list_memories(self, space_id: Optional[str] = None, tab: str = "all", source_agent: Optional[str] = None, include_superseded: bool = False) -> List[Dict[str, Any]]:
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
        with self._lock:
            return [self._row_to_memory_ro(r) for r in self.conn.execute(sql + " ORDER BY recorded_at DESC", params).fetchall()]

    def record_delivery(self, *_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("record_delivery is forbidden on _CommittedReadOnlyDBView")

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
            deadline=deadline,
        )
