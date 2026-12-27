"""Isolated SQLite WAL Persistence Ledger for EDCA Experience Learning.

Strictly separated from EDCA personal memory DB (`edca_main.sqlite3` / `edca_desktop.db`):
- Stored under `<data_dir>/learn/edca_learn.sqlite3`
- Never writes into the `personal` space by default
- Supports versioned migrations & rollback (`SCHEMA_VERSION = 1`)
- Idempotent adoptions keyed by `(job_id, version)` with transactional pointer updates
- Atomic revocation: rolls back `state_pointers`, increments `invalidation_generation` so
  retrieval caches & indexes immediately drop the revoked lesson, and retains `audit_logs`
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1

LESSON_STATUSES = (
    "candidate",
    "pending_verification",
    "verified_scoped",
    "revoked",
    "expired",
)

EVIDENCE_KINDS = (
    "source_fact",
    "migration_hypothesis",
    "local_verification",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_learn_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _jload(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


MIGRATION_V1_UP_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    query_conditions_json TEXT NOT NULL,
    coverage_count INTEGER NOT NULL DEFAULT 0,
    rate_limit_remaining INTEGER,
    rate_limit_reset_at TEXT,
    resume_cursor_json TEXT,
    trigger_slot TEXT,
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_collector_runs_slot
    ON collector_runs(trigger_slot) WHERE trigger_slot IS NOT NULL AND status IN ('running', 'completed');

CREATE TABLE IF NOT EXISTS repos (
    repo_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    license_spdx TEXT NOT NULL,
    license_verified INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    is_fork INTEGER NOT NULL DEFAULT 0,
    default_branch TEXT NOT NULL DEFAULT 'main',
    topics_json TEXT NOT NULL DEFAULT '[]',
    html_url TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    repo_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    license_spdx TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    stars INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    query_tag TEXT NOT NULL DEFAULT '',
    UNIQUE(run_id, repo_id)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_repo_time ON snapshots(repo_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    repo_id INTEGER NOT NULL,
    sha TEXT NOT NULL,
    path TEXT NOT NULL,
    lines TEXT NOT NULL,
    url TEXT NOT NULL,
    hash TEXT NOT NULL,
    claim TEXT NOT NULL,
    kind TEXT NOT NULL,
    problem TEXT NOT NULL DEFAULT '',
    mechanism TEXT NOT NULL DEFAULT '',
    preconditions TEXT NOT NULL DEFAULT '',
    counterexample TEXT NOT NULL DEFAULT '',
    suggestion TEXT NOT NULL DEFAULT '',
    repo_family TEXT NOT NULL DEFAULT '',
    is_fork INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(repo_id, sha, path, lines, hash, kind)
);
CREATE INDEX IF NOT EXISTS idx_evidence_repo_sha ON evidence(repo_id, sha);

CREATE TABLE IF NOT EXISTS lessons (
    id TEXT PRIMARY KEY,
    mechanism TEXT NOT NULL,
    mechanism_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    counterexample TEXT NOT NULL DEFAULT '',
    source_evidence_ids_json TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    supersedes TEXT,
    invalidation_reason TEXT NOT NULL DEFAULT '',
    cue TEXT NOT NULL DEFAULT '',
    suggestion TEXT NOT NULL DEFAULT '',
    repo_family TEXT NOT NULL DEFAULT '',
    source_sha TEXT NOT NULL DEFAULT '',
    h2_trace_id TEXT NOT NULL DEFAULT '',
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lessons_status_scope ON lessons(status, scope);

CREATE TABLE IF NOT EXISTS trials (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE,
    task_family TEXT NOT NULL,
    split TEXT NOT NULL,
    seed INTEGER NOT NULL,
    model_version TEXT NOT NULL,
    upstream_commit TEXT NOT NULL,
    base_rev TEXT NOT NULL,
    candidate_rev TEXT NOT NULL,
    mode TEXT NOT NULL,
    k INTEGER NOT NULL,
    trace_id TEXT NOT NULL,
    trace_json TEXT NOT NULL,
    base_score REAL,
    candidate_score REAL,
    delta_score REAL,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,
    failure_reason TEXT NOT NULL DEFAULT '',
    execution_kind TEXT NOT NULL DEFAULT 'real_h2_deterministic_adapter',
    lesson_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trials_family_split ON trials(task_family, split);

CREATE TABLE IF NOT EXISTS adoptions (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL,
    lesson_id TEXT NOT NULL,
    trial_id TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    approval_status TEXT NOT NULL,
    prev_state_pointer TEXT NOT NULL,
    new_state_pointer TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_adoptions_lesson ON adoptions(lesson_id, created_at DESC);

CREATE TABLE IF NOT EXISTS state_pointers (
    branch_name TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    active_lesson_ids_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    target_id TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_time ON audit_logs(created_at DESC);
"""

