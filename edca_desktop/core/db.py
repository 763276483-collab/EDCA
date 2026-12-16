"""Real SQLite (WAL) local memory database for EDCA Desktop v0.9."""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .privacy import redact_sensitive_text
from .semantic import CURATION_STATUS_LABELS, sanitize_semantic_tags

TZ8 = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ8).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:14]}"


class DesktopDB:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self.last_migration_backup_path: Optional[str] = None
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()
        self._ensure_defaults()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def curation_transaction(self):
        # Other HTTP handlers commit on self.conn. Keep the entire review on
        # its own connection, including the final stale-source checks.
        tx = copy(self)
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
            """
        )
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

    def get_settings(self) -> Dict[str, Any]:
        out = {r["key"]: json.loads(r["value_json"]) for r in self.conn.execute("SELECT key, value_json FROM settings").fetchall()}
        pu = out.get("paused_until")
        if pu:
            try:
                if datetime.fromisoformat(pu) <= datetime.now(TZ8):
                    self.update_settings({"paused_until": None})
                    out["paused_until"] = None
            except Exception:
                pass
        out["is_paused"] = bool(out.get("paused_manual") or out.get("paused_until"))
        return out

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        ts = now_iso()
        for k, v in patch.items():
            self.conn.execute("INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)", (k, json.dumps(v, ensure_ascii=False), ts))
        self.conn.commit()
        return self.get_settings()

    def set_pause(self, mode: str) -> Dict[str, Any]:
        if mode == "15m":
            return self.update_settings({"paused_until": (datetime.now(TZ8) + timedelta(minutes=15)).isoformat(timespec="seconds"), "paused_manual": False})
        if mode == "manual":
            return self.update_settings({"paused_manual": True, "paused_until": None})
        if mode == "private":
            return self.update_settings({"private_mode": True, "paused_manual": True, "paused_until": None})
        return self.update_settings({"paused_manual": False, "paused_until": None, "private_mode": False})

    def list_spaces(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM spaces ORDER BY kind='personal' DESC, created_at ASC").fetchall()]

    def create_space(self, name: str, kind: str = "project", description: str = "", space_id: Optional[str] = None) -> Dict[str, Any]:
        sid = space_id or new_id("sp")
        self.conn.execute("INSERT OR IGNORE INTO spaces (space_id, name, kind, description, excluded, created_at) VALUES (?, ?, ?, ?, 0, ?)", (sid, name.strip(), kind, description.strip(), now_iso()))
        self.conn.commit()
        return dict(self.conn.execute("SELECT * FROM spaces WHERE space_id = ?", (sid,)).fetchone())

    def set_space_excluded(self, space_id: str, excluded: bool) -> None:
        self.conn.execute("UPDATE spaces SET excluded = ? WHERE space_id = ?", (1 if excluded else 0, space_id))
        self.conn.commit()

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
        return self.get_connection(connection_id)  # type: ignore

    def get_connection(self, connection_id: str) -> Optional[Dict[str, Any]]:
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
        return [c for r in self.conn.execute("SELECT connection_id FROM connections ORDER BY created_at ASC").fetchall() if (c := self.get_connection(r["connection_id"]))]

    def mark_connection_handshake(self, connection_id: str) -> None:
        ts = now_iso()
        c = self.get_connection(connection_id)
        if not c:
            return
        caps = c["capabilities"]
        for k in ("search_memory", "explicit_save"):
            if caps.get(k) == "待测试":
                caps[k] = "已验证"
        self.conn.execute("UPDATE connections SET status = 'connected', last_handshake_at = ?, capabilities_json = ?, updated_at = ? WHERE connection_id = ?", (ts, json.dumps(caps, ensure_ascii=False), ts, connection_id))
        self.conn.commit()

    def mark_connection_auto_recorded(self, connection_id: str, role: str) -> None:
        ts = now_iso()
        c = self.get_connection(connection_id)
        if not c:
            return
        caps = c["capabilities"]
        if role == "user":
            caps["auto_record_user"] = "已验证"
        elif role == "assistant":
            caps["auto_record_assistant"] = "已验证"
        self.conn.execute("UPDATE connections SET last_auto_record_at = ?, capabilities_json = ?, updated_at = ? WHERE connection_id = ?", (ts, json.dumps(caps, ensure_ascii=False), ts, connection_id))
        self.conn.commit()

    def set_connection_status(self, connection_id: str, status: str, authorized: Optional[bool] = None) -> None:
        ts = now_iso()
        if authorized is None:
            self.conn.execute("UPDATE connections SET status = ?, updated_at = ? WHERE connection_id = ?", (status, ts, connection_id))
        else:
            self.conn.execute("UPDATE connections SET status = ?, authorized = ?, updated_at = ? WHERE connection_id = ?", (status, 1 if authorized else 0, ts, connection_id))
        self.conn.commit()

    def upsert_session(self, session_id: str, connection_id: str, agent_type: str, space_id: str, title: str = "", source_file_path: Optional[str] = None) -> Dict[str, Any]:
        ts = now_iso()
        ex = self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if ex:
            if source_file_path and not ex["source_file_path"]:
                self.conn.execute("UPDATE sessions SET updated_at = ?, source_file_path = ? WHERE session_id = ?", (ts, source_file_path, session_id))
            else:
                self.conn.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (ts, session_id))
            self.conn.commit()
            return dict(self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())
        self.conn.execute("INSERT INTO sessions (session_id, connection_id, agent_type, space_id, title, excluded, source_file_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)", (session_id, connection_id, agent_type, space_id, title or f"{agent_type} 会话", source_file_path, ts, ts))
        self.conn.commit()
        return dict(self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())

    def set_session_excluded(self, session_id: str, excluded: bool) -> None:
        self.conn.execute("UPDATE sessions SET excluded = ? WHERE session_id = ?", (1 if excluded else 0, session_id))
        self.conn.commit()

    def list_sessions(self, space_id: Optional[str] = None, agent_type: Optional[str] = None, search: str = "") -> List[Dict[str, Any]]:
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
                self.conn.execute("UPDATE messages SET source_file_path = ?, source_line_no = COALESCE(source_line_no, ?) WHERE message_id = ?", (source_file_path, source_line_no, dup["message_id"]))
                self.conn.commit()
                dup = self.conn.execute("SELECT * FROM messages WHERE message_id = ?", (dup["message_id"],)).fetchone()
            d = dict(dup)
            d["redacted_types"] = json.loads(d.pop("redacted_types_json"))
            return (d, False, "idempotent_duplicate")

        self.upsert_session(session_id, connection_id, agent_type, space_id, title=redacted_text[:28] if role == "user" else "", source_file_path=source_file_path)
        mid = new_id("msg")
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
        row = dict(self.conn.execute("SELECT * FROM messages WHERE message_id = ?", (mid,)).fetchone())
        row["redacted_types"] = json.loads(row.pop("redacted_types_json"))
        return (row, True, None)

    def get_message_source_and_context(self, message_id: str, window: int = 2) -> Dict[str, Any]:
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
        return self.get_memory(mid)

    def get_memory(self, memory_id: str) -> Optional[Dict[str, Any]]:
        r = self.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,)).fetchone()
        return self._row_to_memory(r) if r else None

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
        self.conn.execute(
            f"UPDATE memories SET {', '.join(sets)} WHERE memory_id = ? AND deleted_at IS NULL",
            params,
        )
        if commit:
            self.conn.commit()
        return self.get_memory(memory_id)

    def revise_memory(self, memory_id: str, new_summary: str, new_quote: Optional[str] = None, effective_at: Optional[str] = None) -> Optional[Dict[str, Any]]:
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
        if pinned is not None:
            self.conn.execute("UPDATE memories SET pinned = ? WHERE memory_id = ? AND deleted_at IS NULL", (1 if pinned else 0, memory_id))
        if confirm:
            self.conn.execute("UPDATE memories SET status = 'active', curation_status = 'user_confirmed' WHERE memory_id = ? AND deleted_at IS NULL", (memory_id,))
        self.conn.commit()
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
        return {"deleted": True, "mode": mode, "memory_id": memory_id, "source_message_affected": src_msg_id, "boundary_note": "已清除本机原文/记忆/向量与引用记录；本机删除无法撤回已发送到远端宿主的副本或用户另存备份。"}

    def delete_session_cascade(self, session_id: str) -> Dict[str, int]:
        ts = now_iso()
        msg_ids = [r["message_id"] for r in self.conn.execute("SELECT message_id FROM messages WHERE session_id = ?", (session_id,)).fetchall()]
        mem_ids = {mem for mid in msg_ids for mem in self._memories_for_source(mid)}
        for mem_id in mem_ids:
            self._erase_memory(mem_id, ts)
        self.conn.execute("UPDATE messages SET deleted_at = ?, tombstoned_no_regen = 1, text = '' WHERE session_id = ?", (ts, session_id))
        self.conn.execute("UPDATE sessions SET deleted_at = ?, title = '' WHERE session_id = ?", (ts, session_id))
        self.conn.commit()
        return {"deleted_messages": len(msg_ids), "deleted_memories": len(mem_ids)}

    def record_delivery(self, memory_id: str, connection_id: str, agent_type: str, space_id: str, session_id: str, query_preview: str, delivered_snippet: str, match_clues: Sequence[str], raw_score: Optional[float] = None) -> str:
        did = new_id("dlv")
        red_q, _ = redact_sensitive_text(query_preview[:120])
        self.conn.execute(
            "INSERT INTO memory_deliveries (delivery_id, memory_id, connection_id, agent_type, space_id, session_id, query_preview, delivered_snippet, delivery_status, match_clues_json, raw_score, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'provided_to_agent', ?, ?, ?)",
            (did, memory_id, connection_id, agent_type, space_id, session_id, red_q, delivered_snippet, json.dumps(list(match_clues), ensure_ascii=False), raw_score, now_iso()),
        )
        self.conn.commit()
        return did

    def export_snapshot(self, include_messages: bool = True) -> Dict[str, Any]:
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
