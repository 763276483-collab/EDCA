"""Reviewed, same-space fusion. All state changes share one SQLite commit."""
from __future__ import annotations

import hmac
import math
import sqlite3
import time
from typing import NamedTuple

from . import memory_lineage as lineage
from .db import now_iso
from .memory_fusion_math import assess_fusion
from .memory_claims import family_plan
from .memory_evidence import evidence_basis
from .privacy import redact_sensitive_text
from .recall_rules import norm_tag
from .semantic import sanitize_semantic_tags


class ReviewError(Exception):
    def __init__(self, status, message, code="fusion_unavailable"):
        self.status, self.message, self.code = status, message, code
        super().__init__(message)


class Review(NamedTuple):
    ids: tuple
    space: str
    rows: list
    assessment: dict
    token: str
    topic: str


def check_ids(body):
    ids = body.get("source_ids")
    if (not isinstance(ids, list) or not 2 <= len(ids) <= lineage.MAX_SOURCES
            or any(not isinstance(s, str) or not s or s.strip() != s or len(s) > 160 for s in ids)
            or len(set(ids)) != len(ids)):
        raise ReviewError(400, "请选择 2 至 32 条不同的记忆。", "invalid_sources")
    if "space_id" in body and (not isinstance(body["space_id"], str) or not body["space_id"].strip()):
        raise ReviewError(400, "请选择一个有效空间。", "invalid_space")
    return tuple(ids)


def _require_available(db, ids, space):
    # Do not let an expired pause perform an incidental write/commit inside the review.
    if db.get_settings(deadline=time.perf_counter() + 1.0).get("private_mode"):
        raise ReviewError(403, "私密模式下无法执行融合。", "blocked_private_mode")
    if not db.conn.execute("SELECT 1 FROM spaces WHERE space_id=? AND excluded=0", (space,)).fetchone():
        raise ReviewError(409, "所选空间不可用，请刷新。", "inactive_space")
    ph = ",".join("?" for _ in ids)
    # An ordinary source can belong to distinct summaries. An exact replay
    # or a source deliberately collapsed by another summary needs review.
    exists = db.conn.execute(
        f"SELECT l.derived_id FROM memory_fusion_links l JOIN memories m ON m.memory_id=l.derived_id "
        f"WHERE l.source_id IN ({ph}) AND l.stale=0 AND m.deleted_at IS NULL AND m.status='active' "
        "AND m.memory_id NOT IN (SELECT memory_id FROM edca_stale_fusions) "
        "GROUP BY l.derived_id HAVING MAX(l.hide_source)=1 OR (COUNT(*)=? AND COUNT(*)="
        "(SELECT COUNT(*) FROM memory_fusion_links x WHERE x.derived_id=l.derived_id)) LIMIT 1",
        (*ids, len(ids))).fetchone()
    if exists:
        raise ReviewError(409, "已存在对应的融合摘要，请先查看或撤销原摘要。", "already_fused")


