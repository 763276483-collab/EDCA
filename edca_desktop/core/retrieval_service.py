"""EDCA Desktop v0.9 Local Retrieval, Extraction & M1.3 K2 Small-Pack Service."""

from __future__ import annotations

import hashlib
import queue
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_RELEASE_ROOT = Path(__file__).resolve().parent.parent.parent
for _sub in ("edca_v08_m1_3", "edca_v08_m1_2", "edca_v08"):
    _p = _RELEASE_ROOT / _sub
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from edca.ingest import detect_kind_and_modality
from edca.tokenizer import lexical_coverage, tokenize_terms
from edca_m12.models_adapter import FrozenBGEAdapter, batch_cosine_non_negative
from edca_m12.temporal import iso_lte, resolve_temporal_perspective
from edca_m13.packer import evaluate_common_trigger, pack_candidates_shared_prefix

from .db import DesktopDB, now_iso
from .privacy import AGENT_DATA_BOUNDARY_NOTICE, is_curation_exchange, sanitize_for_agent_boundary
from .semantic import (
    CURATION_STATUS_LABELS,
    extract_local_fallback_entities_and_tags,
    infer_category_from_kind,
    sanitize_semantic_tags,
    token_overlap_ratio,
)


_DURABLE_CUE_RE = re.compile(
    r"(叫作|叫做|取名为|命名为|决定|第一版|改为|先做|计划|打算|偏好|习惯|喜欢|不喜欢|记住|记一下|改用|负责|截止|版本|升级到|现在是)"
)
_INTERROGATIVE_RE = re.compile(
    r"([？?]|什么名字|先做什么|多少钱|几楼|哪次|哪位|什么颜色|多少度|吗[。！!]?$)"
)


def classify_auto_memory_candidate(text: str, role: str) -> Dict[str, Any]:
    """Decide whether a message forms an automatic long-term memory candidate.
    - Pure questions / queries are NEVER extracted as factual memories!
    - Assistant guesses/replies are NEVER auto-promoted to user facts!
    """
    t = text.strip()
    if len(t) < 6:
        return {"extract": False, "reason": "too_short"}

    if role == "assistant":
        return {"extract": False, "reason": "assistant_never_auto_promoted"}

    # Fix: Never extract user questions into long-term memory!
    if _INTERROGATIVE_RE.search(t):
        return {"extract": False, "reason": "interrogative_question_excluded"}

    kind, modality = detect_kind_and_modality(t, role)
    if kind == "test":
        return {"extract": True, "kind": "fact", "modality": "quoted", "status": "pending_confirm"}
    if modality == "speculated":
        return {"extract": True, "kind": "hypothesis", "modality": "speculated", "status": "pending_confirm"}
    if modality == "planned" or re.search(r"(第一版|计划|打算|准备先做|改为先做)", t):
        is_dec = bool(re.search(r"(叫作|取名|决定|改为)", t))
        return {"extract": True, "kind": "decision" if is_dec else "plan", "modality": "actual" if is_dec else "planned", "status": "active"}
    if _DURABLE_CUE_RE.search(t):
        return {"extract": True, "kind": "decision", "modality": "actual", "status": "active"}
    # Concrete personal experience with actions, venues, or quantities (incl. temperatures/units)
    if re.search(r"(花了|实付|去了|买了|修了|升级|换了|手冲|水温|九十三度|[零一二两三四五六七八九十\d]+(?:元|度|磅|公斤|GB|TB|M)|和[\u4e00-\u9fff]{2,3})", t):
        return {"extract": True, "kind": "experience", "modality": "actual", "status": "active"}

    return {"extract": False, "reason": "ordinary_chitchat"}


_GLOBAL_MODEL_INIT_LOCK = threading.Lock()
_GLOBAL_BGE_CACHE: Dict[str, FrozenBGEAdapter] = {}
_GLOBAL_UIE_WORKER_CACHE: Dict[Tuple[str, Tuple[str, ...]], Any] = {}


