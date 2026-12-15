"""SQLite persistent storage with strict isolation, versioning, and full cascade deletion."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .models import (
    EdgeRecord,
    EventRecord,
    FactRecord,
    ImpressionRecord,
    PendingClarification,
    SourceSpan,
    TurnRecord,
)


def make_opaque_id(prefix: str, seed_parts: Optional[Sequence[str]] = None) -> str:
    if seed_parts:
        h = hashlib.sha256("|".join(seed_parts).encode("utf-8")).hexdigest()[:16]
        return f"{prefix}_{h}"
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def parse_iso_dt(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt


def iso_compare_lte(ts_a: Optional[str], ts_b: Optional[str]) -> bool:
    if ts_a is None or ts_b is None:
        return False
    return parse_iso_dt(ts_a) <= parse_iso_dt(ts_b)


def iso_compare_lt(ts_a: Optional[str], ts_b: Optional[str]) -> bool:
    if ts_a is None or ts_b is None:
        return False
    return parse_iso_dt(ts_a) < parse_iso_dt(ts_b)


class MemoryStore:
    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS turns (
                turn_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                session_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                text TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                retention TEXT NOT NULL DEFAULT 'keep',
                deleted_at TEXT,
                ext_key TEXT,
                UNIQUE(owner_id, ext_key)
            );
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                kind TEXT NOT NULL,
                body TEXT NOT NULL,
                summary TEXT NOT NULL,
                event_at TEXT,
                source_spans TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                actor TEXT NOT NULL DEFAULT 'user',
                topic TEXT NOT NULL DEFAULT 'general',
                salience REAL NOT NULL DEFAULT 0.0,
                w_score REAL NOT NULL DEFAULT 0.0,
                queued_for_structuring INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE IF NOT EXISTS facts (
                fact_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                value TEXT NOT NULL,
                unit TEXT,
                polarity TEXT NOT NULL DEFAULT 'affirmative',
                modality TEXT NOT NULL DEFAULT 'actual',
                valid_from TEXT,
                valid_to TEXT,
                recorded_at TEXT NOT NULL,
                supersedes TEXT,
                source_spans TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE IF NOT EXISTS retrieval_keys (
                event_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                raw_terms TEXT NOT NULL,
                aliases TEXT NOT NULL,
                summary_terms TEXT NOT NULL,
                exact_entities TEXT NOT NULL,
                embedding_ref TEXT,
                model_revision TEXT,
                text_hash TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE IF NOT EXISTS edges (
                edge_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                from_id TEXT NOT NULL,
                relation TEXT NOT NULL,
                to_id TEXT NOT NULL,
                source_spans TEXT NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 1,
                scope TEXT NOT NULL DEFAULT 'local',
                deleted_at TEXT
            );
            CREATE TABLE IF NOT EXISTS impressions (
                impression_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                topic TEXT NOT NULL,
                proposition TEXT NOT NULL,
                member_event_ids TEXT NOT NULL,
                exception_ids TEXT NOT NULL,
                missing_count INTEGER NOT NULL DEFAULT 0,
                ratio REAL NOT NULL DEFAULT 0.0,
                as_of TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'candidate',
                deleted_at TEXT
            );
            CREATE TABLE IF NOT EXISTS traces (
                trace_id TEXT PRIMARY KEY,
                query_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                snapshot TEXT NOT NULL,
                mode TEXT NOT NULL,
                scores TEXT NOT NULL,
                decision TEXT NOT NULL,
                reason TEXT NOT NULL,
                evidence_refs TEXT NOT NULL,
                cost TEXT NOT NULL,
                versions TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS embedding_cache (
                cache_key TEXT PRIMARY KEY,
                text_hash TEXT NOT NULL,
                model_revision TEXT NOT NULL,
                encode_config TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                source_event_id TEXT
            );
            CREATE TABLE IF NOT EXISTS processing_queue (
                job_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                priority REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending_clarifications (
                session_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                original_question TEXT NOT NULL,
                candidate_event_ids TEXT NOT NULL,
                target_attribute TEXT,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                rounds INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (session_id, owner_id, space)
            );
            CREATE TABLE IF NOT EXISTS confirmed_aliases (
                alias_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                space TEXT NOT NULL,
                topic TEXT NOT NULL,
                alias_text TEXT NOT NULL,
                canonical_text TEXT NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 1,
                revoked_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_turns_owner_space ON turns(owner_id, space, deleted_at);
            CREATE INDEX IF NOT EXISTS idx_events_owner_space ON events(owner_id, space, deleted_at);
            CREATE INDEX IF NOT EXISTS idx_facts_event ON facts(event_id, deleted_at);
            CREATE INDEX IF NOT EXISTS idx_edges_from_to ON edges(owner_id, space, from_id, to_id);
            """
        )
        self.conn.commit()

    def insert_turn(self, turn: TurnRecord) -> Tuple[str, bool]:
        if turn.retention == "disabled":
            return (turn.turn_id, False)
        if turn.ext_key is not None:
            row = self.conn.execute(
                "SELECT turn_id, deleted_at FROM turns WHERE owner_id = ? AND ext_key = ?",
                (turn.owner_id, turn.ext_key),
            ).fetchone()
            if row is not None:
                return (row["turn_id"], False)
        self.conn.execute(
            """
            INSERT INTO turns (
                turn_id, owner_id, space, session_id, actor, text, recorded_at, retention, deleted_at, ext_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                turn.turn_id, turn.owner_id, turn.space, turn.session_id, turn.actor,
                turn.text, turn.recorded_at, turn.retention, turn.deleted_at, turn.ext_key,
            ),
        )
        self.conn.commit()
        return (turn.turn_id, True)

    def get_turn(
        self, turn_id: str, owner_id: str,
        allowed_spaces: Optional[Sequence[str]] = None, as_of: Optional[str] = None,
    ) -> Optional[TurnRecord]:
        row = self.conn.execute(
            "SELECT * FROM turns WHERE turn_id = ? AND owner_id = ? AND deleted_at IS NULL",
            (turn_id, owner_id),
        ).fetchone()
        if row is None:
            return None
        if allowed_spaces is not None and row["space"] not in allowed_spaces:
            return None
        if as_of is not None and not iso_compare_lte(row["recorded_at"], as_of):
            return None
        return self._row_to_turn(row)

    def get_turn_by_ext_key(self, owner_id: str, ext_key: str) -> Optional[TurnRecord]:
        row = self.conn.execute(
            "SELECT * FROM turns WHERE owner_id = ? AND ext_key = ? AND deleted_at IS NULL",
            (owner_id, ext_key),
        ).fetchone()
        return self._row_to_turn(row) if row else None

    def get_adjacent_turns(
        self, turn_id: str, owner_id: str, space: str, as_of: Optional[str] = None,
    ) -> List[TurnRecord]:
        cur = self.get_turn(turn_id, owner_id, [space], as_of=as_of)
        if not cur:
            return []
        rows = self.conn.execute(
            """
            SELECT * FROM turns
            WHERE owner_id = ? AND space = ? AND session_id = ? AND deleted_at IS NULL
            ORDER BY recorded_at ASC, rowid ASC
            """,
            (owner_id, space, cur.session_id),
        ).fetchall()
        turns = [self._row_to_turn(r) for r in rows if as_of is None or iso_compare_lte(r["recorded_at"], as_of)]
        idx = next((i for i, t in enumerate(turns) if t.turn_id == turn_id), -1)
        if idx < 0:
            return []
        adj: List[TurnRecord] = []
        if idx > 0:
            adj.append(turns[idx - 1])
        if idx + 1 < len(turns):
            adj.append(turns[idx + 1])
        return adj

    def list_turns(self, owner_id: str, allowed_spaces: Sequence[str], as_of: Optional[str] = None) -> List[TurnRecord]:
        if not allowed_spaces:
            return []
        placeholders = ",".join("?" for _ in allowed_spaces)
        rows = self.conn.execute(
            f"""
            SELECT * FROM turns
            WHERE owner_id = ? AND space IN ({placeholders}) AND deleted_at IS NULL
            ORDER BY recorded_at ASC, rowid ASC
            """,
            (owner_id, *allowed_spaces),
        ).fetchall()
        out = [self._row_to_turn(r) for r in rows]
        if as_of is not None:
            out = [t for t in out if iso_compare_lte(t.recorded_at, as_of)]
        return out

    def update_turn_text(self, turn_id: str, owner_id: str, new_text: str) -> bool:
        cur = self.conn.execute(
            "UPDATE turns SET text = ? WHERE turn_id = ? AND owner_id = ? AND deleted_at IS NULL",
            (new_text, turn_id, owner_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def _row_to_turn(self, row: sqlite3.Row) -> TurnRecord:
        return TurnRecord(
            turn_id=row["turn_id"], owner_id=row["owner_id"], space=row["space"],
            session_id=row["session_id"], actor=row["actor"], text=row["text"],
            recorded_at=row["recorded_at"], retention=row["retention"],
            deleted_at=row["deleted_at"], ext_key=row["ext_key"],
        )

    def upsert_event(self, ev: EventRecord) -> None:
        for sp in ev.source_spans:
            t_row = self.conn.execute(
                "SELECT deleted_at FROM turns WHERE turn_id = ? AND owner_id = ?",
                (sp.turn_id, ev.owner_id),
            ).fetchone()
            if t_row is not None and t_row["deleted_at"] is not None:
                return
        self.conn.execute(
            """
            INSERT OR REPLACE INTO events (
                event_id, owner_id, space, kind, body, summary, event_at, source_spans,
                status, actor, topic, salience, w_score, queued_for_structuring, recorded_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ev.event_id, ev.owner_id, ev.space, ev.kind, ev.body, ev.summary, ev.event_at,
                json.dumps([s.to_dict() for s in ev.source_spans], ensure_ascii=False),
                ev.status, ev.actor, ev.topic, ev.salience, ev.w_score,
                1 if ev.queued_for_structuring else 0, ev.recorded_at, ev.deleted_at,
            ),
        )
        self.conn.commit()

    def list_events(self, owner_id: str, allowed_spaces: Sequence[str], as_of: Optional[str] = None) -> List[EventRecord]:
        if not allowed_spaces:
            return []
        placeholders = ",".join("?" for _ in allowed_spaces)
        rows = self.conn.execute(
            f"""
            SELECT * FROM events
            WHERE owner_id = ? AND space IN ({placeholders}) AND deleted_at IS NULL AND status != 'deleted'
            ORDER BY recorded_at ASC, event_id ASC
            """,
            (owner_id, *allowed_spaces),
        ).fetchall()
        out = [self._row_to_event(r) for r in rows]
        if as_of is not None:
            out = [e for e in out if iso_compare_lte(e.recorded_at, as_of)]
        return out

    def get_event(
        self, event_id: str, owner_id: str, allowed_spaces: Sequence[str], as_of: Optional[str] = None,
    ) -> Optional[EventRecord]:
        if not allowed_spaces:
            return None
        placeholders = ",".join("?" for _ in allowed_spaces)
        row = self.conn.execute(
            f"""
            SELECT * FROM events
            WHERE event_id = ? AND owner_id = ? AND space IN ({placeholders})
              AND deleted_at IS NULL AND status != 'deleted'
            """,
            (event_id, owner_id, *allowed_spaces),
        ).fetchone()
        if row is None:
            return None
        ev = self._row_to_event(row)
        if as_of is not None and not iso_compare_lte(ev.recorded_at, as_of):
            return None
        return ev

    def _row_to_event(self, row: sqlite3.Row) -> EventRecord:
        spans = [SourceSpan.from_dict(d) for d in json.loads(row["source_spans"])]
        return EventRecord(
            event_id=row["event_id"], owner_id=row["owner_id"], space=row["space"],
            kind=row["kind"], body=row["body"], summary=row["summary"], event_at=row["event_at"],
            source_spans=spans, status=row["status"], actor=row["actor"], topic=row["topic"],
            salience=float(row["salience"]), w_score=float(row["w_score"]),
            queued_for_structuring=bool(row["queued_for_structuring"]),
            recorded_at=row["recorded_at"], deleted_at=row["deleted_at"],
        )

    def upsert_fact(self, fact: FactRecord) -> None:
        ev_row = self.conn.execute(
            "SELECT deleted_at FROM events WHERE event_id = ? AND owner_id = ?",
            (fact.event_id, fact.owner_id),
        ).fetchone()
        if ev_row is None or ev_row["deleted_at"] is not None:
            return
        self.conn.execute(
            """
            INSERT OR REPLACE INTO facts (
                fact_id, event_id, owner_id, space, subject, predicate, value, unit,
                polarity, modality, valid_from, valid_to, recorded_at, supersedes, source_spans, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fact.fact_id, fact.event_id, fact.owner_id, fact.space, fact.subject, fact.predicate,
                fact.value, fact.unit, fact.polarity, fact.modality, fact.valid_from, fact.valid_to,
                fact.recorded_at, fact.supersedes,
                json.dumps([s.to_dict() for s in fact.source_spans], ensure_ascii=False), fact.deleted_at,
            ),
        )
        self.conn.commit()

    def list_facts(
        self, owner_id: str, allowed_spaces: Sequence[str],
        as_of: Optional[str] = None, event_id: Optional[str] = None,
    ) -> List[FactRecord]:
        if not allowed_spaces:
            return []
        placeholders = ",".join("?" for _ in allowed_spaces)
        params: List[Any] = [owner_id, *allowed_spaces]
        sql = f"SELECT * FROM facts WHERE owner_id = ? AND space IN ({placeholders}) AND deleted_at IS NULL"
        if event_id is not None:
            sql += " AND event_id = ?"
            params.append(event_id)
        sql += " ORDER BY recorded_at ASC, fact_id ASC"
        rows = self.conn.execute(sql, params).fetchall()
        out = [self._row_to_fact(r) for r in rows]
        if as_of is not None:
            out = [f for f in out if iso_compare_lte(f.recorded_at, as_of)]
        return out

    def _row_to_fact(self, row: sqlite3.Row) -> FactRecord:
        spans = [SourceSpan.from_dict(d) for d in json.loads(row["source_spans"])]
        return FactRecord(
            fact_id=row["fact_id"], event_id=row["event_id"], owner_id=row["owner_id"],
            space=row["space"], subject=row["subject"], predicate=row["predicate"],
            value=row["value"], unit=row["unit"], polarity=row["polarity"], modality=row["modality"],
            valid_from=row["valid_from"], valid_to=row["valid_to"], recorded_at=row["recorded_at"],
            supersedes=row["supersedes"], source_spans=spans, deleted_at=row["deleted_at"],
        )

    def upsert_retrieval_key(
        self, event_id: str, owner_id: str, space: str,
        raw_terms: Sequence[str], aliases: Sequence[str], summary_terms: Sequence[str],
        exact_entities: Sequence[str], text_hash: str,
        embedding_ref: Optional[str] = None, model_revision: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO retrieval_keys (
                event_id, owner_id, space, raw_terms, aliases, summary_terms, exact_entities,
                embedding_ref, model_revision, text_hash, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                event_id, owner_id, space,
                json.dumps(sorted(set(raw_terms)), ensure_ascii=False),
                json.dumps(sorted(set(aliases)), ensure_ascii=False),
                json.dumps(sorted(set(summary_terms)), ensure_ascii=False),
                json.dumps(sorted(set(exact_entities)), ensure_ascii=False),
                embedding_ref, model_revision, text_hash,
            ),
        )
        self.conn.commit()

    def get_retrieval_key(self, event_id: str, owner_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM retrieval_keys WHERE event_id = ? AND owner_id = ? AND deleted_at IS NULL",
            (event_id, owner_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "event_id": row["event_id"],
            "raw_terms": set(json.loads(row["raw_terms"])),
            "aliases": set(json.loads(row["aliases"])),
            "summary_terms": set(json.loads(row["summary_terms"])),
            "exact_entities": set(json.loads(row["exact_entities"])),
            "embedding_ref": row["embedding_ref"],
            "model_revision": row["model_revision"],
            "text_hash": row["text_hash"],
        }

    def get_cached_embedding(self, text_hash: str, model_revision: str, encode_config: str) -> Optional[List[float]]:
        cache_key = f"{text_hash}|{model_revision}|{encode_config}"
        row = self.conn.execute("SELECT vector_json FROM embedding_cache WHERE cache_key = ?", (cache_key,)).fetchone()
        return json.loads(row["vector_json"]) if row else None

    def put_cached_embedding(
        self, text_hash: str, model_revision: str, encode_config: str,
        vector: Sequence[float], source_event_id: Optional[str] = None,
    ) -> str:
        cache_key = f"{text_hash}|{model_revision}|{encode_config}"
        self.conn.execute(
            """
            INSERT OR REPLACE INTO embedding_cache (
                cache_key, text_hash, model_revision, encode_config, vector_json, source_event_id
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cache_key, text_hash, model_revision, encode_config, json.dumps(list(vector)), source_event_id),
        )
        self.conn.commit()
        return cache_key

    def upsert_edge(self, edge: EdgeRecord) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO edges (
                edge_id, owner_id, space, from_id, relation, to_id, source_spans, confirmed, scope, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                edge.edge_id, edge.owner_id, edge.space, edge.from_id, edge.relation, edge.to_id,
                json.dumps([s.to_dict() for s in edge.source_spans], ensure_ascii=False),
                1 if edge.confirmed else 0, edge.scope, edge.deleted_at,
            ),
        )
        self.conn.commit()

    def list_edges(
        self, owner_id: str, allowed_spaces: Sequence[str],
        node_id: Optional[str] = None, confirmed_only: bool = True,
    ) -> List[EdgeRecord]:
        if not allowed_spaces:
            return []
        placeholders = ",".join("?" for _ in allowed_spaces)
        params: List[Any] = [owner_id, *allowed_spaces]
        sql = f"SELECT * FROM edges WHERE owner_id = ? AND space IN ({placeholders}) AND deleted_at IS NULL"
        if confirmed_only:
            sql += " AND confirmed = 1"
        if node_id is not None:
            sql += " AND (from_id = ? OR to_id = ?)"
            params.extend([node_id, node_id])
        rows = self.conn.execute(sql, params).fetchall()
        return [
            EdgeRecord(
                edge_id=r["edge_id"], owner_id=r["owner_id"], space=r["space"],
                from_id=r["from_id"], relation=r["relation"], to_id=r["to_id"],
                source_spans=[SourceSpan.from_dict(d) for d in json.loads(r["source_spans"])],
                confirmed=bool(r["confirmed"]), scope=r["scope"], deleted_at=r["deleted_at"],
            )
            for r in rows
        ]

    def upsert_impression(self, imp: ImpressionRecord) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO impressions (
                impression_id, owner_id, space, topic, proposition, member_event_ids,
                exception_ids, missing_count, ratio, as_of, status, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                imp.impression_id, imp.owner_id, imp.space, imp.topic, imp.proposition,
                json.dumps(imp.member_event_ids, ensure_ascii=False),
                json.dumps(imp.exception_ids, ensure_ascii=False),
                imp.missing_count, imp.ratio, imp.as_of, imp.status,
            ),
        )
        self.conn.commit()

    def list_impressions(self, owner_id: str, allowed_spaces: Sequence[str]) -> List[ImpressionRecord]:
        if not allowed_spaces:
            return []
        placeholders = ",".join("?" for _ in allowed_spaces)
        rows = self.conn.execute(
            f"SELECT * FROM impressions WHERE owner_id = ? AND space IN ({placeholders}) AND deleted_at IS NULL",
            (owner_id, *allowed_spaces),
        ).fetchall()
        return [
            ImpressionRecord(
                impression_id=r["impression_id"], owner_id=r["owner_id"], space=r["space"],
                topic=r["topic"], proposition=r["proposition"],
                member_event_ids=json.loads(r["member_event_ids"]),
                exception_ids=json.loads(r["exception_ids"]),
                missing_count=int(r["missing_count"]), ratio=float(r["ratio"]),
                as_of=r["as_of"], status=r["status"],
            )
            for r in rows
        ]

    def add_confirmed_alias(
        self, owner_id: str, space: str, topic: str, alias_text: str, canonical_text: str
    ) -> str:
        alias_id = make_opaque_id("al", [owner_id, space, topic, alias_text, canonical_text])
        self.conn.execute(
            """
            INSERT OR REPLACE INTO confirmed_aliases (
                alias_id, owner_id, space, topic, alias_text, canonical_text, confirmed, revoked_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL)
            """,
            (alias_id, owner_id, space, topic, alias_text, canonical_text),
        )
        self.conn.commit()
        return alias_id

    def revoke_alias(self, alias_id: str, owner_id: str, revoked_at: str) -> bool:
        cur = self.conn.execute(
            "UPDATE confirmed_aliases SET revoked_at = ?, confirmed = 0 WHERE alias_id = ? AND owner_id = ?",
            (revoked_at, alias_id, owner_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def list_confirmed_aliases(self, owner_id: str, allowed_spaces: Sequence[str]) -> List[Dict[str, str]]:
        if not allowed_spaces:
            return []
        placeholders = ",".join("?" for _ in allowed_spaces)
        rows = self.conn.execute(
            f"SELECT * FROM confirmed_aliases WHERE owner_id = ? AND space IN ({placeholders}) AND confirmed = 1 AND revoked_at IS NULL",
            (owner_id, *allowed_spaces),
        ).fetchall()
        return [dict(r) for r in rows]

    def enqueue_structuring(
        self, owner_id: str, space: str, turn_id: str, event_id: str, priority: float, created_at: str
    ) -> str:
        job_id = make_opaque_id("job", [owner_id, event_id, created_at])
        self.conn.execute(
            """
            INSERT OR REPLACE INTO processing_queue (
                job_id, owner_id, space, turn_id, event_id, priority, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (job_id, owner_id, space, turn_id, event_id, priority, created_at),
        )
        self.conn.commit()
        return job_id

    def list_queue(self, owner_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM processing_queue WHERE owner_id = ? ORDER BY priority DESC", (owner_id,)).fetchall()
        return [dict(r) for r in rows]

    def set_pending_clarification(self, pending: PendingClarification) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO pending_clarifications (
                session_id, owner_id, space, original_question, candidate_event_ids,
                target_attribute, created_at, expires_at, rounds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pending.session_id, pending.owner_id, pending.space, pending.original_question,
                json.dumps(pending.candidate_event_ids, ensure_ascii=False),
                pending.target_attribute, pending.created_at, pending.expires_at, pending.rounds,
            ),
        )
        self.conn.commit()

    def get_pending_clarification(self, session_id: str, owner_id: str, space: str) -> Optional[PendingClarification]:
        row = self.conn.execute(
            "SELECT * FROM pending_clarifications WHERE session_id = ? AND owner_id = ? AND space = ?",
            (session_id, owner_id, space),
        ).fetchone()
        if row is None:
            return None
        return PendingClarification(
            session_id=row["session_id"], owner_id=row["owner_id"], space=row["space"],
            original_question=row["original_question"],
            candidate_event_ids=json.loads(row["candidate_event_ids"]),
            target_attribute=row["target_attribute"], created_at=row["created_at"],
            expires_at=row["expires_at"], rounds=int(row["rounds"]),
        )

    def clear_pending_clarification(self, session_id: str, owner_id: str, space: str) -> None:
        self.conn.execute(
            "DELETE FROM pending_clarifications WHERE session_id = ? AND owner_id = ? AND space = ?",
            (session_id, owner_id, space),
        )
        self.conn.commit()

    def record_trace(
        self, query_id: str, owner_id: str, space: str, snapshot: Dict[str, Any],
        mode: Dict[str, Any], scores: Any, decision: str, reason: str,
        evidence_refs: List[str], cost: Dict[str, Any], versions: Dict[str, Any], created_at: str,
    ) -> str:
        trace_id = make_opaque_id("tr", [query_id, created_at, uuid.uuid4().hex])
        self.conn.execute(
            """
            INSERT INTO traces (
                trace_id, query_id, owner_id, space, snapshot, mode, scores,
                decision, reason, evidence_refs, cost, versions, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id, query_id, owner_id, space,
                json.dumps(snapshot, ensure_ascii=False), json.dumps(mode, ensure_ascii=False),
                json.dumps(scores, ensure_ascii=False), decision, reason,
                json.dumps(evidence_refs, ensure_ascii=False), json.dumps(cost, ensure_ascii=False),
                json.dumps(versions, ensure_ascii=False), created_at,
            ),
        )
        self.conn.commit()
        return trace_id

    def delete_turn_cascade(self, turn_id: str, owner_id: str, deleted_at: str) -> Dict[str, int]:
        counts = {k: 0 for k in ["turns", "events", "facts", "keys", "embeddings", "edges", "impressions", "queue", "traces_scrubbed"]}
        ev_rows = self.conn.execute("SELECT event_id, source_spans FROM events WHERE owner_id = ?", (owner_id,)).fetchall()
        affected_event_ids = [r["event_id"] for r in ev_rows if any(sp.get("turn_id") == turn_id for sp in json.loads(r["source_spans"]))]

        counts["turns"] = self.conn.execute(
            "UPDATE turns SET deleted_at = ?, text = '' WHERE turn_id = ? AND owner_id = ?",
            (deleted_at, turn_id, owner_id),
        ).rowcount

        for eid in affected_event_ids:
            counts["events"] += self.conn.execute(
                "UPDATE events SET deleted_at = ?, status = 'deleted', body = '', summary = '', source_spans = '[]' WHERE event_id = ? AND owner_id = ?",
                (deleted_at, eid, owner_id),
            ).rowcount
            counts["facts"] += self.conn.execute("DELETE FROM facts WHERE event_id = ? AND owner_id = ?", (eid, owner_id)).rowcount
            counts["keys"] += self.conn.execute("DELETE FROM retrieval_keys WHERE event_id = ? AND owner_id = ?", (eid, owner_id)).rowcount
            counts["embeddings"] += self.conn.execute("DELETE FROM embedding_cache WHERE source_event_id = ?", (eid,)).rowcount
            counts["edges"] += self.conn.execute("DELETE FROM edges WHERE owner_id = ? AND (from_id = ? OR to_id = ?)", (owner_id, eid, eid)).rowcount
            counts["queue"] += self.conn.execute("DELETE FROM processing_queue WHERE owner_id = ? AND (turn_id = ? OR event_id = ?)", (owner_id, turn_id, eid)).rowcount

        affected_set = set(affected_event_ids)
        for r in self.conn.execute("SELECT impression_id, member_event_ids, exception_ids FROM impressions WHERE owner_id = ?", (owner_id,)).fetchall():
            if (set(json.loads(r["member_event_ids"])) | set(json.loads(r["exception_ids"]))) & affected_set:
                counts["impressions"] += self.conn.execute("DELETE FROM impressions WHERE impression_id = ?", (r["impression_id"],)).rowcount

        for r in self.conn.execute("SELECT session_id, space, candidate_event_ids FROM pending_clarifications WHERE owner_id = ?", (owner_id,)).fetchall():
            cands = json.loads(r["candidate_event_ids"])
            rem = [c for c in cands if c not in affected_set]
            if len(rem) != len(cands):
                if not rem:
                    self.conn.execute("DELETE FROM pending_clarifications WHERE session_id = ? AND owner_id = ? AND space = ?", (r["session_id"], owner_id, r["space"]))
                else:
                    self.conn.execute("UPDATE pending_clarifications SET candidate_event_ids = ? WHERE session_id = ? AND owner_id = ? AND space = ?", (json.dumps(rem), r["session_id"], owner_id, r["space"]))

        for r in self.conn.execute("SELECT trace_id, evidence_refs FROM traces WHERE owner_id = ?", (owner_id,)).fetchall():
            refs = json.loads(r["evidence_refs"])
            cleaned = [x for x in refs if x not in affected_set and x != turn_id]
            if len(cleaned) != len(refs):
                self.conn.execute("UPDATE traces SET evidence_refs = ? WHERE trace_id = ?", (json.dumps(cleaned), r["trace_id"]))
                counts["traces_scrubbed"] += 1

        self.conn.commit()
        return counts
