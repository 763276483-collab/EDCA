"""Historical Memory Batch Re-Curation Engine (Preview, Pause/Resume, Apply, Rollback).

Allows users to safely re-extract semantic keywords, categories, entities, summaries,
and detect duplicates/conflicts on existing memories without losing memory_id,
source_message_id, recorded_at, source_agent, previous_version, or valid BGE vectors.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .db import DesktopDB, new_id, now_iso
from .privacy import redact_sensitive_text
from .semantic import (
    RECOMMENDED_CATEGORIES,
    detect_duplicate_or_conflict,
    extract_local_fallback_entities_and_tags,
    infer_category_from_kind,
    is_noise_tag,
    sanitize_semantic_tags,
)


def _has_dirty_keywords(mem: Dict[str, Any]) -> bool:
    kws = mem.get("keywords") or []
    if not kws:
        return True
    if len(kws) > 8:
        return True
    return any(is_noise_tag(str(k)) for k in kws)


def _build_recuration_prompt(items: List[Dict[str, Any]]) -> str:
    payload = [
        {
            "memory_id": it["memory_id"],
            "recorded_at": it["recorded_at"],
            "source_agent": it["source_agent"],
            "current_summary": it["summary"],
            "verbatim_quote": it["verbatim_quote"],
            "current_keywords": it["keywords"],
            "current_category": it["category"],
        }
        for it in items
    ]
    cats = "、".join(RECOMMENDED_CATEGORIES)
    return (
        "# EDCA 历史记忆语义重整任务（已获用户明确授权）\n"
        "请对下方 JSON 数组中的历史记忆逐条整理，输出严格 JSON 数组（不要添加多余解释）：\n"
        "- `memory_id`: 原样保留\n"
        "- `summary`: 脱离上下文仍可独立理解的清晰摘要；如原摘要已准确请保持不变（避免不必要地重算向量）；务必保留否定、反悔、时间范围与条件限制\n"
        "- `keywords`: 3~8 个高质量语义标签（允许不足 3 个，优先完整实体、核心概念、行为意图、项目名；禁止无意义双字切片或凑数标签）\n"
        "- `category`: 推荐分类（" + cats + "）\n"
        "- `entities`: 人物、地点、项目、产品等实体数组\n"
        "- `importance`: 0~1 重要度\n"
        "- `confidence`: 0~1 置信度\n\n"
        "待整理批次：\n```json\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n```"
    )


class HistoricalReCurator:
    def __init__(self, app: Any) -> None:
        self.app = app

    @property
    def db(self) -> DesktopDB:
        return self.app.active_db

    def _job_row_to_dict(self, row: Any) -> Dict[str, Any]:
        d = dict(row)
        d["memory_ids"] = json.loads(d.pop("memory_ids_json") or "[]")
        d["authorized_external"] = bool(d["authorized_external"])
        snaps = self.db.conn.execute(
            "SELECT batch_index, COUNT(*) AS cnt, MAX(created_at) AS applied_at, MAX(rolled_back_at) AS rolled_back_at "
            "FROM re_curation_snapshots WHERE job_id = ? GROUP BY batch_index ORDER BY batch_index DESC",
            (d["job_id"],),
        ).fetchall()
        d["batches"] = [
            {
                "batch_index": int(s["batch_index"]),
                "count": int(s["cnt"]),
                "applied_at": s["applied_at"],
                "rolled_back_at": s["rolled_back_at"],
            }
            for s in snaps
        ]
        return d

    def list_jobs(self) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute("SELECT * FROM re_curation_jobs ORDER BY created_at DESC LIMIT 20").fetchall()
        return [self._job_row_to_dict(r) for r in rows]

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        r = self.db.conn.execute("SELECT * FROM re_curation_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._job_row_to_dict(r) if r else None

    def create_job(
        self,
        *,
        space_id: str = "all",
        filter_status: str = "all",
        batch_size: int = 20,
        authorized_external: bool = False,
    ) -> Dict[str, Any]:
        st = self.app.main_db.get_settings()
        if st.get("private_mode"):
            raise ValueError("私密模式下无法启动历史记忆整理。")
        bsize = max(1, min(100, int(batch_size or 20)))
        all_mems = self.db.list_memories(space_id=space_id, tab="all", include_superseded=False, include_vectors=False, include_deliveries=False)
        selected: List[str] = []
        for m in all_mems:
            if filter_status in ("dirty_keywords", "low_quality"):
                if _has_dirty_keywords(m):
                    selected.append(m["memory_id"])
            elif filter_status == "pending_or_local":
                if m.get("curation_status", "pending_semantic") in ("pending_semantic", "local_auto"):
                    selected.append(m["memory_id"])
            elif filter_status in ("pending_semantic", "local_auto", "llm_curated", "user_confirmed"):
                if m.get("curation_status") == filter_status:
                    selected.append(m["memory_id"])
            else:
                selected.append(m["memory_id"])

        jid = new_id("rcj")
        ts = now_iso()
        status = "completed" if not selected else "running"
        self.db.conn.execute(
            """
            INSERT INTO re_curation_jobs (
                job_id, space_id, filter_status, batch_size, status,
                cursor_offset, total_candidates, processed_count, applied_count,
                memory_ids_json, authorized_external, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?, ?, ?)
            """,
            (jid, space_id, filter_status, bsize, status, len(selected), json.dumps(selected, ensure_ascii=False), 1 if authorized_external else 0, ts, ts),
        )
        self.db.conn.commit()
        return self.get_job(jid)  # type: ignore

    def set_job_state(self, job_id: str, status: str, authorized_external: Optional[bool] = None) -> Dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError("job_not_found")
        if status not in ("running", "paused", "completed"):
            raise ValueError("invalid_job_status")
        if authorized_external is None:
            self.db.conn.execute(
                "UPDATE re_curation_jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                (status, now_iso(), job_id),
            )
        else:
            self.db.conn.execute(
                "UPDATE re_curation_jobs SET status = ?, authorized_external = ?, updated_at = ? WHERE job_id = ?",
                (status, 1 if authorized_external else 0, now_iso(), job_id),
            )
        self.db.conn.commit()
        return self.get_job(job_id)  # type: ignore

    def next_batch(self, job_id: str, authorize_external: Optional[bool] = None) -> Dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError("job_not_found")
        if job["status"] == "paused":
            raise ValueError("任务已暂停，请先点击继续（resume）再拉取下一批。")
        if authorize_external is not None:
            self.db.conn.execute(
                "UPDATE re_curation_jobs SET authorized_external = ?, updated_at = ? WHERE job_id = ?",
                (1 if authorize_external else 0, now_iso(), job_id),
            )
            self.db.conn.commit()
            job = self.get_job(job_id)  # type: ignore

        ids: List[str] = job["memory_ids"]
        offset = int(job["cursor_offset"])
        bsize = int(job["batch_size"])
        batch_ids = ids[offset:offset + bsize]
        batch_index = (offset // bsize) + 1 if bsize > 0 else 1

        all_active = self.db.list_memories(space_id=job["space_id"], tab="all", include_superseded=False, include_vectors=False, include_deliveries=False)
        items: List[Dict[str, Any]] = []
        for mid in batch_ids:
            m = self.db.get_memory(mid)
            if not m:
                continue
            red_sum, _ = redact_sensitive_text(m["summary"])
            red_quote, _ = redact_sensitive_text(m["verbatim_quote"])
            fallback_kw, fallback_ent, _ = extract_local_fallback_entities_and_tags(red_quote)
            existing_clean_kw = sanitize_semantic_tags(m.get("keywords", []), max_count=8, drop_noise=True)
            suggested_kw = existing_clean_kw or fallback_kw
            suggested_ent = sanitize_semantic_tags([*(m.get("entities") or []), *fallback_ent], max_count=12, drop_noise=True)
            suggested_cat = m.get("category") or infer_category_from_kind(m.get("kind", "fact"), red_quote)
            dc = detect_duplicate_or_conflict(red_sum, suggested_ent, suggested_kw, all_active, exclude_memory_id=mid)
            items.append({
                "memory_id": mid,
                "space_id": m["space_id"],
                "recorded_at": m["recorded_at"],
                "source_agent": m["source_agent"],
                "summary": red_sum,
                "verbatim_quote": red_quote,
                "keywords": m.get("keywords", []),
                "entities": m.get("entities", []),
                "category": m.get("category", ""),
                "importance": m.get("importance"),
                "confidence": m.get("confidence"),
                "curation_status": m.get("curation_status", "pending_semantic"),
                "curation_status_label": m.get("curation_status_label", ""),
                "local_suggestion": {
                    "summary": red_sum,
                    "keywords": suggested_kw,
                    "entities": suggested_ent,
                    "category": suggested_cat,
                    "importance": m.get("importance") if m.get("importance") is not None else 0.7,
                    "confidence": m.get("confidence") if m.get("confidence") is not None else 0.8,
                },
                "duplicates": dc["duplicates"],
                "conflicts": dc["conflicts"],
            })

        export_prompt = _build_recuration_prompt(items) if (job["authorized_external"] and items) else None
        return {
            "job": job,
            "batch_index": batch_index,
            "offset": offset,
            "count": len(items),
            "remaining": max(0, len(ids) - (offset + len(batch_ids))),
            "items": items,
            "authorization_required": not job["authorized_external"],
            "export_prompt": export_prompt,
        }

    def preview_batch(self, job_id: str, proposals: List[Dict[str, Any]]) -> Dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError("job_not_found")
        if not isinstance(proposals, list) or not proposals:
            raise ValueError("proposals 必须是非空数组。")

        all_active = self.db.list_memories(space_id=job["space_id"], tab="all", include_superseded=False, include_vectors=False, include_deliveries=False)
        previews: List[Dict[str, Any]] = []
        for raw in proposals:
            if not isinstance(raw, dict) or not raw.get("memory_id"):
                raise ValueError("每条整理建议必须包含 memory_id。")
            mid = str(raw["memory_id"])
            old = self.db.get_memory(mid)
            if not old:
                continue
            new_summary = str(raw.get("summary") or old["summary"]).strip()[:200]
            new_summary, _ = redact_sensitive_text(new_summary)
            raw_kw = raw.get("keywords")
            new_kw = sanitize_semantic_tags(raw_kw if isinstance(raw_kw, list) else old.get("keywords", []), max_count=8, drop_noise=True)
            raw_ent = raw.get("entities")
            new_ent = sanitize_semantic_tags(raw_ent if isinstance(raw_ent, list) else old.get("entities", []), max_count=16, drop_noise=True)
            new_cat = str(raw.get("category") or old.get("category") or infer_category_from_kind(old.get("kind", "fact"), new_summary)).strip()[:40]
            imp = raw.get("importance", old.get("importance"))
            if imp is not None:
                imp = round(max(0.0, min(1.0, float(imp))), 4)
            conf = raw.get("confidence", old.get("confidence"))
            if conf is not None:
                conf = round(max(0.0, min(1.0, float(conf))), 4)
            summary_changed = new_summary != old["summary"]
            dc = detect_duplicate_or_conflict(new_summary, new_ent, new_kw, all_active, exclude_memory_id=mid)
            previews.append({
                "memory_id": mid,
                "before": {
                    "summary": old["summary"],
                    "keywords": old.get("keywords", []),
                    "entities": old.get("entities", []),
                    "category": old.get("category", ""),
                    "importance": old.get("importance"),
                    "confidence": old.get("confidence"),
                    "curation_status": old.get("curation_status", "pending_semantic"),
                },
                "after": {
                    "summary": new_summary,
                    "keywords": new_kw,
                    "entities": new_ent,
                    "category": new_cat,
                    "importance": imp,
                    "confidence": conf,
                    "curation_status": str(raw.get("curation_status") or "llm_curated"),
                },
                "summary_changed": summary_changed,
                "vector_action": "recompute_on_apply" if summary_changed else "preserve_existing",
                "duplicates": dc["duplicates"],
                "conflicts": dc["conflicts"],
            })
        return {"job_id": job_id, "count": len(previews), "previews": previews}

    def apply_batch(
        self,
        job_id: str,
        proposals: List[Dict[str, Any]],
        *,
        confirmed: bool = False,
        advance_cursor: bool = True,
    ) -> Dict[str, Any]:
        if not confirmed:
            raise ValueError("应用历史记忆重整前必须由用户明确确认（confirmed=true）。")
        job = self.get_job(job_id)
        if not job:
            raise KeyError("job_not_found")
        if job["status"] == "paused":
            raise ValueError("任务处于暂停状态，请先恢复后再应用。")

        preview = self.preview_batch(job_id, proposals)
        existing_max = self.db.conn.execute(
            "SELECT COALESCE(MAX(batch_index), 0) AS mx FROM re_curation_snapshots WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        batch_index = int(existing_max["mx"]) + 1 if existing_max else 1
        ts = now_iso()

        applied_ids: List[str] = []
        vectors_preserved = 0
        vectors_recomputed = 0

        with self.db._lock:
            for item in preview["previews"]:
                mid = item["memory_id"]
                raw_row = self.db.conn.execute("SELECT * FROM memories WHERE memory_id = ? AND deleted_at IS NULL", (mid,)).fetchone()
                if not raw_row:
                    continue
                # Save full rollback snapshot first
                self.db.conn.execute(
                    """
                    INSERT INTO re_curation_snapshots (
                        snapshot_id, job_id, batch_index, memory_id,
                        prev_summary, prev_verbatim_quote, prev_keywords_json,
                        prev_category, prev_importance, prev_confidence,
                        prev_entities_json, prev_curation_status,
                        prev_vector_json, prev_vector_model, prev_status, prev_supersedes_id,
                        created_at, rolled_back_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        new_id("rcs"), job_id, batch_index, mid,
                        raw_row["summary"], raw_row["verbatim_quote"], raw_row["keywords_json"],
                        raw_row["category"] or "", raw_row["importance"], raw_row["confidence"],
                        raw_row["entities_json"] or "[]", raw_row["curation_status"] or "pending_semantic",
                        raw_row["vector_json"], raw_row["vector_model"], raw_row["status"], raw_row["supersedes_id"],
                        ts,
                    ),
                )

                after = item["after"]
                new_vec = None
                new_vmodel = None
                if item["summary_changed"]:
                    adapter = self.app.bge_holder.adapter if self.app.bge_holder.status == "ready" else None
                    if adapter is not None:
                        vecs, _ = adapter.encode_memories([after["summary"]])
                        new_vec, new_vmodel = vecs[0], adapter.model_path
                        vectors_recomputed += 1
                else:
                    vectors_preserved += 1

                self.db.update_memory_metadata(
                    mid,
                    summary=after["summary"] if item["summary_changed"] else None,
                    keywords=after["keywords"],
                    category=after["category"],
                    importance=after["importance"],
                    confidence=after["confidence"],
                    entities=after["entities"],
                    curation_status=after["curation_status"],
                    vector=new_vec,
                    vector_model=new_vmodel,
                    commit=False,
                )
                applied_ids.append(mid)

            new_offset = int(job["cursor_offset"]) + (int(job["batch_size"]) if advance_cursor else 0)
            total = int(job["total_candidates"])
            new_offset = min(total, new_offset)
            new_processed = min(total, int(job["processed_count"]) + len(applied_ids))
            new_applied = int(job["applied_count"]) + len(applied_ids)
            new_status = "completed" if new_offset >= total else "running"

            self.db.conn.execute(
                """
                UPDATE re_curation_jobs
                SET cursor_offset = ?, processed_count = ?, applied_count = ?, status = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (new_offset, new_processed, new_applied, new_status, ts, job_id),
            )
            self.db.conn.commit()
            self.db.mark_memories_dirty()
        return {
            "ok": True,
            "job": self.get_job(job_id),
            "batch_index": batch_index,
            "applied_count": len(applied_ids),
            "applied_ids": applied_ids,
            "vectors_preserved": vectors_preserved,
            "vectors_recomputed": vectors_recomputed,
        }

    def rollback_batch(self, job_id: str, batch_index: Optional[int] = None) -> Dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise KeyError("job_not_found")
        if batch_index is None:
            row = self.db.conn.execute(
                "SELECT MAX(batch_index) AS mx FROM re_curation_snapshots WHERE job_id = ? AND rolled_back_at IS NULL",
                (job_id,),
            ).fetchone()
            if not row or row["mx"] is None:
                raise ValueError("没有可回滚的已应用批次。")
            batch_index = int(row["mx"])

        snaps = self.db.conn.execute(
            "SELECT * FROM re_curation_snapshots WHERE job_id = ? AND batch_index = ? AND rolled_back_at IS NULL",
            (job_id, batch_index),
        ).fetchall()
        if not snaps:
            raise ValueError(f"批次 #{batch_index} 不存在或已回滚。")

        ts = now_iso()
        restored_ids: List[str] = []
        with self.db._lock:
            for s in snaps:
                self.db.conn.execute(
                    """
                    UPDATE memories
                    SET summary = ?, verbatim_quote = ?, keywords_json = ?,
                        category = ?, importance = ?, confidence = ?,
                        entities_json = ?, curation_status = ?,
                        vector_json = ?, vector_model = ?, status = ?, supersedes_id = ?
                    WHERE memory_id = ? AND deleted_at IS NULL
                    """,
                    (
                        s["prev_summary"], s["prev_verbatim_quote"], s["prev_keywords_json"],
                        s["prev_category"], s["prev_importance"], s["prev_confidence"],
                        s["prev_entities_json"], s["prev_curation_status"],
                        s["prev_vector_json"], s["prev_vector_model"], s["prev_status"], s["prev_supersedes_id"],
                        s["memory_id"],
                    ),
                )
                self.db.conn.execute(
                    "UPDATE re_curation_snapshots SET rolled_back_at = ? WHERE snapshot_id = ?",
                    (ts, s["snapshot_id"]),
                )
                restored_ids.append(s["memory_id"])

            new_applied = max(0, int(job["applied_count"]) - len(restored_ids))
            new_offset = max(0, int(job["cursor_offset"]) - int(job["batch_size"]))
            self.db.conn.execute(
                "UPDATE re_curation_jobs SET applied_count = ?, cursor_offset = ?, status = 'paused', updated_at = ? WHERE job_id = ?",
                (new_applied, new_offset, ts, job_id),
            )
            self.db.conn.commit()
            self.db.mark_memories_dirty()
        return {
            "ok": True,
            "job": self.get_job(job_id),
            "batch_index": batch_index,
            "restored_count": len(restored_ids),
            "restored_ids": restored_ids,
        }