class _UIESingleThreadWorker:
    """Runs PaddleNLP UIE-nano init and inference strictly on one dedicated thread (avoids Paddle thread-local state issues)."""

    def __init__(self, resolved_dir: str, schema: List[str]) -> None:
        self.resolved_dir = resolved_dir
        self.schema = list(schema)
        self._q: "queue.Queue[Tuple[str, queue.Queue[Any]]]" = queue.Queue()
        self.ready_event = threading.Event()
        self.available = False
        self.error: Optional[str] = None
        self._thread = threading.Thread(target=self._loop, daemon=True, name="edca-uie-worker")
        self._thread.start()

    def _loop(self) -> None:
        tf = None
        try:
            with _GLOBAL_MODEL_INIT_LOCK:
                try:
                    import torch  # type: ignore  # noqa: F401
                except Exception:
                    pass
                from paddlenlp import Taskflow  # type: ignore
                p = Path(self.resolved_dir)
                kwargs: Dict[str, Any] = {
                    "model": "uie-nano",
                    "schema": self.schema,
                    "device_id": -1,
                }
                if p.exists() and p.is_dir():
                    kwargs["task_path"] = str(p.resolve())
                tf = Taskflow("information_extraction", **kwargs)
            self.available = True
        except Exception as exc:
            self.available = False
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.ready_event.set()

        if not self.available or tf is None:
            return
        while True:
            text, reply_q = self._q.get()
            try:
                res = tf(text)
                reply_q.put((True, res))
            except Exception as exc:
                reply_q.put((False, f"{type(exc).__name__}: {exc}"))

    def extract(self, text: str, timeout_s: float = 15.0) -> Tuple[bool, Any]:
        if not self.available:
            return (False, self.error or "uie_unavailable")
        rq: "queue.Queue[Any]" = queue.Queue(maxsize=1)
        self._q.put((text, rq))
        try:
            return rq.get(timeout=timeout_s)
        except queue.Empty:
            return (False, "uie_extract_timeout")


class SharedBGEHolder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.adapter: Optional[FrozenBGEAdapter] = None
        self.status: str = "unloaded"
        self.model_dir: str = ""
        self.error: Optional[str] = None

    def load_async(self, model_dir: str) -> None:
        if not model_dir:
            self.status = "unavailable"
            self.error = "未配置本地 BGE 模型目录（当前使用纯词面检索模式）"
            return
        resolved = str(Path(model_dir).resolve()) if Path(model_dir).exists() else model_dir
        with self._lock:
            if resolved in _GLOBAL_BGE_CACHE:
                self.adapter = _GLOBAL_BGE_CACHE[resolved]
                self.model_dir = resolved
                self.status = "ready"
                self.error = None
                return
            if self.status == "loading" and self.model_dir == resolved:
                return
            self.status = "loading"
            self.model_dir = resolved
            self.error = None

        def _worker() -> None:
            with _GLOBAL_MODEL_INIT_LOCK:
                if resolved in _GLOBAL_BGE_CACHE:
                    ad = _GLOBAL_BGE_CACHE[resolved]
                else:
                    ad = FrozenBGEAdapter(model_path=resolved, device="cpu", local_files_only=Path(resolved).exists())
                    if ad.available:
                        _GLOBAL_BGE_CACHE[resolved] = ad
            with self._lock:
                if ad.available:
                    self.adapter, self.status, self.error = ad, "ready", None
                else:
                    self.adapter, self.status, self.error = None, "unavailable", ad.unavailable_reason

        threading.Thread(target=_worker, daemon=True, name="edca-bge-loader").start()

    def info(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "model_dir": self.model_dir,
            "retrieval_mode": "hybrid_bge_lexical" if self.status == "ready" else "lexical_only",
            "error": self.error,
            "metadata": self.adapter.metadata() if self.adapter and self.adapter.available else None,
        }