def _read_locked(db, body, ids):
    """Read all of the basis including explicit and implicit conflicts."""
    rows = db.get_memories_by_ids(ids, include_vectors=False, include_deliveries=False)
    if len(rows) != len(ids) or tuple(m["memory_id"] for m in rows) != ids:
        raise ReviewError(409, "部分来源已失效，请刷新后重新选择。", "source_missing")
    space = body.get("space_id", rows[0]["space_id"])
    if any(m["space_id"] != space or m.get("owner_id") != "local_user" for m in rows):
        raise ReviewError(400, "只能在同一空间内融合记忆。", "different_spaces")
    _require_available(db, ids, space)
    now = now_iso()
    conflicts = set(db.get_space_unresolved_conflict_map(space))
    # A formal fork may be inconsistent without a materialized conflict row.
    plan = family_plan(db, space, ids, knowledge_cutoff=now, effective_date=now)
    conflicts.update(plan.conflicts)
    conflicts.update(plan.hidden)
    assessment = assess_fusion(rows, target_space=space, conflict_ids=conflicts, now=now)
    evidence, complete = evidence_basis(db.conn, ids)
    if not complete and assessment["allowed"]:
        assessment = {**assessment, "state": "review", "can_supersede": False,
                      "reason_code": "partial_evidence", "proposed_summary": "",
                      "labels": ["逐条核对", "保留原文"],
                      "reason": "原话是消息片段，或另有不同的佐证。请在原文中核对主体和适用条件。"}
    if any(m.get("valid_to") for m in rows):
        # A fixed-duration claim cannot create an unbounded long-term fact.
        assessment = {**assessment, "state": "blocked", "allowed": False, "can_supersede": False,
                      "reason_code": "time", "reason": "有明确截止时间的来源请按原始时段分别查看。",
                      "shared_terms": [], "proposed_summary": "", "labels": ["保留时限"]}
    if any(m.get("pinned") for m in rows):
        assessment["can_supersede"] = False
    proposed = assessment.get("proposed_summary") or ""
    if len(proposed) > 1200:
        assessment["proposed_summary"] = ""
        assessment["can_supersede"] = False
    assessment["auto_eligible"] = bool(
        assessment["allowed"] and assessment["state"] in ("equivalent", "complementary")
        and assessment.get("proposed_summary")
        and all(r.get("curation_status") == "user_confirmed"
                and r.get("confidence") in (None, 1) for r in rows))
    terms = assessment.get("shared_terms") or []
    topic = str(terms[0])[:64] if terms else "融合摘要"
    if not assessment["allowed"]:
        return Review(ids, space, rows, assessment, "", topic)
    # Version + order bind the preview to *every* source, not just the first.
    # No raw text, credentials or vectors go into the opaque response token.
    basis = [[lineage.source_stamp(m), m["keywords"], m["entities"], m.get("category"),
              m.get("curation_status"), m.get("pinned"), m.get("confidence"), m.get("importance"),
              m.get("session_id"), m.get("turn_key"), m.get("curation")] for m in rows]
    token = lineage.digest([lineage.VERSION, db._db_instance_id, space, ids, basis, evidence, assessment])
    return Review(ids, space, rows, assessment, token, topic)


def _checked_review(review, body):
    a = review.assessment
    if not a["allowed"]:
        raise ReviewError(409, a["reason"], a["reason_code"])
    supplied = body.get("preview_token")
    if (not isinstance(supplied, str) or len(supplied) != 64 or not supplied.isascii()
            or not hmac.compare_digest(supplied, review.token)):
        raise ReviewError(409, "来源或状态已变化，请重新预览后确认。", "preview_required")
    strategy = body.get("strategy", "merge_keep_sources")
    if strategy not in ("merge_keep_sources", "supersede_sources"):
        raise ReviewError(400, "融合策略无效。", "invalid_strategy")
    summary = body.get("summary")
    topic = body.get("topic", review.topic)
    if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 1200:
        raise ReviewError(400, "请核对并填写 1 至 1200 字的融合摘要。", "invalid_summary")
    if not isinstance(topic, str) or not 1 <= len(topic.strip()) <= 64:
        raise ReviewError(400, "请填写 1 至 64 字的主题。", "invalid_topic")
    if not isinstance(body.get("pinned", False), bool):
        raise ReviewError(400, "置顶选项无效。", "invalid_pinned")
    summary, hits = redact_sensitive_text(summary.strip())
    topic, extra = redact_sensitive_text(topic.strip())
    if hits or extra:
        raise ReviewError(400, "内容可能含敏感凭据，请移除后再保存。", "sensitive_input")
    if strategy == "supersede_sources" and (not a["can_supersede"] or not a["auto_eligible"]
                                             or topic != review.topic
                                             or summary != a["proposed_summary"].strip()):
        raise ReviewError(409, "只有完全相同且已确认的事实可收起来源。请保留来源。", "keep_required")
    return summary, topic, strategy


def _encode(holder, summary):
    if not holder or holder.status != "ready" or holder.adapter is None:
        return None, None
    try:
        adapter = holder.adapter
        vectors, _ = adapter.encode_memories([summary])
        vector = list(map(float, vectors[0]))
        if not vector or not all(map(math.isfinite, vector)) or not any(vector):
            raise ValueError("invalid_vector")
        return vector, adapter.model_path
    except Exception as exc:
        raise ReviewError(503, "本地向量计算未完成，原记忆保持不变，请稍后重试。", "embedding_failed") from exc


def _shared(rows, key, limit):
    # Intersect full tags. A summary covering two projects must not inherit a
    # union of labels that silently puts each project into the other.
    sets = [{norm_tag(s) for s in m[key]} for m in rows[1:]]
    found = [s for s in rows[0][key] if isinstance(s, str) and all(norm_tag(s) in tags for tags in sets)]
    return sanitize_semantic_tags(found, max_count=limit)


