"""Resident, immutable, space-isolated in-memory retrieval index for EDCA Desktop v0.9.

SQLite remains the single authoritative source of truth. Every snapshot stored here
can be discarded and rebuilt at any time. Consistency is guarded by:
  1. Per-DB instance ID + db_path isolation (main DB, demo DB, :memory: never mix).
  2. Space-level isolation (each space owns its own immutable SpaceMemorySnapshot).
  3. In-process mutation generation counters bumped ONLY after SQLite commits.
  4. SQLite PRAGMA data_version detection for commits from separate connections
     (e.g. curation_transaction(), external scripts, or other processes).
  5. SQLite total_changes delta tracking to detect untracked raw SQL writes on
     the same connection without letting handshake/delivery/message archival
     trigger unnecessary rebuilds.
  6. Bypassing cache reads & writes completely while db.conn.in_transaction is True.
  7. Single-flight per-(db, space) rebuild locks + optimistic post-build validation
     before atomic snapshot swap.

Lock ordering invariant (deadlock-free):
  NEVER acquire db._lock while holding MemoryIndexManager._lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Tuple

import numpy as np

_VALID_NUM_TYPES = {float, int}

_RELEASE_ROOT = Path(__file__).resolve().parent.parent.parent
for _sub in ("edca_v08_m1_3", "edca_v08_m1_2", "edca_v08"):
    _p = _RELEASE_ROOT / _sub
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from edca.tokenizer import tokenize_terms
from edca_m12.temporal import parse_iso_dt

if TYPE_CHECKING:
    from .db import DesktopDB


def normalize_model_key(model_id: Optional[str]) -> str:
    """Normalize a vector model identifier without performing filesystem I/O."""
    raw = (model_id or "").strip()
    if not raw:
        return ""
    if ("/" in raw or "\\" in raw) and not raw.startswith(("hf:", "http://", "https://")):
        return os.path.normcase(os.path.normpath(raw))
    return raw


def _safe_parse_dt(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return parse_iso_dt(ts)
    except Exception:
        return None


def _parse_and_normalize_vector(raw_json: Optional[str]) -> Tuple[str, Optional[np.ndarray]]:
    """Parse a JSON vector string into a finite unit-norm float32 array.

    Returns (state, normalized_vec):
      - ("missing", None): vector_json is NULL/empty
      - ("valid", ndarray[float32]): finite, non-zero, L2-normalized in float64 then cast to float32
      - ("invalid", None): malformed JSON, non-list, bad element type, NaN/Inf, or zero norm
    """
    if raw_json is None or raw_json == "":
        return ("missing", None)
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return ("invalid", None)
    if not isinstance(parsed, list) or len(parsed) == 0:
        return ("invalid", None)
    # C-speed exact type check (rejects bool, str, None, nested lists; bool is not in {float, int}).
    if not set(map(type, parsed)).issubset(_VALID_NUM_TYPES):
        return ("invalid", None)
    try:
        arr64 = np.asarray(parsed, dtype=np.float64)
    except Exception:
        return ("invalid", None)
    if arr64.ndim != 1 or arr64.size == 0 or not np.all(np.isfinite(arr64)):
        return ("invalid", None)
    norm = float(np.linalg.norm(arr64))
    if not np.isfinite(norm) or norm <= 1e-12:
        return ("invalid", None)
    unit32 = np.asarray(arr64 / norm, dtype=np.float32)
    if not np.all(np.isfinite(unit32)):
        return ("invalid", None)
    return ("valid", unit32)


def _compute_row_digest(r: Tuple[Any, ...]) -> bytes:
    """Fast 16-byte blake2b digest over all raw SQLite columns of an index row."""
    joined = "\x1f".join("\x00" if col is None else (col if isinstance(col, str) else str(col)) for col in r)
    return hashlib.blake2b(joined.encode("utf-8", errors="surrogatepass"), digest_size=16).digest()


class IndexedMemoryEntry:
    """Compact immutable metadata & pre-tokenized lexical terms for a single memory."""

    __slots__ = (
        "memory_id",
        "space_id",
        "summary",
        "verbatim_quote",
        "speaker",
        "source_agent",
        "recorded_at",
        "recorded_at_dt",
        "effective_at",
        "status",
        "modality",
        "category",
        "curated",
        "curation_topic",
        "curation_status_field",
        "curation_effective_at",
        "has_previous_version",
        "supersedes_id",
        "d_terms",
        "has_valid_vector",
        "vector_group_key",
        "vector_row_idx",
        "version_sig",
        "unresolved_conflict_ids",
        "row_digest",
        "vector_state",
    )

    def __init__(
        self,
        *,
        memory_id: str,
        space_id: str,
        summary: str,
        verbatim_quote: str,
        speaker: str,
        source_agent: str,
        recorded_at: str,
        recorded_at_dt: Optional[datetime],
        effective_at: str,
        status: str,
        modality: str,
        category: str,
        curated: bool,
        curation_topic: str,
        curation_status_field: str,
        curation_effective_at: str,
        has_previous_version: bool,
        supersedes_id: Optional[str],
        d_terms: FrozenSet[str],
        has_valid_vector: bool,
        vector_group_key: Optional[Tuple[str, int]],
        vector_row_idx: int,
        version_sig: str,
        unresolved_conflict_ids: Tuple[str, ...] = (),
        row_digest: bytes = b"",
        vector_state: str = "missing",
    ) -> None:
        self.memory_id = memory_id
        self.space_id = space_id
        self.summary = summary
        self.verbatim_quote = verbatim_quote
        self.speaker = speaker
        self.source_agent = source_agent
        self.recorded_at = recorded_at
        self.recorded_at_dt = recorded_at_dt
        self.effective_at = effective_at
        self.status = status
        self.modality = modality
        self.category = category
        self.curated = curated
        self.curation_topic = curation_topic
        self.curation_status_field = curation_status_field
        self.curation_effective_at = curation_effective_at
        self.has_previous_version = has_previous_version
        self.supersedes_id = supersedes_id
        self.d_terms = d_terms
        self.has_valid_vector = has_valid_vector
        self.vector_group_key = vector_group_key
        self.vector_row_idx = vector_row_idx
        self.version_sig = version_sig
        self.unresolved_conflict_ids = unresolved_conflict_ids
        self.row_digest = row_digest
        self.vector_state = vector_state

    def clone_reindexed(
        self,
        *,
        vector_row_idx: int,
        unresolved_conflict_ids: Tuple[str, ...],
    ) -> "IndexedMemoryEntry":
        return IndexedMemoryEntry(
            memory_id=self.memory_id,
            space_id=self.space_id,
            summary=self.summary,
            verbatim_quote=self.verbatim_quote,
            speaker=self.speaker,
            source_agent=self.source_agent,
            recorded_at=self.recorded_at,
            recorded_at_dt=self.recorded_at_dt,
            effective_at=self.effective_at,
            status=self.status,
            modality=self.modality,
            category=self.category,
            curated=self.curated,
            curation_topic=self.curation_topic,
            curation_status_field=self.curation_status_field,
            curation_effective_at=self.curation_effective_at,
            has_previous_version=self.has_previous_version,
            supersedes_id=self.supersedes_id,
            d_terms=self.d_terms,
            has_valid_vector=self.has_valid_vector,
            vector_group_key=self.vector_group_key,
            vector_row_idx=vector_row_idx,
            version_sig=self.version_sig,
            unresolved_conflict_ids=unresolved_conflict_ids,
            row_digest=self.row_digest,
            vector_state=self.vector_state,
        )


class VectorMatrixGroup:
    """Contiguous L2-normalized float32 vector matrix for one (model_key, dim) pair."""

    __slots__ = ("model_key", "dim", "entry_indices", "matrix", "nbytes")

    def __init__(
        self,
        model_key: str,
        dim: int,
        entry_indices: np.ndarray,
        matrix: np.ndarray,
    ) -> None:
        self.model_key = model_key
        self.dim = dim
        self.entry_indices = entry_indices
        self.matrix = matrix
        self.nbytes = int(matrix.nbytes + entry_indices.nbytes)


class SpaceMemorySnapshot:
    """Immutable per-(db, space) retrieval snapshot."""

    __slots__ = (
        "db_instance_id",
        "db_path",
        "space_id",
        "snapshot_generation",
        "db_generation",
        "space_generation",
        "data_version",
        "built_at_iso",
        "build_time_ms",
        "entries",
        "entry_index_by_id",
        "vector_groups",
        "total_count",
        "valid_vector_count",
        "invalid_vector_count",
        "missing_vector_count",
        "approx_vector_bytes",
    )

    def __init__(
        self,
        *,
        db_instance_id: str,
        db_path: str,
        space_id: str,
        snapshot_generation: int,
        db_generation: int,
        space_generation: int,
        data_version: int,
        built_at_iso: str,
        build_time_ms: float,
        entries: Tuple[IndexedMemoryEntry, ...],
        vector_groups: Tuple[VectorMatrixGroup, ...],
        valid_vector_count: int,
        invalid_vector_count: int,
        missing_vector_count: int,
    ) -> None:
        self.db_instance_id = db_instance_id
        self.db_path = db_path
        self.space_id = space_id
        self.snapshot_generation = snapshot_generation
        self.db_generation = db_generation
        self.space_generation = space_generation
        self.data_version = data_version
        self.built_at_iso = built_at_iso
        self.build_time_ms = build_time_ms
        self.entries = entries
        self.entry_index_by_id = {e.memory_id: idx for idx, e in enumerate(entries)}
        self.vector_groups = vector_groups
        self.total_count = len(entries)
        self.valid_vector_count = valid_vector_count
        self.invalid_vector_count = invalid_vector_count
        self.missing_vector_count = missing_vector_count
        self.approx_vector_bytes = sum(g.nbytes for g in vector_groups)


def _build_entry_from_row(
    r: Tuple[Any, ...],
    *,
    conflict_map: Optional[Dict[str, Tuple[str, ...]]],
    entry_pos: int,
    grouped_indices: Dict[Tuple[str, int], List[int]],
    grouped_vecs: Dict[Tuple[str, int], List[np.ndarray]],
    intern: Any,
    memory_version_sig_fn: Any,
) -> Optional[Tuple[IndexedMemoryEntry, str]]:
    (
        memory_id,
        r_space_id,
        speaker,
        source_agent,
        _kind,
        modality,
        summary,
        verbatim_quote,
        keywords_json,
        entities_json,
        category,
        recorded_at,
        effective_at,
        supersedes_id,
        status,
        vector_json,
        vector_model,
        curation_json,
        has_prev_flag,
    ) = r

    if status == "deleted":
        return None

    s_summary = summary or ""
    s_quote = verbatim_quote or ""
    s_category = category or ""

    try:
        keywords = json.loads(keywords_json) if keywords_json else []
        if not isinstance(keywords, list):
            keywords = []
    except Exception:
        keywords = []
    try:
        entities = json.loads(entities_json) if entities_json else []
        if not isinstance(entities, list):
            entities = []
    except Exception:
        entities = []

    curated = False
    cur_obj: Any = None
    c_topic = ""
    c_status_field = ""
    c_use_when = ""
    c_effective_at = ""
    if curation_json:
        try:
            cur = json.loads(curation_json)
            cur_obj = cur
            if isinstance(cur, dict):
                curated = True
                c_topic = str(cur.get("topic", ""))
                c_status_field = str(cur.get("status", ""))
                c_use_when = str(cur.get("use_when", ""))
                c_effective_at = str(cur.get("effective_at", ""))
        except Exception:
            curated = False
            cur_obj = curation_json

    # Exact parity with legacy retrieve_k2_pack lexical document text construction.
    extra_parts: List[str] = [*keywords, *entities]
    if s_category:
        extra_parts.append(str(s_category))
    if curated:
        extra_parts.extend([c_topic, c_use_when])
    extra = " ".join(extra_parts)
    raw_terms = tokenize_terms(f"{s_summary} {s_quote} {extra}")
    d_terms = frozenset(intern(t) for t in raw_terms)

    vec_state, unit_vec = _parse_and_normalize_vector(vector_json)
    v_gkey: Optional[Tuple[str, int]] = None
    v_row = -1
    if vec_state == "valid" and unit_vec is not None:
        mkey = normalize_model_key(vector_model)
        v_gkey = (mkey, int(unit_vec.shape[0]))
        bucket_idx = grouped_indices.setdefault(v_gkey, [])
        bucket_vec = grouped_vecs.setdefault(v_gkey, [])
        v_row = len(bucket_idx)
        bucket_idx.append(entry_pos)
        bucket_vec.append(unit_vec)

    rec_at_str = recorded_at or ""
    v_sig = memory_version_sig_fn(
        space_id=r_space_id,
        status=status,
        modality=modality,
        summary=summary,
        verbatim_quote=verbatim_quote,
        keywords_json=keywords if keywords_json else "[]",
        entities_json=entities if entities_json else "[]",
        category=category,
        recorded_at=recorded_at,
        effective_at=effective_at,
        supersedes_id=supersedes_id,
        curation_json=cur_obj if curation_json else None,
    )
    entry = IndexedMemoryEntry(
        memory_id=str(memory_id),
        space_id=str(r_space_id),
        summary=s_summary,
        verbatim_quote=s_quote,
        speaker=speaker or "user",
        source_agent=source_agent or "manual",
        recorded_at=rec_at_str,
        recorded_at_dt=_safe_parse_dt(rec_at_str),
        effective_at=effective_at or "",
        status=status or "active",
        modality=modality or "actual",
        category=s_category,
        curated=curated,
        curation_topic=c_topic,
        curation_status_field=c_status_field,
        curation_effective_at=c_effective_at,
        has_previous_version=bool(has_prev_flag),
        supersedes_id=str(supersedes_id) if supersedes_id else None,
        d_terms=d_terms,
        has_valid_vector=(v_gkey is not None),
        vector_group_key=v_gkey,
        vector_row_idx=v_row,
        version_sig=v_sig,
        unresolved_conflict_ids=(conflict_map.get(str(memory_id), ()) if conflict_map else ()),
        row_digest=_compute_row_digest(r),
        vector_state=vec_state,
    )
    return (entry, vec_state)


def _prev_vector_lookup(prev_snap: Optional[SpaceMemorySnapshot]) -> Dict[Tuple[str, int], np.ndarray]:
    if prev_snap is None:
        return {}
    return {(g.model_key, g.dim): g.matrix for g in prev_snap.vector_groups}


def _build_snapshot_from_rows(
    *,
    rows: List[Tuple[Any, ...]],
    db_instance_id: str,
    db_path: str,
    space_id: str,
    snapshot_generation: int,
    db_generation: int,
    space_generation: int,
    data_version: int,
    built_at_iso: str,
    t_build_start: float,
    conflict_map: Optional[Dict[str, Tuple[str, ...]]] = None,
    prev_snap: Optional[SpaceMemorySnapshot] = None,
) -> SpaceMemorySnapshot:
    from .db import memory_version_sig

    intern = sys.intern
    entries: List[IndexedMemoryEntry] = []
    grouped_indices: Dict[Tuple[str, int], List[int]] = {}
    grouped_vecs: Dict[Tuple[str, int], List[np.ndarray]] = {}
    valid_vec_count = 0
    invalid_vec_count = 0
    missing_vec_count = 0

    prev_entries_by_id: Dict[str, IndexedMemoryEntry] = {}
    prev_mats = _prev_vector_lookup(prev_snap)
    if prev_snap is not None:
        prev_entries_by_id = {e.memory_id: e for e in prev_snap.entries}

    for r in rows:
        status = r[14]
        if status == "deleted":
            continue
        mid = str(r[0])
        prev_e = prev_entries_by_id.get(mid)
        if prev_e is not None and prev_e.row_digest:
            rdig = _compute_row_digest(r)
            if rdig == prev_e.row_digest:
                entry_pos = len(entries)
                v_row = -1
                if prev_e.has_valid_vector and prev_e.vector_group_key is not None and prev_e.vector_row_idx >= 0:
                    mat_prev = prev_mats.get(prev_e.vector_group_key)
                    if mat_prev is not None and prev_e.vector_row_idx < mat_prev.shape[0]:
                        bucket_idx = grouped_indices.setdefault(prev_e.vector_group_key, [])
                        bucket_vec = grouped_vecs.setdefault(prev_e.vector_group_key, [])
                        v_row = len(bucket_idx)
                        bucket_idx.append(entry_pos)
                        bucket_vec.append(mat_prev[prev_e.vector_row_idx])
                        valid_vec_count += 1
                    else:
                        prev_e = None
                elif prev_e.vector_state == "invalid":
                    invalid_vec_count += 1
                else:
                    missing_vec_count += 1

                if prev_e is not None:
                    c_ids = conflict_map.get(mid, ()) if conflict_map else ()
                    entries.append(prev_e.clone_reindexed(vector_row_idx=v_row, unresolved_conflict_ids=c_ids))
                    continue

        built = _build_entry_from_row(
            r,
            conflict_map=conflict_map,
            entry_pos=len(entries),
            grouped_indices=grouped_indices,
            grouped_vecs=grouped_vecs,
            intern=intern,
            memory_version_sig_fn=memory_version_sig,
        )
        if built is None:
            continue
        entry, vec_state = built
        if vec_state == "valid":
            valid_vec_count += 1
        elif vec_state == "invalid":
            invalid_vec_count += 1
        else:
            missing_vec_count += 1
        entries.append(entry)

    vector_groups: List[VectorMatrixGroup] = []
    for gkey in sorted(grouped_indices.keys()):
        mkey, dim = gkey
        idxs = np.asarray(grouped_indices[gkey], dtype=np.int32)
        mat = np.ascontiguousarray(np.vstack(grouped_vecs[gkey]), dtype=np.float32)
        vector_groups.append(VectorMatrixGroup(mkey, dim, idxs, mat))

    build_ms = round((time.perf_counter() - t_build_start) * 1000.0, 3)
    return SpaceMemorySnapshot(
        db_instance_id=db_instance_id,
        db_path=db_path,
        space_id=space_id,
        snapshot_generation=snapshot_generation,
        db_generation=db_generation,
        space_generation=space_generation,
        data_version=data_version,
        built_at_iso=built_at_iso,
        build_time_ms=build_ms,
        entries=tuple(entries),
        vector_groups=tuple(vector_groups),
        valid_vector_count=valid_vec_count,
        invalid_vector_count=invalid_vec_count,
        missing_vector_count=missing_vec_count,
    )


def _patch_snapshot_incremental(
    *,
    prev_snap: SpaceMemorySnapshot,
    dirty_ids: Tuple[str, ...],
    dirty_rows: List[Tuple[Any, ...]],
    db_instance_id: str,
    db_path: str,
    space_id: str,
    snapshot_generation: int,
    db_generation: int,
    space_generation: int,
    data_version: int,
    built_at_iso: str,
    t_build_start: float,
    conflict_map: Optional[Dict[str, Tuple[str, ...]]] = None,
) -> SpaceMemorySnapshot:
    """Apply an O(k) targeted patch to prev_snap for tracked in-process memory mutations."""
    from .db import memory_version_sig

    intern = sys.intern
    dirty_set = set(dirty_ids)
    prev_mats = _prev_vector_lookup(prev_snap)

    # Start with unchanged entries from prev_snap (preserving their vectors without re-parsing).
    kept_pairs: List[Tuple[str, IndexedMemoryEntry, Optional[np.ndarray]]] = []
    for e in prev_snap.entries:
        if e.memory_id in dirty_set:
            continue
        vec_arr: Optional[np.ndarray] = None
        if e.has_valid_vector and e.vector_group_key is not None and e.vector_row_idx >= 0:
            mat_prev = prev_mats.get(e.vector_group_key)
            if mat_prev is not None and e.vector_row_idx < mat_prev.shape[0]:
                vec_arr = mat_prev[e.vector_row_idx]
        kept_pairs.append((e.recorded_at, e, vec_arr))

    # Build fresh entries only for the dirty rows still active in this space.
    tmp_gidx: Dict[Tuple[str, int], List[int]] = {}
    tmp_gvec: Dict[Tuple[str, int], List[np.ndarray]] = {}
    fresh_pairs: List[Tuple[str, IndexedMemoryEntry, Optional[np.ndarray]]] = []
    for r in dirty_rows:
        built = _build_entry_from_row(
            r,
            conflict_map=conflict_map,
            entry_pos=0,
            grouped_indices=tmp_gidx,
            grouped_vecs=tmp_gvec,
            intern=intern,
            memory_version_sig_fn=memory_version_sig,
        )
        if built is None:
            continue
        entry, _vs = built
        vec_arr = None
        if entry.has_valid_vector and entry.vector_group_key is not None and entry.vector_row_idx >= 0:
            vec_arr = tmp_gvec[entry.vector_group_key][entry.vector_row_idx]
        fresh_pairs.append((entry.recorded_at, entry, vec_arr))

    combined = kept_pairs + fresh_pairs
    # Keep exact recorded_at DESC ordering parity with SQL ORDER BY m.recorded_at DESC.
    if fresh_pairs:
        combined.sort(key=lambda x: x[0], reverse=True)

    entries: List[IndexedMemoryEntry] = []
    grouped_indices: Dict[Tuple[str, int], List[int]] = {}
    grouped_vecs: Dict[Tuple[str, int], List[np.ndarray]] = {}
    valid_vec_count = 0
    invalid_vec_count = 0
    missing_vec_count = 0

    for _rec_at, e, vec_arr in combined:
        pos = len(entries)
        v_row = -1
        if e.has_valid_vector and e.vector_group_key is not None and vec_arr is not None:
            b_idx = grouped_indices.setdefault(e.vector_group_key, [])
            b_vec = grouped_vecs.setdefault(e.vector_group_key, [])
            v_row = len(b_idx)
            b_idx.append(pos)
            b_vec.append(vec_arr)
            valid_vec_count += 1
        elif e.vector_state == "invalid":
            invalid_vec_count += 1
        else:
            missing_vec_count += 1
        c_ids = conflict_map.get(e.memory_id, ()) if conflict_map else ()
        entries.append(e.clone_reindexed(vector_row_idx=v_row, unresolved_conflict_ids=c_ids))

    vector_groups: List[VectorMatrixGroup] = []
    for gkey in sorted(grouped_indices.keys()):
        mkey, dim = gkey
        idxs = np.asarray(grouped_indices[gkey], dtype=np.int32)
        mat = np.ascontiguousarray(np.vstack(grouped_vecs[gkey]), dtype=np.float32)
        vector_groups.append(VectorMatrixGroup(mkey, dim, idxs, mat))

    build_ms = round((time.perf_counter() - t_build_start) * 1000.0, 3)
    return SpaceMemorySnapshot(
        db_instance_id=db_instance_id,
        db_path=db_path,
        space_id=space_id,
        snapshot_generation=snapshot_generation,
        db_generation=db_generation,
        space_generation=space_generation,
        data_version=data_version,
        built_at_iso=built_at_iso,
        build_time_ms=build_ms,
        entries=tuple(entries),
        vector_groups=tuple(vector_groups),
        valid_vector_count=valid_vec_count,
        invalid_vector_count=invalid_vec_count,
        missing_vector_count=missing_vec_count,
    )


class MemoryIndexManager:
    """Thread-safe manager owning immutable per-(db_instance, space) snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._build_locks: Dict[Tuple[str, str], threading.Lock] = {}
        self._snapshots: Dict[Tuple[str, str], SpaceMemorySnapshot] = {}
        self._last_data_version: Dict[str, int] = {}
        self._global_snapshot_gen: int = 0
        # Telemetry counters
        self._seen_space_keys: set[Tuple[str, str]] = set()
        self._hits: int = 0
        self._misses: int = 0
        self._builds: int = 0
        self._cold_builds: int = 0
        self._post_write_rebuilds: int = 0
        self._stale_aborts: int = 0
        self._evictions: int = 0
        self._last_build_ms: float = 0.0
        self._total_build_ms: float = 0.0
        self._build_lock_wait_ms_total: float = 0.0
        self._last_build_lock_wait_ms: float = 0.0
        self._db_lock_wait_ms_total: float = 0.0
        self._last_db_lock_wait_ms: float = 0.0

    def _get_build_lock(self, key: Tuple[str, str]) -> threading.Lock:
        with self._lock:
            lk = self._build_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._build_locks[key] = lk
            return lk

    def _evict_db_locked(self, db_instance_id: str) -> int:
        to_del = [k for k in self._snapshots if k[0] == db_instance_id]
        for k in to_del:
            del self._snapshots[k]
        self._evictions += len(to_del)
        return len(to_del)

    def invalidate_db(self, db: "DesktopDB") -> int:
        db_id = getattr(db, "_db_instance_id", None)
        if not db_id:
            return 0
        with self._lock:
            removed = self._evict_db_locked(db_id)
            self._last_data_version.pop(db_id, None)
            self._seen_space_keys = {k for k in self._seen_space_keys if k[0] != db_id}
            bl_del = [k for k in self._build_locks if k[0] == db_id]
            for k in bl_del:
                if not self._build_locks[k].locked():
                    del self._build_locks[k]
            return removed

    def invalidate_space(self, db: "DesktopDB", space_id: str) -> None:
        db_id = getattr(db, "_db_instance_id", None)
        if not db_id:
            return
        with self._lock:
            if self._snapshots.pop((db_id, space_id), None) is not None:
                self._evictions += 1

    def get_snapshot(
        self,
        db: "DesktopDB",
        space_id: str,
        *,
        deadline: Optional[float] = None,
        meta_out: Optional[Dict[str, Any]] = None,
    ) -> Optional[SpaceMemorySnapshot]:
        """Return a verified immutable snapshot for (db, space_id), or None to fall back safely.

        Returns None (triggering legacy direct DB retrieval) when:
          - db lacks index coherence helpers
          - db.conn.in_transaction is True (never cache or mask uncommitted state)
          - concurrent mutation invalidated the snapshot while it was being built
        Raises LockBudgetExceeded when deadline expires waiting for db._lock or build_lock.
        """
        if not hasattr(db, "index_state_token") or not hasattr(db, "list_memories_for_index_rows"):
            return None

        from .db import LockBudgetExceeded, _acquire_lock_budget, now_iso

        state = db.index_state_token(space_id, deadline=deadline)
        if state["in_transaction"]:
            return None

        db_id = state["db_instance_id"]
        dv = state["data_version"]
        db_gen = state["db_generation"]
        sp_gen = state["space_generation"]
        tc_mismatch = state["total_changes_mismatch"]
        key = (db_id, space_id)

        # Fast path: check cached snapshot against live state token.
        with self._lock:
            prev_dv = self._last_data_version.get(db_id)
            if tc_mismatch or (prev_dv is not None and prev_dv != dv):
                self._evict_db_locked(db_id)
                self._last_data_version[db_id] = dv
            else:
                snap = self._snapshots.get(key)
                if (
                    snap is not None
                    and snap.db_generation == db_gen
                    and snap.space_generation == sp_gen
                    and snap.data_version == dv
                ):
                    self._hits += 1
                    if meta_out is not None:
                        meta_out["hit"] = True
                    return snap
            self._misses += 1

        # Single-flight rebuild per (db_instance_id, space_id), honoring request deadline.
        build_lock = self._get_build_lock(key)
        t_bl0 = time.perf_counter()
        if deadline is None:
            build_lock.acquire()
        else:
            rem = deadline - time.perf_counter()
            if rem <= 0.0:
                raise LockBudgetExceeded("index_build_lock_timeout")
            if not build_lock.acquire(timeout=rem):
                raise LockBudgetExceeded("index_build_lock_timeout")
        bl_wait_ms = (time.perf_counter() - t_bl0) * 1000.0
        with self._lock:
            self._build_lock_wait_ms_total += bl_wait_ms
            self._last_build_lock_wait_ms = bl_wait_ms
        if meta_out is not None:
            meta_out["build_lock_wait_ms"] = meta_out.get("build_lock_wait_ms", 0.0) + bl_wait_ms
        try:
            state_before = db.index_state_token(space_id, deadline=deadline)
            if state_before["in_transaction"]:
                return None

            dv_b = state_before["data_version"]
            db_gen_b = state_before["db_generation"]
            sp_gen_b = state_before["space_generation"]
            tc_mismatch_b = state_before["total_changes_mismatch"]

            prev_snap_for_reuse: Optional[SpaceMemorySnapshot] = None
            with self._lock:
                prev_dv = self._last_data_version.get(db_id)
                if tc_mismatch_b or (prev_dv is not None and prev_dv != dv_b):
                    prev_snap_for_reuse = self._snapshots.get(key)
                    self._evict_db_locked(db_id)
                    self._last_data_version[db_id] = dv_b
                else:
                    snap = self._snapshots.get(key)
                    if (
                        snap is not None
                        and snap.db_generation == db_gen_b
                        and snap.space_generation == sp_gen_b
                        and snap.data_version == dv_b
                    ):
                        # Another thread completed the rebuild while we waited.
                        self._hits += 1
                        if meta_out is not None:
                            meta_out["hit"] = True
                        return snap
                    prev_snap_for_reuse = snap

            # Step 1: read targeted dirty rows (O(k)) when eligible, or compact raw rows (O(N)) under db._lock.
            t_build0 = time.perf_counter()
            t_dbl0 = time.perf_counter()
            dirty_ids_inc: Optional[Tuple[str, ...]] = None
            rows: List[Tuple[Any, ...]] = []
            with _acquire_lock_budget(db._lock, deadline):
                dbl_wait_ms = (time.perf_counter() - t_dbl0) * 1000.0
                with self._lock:
                    self._db_lock_wait_ms_total += dbl_wait_ms
                    self._last_db_lock_wait_ms = dbl_wait_ms
                if meta_out is not None:
                    meta_out["db_lock_wait_ms"] = meta_out.get("db_lock_wait_ms", 0.0) + dbl_wait_ms
                st_read = db.index_state_token(space_id, deadline=deadline)
                if st_read["in_transaction"]:
                    return None
                if (
                    prev_snap_for_reuse is not None
                    and not st_read["total_changes_mismatch"]
                    and prev_snap_for_reuse.db_generation == st_read["db_generation"]
                    and prev_snap_for_reuse.data_version == st_read["data_version"]
                    and hasattr(db, "get_dirty_memory_ids_since")
                    and hasattr(db, "list_memories_for_index_rows_by_ids")
                ):
                    dirty_ids_inc = db.get_dirty_memory_ids_since(
                        space_id,
                        prev_snap_for_reuse.space_generation,
                        st_read["space_generation"],
                    )
                if dirty_ids_inc is not None:
                    rows = (
                        db.list_memories_for_index_rows_by_ids(
                            space_id=space_id,
                            memory_ids=dirty_ids_inc,
                            include_superseded=True,
                            deadline=deadline,
                        )
                        if dirty_ids_inc
                        else []
                    )
                else:
                    rows = db.list_memories_for_index_rows(space_id=space_id, include_superseded=True, deadline=deadline)
                conflict_map = (
                    db.get_space_unresolved_conflict_map(space_id, deadline=deadline)
                    if hasattr(db, "get_space_unresolved_conflict_map")
                    else {}
                )

            # Step 2: tokenize & build normalized float32 matrix OUTSIDE db._lock.
            built_iso = now_iso()
            with self._lock:
                self._global_snapshot_gen += 1
                snap_gen = self._global_snapshot_gen

            if dirty_ids_inc is not None and prev_snap_for_reuse is not None:
                new_snap = _patch_snapshot_incremental(
                    prev_snap=prev_snap_for_reuse,
                    dirty_ids=dirty_ids_inc,
                    dirty_rows=rows,
                    db_instance_id=db_id,
                    db_path=st_read["db_path"],
                    space_id=space_id,
                    snapshot_generation=snap_gen,
                    db_generation=st_read["db_generation"],
                    space_generation=st_read["space_generation"],
                    data_version=st_read["data_version"],
                    built_at_iso=built_iso,
                    t_build_start=t_build0,
                    conflict_map=conflict_map,
                )
            else:
                new_snap = _build_snapshot_from_rows(
                    rows=rows,
                    db_instance_id=db_id,
                    db_path=st_read["db_path"],
                    space_id=space_id,
                    snapshot_generation=snap_gen,
                    db_generation=st_read["db_generation"],
                    space_generation=st_read["space_generation"],
                    data_version=st_read["data_version"],
                    built_at_iso=built_iso,
                    t_build_start=t_build0,
                    conflict_map=conflict_map,
                    prev_snap=prev_snap_for_reuse,
                )

            # Step 3: verify DB state did not mutate during snapshot construction.
            # If the request budget expired during pure-CPU build, probe db._lock non-blockingly
            # so a finished valid snapshot is still cached for subsequent calls instead of
            # livelocking every future query into repeated full rebuilds.
            stale_abort = False
            def _verify_after_locked() -> bool:
                st_after = db.index_state_token(space_id)
                if (
                    st_after["in_transaction"]
                    or st_after["db_generation"] != st_read["db_generation"]
                    or st_after["space_generation"] != st_read["space_generation"]
                    or st_after["data_version"] != st_read["data_version"]
                    or st_after["total_changes"] != st_read["total_changes"]
                ):
                    return True
                if st_read["total_changes_mismatch"]:
                    # We rebuilt cleanly after an untracked raw SQL write on this connection.
                    # Bump db_generation so all sibling spaces must also rebuild before reuse,
                    # then sync expected total_changes to the observed committed count.
                    synced_db_gen = db.acknowledge_synced_total_changes(st_read["total_changes"])
                    new_snap.db_generation = synced_db_gen
                return False

            if deadline is not None and time.perf_counter() >= deadline:
                if not db._lock.acquire(blocking=False):
                    raise LockBudgetExceeded("index_step3_lock_timeout")
                try:
                    stale_abort = _verify_after_locked()
                finally:
                    db._lock.release()
            else:
                with _acquire_lock_budget(db._lock, deadline):
                    stale_abort = _verify_after_locked()

            if stale_abort:
                with self._lock:
                    self._stale_aborts += 1
                return None

            # Step 4: atomically swap snapshot into manager.
            with self._lock:
                if st_read["total_changes_mismatch"]:
                    self._evict_db_locked(db_id)
                self._last_data_version[db_id] = st_read["data_version"]
                self._snapshots[key] = new_snap
                self._builds += 1
                is_cold = key not in self._seen_space_keys
                if is_cold:
                    self._seen_space_keys.add(key)
                    self._cold_builds += 1
                else:
                    self._post_write_rebuilds += 1
                self._last_build_ms = new_snap.build_time_ms
                self._total_build_ms += new_snap.build_time_ms
            if meta_out is not None:
                meta_out["cold_build"] = is_cold
                meta_out["post_write_rebuild"] = not is_cold
                meta_out["build_ms"] = new_snap.build_time_ms
            return new_snap
        finally:
            build_lock.release()

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0
            self._builds = 0
            self._cold_builds = 0
            self._post_write_rebuilds = 0
            self._stale_aborts = 0
            self._evictions = 0
            self._last_build_ms = 0.0
            self._total_build_ms = 0.0
            self._build_lock_wait_ms_total = 0.0
            self._last_build_lock_wait_ms = 0.0
            self._db_lock_wait_ms_total = 0.0
            self._last_db_lock_wait_ms = 0.0

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            snaps = list(self._snapshots.values())
            total_req = self._hits + self._misses
            return {
                "hits": self._hits,
                "misses": self._misses,
                "builds": self._builds,
                "cold_builds": self._cold_builds,
                "post_write_rebuilds": self._post_write_rebuilds,
                "stale_aborts": self._stale_aborts,
                "evictions": self._evictions,
                "hit_rate": round(self._hits / total_req, 4) if total_req > 0 else 0.0,
                "snapshot_count": len(snaps),
                "entry_count": sum(s.total_count for s in snaps),
                "valid_vector_count": sum(s.valid_vector_count for s in snaps),
                "invalid_vector_count": sum(s.invalid_vector_count for s in snaps),
                "missing_vector_count": sum(s.missing_vector_count for s in snaps),
                "approx_vector_bytes": sum(s.approx_vector_bytes for s in snaps),
                "last_build_ms": round(self._last_build_ms, 3),
                "total_build_ms": round(self._total_build_ms, 3),
                "last_build_lock_wait_ms": round(self._last_build_lock_wait_ms, 3),
                "build_lock_wait_ms_total": round(self._build_lock_wait_ms_total, 3),
                "last_db_lock_wait_ms": round(self._last_db_lock_wait_ms, 3),
                "db_lock_wait_ms_total": round(self._db_lock_wait_ms_total, 3),
            }