class SharedUIEHolder:
    """Thread-safe write-time-only PaddleNLP UIE-nano holder with dedicated worker thread & offline task_path."""

    def __init__(self, schema: Optional[Sequence[str]] = None) -> None:
        self._lock = threading.Lock()
        self._worker: Optional[_UIESingleThreadWorker] = None
        self.schema: List[str] = list(schema) if schema is not None else ["人物", "地点", "时间", "金额"]
        self.status: str = "unloaded"
        self.model_dir: str = ""
        self.error: Optional[str] = None
        self.write_calls: int = 0
        self.query_calls: int = 0

    def load_async(self, model_dir: str) -> None:
        if not model_dir:
            self.status = "unavailable"
            self.error = "未配置本地 UIE-nano 模型目录（当前使用规则关键词抽取）"
            return
        resolved = str(Path(model_dir).resolve()) if Path(model_dir).exists() else model_dir
        cache_key = (resolved, tuple(self.schema))
        with self._lock:
            if cache_key in _GLOBAL_UIE_WORKER_CACHE:
                wk = _GLOBAL_UIE_WORKER_CACHE[cache_key]
                self._worker = wk
                self.model_dir = resolved
                if wk.ready_event.is_set():
                    self.status = "ready" if wk.available else "unavailable"
                    self.error = wk.error
                    return
            if self.status == "loading" and self.model_dir == resolved:
                return
            self.status = "loading"
            self.model_dir = resolved
            self.error = None

        def _waiter() -> None:
            with self._lock:
                wk = _GLOBAL_UIE_WORKER_CACHE.get(cache_key)
                if wk is None:
                    wk = _UIESingleThreadWorker(resolved, self.schema)
                    _GLOBAL_UIE_WORKER_CACHE[cache_key] = wk
            wk.ready_event.wait()
            with self._lock:
                self._worker = wk
                if wk.available:
                    self.status, self.error = "ready", None
                else:
                    self.status, self.error = "unavailable", wk.error

        threading.Thread(target=_waiter, daemon=True, name="edca-uie-waiter").start()

    def extract_write_entities(self, text: str) -> List[Dict[str, Any]]:
        """Run UIE-nano strictly at write time on its dedicated thread. Returns list of {type, text, start, end}."""
        with self._lock:
            if self.status != "ready" or self._worker is None:
                return []
            wk = self._worker
        ok, payload = wk.extract(text)
        if not ok:
            self.error = f"extract_error: {payload}"
            return []
        self.write_calls += 1
        raw_dict = payload[0] if isinstance(payload, list) and payload else {}
        out: List[Dict[str, Any]] = []
        for etype in self.schema:
            for item in raw_dict.get(etype, []):
                etext = str(item.get("text", "")).strip()
                if etext:
                    st = item.get("start")
                    en = item.get("end")
                    out.append({
                        "type": etype,
                        "text": etext,
                        "start": int(st) if st is not None else None,
                        "end": int(en) if en is not None else None,
                    })
        return out

    def info(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "model_dir": self.model_dir,
            "schema": self.schema,
            "write_only": True,
            "write_calls": self.write_calls,
            "query_calls": self.query_calls,
            "error": self.error,
        }