def _write_locked(db, review, body, summary, topic, strategy, vector, model):
    ts = now_iso()
    a = review.assessment
    original = summary == a["proposed_summary"].strip()
    values = [r["confidence"] for r in review.rows if r.get("confidence") is not None]
    # Confidence is the weakest explicit input bound, never a sum of votes.
    confidence = min(values) if values else None
    verified = a["auto_eligible"] and original and topic == review.topic
    metadata = dict(version=lineage.VERSION, topic=topic, strategy=strategy, fused_at=ts,
                    source_ids=list(review.ids), source_stamps=[lineage.source_stamp(m) for m in review.rows],
                    shared_clues=a["shared_terms"], summary_stamp=lineage.digest(summary),
                    auto_eligible=verified, state=a["state"], source_groups=a["source_groups"],
                    source_weights=a["source_weights"], source_claims=a["source_claims"],
                    evidence_groups=a["evidence_groups"], effective_support=a["effective_support"],
                    support_floor=a["support_floor"])
    # No source_message_id or curation_sources link: deleting a synthetic
    # summary must never cascade into deletion of the user's messages.
    curation = dict(topic=topic, status="融合摘要" if verified else "融合摘要·仅主动查看",
                    effective_at=ts, use_when="由已核对的多条记忆整理，非逐字引用",
                    evidence=[], fusion=metadata)
    categories = {m["category"] for m in review.rows}
    category = next(iter(categories)) if len(categories) == 1 and verified else "其他事实"
    result = db.create_memory(
        space_id=review.space, summary=summary, verbatim_quote="【融合摘要，非逐字引用】" + summary,
        source_agent="edca_fusion", speaker="assistant", kind="fused", modality="actual",
        recorded_at=ts, effective_at=ts, pinned=body.get("pinned", False), status="active",
        keywords=[*_shared(review.rows, "keywords", 7), "融合记忆"],
        entities=_shared(review.rows, "entities", 12), category=category,
        confidence=confidence, curation_status="user_confirmed", vector=vector, vector_model=model, curation=curation,
        commit=False, fusion_ids=review.ids)
    if result and verified and a["state"] == "equivalent":
        db.conn.executemany(
            "INSERT INTO memory_claim_members(derived_id,source_id,space_id,accepted_at) VALUES(?,?,?,?)",
            ((result["memory_id"], source, review.space, ts) for source in review.ids))
    return result


def fuse(db, holder, body, *, preview=False):
    """No DB lock while encoding. Preview and transaction use the same resolver."""
    try:
        if not isinstance(body, dict):
            raise ReviewError(400, "请选择来源。", "invalid_request")
        ids = check_ids(body)
        with db._lock:
            if db.conn.in_transaction:
                raise ReviewError(409, "记忆库正在写入，请稍后重试。", "busy")
            # One consistent snapshot for permissions, content and provenance.
            db.conn.execute("BEGIN")
            try:
                first = _read_locked(db, body, ids)
            finally:
                db.conn.rollback()
        if preview:
            sources = [{k: m[k] for k in ("memory_id", "summary", "source_agent", "recorded_at")}
                       for m in first.rows] if first.assessment["allowed"] else []
            return 200, dict(assessment=first.assessment, preview_token=first.token,
                             topic=first.topic, sources=sources)
        summary, topic, strategy = _checked_review(first, body)
        vector, model = _encode(holder, summary)
        with db._lock:
            if db.conn.in_transaction:
                raise ReviewError(409, "记忆库正在写入，请稍后重试。", "busy")
            before = db.conn.total_changes
            db.conn.execute("BEGIN IMMEDIATE")
            try:
                current = _read_locked(db, body, ids)
                _checked_review(current, body)
                result = _write_locked(db, current, body, summary, topic, strategy, vector, model)
                if not result or not result.get("fusion") or result["fusion"]["source_ids"] != list(ids):
                    raise ReviewError(409, "来源未能完整绑定，本次未保存。", "lineage_incomplete")
                db.conn.commit()
            except BaseException:
                db.conn.rollback()
                raise
            db.mark_memories_dirty((current.space,), tc_before=before)
        result.pop("_vector", None)
        return 201, {"memory": result}
    except ReviewError as err:
        return err.status, {"error": err.message, "code": err.code}
    except sqlite3.Error:
        return 503, {"error": "数据库暂不可用，融合未完成。", "code": "database_busy"}