MIGRATION_V1_DOWN_SQL = """
DROP TABLE IF EXISTS audit_logs;
DROP TABLE IF EXISTS state_pointers;
DROP TABLE IF EXISTS adoptions;
DROP TABLE IF EXISTS trials;
DROP TABLE IF EXISTS lessons;
DROP TABLE IF EXISTS evidence;
DROP TABLE IF EXISTS snapshots;
DROP TABLE IF EXISTS repos;
DROP TABLE IF EXISTS collector_runs;
DROP TABLE IF EXISTS meta_state;
DELETE FROM schema_migrations WHERE version = 1;
"""


class LearnLedger:
    """Thread-safe SQLite WAL ledger for EDCA Experience Learning."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.migrate_up()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def migrate_up(self) -> int:
        with self._lock:
            self.conn.executescript(MIGRATION_V1_UP_SQL)
            now = utc_now_iso()
            self.conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, now),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO meta_state (key, value, updated_at) VALUES ('invalidation_generation', '1', ?)",
                (now,),
            )
            for branch in ("production", "experiment"):
                self.conn.execute(
                    "INSERT OR IGNORE INTO state_pointers (branch_name, snapshot_id, active_lesson_ids_json, updated_at) VALUES (?, ?, '[]', ?)",
                    (branch, f"snap_{branch}_base_0", now),
                )
            self.conn.commit()
            return SCHEMA_VERSION

    def migrate_down(self) -> int:
        with self._lock:
            self.conn.executescript(MIGRATION_V1_DOWN_SQL)
            self.conn.commit()
            return 0

    def get_invalidation_generation(self) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM meta_state WHERE key = 'invalidation_generation'"
            ).fetchone()
            return int(row["value"]) if row else 1

    def _bump_invalidation_generation_locked(self) -> int:
        cur = self.get_invalidation_generation()
        nxt = cur + 1
        self.conn.execute(
            "INSERT INTO meta_state (key, value, updated_at) VALUES ('invalidation_generation', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (str(nxt), utc_now_iso()),
        )
        return nxt

    def log_audit(
        self,
        event_type: str,
        actor: str,
        target_id: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> str:
        aid = new_learn_id("aud")
        with self._lock:
            self.conn.execute(
                "INSERT INTO audit_logs (id, event_type, actor, target_id, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (aid, event_type, actor, target_id, _jdump(details or {}), utc_now_iso()),
            )
            self.conn.commit()
        return aid

    def list_audit_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["details"] = _jload(d.pop("details_json", "{}"), {})
            out.append(d)
        return out

    # ---------------- Collector Runs / Repos / Snapshots ----------------

    def start_collector_run(
        self,
        run_id: Optional[str],
        query_conditions: Dict[str, Any],
        *,
        trigger_slot: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Create a collector run. Rejects duplicate trigger_slot cleanly."""
        rid = run_id or new_learn_id("crun")
        now = utc_now_iso()
        with self._lock:
            if trigger_slot:
                existing = self.conn.execute(
                    "SELECT * FROM collector_runs WHERE trigger_slot = ? AND status IN ('running', 'completed')",
                    (trigger_slot,),
                ).fetchone()
                if existing is not None:
                    rec = dict(existing)
                    rec["query_conditions"] = _jload(rec.pop("query_conditions_json", "{}"), {})
                    rec["resume_cursor"] = _jload(rec.pop("resume_cursor_json", None), None)
                    return (False, rec)
            self.conn.execute(
                """
                INSERT INTO collector_runs
                    (run_id, started_at, status, query_conditions_json, coverage_count, trigger_slot)
                VALUES (?, ?, 'running', ?, 0, ?)
                """,
                (rid, now, _jdump(query_conditions), trigger_slot),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM collector_runs WHERE run_id = ?", (rid,)).fetchone()
            rec = dict(row)
            rec["query_conditions"] = _jload(rec.pop("query_conditions_json", "{}"), {})
            rec["resume_cursor"] = _jload(rec.pop("resume_cursor_json", None), None)
            return (True, rec)

    def update_collector_run(
        self,
        run_id: str,
        *,
        status: Optional[str] = None,
        coverage_count: Optional[int] = None,
        rate_limit_remaining: Optional[int] = None,
        rate_limit_reset_at: Optional[str] = None,
        resume_cursor: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        sets: List[str] = []
        vals: List[Any] = []
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        if coverage_count is not None:
            sets.append("coverage_count = ?")
            vals.append(int(coverage_count))
        if rate_limit_remaining is not None:
            sets.append("rate_limit_remaining = ?")
            vals.append(int(rate_limit_remaining))
        if rate_limit_reset_at is not None:
            sets.append("rate_limit_reset_at = ?")
            vals.append(rate_limit_reset_at)
        if resume_cursor is not None:
            sets.append("resume_cursor_json = ?")
            vals.append(_jdump(resume_cursor))
        if error is not None:
            sets.append("error = ?")
            vals.append(error[:500])
        if finished:
            sets.append("finished_at = ?")
            vals.append(utc_now_iso())
        if not sets:
            return
        vals.append(run_id)
        with self._lock:
            self.conn.execute(f"UPDATE collector_runs SET {', '.join(sets)} WHERE run_id = ?", vals)
            self.conn.commit()

    def list_collector_runs(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM collector_runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["query_conditions"] = _jload(d.pop("query_conditions_json", "{}"), {})
            d["resume_cursor"] = _jload(d.pop("resume_cursor_json", None), None)
            out.append(d)
        return out

    def upsert_repo_and_snapshot(
        self,
        *,
        repo_id: int,
        full_name: str,
        license_spdx: str,
        license_verified: bool,
        archived: bool,
        is_fork: bool,
        observed_at: str,
        stars: int,
        run_id: str,
        query_tag: str = "",
        default_branch: str = "main",
        topics: Optional[Sequence[str]] = None,
        html_url: str = "",
        description: str = "",
        head_sha: str = "",
    ) -> Tuple[bool, str]:
        """Idempotently upserts repo metadata and inserts a snapshot (unique per run_id + repo_id).

        Returns (inserted_snapshot: bool, snapshot_id: str).
        """
        now = utc_now_iso()
        snap_id = f"snap_{run_id}_{int(repo_id)}"
        with self._lock:
            prev_row = self.conn.execute(
                "SELECT head_sha FROM repos WHERE repo_id = ?", (int(repo_id),)
            ).fetchone()
            prev_sha = prev_row["head_sha"] if prev_row else ""

            self.conn.execute(
                """
                INSERT INTO repos
                    (repo_id, full_name, license_spdx, license_verified, archived, is_fork,
                     default_branch, topics_json, html_url, description, head_sha, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    license_spdx = excluded.license_spdx,
                    license_verified = excluded.license_verified,
                    archived = excluded.archived,
                    is_fork = excluded.is_fork,
                    default_branch = excluded.default_branch,
                    topics_json = excluded.topics_json,
                    html_url = excluded.html_url,
                    description = excluded.description,
                    head_sha = CASE WHEN excluded.head_sha != '' THEN excluded.head_sha ELSE repos.head_sha END,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    int(repo_id),
                    full_name,
                    license_spdx,
                    1 if license_verified else 0,
                    1 if archived else 0,
                    1 if is_fork else 0,
                    default_branch,
                    _jdump(list(topics or [])),
                    html_url,
                    description[:400],
                    head_sha,
                    now,
                    now,
                ),
            )

            # Flag linked lessons for review if upstream commit SHA changed (never overwrite history)
            if prev_sha and head_sha and prev_sha != head_sha:
                self._flag_lessons_for_source_change_locked(int(repo_id), prev_sha, head_sha)

            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO snapshots
                    (snapshot_id, repo_id, full_name, license_spdx, observed_at, stars, run_id, query_tag)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (snap_id, int(repo_id), full_name, license_spdx, observed_at, int(stars), run_id, query_tag),
            )
            inserted = cur.rowcount > 0
            self.conn.commit()
            return (inserted, snap_id)

    def _flag_lessons_for_source_change_locked(self, repo_id: int, old_sha: str, new_sha: str) -> None:
        ev_rows = self.conn.execute(
            "SELECT id FROM evidence WHERE repo_id = ?", (repo_id,)
        ).fetchall()
        ev_ids = {r["id"] for r in ev_rows}
        if not ev_ids:
            return
        lessons = self.conn.execute(
            "SELECT id, source_evidence_ids_json FROM lessons WHERE status IN ('verified_scoped', 'pending_verification')"
        ).fetchall()
        now = utc_now_iso()
        for lr in lessons:
            l_evs = set(_jload(lr["source_evidence_ids_json"], []))
            if l_evs & ev_ids:
                self.conn.execute(
                    "UPDATE lessons SET needs_review = 1, review_reason = ?, updated_at = ? WHERE id = ?",
                    (f"source_sha_changed:{old_sha[:10]}->{new_sha[:10]}", now, lr["id"]),
                )

    def get_snapshots_for_run(self, run_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM snapshots WHERE run_id = ? ORDER BY repo_id ASC", (run_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_snapshots_for_repo(self, repo_id: int) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM snapshots WHERE repo_id = ? ORDER BY observed_at DESC", (int(repo_id),)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_repos(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM repos ORDER BY last_seen_at DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["topics"] = _jload(d.pop("topics_json", "[]"), [])
            out.append(d)
        return out

    # ---------------- Evidence ----------------

    def add_evidence(
        self,
        *,
        evidence_id: Optional[str] = None,
        repo_id: int,
        sha: str,
        path: str,
        lines: str,
        url: str,
        content_hash: str,
        claim: str,
        kind: str,
        problem: str = "",
        mechanism: str = "",
        preconditions: str = "",
        counterexample: str = "",
        suggestion: str = "",
        repo_family: str = "",
        is_fork: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        if kind not in EVIDENCE_KINDS:
            raise ValueError(f"invalid evidence kind: {kind!r}")
        if not url.strip() or not sha.strip() or not claim.strip() or not content_hash.strip():
            raise ValueError("evidence requires non-empty sha, url, content_hash, and claim (abstain otherwise)")
        eid = evidence_id or new_learn_id("ev")
        now = utc_now_iso()
        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM evidence WHERE repo_id = ? AND sha = ? AND path = ? AND lines = ? AND hash = ? AND kind = ?",
                (int(repo_id), sha, path, lines, content_hash, kind),
            ).fetchone()
            if existing is not None:
                return (False, dict(existing))
            self.conn.execute(
                """
                INSERT INTO evidence
                    (id, repo_id, sha, path, lines, url, hash, claim, kind,
                     problem, mechanism, preconditions, counterexample, suggestion, repo_family, is_fork, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    int(repo_id),
                    sha,
                    path,
                    lines,
                    url,
                    content_hash,
                    claim,
                    kind,
                    problem,
                    mechanism,
                    preconditions,
                    counterexample,
                    suggestion,
                    repo_family,
                    1 if is_fork else 0,
                    now,
                ),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM evidence WHERE id = ?", (eid,)).fetchone()
            return (True, dict(row))

    def get_evidence(self, evidence_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
        return dict(row) if row else None

    def list_evidence(self, repo_id: Optional[int] = None, kind: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        vals: List[Any] = []
        if repo_id is not None:
            clauses.append("repo_id = ?")
            vals.append(int(repo_id))
        if kind:
            clauses.append("kind = ?")
            vals.append(kind)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        vals.append(limit)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM evidence {where} ORDER BY created_at DESC LIMIT ?", vals
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- Lessons ----------------

    def create_lesson(
        self,
        *,
        lesson_id: Optional[str] = None,
        mechanism: str,
        scope: str,
        source_evidence_ids: Sequence[str],
        counterexample: str = "",
        status: str = "candidate",
        supersedes: Optional[str] = None,
        cue: str = "",
        suggestion: str = "",
        repo_family: str = "",
        source_sha: str = "",
        h2_trace_id: str = "",
    ) -> Tuple[bool, Dict[str, Any]]:
        if status not in LESSON_STATUSES:
            raise ValueError(f"invalid lesson status: {status!r}")
        ev_ids = [str(e).strip() for e in source_evidence_ids if str(e).strip()]
        if not ev_ids:
            raise ValueError("lesson must reference at least one evidence ID (abstain when no evidence)")
        mech_key = hashlib.sha256(f"{mechanism.strip().lower()}|{scope.strip().lower()}".encode("utf-8")).hexdigest()[:16]
        now = utc_now_iso()
        with self._lock:
            # Verify all referenced evidence IDs actually exist in the ledger
            placeholders = ",".join("?" for _ in ev_ids)
            found = {
                r["id"]
                for r in self.conn.execute(
                    f"SELECT id FROM evidence WHERE id IN ({placeholders})", ev_ids
                ).fetchall()
            }
            missing = [e for e in ev_ids if e not in found]
            if missing:
                raise ValueError(f"unverified evidence_id(s): {', '.join(missing)}")

            # Deduplicate by (mechanism_key, scope, source_sha) while allowing conflicting versions to coexist
            dup = self.conn.execute(
                "SELECT * FROM lessons WHERE mechanism_key = ? AND scope = ? AND source_sha = ? AND status != 'revoked'",
                (mech_key, scope, source_sha),
            ).fetchone()
            if dup is not None:
                return (False, self._decode_lesson_row(dup))

            version = 1
            if supersedes:
                prev = self.conn.execute("SELECT version FROM lessons WHERE id = ?", (supersedes,)).fetchone()
                if prev:
                    version = int(prev["version"]) + 1

            lid = lesson_id or new_learn_id("les")
            self.conn.execute(
                """
                INSERT INTO lessons
                    (id, mechanism, mechanism_key, scope, counterexample, source_evidence_ids_json,
                     status, version, supersedes, invalidation_reason, cue, suggestion,
                     repo_family, source_sha, h2_trace_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lid,
                    mechanism.strip(),
                    mech_key,
                    scope.strip(),
                    counterexample.strip(),
                    _jdump(ev_ids),
                    status,
                    version,
                    supersedes,
                    cue.strip(),
                    suggestion.strip(),
                    repo_family.strip(),
                    source_sha.strip(),
                    h2_trace_id.strip(),
                    now,
                    now,
                ),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM lessons WHERE id = ?", (lid,)).fetchone()
            return (True, self._decode_lesson_row(row))

    def _decode_lesson_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["source_evidence_ids"] = _jload(d.pop("source_evidence_ids_json", "[]"), [])
        d["needs_review"] = bool(d.get("needs_review"))
        return d

    def get_lesson(self, lesson_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        return self._decode_lesson_row(row) if row else None

    def list_lessons(
        self,
        *,
        status: Optional[str] = None,
        scope: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        vals: List[Any] = []
        if status:
            clauses.append("status = ?")
            vals.append(status)
        if scope:
            clauses.append("scope = ?")
            vals.append(scope)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        vals.append(limit)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM lessons {where} ORDER BY updated_at DESC LIMIT ?", vals
            ).fetchall()
        return [self._decode_lesson_row(r) for r in rows]

    def transition_lesson_status(
        self,
        lesson_id: str,
        new_status: str,
        *,
        reason: str = "",
        actor: str = "system",
        h2_trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if new_status not in LESSON_STATUSES:
            raise ValueError(f"invalid status: {new_status!r}")
        now = utc_now_iso()
        with self._lock:
            cur = self.get_lesson(lesson_id)
            if not cur:
                raise KeyError(f"lesson not found: {lesson_id}")
            if h2_trace_id is not None:
                self.conn.execute(
                    "UPDATE lessons SET status = ?, invalidation_reason = ?, h2_trace_id = ?, updated_at = ? WHERE id = ?",
                    (new_status, reason, h2_trace_id, now, lesson_id),
                )
            else:
                self.conn.execute(
                    "UPDATE lessons SET status = ?, invalidation_reason = ?, updated_at = ? WHERE id = ?",
                    (new_status, reason, now, lesson_id),
                )
            self._bump_invalidation_generation_locked()
            self.conn.execute(
                "INSERT INTO audit_logs (id, event_type, actor, target_id, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    new_learn_id("aud"),
                    f"lesson_status_{new_status}",
                    actor,
                    lesson_id,
                    _jdump({"from": cur["status"], "to": new_status, "reason": reason}),
                    now,
                ),
            )
            self.conn.commit()
            return self.get_lesson(lesson_id)  # type: ignore[return-value]

    # ---------------- Trials ----------------

    def record_trial(
        self,
        *,
        trial_id: Optional[str] = None,
        job_id: str,
        task_family: str,
        split: str,
        seed: int,
        model_version: str,
        upstream_commit: str,
        base_rev: str,
        candidate_rev: str,
        mode: str,
        k: int,
        trace_id: str,
        trace: Dict[str, Any],
        base_score: Optional[float],
        candidate_score: Optional[float],
        cost_usd: float,
        latency_ms: float,
        status: str,
        failure_reason: str = "",
        execution_kind: str = "real_h2_deterministic_adapter",
        lesson_id: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Idempotently records a controlled trial keyed by unique job_id."""
        now = utc_now_iso()
        delta = (
            round(float(candidate_score) - float(base_score), 6)
            if base_score is not None and candidate_score is not None
            else None
        )
        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM trials WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing is not None:
                return (False, self._decode_trial_row(existing))
            tid = trial_id or new_learn_id("trl")
            self.conn.execute(
                """
                INSERT INTO trials
                    (id, job_id, task_family, split, seed, model_version, upstream_commit,
                     base_rev, candidate_rev, mode, k, trace_id, trace_json,
                     base_score, candidate_score, delta_score, cost_usd, latency_ms,
                     status, failure_reason, execution_kind, lesson_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    job_id,
                    task_family,
                    split,
                    int(seed),
                    model_version,
                    upstream_commit,
                    base_rev,
                    candidate_rev,
                    mode,
                    int(k),
                    trace_id,
                    _jdump(trace),
                    base_score,
                    candidate_score,
                    delta,
                    float(cost_usd),
                    float(latency_ms),
                    status,
                    failure_reason[:500],
                    execution_kind,
                    lesson_id,
                    now,
                ),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM trials WHERE id = ?", (tid,)).fetchone()
            return (True, self._decode_trial_row(row))

    def _decode_trial_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["trace"] = _jload(d.pop("trace_json", "{}"), {})
        return d

    def get_trial(self, trial_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM trials WHERE id = ?", (trial_id,)).fetchone()
        return self._decode_trial_row(row) if row else None

    def list_trials(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM trials ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._decode_trial_row(r) for r in rows]

    # ---------------- State Pointers & Transactional Idempotent Adoptions / Revocations ----------------

    def get_state_pointer(self, branch_name: str = "production") -> Dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM state_pointers WHERE branch_name = ?", (branch_name,)
            ).fetchone()
        if not row:
            return {"branch_name": branch_name, "snapshot_id": f"snap_{branch_name}_base_0", "active_lesson_ids": [], "updated_at": ""}
        d = dict(row)
        d["active_lesson_ids"] = _jload(d.pop("active_lesson_ids_json", "[]"), [])
        return d

    def adopt_lesson(
        self,
        *,
        job_id: str,
        lesson_id: str,
        trial_id: str,
        approved_by: str = "user",
        branch_name: str = "production",
        simulate_tx_failure: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Promote a verified lesson into `verified_scoped` and advance `state_pointers` atomically.

        Idempotent on `(job_id, lesson.version)`. If any step fails inside the transaction,
        neither `lessons.status` nor `state_pointers` is updated.
        """
        now = utc_now_iso()
        with self._lock:
            lesson = self.get_lesson(lesson_id)
            if not lesson:
                raise KeyError(f"lesson not found: {lesson_id}")
            trial = self.get_trial(trial_id)
            if not trial:
                raise KeyError(f"trial not found: {trial_id}")
            if trial["base_score"] is None or trial["candidate_score"] is None:
                raise ValueError("cannot promote without objective evaluator scores; keep pending_verification")
            if trial["status"] not in ("verified", "completed", "proposed"):
                raise ValueError(f"trial status {trial['status']!r} not eligible for promotion")

            idem_key = f"adopt:{job_id}:v{lesson['version']}"
            existing = self.conn.execute(
                "SELECT * FROM adoptions WHERE idempotency_key = ?", (idem_key,)
            ).fetchone()
            if existing is not None:
                return (False, dict(existing))

            ptr = self.get_state_pointer(branch_name)
            prev_snap = ptr["snapshot_id"]
            active_ids = list(ptr["active_lesson_ids"])
            if lesson_id not in active_ids:
                active_ids.append(lesson_id)
            new_snap = f"snap_{branch_name}_{hashlib.sha256((prev_snap + ':' + ','.join(active_ids)).encode()).hexdigest()[:12]}"
            adopt_id = new_learn_id("adp")

            try:
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute(
                    "UPDATE lessons SET status = 'verified_scoped', invalidation_reason = '', needs_review = 0, updated_at = ? WHERE id = ?",
                    (now, lesson_id),
                )
                if simulate_tx_failure:
                    raise RuntimeError("simulated_transaction_failure")
                self.conn.execute(
                    """
                    INSERT INTO adoptions
                        (id, idempotency_key, job_id, lesson_id, trial_id, approved_by,
                         approval_status, prev_state_pointer, new_state_pointer, action, reason, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'approved', ?, ?, 'adopt', 'user_confirmed_promotion', ?)
                    """,
                    (adopt_id, idem_key, job_id, lesson_id, trial_id, approved_by, prev_snap, new_snap, now),
                )
                self.conn.execute(
                    "UPDATE state_pointers SET snapshot_id = ?, active_lesson_ids_json = ?, updated_at = ? WHERE branch_name = ?",
                    (new_snap, _jdump(active_ids), now, branch_name),
                )
                self._bump_invalidation_generation_locked()
                self.conn.execute(
                    "INSERT INTO audit_logs (id, event_type, actor, target_id, details_json, created_at) VALUES (?, 'lesson_adopted', ?, ?, ?, ?)",
                    (
                        new_learn_id("aud"),
                        approved_by,
                        lesson_id,
                        _jdump({"trial_id": trial_id, "prev": prev_snap, "new": new_snap, "branch": branch_name}),
                        now,
                    ),
                )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

            row = self.conn.execute("SELECT * FROM adoptions WHERE id = ?", (adopt_id,)).fetchone()
            return (True, dict(row))

    def revoke_lesson(
        self,
        *,
        lesson_id: str,
        reason: str = "user_revoked",
        actor: str = "user",
        branch_name: str = "production",
    ) -> Dict[str, Any]:
        """Atomically revoke a lesson, roll back `state_pointers`, invalidate retrieval cache, and keep audit logs."""
        now = utc_now_iso()
        with self._lock:
            lesson = self.get_lesson(lesson_id)
            if not lesson:
                raise KeyError(f"lesson not found: {lesson_id}")
            ptr = self.get_state_pointer(branch_name)
            prev_snap = ptr["snapshot_id"]
            active_ids = [lid for lid in ptr["active_lesson_ids"] if lid != lesson_id]

            # If last adoption was for this lesson, restore its exact prev_state_pointer; otherwise derive clean snapshot
            last_adp = self.conn.execute(
                "SELECT * FROM adoptions WHERE lesson_id = ? AND action = 'adopt' ORDER BY created_at DESC LIMIT 1",
                (lesson_id,),
            ).fetchone()
            if last_adp and last_adp["new_state_pointer"] == prev_snap:
                rolled_snap = str(last_adp["prev_state_pointer"])
            else:
                rolled_snap = f"snap_{branch_name}_rev_{hashlib.sha256((prev_snap + ':' + ','.join(active_ids)).encode()).hexdigest()[:10]}"

            rev_id = new_learn_id("adp")
            idem_key = f"revoke:{lesson_id}:{prev_snap}:{uuid.uuid4().hex[:6]}"
            trial_ref = str(last_adp["trial_id"]) if last_adp else "none"
            job_ref = str(last_adp["job_id"]) if last_adp else f"revoke_{lesson_id}"

            try:
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute(
                    "UPDATE lessons SET status = 'revoked', invalidation_reason = ?, updated_at = ? WHERE id = ?",
                    (reason, now, lesson_id),
                )
                self.conn.execute(
                    """
                    INSERT INTO adoptions
                        (id, idempotency_key, job_id, lesson_id, trial_id, approved_by,
                         approval_status, prev_state_pointer, new_state_pointer, action, reason, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'revoked', ?, ?, 'revoke', ?, ?)
                    """,
                    (rev_id, idem_key, job_ref, lesson_id, trial_ref, actor, prev_snap, rolled_snap, reason, now),
                )
                self.conn.execute(
                    "UPDATE state_pointers SET snapshot_id = ?, active_lesson_ids_json = ?, updated_at = ? WHERE branch_name = ?",
                    (rolled_snap, _jdump(active_ids), now, branch_name),
                )
                gen = self._bump_invalidation_generation_locked()
                self.conn.execute(
                    "INSERT INTO audit_logs (id, event_type, actor, target_id, details_json, created_at) VALUES (?, 'lesson_revoked', ?, ?, ?, ?)",
                    (
                        new_learn_id("aud"),
                        actor,
                        lesson_id,
                        _jdump({"reason": reason, "prev": prev_snap, "rolled_back_to": rolled_snap, "invalidation_gen": gen}),
                        now,
                    ),
                )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

            return {
                "ok": True,
                "lesson_id": lesson_id,
                "status": "revoked",
                "prev_state_pointer": prev_snap,
                "new_state_pointer": rolled_snap,
                "invalidation_generation": gen,
                "active_lesson_ids": active_ids,
            }

    def list_adoptions(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM adoptions ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