class RetrievalAndMemoryService:
    def __init__(
        self,
        db: DesktopDB,
        bge_holder: Optional[SharedBGEHolder] = None,
        uie_holder: Optional[SharedUIEHolder] = None,
    ) -> None:
        self.db = db
        self.bge = bge_holder or SharedBGEHolder()
        self.uie = uie_holder or SharedUIEHolder()

    def ingest_turn_event(
        self, connection_id: str, agent_type: str, session_id: str, space_id: str,
        turn_key: str, role: str, text: str, msg_version: int = 1,
        source_channel: str = "hook", recorded_at: Optional[str] = None,
        force_extract: bool = False,
        archive_only: bool = False,
        source_file_path: Optional[str] = None,
        source_line_no: Optional[int] = None,
        keywords: Optional[Sequence[str]] = None,
        category: Optional[str] = None,
        importance: Optional[float] = None,
        confidence: Optional[float] = None,
        entities: Optional[Sequence[str]] = None,
        curation_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        if is_curation_exchange(text):
            return {"accepted": False, "reason": "curation_exchange"}
        conn = self.db.get_connection(connection_id)
        if conn is None or not conn["authorized"] or conn["status"] in ("paused", "disconnected"):
            return {"accepted": False, "reason": "connection_not_authorized_or_paused"}
        if space_id not in conn["allowed_spaces"]:
            return {"accepted": False, "reason": "space_not_authorized_for_connection"}
        perms = conn["perms"]
        if role == "user" and not perms.get("save_user", True):
            return {"accepted": False, "reason": "save_user_disabled"}
        if role == "assistant" and not perms.get("save_assistant", True):
            return {"accepted": False, "reason": "save_assistant_disabled"}

        msg, created, blocked = self.db.insert_message_idempotent(
            connection_id, agent_type, session_id, space_id, turn_key, role, text, msg_version, source_channel, recorded_at,
            source_file_path=source_file_path, source_line_no=source_line_no,
        )
        if msg is None:
            return {"accepted": False, "reason": blocked}
        if source_channel == "hook":
            self.db.mark_connection_auto_recorded(connection_id, role)

        created_mem = None
        updated_mem = None
        existing_mem_id: Optional[str] = None
        merged_from_hook = False
        skipped_duplicate_hook = False
        uie_entities: List[Dict[str, Any]] = []

        has_llm_structured = source_channel == "mcp" and any(
            x is not None for x in (keywords, category, importance, confidence, entities)
        )

        if created and not archive_only and (source_channel == "mcp" or perms.get("auto_extract", True)):
            cand = classify_auto_memory_candidate(msg["text"], role)
            if not cand.get("extract") and source_channel == "mcp" and role == "user":
                cand = {"extract": True, "kind": "fact", "modality": "actual", "status": "active"}
            elif not cand.get("extract") and force_extract and source_channel == "history_import" and role == "user" and not _INTERROGATIVE_RE.search(msg["text"]):
                cand = {"extract": True, "kind": "fact", "modality": "actual", "status": "active"}

            if cand.get("extract"):
                # Prepare semantic fields (NEVER mix raw Bigram slices into user-facing keywords!)
                if has_llm_structured:
                    clean_kw = sanitize_semantic_tags(keywords or [], max_count=8, max_len=40, drop_noise=True)
                    clean_ent = sanitize_semantic_tags(entities or [], max_count=16, max_len=60, drop_noise=True)
                    eff_category = (category or "").strip()[:40] or infer_category_from_kind(cand["kind"], msg["text"])
                    eff_status = curation_status or "llm_curated"
                    eff_imp = importance
                    eff_conf = confidence
                else:
                    if self.uie.status == "ready":
                        uie_entities = self.uie.extract_write_entities(msg["text"])
                    clean_kw, clean_ent, fallback_status = extract_local_fallback_entities_and_tags(msg["text"], uie_entities)
                    eff_category = (category or "").strip()[:40] or infer_category_from_kind(cand["kind"], msg["text"])
                    eff_status = curation_status or fallback_status
                    eff_imp = importance
                    eff_conf = confidence

                # Hook <-> MCP same-turn coordination (merge/link instead of duplicating!)
                recent_turn_mems = self.db.find_turn_memory(
                    space_id=space_id,
                    turn_key=turn_key,
                    source_agent=agent_type,
                    session_id=session_id if source_channel == "hook" else None,
                    window_seconds=180,
                )

                def _is_same_turn_match(m: Dict[str, Any]) -> bool:
                    if m.get("turn_key") and turn_key and m["turn_key"] == turn_key:
                        return True
                    sim = token_overlap_ratio(msg["text"], m.get("verbatim_quote", "") or m.get("summary", ""))
                    if sim >= 0.30:
                        return True
                    m_ents = {e.lower() for e in (m.get("entities") or [])}
                    c_ents = {e.lower() for e in clean_ent}
                    if m_ents and c_ents and (m_ents & c_ents) and sim >= 0.14:
                        return True
                    return False

                if source_channel == "mcp":
                    hook_match = next(
                        (m for m in recent_turn_mems if m.get("curation_status") in ("local_auto", "pending_semantic") and _is_same_turn_match(m)),
                        None,
                    )
                    if hook_match is not None:
                        vec, v_model = None, None
                        summary_changed = msg["text"][:200] != hook_match.get("summary")
                        if summary_changed and self.bge.status == "ready" and self.bge.adapter is not None:
                            vecs, _ = self.bge.adapter.encode_memories([msg["text"]])
                            vec, v_model = vecs[0], self.bge.adapter.model_path
                        updated_mem = self.db.update_memory_metadata(
                            hook_match["memory_id"],
                            summary=msg["text"][:200],
                            keywords=clean_kw if (clean_kw or has_llm_structured) else hook_match.get("keywords"),
                            category=eff_category,
                            importance=eff_imp if eff_imp is not None else hook_match.get("importance"),
                            confidence=eff_conf if eff_conf is not None else hook_match.get("confidence"),
                            entities=clean_ent if (clean_ent or has_llm_structured) else hook_match.get("entities"),
                            curation_status="llm_curated" if has_llm_structured else eff_status,
                            vector=vec,
                            vector_model=v_model,
                        )
                        existing_mem_id = hook_match["memory_id"]
                        merged_from_hook = True
                elif source_channel == "hook":
                    mcp_match = next(
                        (m for m in recent_turn_mems if m.get("curation_status") == "llm_curated" and _is_same_turn_match(m)),
                        None,
                    )
                    if mcp_match is not None:
                        existing_mem_id = mcp_match["memory_id"]
                        skipped_duplicate_hook = True

                if not merged_from_hook and not skipped_duplicate_hook:
                    vec, v_model = None, None
                    if self.bge.status == "ready" and self.bge.adapter is not None:
                        vecs, _ = self.bge.adapter.encode_memories([msg["text"]])
                        vec, v_model = vecs[0], self.bge.adapter.model_path
                    summary_val = msg["text"][:200] if has_llm_structured else msg["text"][:80]
                    created_mem = self.db.create_memory(
                        space_id=space_id, summary=summary_val, verbatim_quote=msg["text"],
                        source_agent=agent_type, speaker=role, kind=cand["kind"], modality=cand["modality"],
                        source_message_id=msg["message_id"], keywords=clean_kw,
                        recorded_at=msg["recorded_at"], effective_at=msg["recorded_at"],
                        status=cand["status"], vector=vec, vector_model=v_model,
                        category=eff_category, importance=eff_imp, confidence=eff_conf,
                        entities=clean_ent, curation_status=eff_status,
                        turn_key=turn_key, session_id=session_id,
                    )
        elif not created:
            row = self.db.conn.execute(
                "SELECT memory_id FROM memories WHERE source_message_id = ? AND status != 'deleted' ORDER BY recorded_at DESC LIMIT 1",
                (msg["message_id"],),
            ).fetchone()
            cand_mem = self.db.get_memory(str(row["memory_id"])) if row else None
            if cand_mem is None:
                turn_matches = self.db.find_turn_memory(
                    space_id=space_id, turn_key=turn_key, source_agent=agent_type, session_id=session_id, window_seconds=300
                )
                if turn_matches:
                    cand_mem = turn_matches[0]

            if cand_mem is not None:
                existing_mem_id = cand_mem["memory_id"]
                if source_channel == "mcp" and has_llm_structured and cand_mem.get("curation_status") in ("local_auto", "pending_semantic"):
                    from .privacy import redact_sensitive_text as _redact
                    redacted_text, _ = _redact(text)
                    clean_kw = sanitize_semantic_tags(keywords or [], max_count=8, max_len=40, drop_noise=True)
                    clean_ent = sanitize_semantic_tags(entities or [], max_count=16, max_len=60, drop_noise=True)
                    eff_category = (category or "").strip()[:40] or cand_mem.get("category") or infer_category_from_kind(cand_mem.get("kind", "fact"), redacted_text)
                    vec, v_model = None, None
                    summary_changed = redacted_text[:200] != cand_mem.get("summary")
                    if summary_changed and self.bge.status == "ready" and self.bge.adapter is not None:
                        vecs, _ = self.bge.adapter.encode_memories([redacted_text])
                        vec, v_model = vecs[0], self.bge.adapter.model_path
                    updated_mem = self.db.update_memory_metadata(
                        cand_mem["memory_id"],
                        summary=redacted_text[:200],
                        keywords=clean_kw,
                        category=eff_category,
                        importance=importance if importance is not None else cand_mem.get("importance"),
                        confidence=confidence if confidence is not None else cand_mem.get("confidence"),
                        entities=clean_ent,
                        curation_status=curation_status or "llm_curated",
                        vector=vec,
                        vector_model=v_model,
                    )
                    merged_from_hook = True
                elif source_channel == "hook" and cand_mem.get("curation_status") == "llm_curated":
                    skipped_duplicate_hook = True

        target_mem = created_mem or updated_mem
        return {
            "accepted": True,
            "duplicate": (not created) and (not merged_from_hook),
            "message_id": msg["message_id"],
            "redacted_types": msg["redacted_types"],
            "memory_created": created_mem["memory_id"] if created_mem else None,
            "memory_updated": updated_mem["memory_id"] if updated_mem else None,
            "existing_memory_id": existing_mem_id,
            "merged_from_hook": merged_from_hook,
            "skipped_duplicate_hook": skipped_duplicate_hook,
            "curation_status": target_mem["curation_status"] if target_mem else None,
            "curation_status_label": CURATION_STATUS_LABELS.get(target_mem["curation_status"], "") if target_mem else None,
            "keywords": target_mem["keywords"] if target_mem else [],
            "category": target_mem["category"] if target_mem else "",
            "uie_entities": uie_entities,
        }

    def read_authorized_fragment(self, connection_id: str, memory_id: str) -> Tuple[int, Dict[str, Any]]:
        st = self.db.get_settings()
        if st.get("private_mode"):
            return (403, {"ok": False, "error": "blocked_private_mode"})
        conn = self.db.get_connection(connection_id)
        if conn is None or not conn["authorized"] or conn["status"] in ("paused", "disconnected") or not conn["perms"].get("allow_read", True):
            return (403, {"ok": False, "error": "unauthorized_or_paused"})
        mem = self.db.get_memory(memory_id)
        if mem is None or mem.get("status") == "deleted":
            return (404, {"ok": False, "error": "memory_not_found"})
        if mem["space_id"] not in conn["allowed_spaces"]:
            return (403, {"ok": False, "error": "space_not_authorized_for_connection"})
        all_sp = {s["space_id"]: s for s in self.db.list_spaces()}
        sp = all_sp.get(mem["space_id"])
        if not sp or sp.get("excluded"):
            return (403, {"ok": False, "error": "space_excluded"})
        mem.pop("_vector", None)
        safe_quote = sanitize_for_agent_boundary(mem.get("verbatim_quote", ""))
        safe_summary = sanitize_for_agent_boundary(mem.get("summary", ""))
        prev = mem.get("previous_version")
        if isinstance(prev, dict):
            pq = sanitize_for_agent_boundary(prev.get("verbatim_quote", ""))
            ps = sanitize_for_agent_boundary(prev.get("summary", ""))
            prev = {**prev, "verbatim_quote": pq, "summary": ps}
        src_msg_id = mem.get("source_message_id")
        if not src_msg_id:
            crow = self.db.conn.execute("SELECT message_id FROM curation_sources WHERE memory_id = ? LIMIT 1", (mem["memory_id"],)).fetchone()
            if crow:
                src_msg_id = crow["message_id"]
        src_info = self.db.get_message_source_and_context(src_msg_id, window=2) if src_msg_id else {}
        safe_ctx = [
            {**c, "text": sanitize_for_agent_boundary(c.get("text", ""))}
            for c in src_info.get("session_context", [])
        ]
        is_remote = conn.get("agent_type") in ("chatgpt_web", "remote_pc") or str(connection_id).startswith("conn_link_")
        return (200, {
            "ok": True,
            "boundary_notice": AGENT_DATA_BOUNDARY_NOTICE,
            "memory": {
                "memory_id": mem["memory_id"],
                "space_id": mem["space_id"],
                "summary": safe_summary,
                "verbatim_quote": safe_quote,
                "source_agent": mem.get("source_agent"),
                "speaker": mem.get("speaker"),
                "kind": mem.get("kind"),
                "modality": mem.get("modality"),
                "recorded_at": mem.get("recorded_at"),
                "effective_at": mem.get("effective_at"),
                "valid_to": mem.get("valid_to"),
                "status": mem.get("status"),
                "keywords": mem.get("keywords", []),
                "category": mem.get("category", ""),
                "importance": mem.get("importance"),
                "confidence": mem.get("confidence"),
                "entities": mem.get("entities", []),
                "curation_status": mem.get("curation_status", "pending_semantic"),
                "curation_status_label": mem.get("curation_status_label", ""),
                "previous_version": prev,
                "session_id": src_info.get("session_id"),
                "source_file_path": None if is_remote else src_info.get("source_file_path"),
                "source_line_no": None if is_remote else src_info.get("source_line_no"),
                "session_context": safe_ctx,
            },
        })

    def retrieve_k2_pack(
        self, query: str, allowed_spaces: Sequence[str],
        connection_id: Optional[str] = None, agent_type: str = "ui_search", session_id: str = "ui",
        recent_history: Sequence[str] = (), query_time: Optional[str] = None, explicit_as_of: Optional[str] = None,
        max_k: Optional[int] = None, budget_chars: int = 256, record_delivery: bool = False,
        include_superseded_for_history: bool = True, explicit_search: bool = False,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        st = self.db.get_settings()
        timeout_ms = float(st.get("hot_retrieval_timeout_ms", 800))

        if connection_id is not None and st.get("private_mode"):
            return {"status": "blocked_private_mode", "retrieval_mode": self.bge.info()["retrieval_mode"], "records_text": "", "boundary_notice": "", "items": [], "sent_count": 0, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3)}

        effective_spaces = list(allowed_spaces)
        if connection_id is not None:
            conn = self.db.get_connection(connection_id)
            if conn is None or not conn["authorized"] or conn["status"] in ("paused", "disconnected") or not conn["perms"].get("allow_read", True):
                return {"status": "unauthorized_or_paused", "retrieval_mode": self.bge.info()["retrieval_mode"], "records_text": "", "boundary_notice": "", "items": [], "sent_count": 0, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3)}
            granted = set(conn["allowed_spaces"])
            effective_spaces = [s for s in effective_spaces if s in granted] if effective_spaces else list(granted)

        all_sp = {s["space_id"]: s for s in self.db.list_spaces()}
        effective_spaces = [s for s in effective_spaces if s in all_sp and not all_sp[s]["excluded"]]

        qtime = query_time or now_iso()
        temporal = resolve_temporal_perspective(query, qtime, explicit_as_of=explicit_as_of)
        k_cutoff = temporal.knowledge_cutoff
        asking_prior = bool(re.search(r"(之前|原来|此前|以前|原先|改之前)", query))

        visible_mems: List[Dict[str, Any]] = []
        for sp_id in effective_spaces:
            for m in self.db.list_memories(space_id=sp_id, include_superseded=include_superseded_for_history):
                if m["status"] == "deleted" or not iso_lte(m["recorded_at"], k_cutoff):
                    continue
                if (m["status"] == "superseded" or m["modality"] == "historical") and temporal.mode == "current" and not asking_prior:
                    continue
                visible_mems.append(m)

        if connection_id is not None and not explicit_search:
            fake_snap = {"user_memory_opt_out": False, "unresolved_temporal_reason": None, "visible_count": len(visible_mems)}
            trig = evaluate_common_trigger(query, recent_history, qtime, fake_snap)
            if not trig["allow_memory"]:
                return {"status": "skipped_by_trigger", "close_reason": trig["close_reason"], "retrieval_mode": self.bge.info()["retrieval_mode"], "records_text": "", "boundary_notice": "", "items": [], "sent_count": 0, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3)}

        if not visible_mems:
            return {"status": "empty", "retrieval_mode": self.bge.info()["retrieval_mode"], "records_text": "", "boundary_notice": "", "items": [], "sent_count": 0, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3)}

        q_terms = tokenize_terms(query)
        h_terms = [tokenize_terms(h) for h in reversed(recent_history[-6:])]
        lex_scores: List[Tuple[float, List[str]]] = []
        for m in visible_mems:
            extra_parts: List[str] = [*m.get("keywords", []), *m.get("entities", [])]
            if m.get("category"):
                extra_parts.append(str(m["category"]))
            if "curation" in m:
                extra_parts.extend([m["curation"]["topic"], m["curation"]["use_when"]])
            extra = " ".join(extra_parts)
            d_terms = tokenize_terms(f"{m['summary']} {m['verbatim_quote']} {extra}")
            lq = lexical_coverage(q_terms, d_terms)
            lh = max(((0.80 ** (j - 1)) * lexical_coverage(ht, d_terms) for j, ht in enumerate(h_terms, start=1)), default=0.0)
            a_w = 0.35 if (lh > 0 and re.search(r"(那次|那个|上次|之前|它)", query)) else 0.0
            lex_scores.append(((1.0 - a_w) * lq + a_w * lh, sorted(q_terms & d_terms)[:8]))

        use_bge = (self.bge.status == "ready" and self.bge.adapter is not None and ((time.perf_counter() - t0) * 1000.0) < timeout_ms * 0.6)
        sem_scores: List[Optional[float]] = [None] * len(visible_mems)
        if use_bge and self.bge.adapter is not None:
            q_vecs, _ = self.bge.adapter.encode_queries([query])
            valid_idx = [i for i, m in enumerate(visible_mems) if m.get("_vector")]
            if valid_idx:
                sims = batch_cosine_non_negative(q_vecs[0], [visible_mems[i]["_vector"] for i in valid_idx], use_numpy=True)
                for idx, s_val in zip(valid_idx, sims):
                    sem_scores[idx] = s_val

        asking_experience = bool(re.search(
            r"(经验|踩坑|避坑|教训|复盘|报错|异常|失败|bug|故障|排查|解决|修复|架构|选型|方案|优化|怎么解决|为什么会|注意事项|最佳实践|套路|坑)",
            query,
            re.IGNORECASE,
        ))
        ranked: List[Dict[str, Any]] = []
        for i, m in enumerate(visible_mems):
            ls, clues = lex_scores[i]
            ss = sem_scores[i]
            score = (0.65 * ss + 0.35 * ls) if ss is not None else ls
            if score <= 0.0:
                continue
            cat = str(m.get("category") or "").strip()
            if cat == "项目经验":
                if asking_experience:
                    score = min(1.0, score + 0.08)
                elif score >= 0.25:
                    score = min(1.0, score + 0.015)
            elif asking_experience and cat in ("项目约定", "项目决策") and score >= 0.20:
                score = min(1.0, score + 0.03)
            body_text = m["verbatim_quote"]
            if "curation" in m:
                c = m["curation"]
                body_text = f"[{c['topic']} · {c['status']}] {m['summary']}"
            if m["status"] == "superseded":
                body_text = f"[旧计划/已被修订] {body_text}"
            elif m.get("previous_version") and "curation" not in m:
                body_text = f"[当前有效/已修订] {body_text}"
            ranked.append({
                "source_turn_id": m["memory_id"], "memory_id": m["memory_id"], "space_id": m["space_id"],
                "actor": m["speaker"], "curated": "curation" in m,
                "recorded_at": m["recorded_at"], "effective_at": m["curation"]["effective_at"] if "curation" in m else m["effective_at"],
                "status": m["status"], "summary": m["summary"], "body": sanitize_for_agent_boundary(body_text),
                "raw_score": round(score, 4), "lexical_score": round(ls, 4),
                "semantic_score": round(ss, 4) if ss is not None else None,
                "match_clues": clues, "source_agent": m["source_agent"], "previous_version": m.get("previous_version"),
            })

        ranked.sort(key=lambda x: (-x["raw_score"], x["recorded_at"] or "", x["memory_id"]))
        eff_k = max_k if max_k is not None else (3 if st.get("experimental_k3_enabled") else 2)
        req_seed = hashlib.sha256(f"{query}|{qtime}|{len(ranked)}".encode("utf-8")).hexdigest()[:12]
        packed = pack_candidates_shared_prefix(ranked, query, max_k=eff_k, budget_chars=budget_chars, request_seed=req_seed)

        ranked_by_id = {r["memory_id"]: r for r in ranked}
        delivered_items = []
        for si in packed["sent_items"]:
            meta = ranked_by_id[si["source_turn_id"]]
            # The legacy packer labels every non-assistant as a user. Keep the
            # same character budget while preserving unknown/tool/report roles.
            if meta["curated"] and meta["actor"] != "user":
                label = {"assistant": "助手原话", "tool": "工具"}.get(meta["actor"], "原文")
                si["line"] = re.sub(r"^(\[[^|]+\|)[^|]+", lambda m: m[1] + label, si["line"], count=1)
            delivered_items.append({
                "short_id": si["short_id"], "memory_id": meta["memory_id"], "space_id": meta["space_id"],
                "summary": meta["summary"], "excerpt": si["raw_excerpt"], "line": si["line"],
                "source_agent": meta["source_agent"], "recorded_at": meta["recorded_at"], "effective_at": meta["effective_at"],
                "status": meta["status"], "match_clues": meta["match_clues"], "raw_score": meta["raw_score"],
                "previous_version": meta["previous_version"],
            })
            if record_delivery and connection_id is not None:
                self.db.record_delivery(meta["memory_id"], connection_id, agent_type, meta["space_id"], session_id, query, si["line"], meta["match_clues"], meta["raw_score"])

        records_text = "\n".join(item["line"] for item in delivered_items)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "status": "ok" if not packed["budget_blocked"] else "budget_blocked",
            "retrieval_mode": "hybrid_bge_lexical" if use_bge else "lexical_only",
            "temporal": temporal.to_dict(), "records_text": records_text,
            "boundary_notice": AGENT_DATA_BOUNDARY_NOTICE if packed["records_text"] else "",
            "sent_count": packed["sent_count"], "budget_chars": budget_chars,
            "total_records_chars": len(records_text),
            "items": delivered_items, "all_hits_count": len(ranked),
            "elapsed_ms": elapsed_ms, "within_hot_timeout": elapsed_ms <= timeout_ms,
        }


