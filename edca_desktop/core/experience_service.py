"""Cross-Project Experience Distillation & Scheduled Retrospectives for EDCA Desktop.

Scans non-group local AI coding/chat sessions (Codex, Antigravity, Claude Code, DSH,
Gemini CLI, WorkBuddy, Cursor), EDCA group chats, and recent EDCA memories; invokes the
user's chosen local Agent in read-only headless mode (reusing group_chat's runner); and
distills reusable cross-project lessons into the dedicated `项目经验` category.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .db import now_iso
from .group_chat import (
    GroupChatService,
    _codex_turn,
    _create_dsh_headless_patch,
    _headless_env,
    _hidden_win_kwargs,
    _notify_windows_toast,
    _parse_codex_model_and_effort,
    _resolve_dsh_command,
    build_group_agent_argv,
    extract_session_and_text_from_jsonl,
    kill_process_tree,
)
from .history_importer import (
    AGENT_HISTORY_PATTERNS,
    MAX_FILE_BYTES,
    _expand,
    _parse_json,
    _parse_jsonl,
    _parse_markdown_or_text,
)
from .privacy import redact_sensitive_text
from .semantic import sanitize_semantic_tags

LOCAL_TZ = timezone(timedelta(hours=8))

SOURCE_CATALOG: List[Dict[str, str]] = [
    {"id": "codex", "label": "Codex 会话", "desc": "~/.codex/sessions 等本地编码会话"},
    {"id": "antigravity", "label": "Antigravity 会话", "desc": "~/.gemini/antigravity/brain 对话与知识"},
    {"id": "claude_code", "label": "Claude Code", "desc": "~/.claude/projects 本地项目会话"},
    {"id": "deepseek_harness", "label": "DeepSeek Harness", "desc": "~/.deepseek 本地会话记录"},
    {"id": "gemini_cli", "label": "Gemini CLI", "desc": "~/.gemini 本地会话与配置"},
    {"id": "workbuddy", "label": "WorkBuddy", "desc": "~/.workbuddy 本地会话记录"},
    {"id": "cursor", "label": "Cursor", "desc": "Cursor 本地对话会话"},
    {"id": "groups", "label": "EDCA 群聊协作", "desc": "EDCA 多 Agent 群聊消息记录"},
    {"id": "memories", "label": "EDCA 已有记忆", "desc": "从近期项目进展/决策中提炼通用经验"},
]

_SOURCE_TO_HISTORY_KEYS: Dict[str, List[str]] = {
    "codex": ["codex_cli", "codex_desktop"],
    "antigravity": ["antigravity"],
    "claude_code": ["claude_code"],
    "deepseek_harness": ["deepseek_harness"],
    "gemini_cli": ["gemini_cli"],
    "workbuddy": ["workbuddy"],
    "cursor": ["cursor"],
}

_SOURCE_LABELS: Dict[str, str] = {item["id"]: item["label"] for item in SOURCE_CATALOG}

DEFAULT_EXPERIENCE_CONFIG: Dict[str, Any] = {
    "agent_type": "codex",
    "model_override": "",
    "space_id": "personal",
    "sources": ["codex", "antigravity", "claude_code", "deepseek_harness", "groups", "memories"],
    "lookback_hours": 72,
    "incremental_only": True,
    "manual_save_mode": "preview",
    "schedule_save_mode": "auto_save",
    "schedule_enabled": False,
    "schedule_type": "daily",  # "daily" | "interval"
    "daily_time": "23:00",
    "interval_hours": 12,
    "next_run_at": "",
    "last_run_at": "",
    "last_watermark": "",
    "last_status": "",
    "last_error": "",
    "run_count": 0,
    "max_cards_per_run": 5,
    "custom_focus": "",
}

_JSON_ARRAY_FENCE_RE = re.compile(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", re.IGNORECASE)


def _now_dt() -> datetime:
    return datetime.now(LOCAL_TZ)


def _parse_iso_safe(ts: str) -> Optional[datetime]:
    s = (ts or "").strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(LOCAL_TZ)
    except Exception:
        return None


def compute_next_experience_run_at(
    schedule_type: str,
    daily_time: str = "23:00",
    interval_hours: int = 12,
    now_dt: Optional[datetime] = None,
) -> str:
    base = (now_dt or _now_dt()).astimezone(LOCAL_TZ)
    stype = (schedule_type or "daily").strip().lower()
    if stype == "interval":
        hrs = max(1, min(168, int(interval_hours or 12)))
        nxt = base + timedelta(hours=hrs)
        return nxt.replace(microsecond=0).isoformat()
    # daily HH:MM
    hh, mm = 23, 0
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(daily_time or "23:00"))
    if m:
        hh = max(0, min(23, int(m.group(1))))
        mm = max(0, min(59, int(m.group(2))))
    cand = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= base + timedelta(seconds=15):
        cand = cand + timedelta(days=1)
    return cand.isoformat()


def _epoch_to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=LOCAL_TZ).replace(microsecond=0).isoformat()


def _normalize_compare_text(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _is_duplicate_experience(candidate_text: str, existing_texts: Sequence[str]) -> bool:
    norm_c = _normalize_compare_text(candidate_text)
    if len(norm_c) < 8:
        return True
    c_grams = {norm_c[i : i + 3] for i in range(max(1, len(norm_c) - 2))}
    for ex in existing_texts:
        norm_e = _normalize_compare_text(ex)
        if not norm_e:
            continue
        if norm_c in norm_e or norm_e in norm_c:
            return True
        e_grams = {norm_e[i : i + 3] for i in range(max(1, len(norm_e) - 2))}
        if not c_grams or not e_grams:
            continue
        overlap = len(c_grams & e_grams) / max(1, min(len(c_grams), len(e_grams)))
        if overlap >= 0.72:
            return True
    return False


def format_experience_summary(card: Dict[str, Any]) -> str:
    title = str(card.get("title") or "").strip()
    scenario = str(card.get("scenario") or "").strip()
    root_cause = str(card.get("root_cause") or "").strip()
    solution = str(card.get("solution") or "").strip()
    parts: List[str] = []
    if scenario:
        parts.append(f"场景：{scenario}")
    if root_cause:
        parts.append(f"根因：{root_cause}")
    if solution:
        parts.append(f"解法/避坑：{solution}")
    body = "｜".join(parts) if parts else str(card.get("summary") or "").strip()
    if title:
        return f"【{title}】{body}" if body else f"【{title}】"
    return body


def parse_experience_cards_json(raw_text: str, max_cards: int = 8) -> List[Dict[str, Any]]:
    """Extract structured experience cards from LLM output (tolerates markdown fences)."""
    text = (raw_text or "").strip()
    if not text:
        return []
    candidates: List[str] = []
    for m in _JSON_ARRAY_FENCE_RE.finditer(text):
        candidates.append(m.group(1))
    lidx = text.find("[")
    ridx = text.rfind("]")
    if lidx != -1 and ridx > lidx:
        candidates.append(text[lidx : ridx + 1])
    candidates.append(text)

    parsed_arr: Optional[List[Any]] = None
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, list):
                parsed_arr = obj
                break
            if isinstance(obj, dict) and isinstance(obj.get("experiences"), list):
                parsed_arr = obj["experiences"]
                break
            if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                parsed_arr = obj["items"]
                break
        except ValueError:
            continue
    if not parsed_arr:
        return []

    out: List[Dict[str, Any]] = []
    seen_norm: List[str] = []
    for item in parsed_arr:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("topic") or "").strip()[:60]
        scenario = str(item.get("scenario") or item.get("trigger") or "").strip()[:180]
        root_cause = str(item.get("root_cause") or item.get("cause") or item.get("why") or "").strip()[:220]
        solution = str(item.get("solution") or item.get("fix") or item.get("rule") or "").strip()[:260]
        raw_summary = str(item.get("summary") or item.get("text") or "").strip()
        if not (scenario or root_cause or solution or raw_summary):
            continue
        card = {
            "title": title,
            "scenario": scenario,
            "root_cause": root_cause,
            "solution": solution,
            "summary": raw_summary,
        }
        formatted = format_experience_summary(card)
        formatted, _ = redact_sensitive_text(formatted)
        if len(formatted) < 12:
            continue
        if _is_duplicate_experience(formatted, seen_norm):
            continue
        seen_norm.append(formatted)

        kws_raw = item.get("keywords") or item.get("tags") or []
        if isinstance(kws_raw, str):
            kws_raw = [x.strip() for x in re.split(r"[,，、;；]+", kws_raw) if x.strip()]
        kws = sanitize_semantic_tags(kws_raw if isinstance(kws_raw, list) else [], max_count=8, max_len=36, drop_noise=True)
        if not kws and title:
            kws = sanitize_semantic_tags([title], max_count=4, max_len=36, drop_noise=True)

        ents_raw = item.get("entities") or []
        if isinstance(ents_raw, str):
            ents_raw = [x.strip() for x in re.split(r"[,，、;；]+", ents_raw) if x.strip()]
        ents = sanitize_semantic_tags(ents_raw if isinstance(ents_raw, list) else [], max_count=12, max_len=48, drop_noise=True)

        try:
            imp = float(item.get("importance", 0.85))
            imp = max(0.3, min(1.0, round(imp, 2)))
        except Exception:
            imp = 0.85

        source_hint = str(item.get("source_hint") or item.get("source") or "").strip()[:120]
        out.append({
            "card_id": f"ecard_{hashlib.sha1(formatted.encode('utf-8')).hexdigest()[:10]}",
            "title": title or formatted[:24],
            "scenario": scenario,
            "root_cause": root_cause,
            "solution": solution,
            "summary": formatted,
            "keywords": kws,
            "entities": ents,
            "importance": imp,
            "source_hint": source_hint,
            "selected": True,
        })
        if len(out) >= max(1, min(12, int(max_cards or 5))):
            break
    return out


class ExperienceService:
    """Standalone cross-project experience distiller & background scheduler."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._lock = threading.RLock()
        self._running = False
        self._active_run_id: Optional[str] = None
        self._active_proc: Optional[subprocess.Popen[bytes]] = None
        self._cancel_event = threading.Event()
        self._custom_executor: Optional[Callable[..., Dict[str, Any]]] = None
        self._sched_stop = threading.Event()
        self._sched_thread: Optional[threading.Thread] = None
        self._start_scheduler_thread()

    def _start_scheduler_thread(self) -> None:
        if os.environ.get("EDCA_DISABLE_EXPERIENCE_SCHEDULER") == "1":
            return
        if self._sched_thread is not None and self._sched_thread.is_alive():
            return
        self._sched_stop.clear()
        self._sched_thread = threading.Thread(
            target=self._scheduler_loop,
            name="edca-experience-scheduler",
            daemon=True,
        )
        self._sched_thread.start()

    def shutdown(self) -> None:
        self._sched_stop.set()
        self.cancel_active_run()

    # ------------------------------------------------------------------
    # Config & Status
    # ------------------------------------------------------------------

    def get_config(self) -> Dict[str, Any]:
        st = self.app.main_db.get_settings()
        saved = st.get("experience_config") if isinstance(st.get("experience_config"), dict) else {}
        cfg = {**DEFAULT_EXPERIENCE_CONFIG, **saved}
        if not isinstance(cfg.get("sources"), list):
            cfg["sources"] = list(DEFAULT_EXPERIENCE_CONFIG["sources"])
        cfg["lookback_hours"] = max(1, min(720, int(cfg.get("lookback_hours") or 72)))
        cfg["interval_hours"] = max(1, min(168, int(cfg.get("interval_hours") or 12)))
        cfg["max_cards_per_run"] = max(1, min(10, int(cfg.get("max_cards_per_run") or 5)))
        if cfg["schedule_enabled"] and not cfg.get("next_run_at"):
            cfg["next_run_at"] = compute_next_experience_run_at(
                cfg["schedule_type"], cfg["daily_time"], cfg["interval_hours"]
            )
        return cfg

    def update_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.get_config()
        allowed = set(DEFAULT_EXPERIENCE_CONFIG.keys())
        nxt = dict(cur)
        sched_changed = False
        for k, v in (patch or {}).items():
            if k not in allowed:
                continue
            if k == "sources":
                valid_ids = {s["id"] for s in SOURCE_CATALOG}
                if isinstance(v, list):
                    nxt[k] = [str(x) for x in v if str(x) in valid_ids]
            elif k in ("incremental_only", "schedule_enabled"):
                bval = bool(v)
                if k == "schedule_enabled" and bval != bool(cur.get("schedule_enabled")):
                    sched_changed = True
                nxt[k] = bval
            elif k in ("lookback_hours", "interval_hours", "max_cards_per_run", "run_count"):
                ival = int(v or 0)
                if k == "interval_hours" and ival != int(cur.get("interval_hours") or 12):
                    sched_changed = True
                nxt[k] = ival
            elif k in ("manual_save_mode", "schedule_save_mode"):
                nxt[k] = "auto_save" if str(v) == "auto_save" else "preview"
            elif k == "schedule_type":
                sv = "interval" if str(v) == "interval" else "daily"
                if sv != cur.get("schedule_type"):
                    sched_changed = True
                nxt[k] = sv
            elif k == "daily_time":
                sv = str(v or "23:00").strip()
                if sv != cur.get("daily_time"):
                    sched_changed = True
                nxt[k] = sv
            else:
                nxt[k] = str(v or "").strip()

        nxt["lookback_hours"] = max(1, min(720, int(nxt.get("lookback_hours") or 72)))
        nxt["interval_hours"] = max(1, min(168, int(nxt.get("interval_hours") or 12)))
        nxt["max_cards_per_run"] = max(1, min(10, int(nxt.get("max_cards_per_run") or 5)))

        if nxt["schedule_enabled"]:
            explicit_next = str((patch or {}).get("next_run_at") or "").strip()
            if explicit_next:
                nxt["next_run_at"] = explicit_next
            elif sched_changed or not nxt.get("next_run_at"):
                nxt["next_run_at"] = compute_next_experience_run_at(
                    nxt["schedule_type"], nxt["daily_time"], nxt["interval_hours"]
                )
        else:
            nxt["next_run_at"] = ""

        self.app.main_db.update_settings({"experience_config": nxt})
        return nxt

    def get_overview(self) -> Dict[str, Any]:
        cfg = self.get_config()
        runs = self.app.active_db.list_experience_runs(limit=25)
        exp_mems = self.list_experience_memories(space_id="all", limit=100)
        with self._lock:
            active_run_id = self._active_run_id if self._running else None
        return {
            "ok": True,
            "config": cfg,
            "source_catalog": SOURCE_CATALOG,
            "running": bool(active_run_id),
            "active_run_id": active_run_id,
            "runs": runs,
            "experience_count": len(exp_mems),
            "experiences": exp_mems,
        }

    def list_experience_memories(
        self,
        space_id: str = "all",
        query: str = "",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        sp = None if (not space_id or space_id == "all") else space_id
        mems = self.app.active_db.list_memories(
            space_id=sp,
            include_superseded=False,
            include_vectors=False,
            include_deliveries=False,
            category="项目经验",
        )
        q = (query or "").strip().lower()
        out: List[Dict[str, Any]] = []
        for m in mems:
            if m.get("status") == "deleted":
                continue
            if str(m.get("category") or "").strip() != "项目经验":
                continue
            if q:
                hay = " ".join([
                    str(m.get("summary") or ""),
                    str(m.get("verbatim_quote") or ""),
                    " ".join(m.get("keywords") or []),
                    " ".join(m.get("entities") or []),
                ]).lower()
                if q not in hay:
                    continue
            out.append({
                "memory_id": m["memory_id"],
                "space_id": m["space_id"],
                "summary": m["summary"],
                "verbatim_quote": m["verbatim_quote"],
                "keywords": m.get("keywords") or [],
                "entities": m.get("entities") or [],
                "importance": m.get("importance"),
                "category": m.get("category") or "项目经验",
                "source_agent": m.get("source_agent") or "",
                "recorded_at": m.get("recorded_at") or "",
                "curation_status": m.get("curation_status") or "",
            })
        out.sort(key=lambda x: x.get("recorded_at") or "", reverse=True)
        return out[: max(1, min(300, int(limit or 100)))]

    # ------------------------------------------------------------------
    # Local Session & Source Discovery
    # ------------------------------------------------------------------

    def discover_recent_sources(
        self,
        sources: Optional[Sequence[str]] = None,
        lookback_hours: int = 168,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        cfg = self.get_config()
        wanted = set(sources if sources is not None else cfg.get("sources") or [])
        wm_dt = _parse_iso_safe(str(cfg.get("last_watermark") or ""))
        cutoff_epoch = time.time() - max(1, int(lookback_hours or 168)) * 3600.0
        items: List[Dict[str, Any]] = []
        seen_paths: set[str] = set()

        # 1. Local non-group agent sessions
        for src_id, hist_keys in _SOURCE_TO_HISTORY_KEYS.items():
            if src_id not in wanted:
                continue
            matched_files: List[Tuple[float, Path]] = []
            for hk in hist_keys:
                for pat in AGENT_HISTORY_PATTERNS.get(hk, []):
                    for raw in glob.glob(_expand(pat), recursive=True):
                        p = Path(raw)
                        try:
                            st = p.stat()
                        except OSError:
                            continue
                        if not p.is_file() or st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                            continue
                        if st.st_mtime < cutoff_epoch:
                            continue
                        key = str(p.resolve()).lower()
                        if key in seen_paths:
                            continue
                        seen_paths.add(key)
                        matched_files.append((st.st_mtime, p))
            matched_files.sort(key=lambda x: x[0], reverse=True)
            for mtime, p in matched_files[:20]:
                updated_iso = _epoch_to_iso(mtime)
                updated_dt = _parse_iso_safe(updated_iso)
                is_new = True if wm_dt is None else (updated_dt is not None and updated_dt > wm_dt)
                title = self._friendly_session_title(src_id, p)
                items.append({
                    "item_id": f"file:{hashlib.sha1(str(p.resolve()).encode('utf-8')).hexdigest()[:14]}",
                    "kind": "session_file",
                    "source_type": src_id,
                    "source_label": _SOURCE_LABELS.get(src_id, src_id),
                    "title": title,
                    "path": str(p),
                    "size_kb": round(p.stat().st_size / 1024.0, 1),
                    "updated_at": updated_iso,
                    "is_new": is_new,
                })

        # 2. EDCA Group Chats
        if "groups" in wanted:
            for g in self.app.active_db.list_groups():
                upd = str(g.get("updated_at") or "")
                upd_dt = _parse_iso_safe(upd)
                if upd_dt and upd_dt.timestamp() < cutoff_epoch:
                    continue
                msgs = self.app.active_db.list_group_messages(g["group_id"], limit=5)
                if not msgs:
                    continue
                is_new = True if wm_dt is None else (upd_dt is not None and upd_dt > wm_dt)
                items.append({
                    "item_id": f"group:{g['group_id']}",
                    "kind": "group_chat",
                    "source_type": "groups",
                    "source_label": "EDCA 群聊协作",
                    "title": g.get("name") or g["group_id"],
                    "path": g["group_id"],
                    "size_kb": len(msgs),
                    "updated_at": upd,
                    "is_new": is_new,
                })

        items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return items[: max(1, min(120, int(limit or 50)))]

    @staticmethod
    def _friendly_session_title(src_id: str, path: Path) -> str:
        name = path.name
        if src_id == "antigravity" and name == "transcript.jsonl":
            # ~/.gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl
            parts = path.parts
            for idx, part in enumerate(parts):
                if part.lower() == "brain" and idx + 1 < len(parts):
                    return f"Antigravity 会话 {parts[idx + 1][:8]}"
        if len(name) > 48:
            return name[:45] + "..."
        return name

    # ------------------------------------------------------------------
    # Material Collection & Prompt Construction
    # ------------------------------------------------------------------

    def _collect_materials(
        self,
        *,
        sources: Sequence[str],
        space_id: str,
        lookback_hours: int,
        incremental_only: bool,
        watermark_iso: str,
        selected_item_ids: Optional[Sequence[str]] = None,
    ) -> Tuple[str, int, int, str]:
        """Return (digest_text, scanned_sessions_count, scanned_messages_count, latest_ts_iso)."""
        wanted = set(sources)
        selected_set = {str(x) for x in (selected_item_ids or []) if str(x).strip()}
        wm_dt = _parse_iso_safe(watermark_iso) if (incremental_only and not selected_set) else None
        cutoff_dt = _now_dt() - timedelta(hours=max(1, int(lookback_hours or 72)))
        effective_min_dt = wm_dt if (wm_dt and wm_dt > cutoff_dt) else cutoff_dt

        blocks: List[str] = []
        total_chars = 0
        max_total_chars = 22000
        scanned_sessions = 0
        scanned_messages = 0
        latest_ts = now_iso()

        # Discover candidate session files + groups
        candidates = self.discover_recent_sources(
            sources=list(wanted),
            lookback_hours=max(lookback_hours, 720) if selected_set else lookback_hours,
            limit=80,
        )
        if selected_set:
            candidates = [c for c in candidates if c["item_id"] in selected_set]
        elif wm_dt is not None:
            candidates = [c for c in candidates if c.get("is_new")]

        for item in candidates[:14]:
            if total_chars >= max_total_chars:
                break
            if item["kind"] == "session_file":
                p = Path(item["path"])
                if not p.is_file():
                    continue
                recs = self._parse_session_file(p, item["source_type"], max_items=60)
                if not recs:
                    continue
                # Keep tail of conversation where debugging conclusions & fixes live
                picked = recs[-28:]
                lines: List[str] = []
                for r in picked:
                    role_lbl = "用户" if r.get("role") == "user" else "助手"
                    txt = str(r.get("text") or "").replace("\r", " ").replace("\n", " ").strip()
                    if not txt:
                        continue
                    lines.append(f"- [{role_lbl}] {txt[:320]}")
                if not lines:
                    continue
                block = (
                    f"### 来源：{item['source_label']}｜{item['title']}（更新于 {item['updated_at'][:16]}）\n"
                    f"路径：{item['path']}\n" + "\n".join(lines)
                )
                if total_chars + len(block) > max_total_chars:
                    block = block[: max(400, max_total_chars - total_chars)]
                blocks.append(block)
                total_chars += len(block)
                scanned_sessions += 1
                scanned_messages += len(lines)

            elif item["kind"] == "group_chat":
                gid = item["path"]
                msgs = self.app.active_db.list_group_messages(gid, limit=60)
                filtered_lines: List[str] = []
                for m in msgs:
                    mdt = _parse_iso_safe(str(m.get("created_at") or ""))
                    if not selected_set and mdt is not None:
                        if wm_dt is not None and mdt <= wm_dt:
                            continue
                        if mdt < effective_min_dt:
                            continue
                    content, _ = redact_sensitive_text(str(m.get("content") or ""))
                    content = content.replace("\r", " ").replace("\n", " ").strip()
                    if not content:
                        continue
                    filtered_lines.append(f"- [{m.get('sender_name') or m.get('sender_type')}] {content[:320]}")
                if not filtered_lines:
                    continue
                block = f"### 来源：EDCA 群聊｜{item['title']}\n" + "\n".join(filtered_lines[-28:])
                if total_chars + len(block) > max_total_chars:
                    block = block[: max(400, max_total_chars - total_chars)]
                blocks.append(block)
                total_chars += len(block)
                scanned_sessions += 1
                scanned_messages += len(filtered_lines[-28:])

        # Optional: recent EDCA memories (exclude already-distilled 项目经验)
        if "memories" in wanted and not selected_set and total_chars < max_total_chars - 600:
            mems = self.app.active_db.list_memories(space_id=space_id, include_superseded=False)
            mem_lines: List[str] = []
            for m in reversed(mems):
                if m.get("status") == "deleted":
                    continue
                if str(m.get("category") or "").strip() == "项目经验":
                    continue
                mdt = _parse_iso_safe(str(m.get("recorded_at") or ""))
                if mdt is not None:
                    if wm_dt is not None and mdt <= wm_dt:
                        continue
                    if mdt < effective_min_dt:
                        continue
                cat = m.get("category") or "记忆"
                summ = str(m.get("summary") or "").replace("\n", " ").strip()
                if summ:
                    mem_lines.append(f"- [{cat}|{str(m.get('recorded_at') or '')[:10]}] {summ[:260]}")
                if len(mem_lines) >= 24:
                    break
            if mem_lines:
                block = "### 来源：EDCA 近期已记录记忆\n" + "\n".join(mem_lines)
                if total_chars + len(block) > max_total_chars:
                    block = block[: max(400, max_total_chars - total_chars)]
                blocks.append(block)
                total_chars += len(block)
                scanned_sessions += 1
                scanned_messages += len(mem_lines)

        return ("\n\n".join(blocks), scanned_sessions, scanned_messages, latest_ts)

    @staticmethod
    def _parse_session_file(path: Path, src_id: str, max_items: int = 60) -> List[Dict[str, Any]]:
        suf = path.suffix.lower()
        try:
            if suf == ".jsonl":
                return _parse_jsonl(path, src_id, max_items=max_items)
            if suf == ".json":
                return _parse_json(path, src_id, max_items=max_items)
            if suf in (".md", ".txt"):
                return _parse_markdown_or_text(path, src_id, max_items=max_items)
        except Exception:
            return []
        return []

    def _build_distillation_prompt(
        self,
        digest_text: str,
        existing_experiences: Sequence[str],
        max_cards: int,
        custom_focus: str = "",
    ) -> str:
        existing_block = (
            "\n".join(f"- {s[:180]}" for s in existing_experiences[:35])
            if existing_experiences
            else "（暂无已有项目经验）"
        )
        focus_line = f"\n【用户额外关注方向】\n{custom_focus.strip()}\n" if custom_focus.strip() else ""
        return (
            "# EDCA 跨项目工程经验复盘任务\n"
            "你是一名严谨的软件工程复盘专家。请通读下方来自本机多端 AI 协作的对话摘录，**只提炼真正具有跨项目复用价值的项目经验、踩坑根因、架构取舍与避坑红线**。\n\n"
            "## 严格要求\n"
            "1. **拒绝流水账**：不要记录“某天改了哪个文件/打了哪个包/做了什么日常功能”；只保留换一个新项目或日后排障时能直接帮你少踩坑的经验。\n"
            "2. **去重**：如果某条经验已经包含在下方《已有项目经验》中，请跳过，不要重复输出。\n"
            "3. **数量**：最多输出 "
            f"{max_cards} 条高价值经验；如果本批素材里没有值得沉淀的通用经验，请直接输出空数组 `[]`。\n"
            "4. **禁止隐私**：严禁输出密码、API Key、Token、账号凭据。\n"
            "5. **严格输出格式**：只输出一个合法 JSON 数组（不要任何解释文字），每条对象字段如下：\n"
            "```json\n"
            "[\n"
            "  {\n"
            "    \"title\": \"简短标题（8-20字）\",\n"
            "    \"scenario\": \"触发场景或问题现象\",\n"
            "    \"root_cause\": \"真实根因或关键机制\",\n"
            "    \"solution\": \"有效解法、可复用套路或避坑红线\",\n"
            "    \"keywords\": [\"完整技术标签1\", \"标签2\", \"标签3\"],\n"
            "    \"entities\": [\"涉及工具/框架/模块名\"],\n"
            "    \"importance\": 0.85,\n"
            "    \"source_hint\": \"来源会话简述\"\n"
            "  }\n"
            "]\n"
            "```\n"
            f"{focus_line}\n"
            "## 已有项目经验（请勿重复）\n"
            f"{existing_block}\n\n"
            "## 本次待复盘素材\n"
            f"{digest_text}\n"
        )

    # ------------------------------------------------------------------
    # Agent Runner (Reuses group_chat.py primitives in read-only mode)
    # ------------------------------------------------------------------

    def _invoke_agent(
        self,
        agent_type: str,
        model_override: str,
        prompt: str,
        timeout_sec: int = 720,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        if self._custom_executor is not None:
            res = self._custom_executor(
                agent_type=agent_type,
                model_override=model_override,
                prompt=prompt,
            )
            res.setdefault("elapsed_ms", int((time.monotonic() - t0) * 1000))
            return res

        if agent_type == "workbuddy":
            from learn.summary_agents import invoke, explain
            try:
                text = invoke(agent_type, model_override, prompt, timeout_sec)
                return {"ok": True, "text": text, "elapsed_ms": int((time.monotonic()-t0)*1000)}
            except Exception as exc:
                return {"ok": False, "error": explain(exc), "elapsed_ms": int((time.monotonic()-t0)*1000)}
        if not self.app.group_chat._agent_cache:
            self.app.group_chat.probe_agents(refresh=True)
        agent_info = (self.app.group_chat._agent_cache or {}).get(agent_type) or {}
        if not agent_info.get("installed"):
            self.app.group_chat.probe_agents(refresh=True)
            agent_info = (self.app.group_chat._agent_cache or {}).get(agent_type) or {}

        cwd = str(Path(__file__).resolve().parent.parent)
        dsh_patch_path: Optional[str] = None
        dsh_extra_env: Optional[Dict[str, str]] = None
        if agent_type == "dsh":
            _, dsh_extra_env = _resolve_dsh_command(agent_info)
            dsh_patch_path = _create_dsh_headless_patch(model_override or "")

        argv, stdin_bytes, err = build_group_agent_argv(
            agent_type=agent_type,
            agent_info=agent_info,
            prompt=prompt,
            cwd=cwd,
            access_mode="read_only",
            session_id=None,
            model_override=model_override or "",
            dsh_patch_path=dsh_patch_path,
        )
        if err or not argv:
            if dsh_patch_path:
                try:
                    os.remove(dsh_patch_path)
                except Exception:
                    pass
            return {"ok": False, "error": err or f"无法调用本机 Agent：{agent_type}", "elapsed_ms": 0}

        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_headless_env(dsh_extra_env),
                **_hidden_win_kwargs(),
            )
        except Exception as exc:
            if dsh_patch_path:
                try:
                    os.remove(dsh_patch_path)
                except Exception:
                    pass
            return {"ok": False, "error": f"启动 Agent 失败：{type(exc).__name__}: {exc}", "elapsed_ms": 0}

        with self._lock:
            self._active_proc = proc
        try:
            if agent_type == "codex":
                stdout_b, stderr_b, rc = _codex_turn(proc, stdin_bytes or b"", timeout_sec)
            else:
                stdout_b, stderr_b = proc.communicate(input=stdin_bytes or b"", timeout=timeout_sec)
                rc = proc.returncode or 0
        except subprocess.TimeoutExpired:
            kill_process_tree(proc.pid)
            return {"ok": False, "error": f"经验总结超时（超过 {timeout_sec // 60} 分钟）", "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        except Exception as exc:
            kill_process_tree(proc.pid)
            return {"ok": False, "error": f"执行中断：{type(exc).__name__}: {exc}", "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None
            if dsh_patch_path:
                try:
                    os.remove(dsh_patch_path)
                except Exception:
                    pass

        if self._cancel_event.is_set():
            return {"ok": False, "error": "已手动停止", "elapsed_ms": int((time.monotonic() - t0) * 1000)}

        out_text = (stdout_b or b"").decode("utf-8", errors="ignore")
        err_text = (stderr_b or b"").decode("utf-8", errors="ignore").strip()
        _, final_text = extract_session_and_text_from_jsonl(agent_type, out_text)
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        json_err = GroupChatService._extract_json_error(out_text, final_text)
        if json_err:
            if agent_type == "codex" and "'minimal' is not supported" in json_err:
                base_m, _ = _parse_codex_model_and_effort(model_override or "")
                return self._invoke_agent(agent_type, f"{base_m}@low" if base_m else "@low", prompt, timeout_sec=timeout_sec)
            return {"ok": False, "error": json_err, "elapsed_ms": elapsed_ms}
        if rc != 0 and not final_text:
            return {"ok": False, "error": err_text[:500] or f"退出码 {rc}", "elapsed_ms": elapsed_ms}
        if not final_text:
            return {"ok": False, "error": err_text[:500] or "Agent 未返回有效内容", "elapsed_ms": elapsed_ms}
        return {"ok": True, "text": final_text, "elapsed_ms": elapsed_ms}

    # ------------------------------------------------------------------
    # Run Trigger, Execution & Draft Approval
    # ------------------------------------------------------------------

    def cancel_active_run(self) -> Dict[str, Any]:
        self._cancel_event.set()
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            kill_process_tree(proc.pid)
        return {"ok": True}

    def start_run(
        self,
        *,
        trigger_type: str = "manual",
        agent_type: Optional[str] = None,
        model_override: Optional[str] = None,
        space_id: Optional[str] = None,
        sources: Optional[Sequence[str]] = None,
        lookback_hours: Optional[int] = None,
        incremental_only: Optional[bool] = None,
        save_mode: Optional[str] = None,
        selected_item_ids: Optional[Sequence[str]] = None,
        custom_focus: Optional[str] = None,
        sync: bool = False,
    ) -> Dict[str, Any]:
        cfg = self.get_config()
        eff_agent = (agent_type or cfg.get("agent_type") or "codex").strip()
        eff_model = (model_override if model_override is not None else cfg.get("model_override") or "").strip()
        eff_space = (space_id or cfg.get("space_id") or "personal").strip() or "personal"
        eff_sources = list(sources if sources is not None else cfg.get("sources") or [])
        eff_lookback = max(1, min(720, int(lookback_hours if lookback_hours is not None else cfg.get("lookback_hours") or 72)))
        eff_inc = bool(cfg.get("incremental_only", True) if incremental_only is None else incremental_only)
        default_mode = cfg.get("schedule_save_mode", "auto_save") if trigger_type == "schedule" else cfg.get("manual_save_mode", "preview")
        eff_mode = "auto_save" if (save_mode or default_mode) == "auto_save" else "preview"
        eff_focus = str(custom_focus if custom_focus is not None else cfg.get("custom_focus") or "").strip()
        eff_max_cards = int(cfg.get("max_cards_per_run") or 5)

        with self._lock:
            if self._running:
                return {"ok": False, "error": "当前已有经验总结任务正在运行，请稍候完成后再试。", "active_run_id": self._active_run_id}
            self._running = True
            self._cancel_event.clear()
            run_rec = self.app.active_db.create_experience_run(
                trigger_type=trigger_type,
                agent_type=eff_agent,
                model_override=eff_model,
                space_id=eff_space,
                save_mode=eff_mode,
                sources=eff_sources,
                status="running",
            )
            self._active_run_id = run_rec["run_id"]

        def _worker() -> None:
            self._execute_run(
                run_id=run_rec["run_id"],
                trigger_type=trigger_type,
                agent_type=eff_agent,
                model_override=eff_model,
                space_id=eff_space,
                sources=eff_sources,
                lookback_hours=eff_lookback,
                incremental_only=eff_inc,
                save_mode=eff_mode,
                selected_item_ids=list(selected_item_ids or []),
                custom_focus=eff_focus,
                max_cards=eff_max_cards,
            )

        if sync:
            _worker()
            return {"ok": True, "run": self.app.active_db.get_experience_run(run_rec["run_id"])}

        t = threading.Thread(target=_worker, name=f"edca-exp-{run_rec['run_id']}", daemon=True)
        t.start()
        return {"ok": True, "run": run_rec}

    def _execute_run(
        self,
        *,
        run_id: str,
        trigger_type: str,
        agent_type: str,
        model_override: str,
        space_id: str,
        sources: Sequence[str],
        lookback_hours: int,
        incremental_only: bool,
        save_mode: str,
        selected_item_ids: Sequence[str],
        custom_focus: str,
        max_cards: int,
    ) -> None:
        t0 = time.monotonic()
        try:
            cfg = self.get_config()
            watermark = str(cfg.get("last_watermark") or "")
            digest_text, scanned_sessions, scanned_messages, latest_ts = self._collect_materials(
                sources=sources,
                space_id=space_id,
                lookback_hours=lookback_hours,
                incremental_only=incremental_only,
                watermark_iso=watermark,
                selected_item_ids=selected_item_ids,
            )
            if not digest_text.strip() or scanned_sessions == 0:
                note = "未检测到新的可复盘会话或记忆，本次已跳过（不消耗模型额度）。"
                self.app.active_db.update_experience_run(
                    run_id,
                    {
                        "status": "skipped_no_changes",
                        "scanned_sessions": 0,
                        "scanned_messages": 0,
                        "summary_note": note,
                        "watermark_to": latest_ts,
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    },
                )
                self._record_config_run_outcome(status="skipped_no_changes", error="", advance_watermark=None)
                return

            existing_mems = self.list_experience_memories(space_id=space_id, limit=60)
            existing_summaries = [m["summary"] for m in existing_mems]
            prompt = self._build_distillation_prompt(
                digest_text=digest_text,
                existing_experiences=existing_summaries,
                max_cards=max_cards,
                custom_focus=custom_focus,
            )
            res = self._invoke_agent(agent_type, model_override, prompt)
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            if not res.get("ok"):
                err = str(res.get("error") or "执行失败")
                self.app.active_db.update_experience_run(
                    run_id,
                    {
                        "status": "failed",
                        "scanned_sessions": scanned_sessions,
                        "scanned_messages": scanned_messages,
                        "error_text": err,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                self._record_config_run_outcome(status="failed", error=err, advance_watermark=None)
                return

            cards = parse_experience_cards_json(str(res.get("text") or ""), max_cards=max_cards)
            # Filter out duplicates against existing DB 项目经验
            fresh_cards = [c for c in cards if not _is_duplicate_experience(c["summary"], existing_summaries)]

            if not fresh_cards:
                note = f"已复盘 {scanned_sessions} 个来源（{scanned_messages} 条消息），未发现需要新增的重复外通用项目经验。"
                self.app.active_db.update_experience_run(
                    run_id,
                    {
                        "status": "completed",
                        "scanned_sessions": scanned_sessions,
                        "scanned_messages": scanned_messages,
                        "draft_items": [],
                        "saved_memory_ids": [],
                        "summary_note": note,
                        "watermark_to": latest_ts,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                self._record_config_run_outcome(status="completed", error="", advance_watermark=latest_ts if not selected_item_ids else None)
                if trigger_type == "schedule":
                    _notify_windows_toast("EDCA 定时经验总结完成", note)
                return

            if save_mode == "auto_save":
                saved_ids = self._persist_cards(fresh_cards, space_id=space_id, agent_type=agent_type)
                note = f"已复盘 {scanned_sessions} 个来源（{scanned_messages} 条消息），自动去重入库 {len(saved_ids)} 条「项目经验」。"
                self.app.active_db.update_experience_run(
                    run_id,
                    {
                        "status": "completed",
                        "scanned_sessions": scanned_sessions,
                        "scanned_messages": scanned_messages,
                        "draft_items": fresh_cards,
                        "saved_memory_ids": saved_ids,
                        "summary_note": note,
                        "watermark_to": latest_ts,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                self._record_config_run_outcome(status="completed", error="", advance_watermark=latest_ts if not selected_item_ids else None)
                _notify_windows_toast("EDCA 项目经验已沉淀", note)
            else:
                note = f"已从 {scanned_sessions} 个来源提炼出 {len(fresh_cards)} 条项目经验草稿，请勾选确认后入库。"
                self.app.active_db.update_experience_run(
                    run_id,
                    {
                        "status": "pending_review",
                        "scanned_sessions": scanned_sessions,
                        "scanned_messages": scanned_messages,
                        "draft_items": fresh_cards,
                        "summary_note": note,
                        "watermark_to": latest_ts,
                        "elapsed_ms": elapsed_ms,
                    },
                )
                self._record_config_run_outcome(status="pending_review", error="", advance_watermark=None)
                _notify_windows_toast("EDCA 经验草稿待确认", note)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self.app.active_db.update_experience_run(
                run_id,
                {"status": "failed", "error_text": err, "elapsed_ms": int((time.monotonic() - t0) * 1000)},
            )
            self._record_config_run_outcome(status="failed", error=err, advance_watermark=None)
        finally:
            with self._lock:
                self._running = False
                self._active_run_id = None

    def _record_config_run_outcome(
        self,
        *,
        status: str,
        error: str,
        advance_watermark: Optional[str],
    ) -> None:
        cur = self.get_config()
        patch: Dict[str, Any] = {
            "last_run_at": now_iso(),
            "last_status": status,
            "last_error": error,
            "run_count": int(cur.get("run_count") or 0) + 1,
        }
        if advance_watermark:
            patch["last_watermark"] = advance_watermark
        self.update_config(patch)

    def _persist_cards(
        self,
        cards: Sequence[Dict[str, Any]],
        *,
        space_id: str,
        agent_type: str,
    ) -> List[str]:
        existing = [m["summary"] for m in self.list_experience_memories(space_id=space_id, limit=80)]
        saved_ids: List[str] = []
        ts = now_iso()
        bge = self.app.bge_holder
        for card in cards:
            summary = str(card.get("summary") or "").strip()
            if not summary:
                summary = format_experience_summary(card)
            summary, _ = redact_sensitive_text(summary)
            if len(summary) < 10 or _is_duplicate_experience(summary, existing):
                continue
            existing.append(summary)
            vec, v_model = None, None
            adapter = bge.adapter if bge.status == "ready" else None
            if adapter is not None:
                try:
                    vecs, _ = adapter.encode_memories([summary])
                    vec, v_model = vecs[0], adapter.model_path
                except Exception:
                    vec, v_model = None, None
            kws = sanitize_semantic_tags(card.get("keywords") or [], max_count=8, max_len=36, drop_noise=True)
            ents = sanitize_semantic_tags(card.get("entities") or [], max_count=12, max_len=48, drop_noise=True)
            imp = card.get("importance")
            try:
                imp_val = max(0.3, min(1.0, float(imp))) if imp is not None else 0.85
            except Exception:
                imp_val = 0.85
            src_hint = str(card.get("source_hint") or "").strip()
            quote = f"{summary}（复盘来源：{src_hint}）" if src_hint else summary
            tkey = "exp_" + hashlib.sha256(f"{space_id}\0{summary}".encode("utf-8")).hexdigest()[:24]
            mem = self.app.active_db.create_memory(
                space_id=space_id or "personal",
                summary=summary[:260],
                verbatim_quote=quote,
                source_agent=f"experience_{agent_type}",
                speaker="user",
                kind="rule",
                modality="current",
                source_message_id=None,
                keywords=kws,
                recorded_at=ts,
                effective_at=ts,
                status="active",
                vector=vec,
                vector_model=v_model,
                category="项目经验",
                importance=imp_val,
                confidence=0.9,
                entities=ents,
                curation_status="llm_curated",
                turn_key=tkey,
                session_id=f"exp_{ts[:10]}",
            )
            if mem and mem.get("memory_id"):
                saved_ids.append(str(mem["memory_id"]))
        return saved_ids

    def apply_run_drafts(
        self,
        run_id: str,
        *,
        items: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        run = self.app.active_db.get_experience_run(run_id)
        if not run:
            return {"ok": False, "error": "找不到对应的复盘记录"}
        chosen = items if isinstance(items, list) else [c for c in (run.get("draft_items") or []) if c.get("selected", True)]
        if not chosen:
            updated = self.app.active_db.update_experience_run(
                run_id,
                {"status": "discarded", "summary_note": "已放弃本次草稿，未写入记忆库。"},
            )
            return {"ok": True, "saved_count": 0, "saved_memory_ids": [], "run": updated}

        saved_ids = self._persist_cards(
            chosen,
            space_id=run.get("space_id") or "personal",
            agent_type=run.get("agent_type") or "codex",
        )
        note = f"已确认入库 {len(saved_ids)} 条「项目经验」记忆。"
        updated = self.app.active_db.update_experience_run(
            run_id,
            {
                "status": "completed",
                "saved_memory_ids": saved_ids,
                "summary_note": note,
            },
        )
        wm = str(run.get("watermark_to") or "")
        if wm:
            self.update_config({"last_watermark": wm, "last_status": "completed"})
        return {"ok": True, "saved_count": len(saved_ids), "saved_memory_ids": saved_ids, "run": updated}

    def discard_run_drafts(self, run_id: str) -> Dict[str, Any]:
        run = self.app.active_db.get_experience_run(run_id)
        if not run:
            return {"ok": False, "error": "找不到对应的复盘记录"}
        updated = self.app.active_db.update_experience_run(
            run_id,
            {"status": "discarded", "summary_note": "已忽略本次复盘草稿。"},
        )
        return {"ok": True, "run": updated}

    # ------------------------------------------------------------------
    # Independent Background Scheduler
    # ------------------------------------------------------------------

    def tick_scheduler(self, now_dt: Optional[datetime] = None, sync: bool = False) -> bool:
        """Check if the scheduled experience distillation is due and trigger it once."""
        cfg = self.get_config()
        if not cfg.get("schedule_enabled"):
            return False
        nxt_dt = _parse_iso_safe(str(cfg.get("next_run_at") or ""))
        cur_dt = (now_dt or _now_dt()).astimezone(LOCAL_TZ)
        if nxt_dt is None:
            self.update_config({
                "next_run_at": compute_next_experience_run_at(
                    cfg["schedule_type"], cfg["daily_time"], cfg["interval_hours"], now_dt=cur_dt
                )
            })
            return False
        if cur_dt < nxt_dt:
            return False

        # Advance next_run_at immediately to prevent duplicate firing
        new_next = compute_next_experience_run_at(
            cfg["schedule_type"], cfg["daily_time"], cfg["interval_hours"], now_dt=cur_dt
        )
        self.app.main_db.update_settings({"experience_config": {**cfg, "next_run_at": new_next}})
        res = self.start_run(trigger_type="schedule", sync=sync)
        return bool(res.get("ok"))

    def _scheduler_loop(self) -> None:
        while not self._sched_stop.wait(timeout=20.0):
            try:
                self.tick_scheduler(sync=False)
            except Exception:
                pass