def seed_isolated_demo_db(demo_db: DesktopDB) -> Dict[str, Any]:
    demo_db.create_space("页声阅读器", kind="project", description="示例项目：本地小说阅读器开发", space_id="proj_yesheng")
    demo_db.upsert_connection("conn_demo_gemini", "gemini_cli", "Gemini CLI（示例）", "0.1-demo", "connected", True, ["personal", "proj_yesheng"], capabilities={"search_memory": "已验证", "explicit_save": "已验证", "auto_record_user": "已验证", "auto_record_assistant": "已验证", "auto_inject_context": "已验证"})
    demo_db.upsert_connection("conn_demo_claude", "claude_code", "Claude Code（示例）", "1.0-demo", "connected", True, ["proj_yesheng"], capabilities={"search_memory": "已验证", "explicit_save": "已验证", "auto_record_user": "已验证", "auto_record_assistant": "已验证", "auto_inject_context": "已验证"})
    svc = RetrievalAndMemoryService(demo_db)
    svc.ingest_turn_event("conn_demo_gemini", "gemini_cli", "sess_demo_1", "proj_yesheng", "turn_1", "user", "咱们把阅读器项目叫作页声，第一版先做好横屏双页。", recorded_at="2026-12-10T10:15:00+08:00")
    svc.ingest_turn_event("conn_demo_gemini", "gemini_cli", "sess_demo_1", "proj_yesheng", "turn_1", "assistant", "好的，已确认项目名为“页声”，第一版优先实现横屏双页排版与翻页手感。", recorded_at="2026-12-10T10:15:12+08:00")
    svc.ingest_turn_event("conn_demo_gemini", "gemini_cli", "sess_demo_2", "personal", "turn_1", "user", "周六用中浅烘埃塞豆手冲咖啡，水温拉到九十三度才压住酸涩。", recorded_at="2026-12-13T09:30:00+08:00")
    svc.retrieve_k2_pack("阅读器最后起了什么名字？第一版先做什么？", ["proj_yesheng"], connection_id="conn_demo_claude", agent_type="claude_code", session_id="sess_demo_claude_1", record_delivery=True)
    return {"seeded": True, "memories": len(demo_db.list_memories())}
