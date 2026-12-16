"""Read-only Local History & Past Memory Importer for Connected Agents."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .adapters.registry import get_agent_spec
from .db import now_iso
from .curation_contract import REFUSAL, sanitize
from .privacy import is_curation_exchange, redact_sensitive_text
from .retrieval_service import RetrievalAndMemoryService, classify_auto_memory_candidate

MAX_FILE_BYTES = 12 * 1024 * 1024  # 12 MB safety cap per file
MAX_TEXT_LEN = 1200

_XML_WRAPPER_RE = re.compile(
    r"<(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|EPHEMERAL_MESSAGE|system-reminder)[^>]*>.*?</(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|EPHEMERAL_MESSAGE|system-reminder)>",
    re.DOTALL | re.IGNORECASE,
)
_USER_REQ_TAG_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_MULTI_SPACE_RE = re.compile(r"\s+")


def _expand(pattern: str) -> str:
    return os.path.expandvars(os.path.expanduser(pattern))


# Default read-only local history/memory search patterns per agent_type
AGENT_HISTORY_PATTERNS: Dict[str, List[str]] = {
    "antigravity": [
        "~/.gemini/antigravity/knowledge/**/*.md",
        "~/.gemini/antigravity/memories/**/*.md",
        "~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl",
    ],
    "gemini_cli": [
        "~/.gemini/GEMINI.md",
        "~/.gemini/tmp/*/chats/*.json",
        "~/.gemini/history/**/*.json",
        "~/.gemini/history/**/*.jsonl",
    ],
    "codex_cli": [
        "~/.codex/AGENTS.md",
        "~/.codex/history.jsonl",
        "~/.codex/sessions/**/*.jsonl",
    ],
    "codex_desktop": [
        "%APPDATA%/Codex/history.jsonl",
        "%APPDATA%/Codex/sessions/**/*.jsonl",
        "~/.codex/history.jsonl",
        "~/.codex/sessions/**/*.jsonl",
    ],
    "claude_code": [
        "~/.claude/CLAUDE.md",
        "~/.claude/history.jsonl",
        "~/.claude/projects/**/*.jsonl",
    ],
    "claude_desktop": [
        "%APPDATA%/Claude/**/*.json",
    ],
    "deepseek_harness": [
        "~/.deepseek/**/*.jsonl",
        "~/.deepseek/**/*.json",
        "~/.deepseek/**/*.md",
        "%APPDATA%/DeepSeek/**/*.jsonl",
        "%APPDATA%/DeepSeek/**/*.json",
    ],
    "workbuddy": [
        "~/.workbuddy/**/*.jsonl",
        "~/.workbuddy/**/*.json",
        "~/.workbuddy/**/*.md",
        "%APPDATA%/WorkBuddy/**/*.jsonl",
        "%APPDATA%/WorkBuddy/**/*.json",
    ],
    "cursor": [
        "~/.cursor/**/*.md",
        "~/.cursor/chats/**/*.json",
        "%APPDATA%/Cursor/User/workspaceStorage/*/chatSessions/*.json",
    ],
    "vscode_copilot": [
        "%APPDATA%/Code/User/workspaceStorage/*/chatSessions/*.json",
    ],
    "openclaw": [
        "~/.openclaw/**/*.jsonl",
        "~/.openclaw/**/*.json",
        "~/.openclaw/**/*.md",
    ],
    "chatgpt_web": [
        "~/Downloads/conversations.json",
        "~/Desktop/conversations.json",
    ],
    "chatgpt_work": [
        "~/Downloads/conversations.json",
        "~/.codex/sessions/**/*.jsonl",
    ],
}

_EXPLICIT_MEMORY_FILE_HINTS = (
    "gemini.md",
    "claude.md",
    "agents.md",
    "memory.md",
    "memories",
    "knowledge",
)


def _is_explicit_memory_path(path: Path) -> bool:
    low = str(path).replace("\\", "/").lower()
    return any(h in low for h in _EXPLICIT_MEMORY_FILE_HINTS)


def _epoch_or_str_to_iso(val: Any, fallback_mtime: float) -> str:
    if isinstance(val, (int, float)) and val > 1_000_000_000:
        ts = val / 1000.0 if val > 1_000_000_000_000 else float(val)
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    if isinstance(val, str) and len(val) >= 10 and val[0:4].isdigit():
        return val
    return datetime.fromtimestamp(fallback_mtime, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("type", "")
                if t in ("tool_use", "tool_result", "thinking", "thought", "image", "image_url"):
                    continue
                for k in ("text", "content", "value", "message"):
                    if isinstance(item.get(k), str) and item[k].strip():
                        parts.append(item[k])
                        break
        return "\n".join(parts)
    if isinstance(content, dict):
        for k in ("text", "content", "message", "parts"):
            if k in content:
                return _extract_text_from_content(content[k])
    return ""


_USER_REQ_INNER_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)


def _clean_text(raw: str) -> str:
    if not raw:
        return ""
    m = _USER_REQ_INNER_RE.search(raw)
    s = m.group(1) if m else raw
    s = _XML_WRAPPER_RE.sub(" ", s)
    s = _USER_REQ_TAG_RE.sub("", s)
    s = _CODE_FENCE_RE.sub(" [代码片段] ", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return s


def _private_record(record: Any) -> bool:
    return isinstance(record, dict) and any(record.get(k) for k in (
        "private", "private_mode", "is_private", "is_temporary", "excluded", "deleted_at",
        "tombstoned_no_regen", "do_not_save"))


def _normalize_role(raw_role: Any) -> Optional[str]:
    if not isinstance(raw_role, str):
        return None
    r = raw_role.strip().lower()
    if r in ("user", "human", "user_message", "prompt"):
        return "user"
    if r in ("assistant", "model", "ai", "bot"):
        return "assistant"
    return None


def _make_record(
    agent_type: str,
    source_file: Path,
    session_hint: str,
    role: str,
    text: str,
    recorded_at: str,
    is_explicit_memory: bool = False,
    source_line_no: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    if is_curation_exchange(text):
        return None
    cleaned = sanitize(_clean_text(text))
    if not cleaned:
        return None
    # Skip slash commands and pure boilerplate
    if cleaned.startswith("/") and len(cleaned) < 40:
        return None
    redacted, _ = redact_sensitive_text(cleaned[:MAX_TEXT_LEN].rstrip() + "…" if len(cleaned) > MAX_TEXT_LEN else cleaned)
    h = hashlib.sha1(f"{agent_type}|{session_hint}|{role}|{redacted}".encode("utf-8")).hexdigest()[:16]
    cand = classify_auto_memory_candidate(redacted, role)
    will_extract = bool(cand.get("extract")) or (is_explicit_memory and role == "user")
    return {
        "turn_key": f"hist_{agent_type}_{h}",
        "session_id": f"hist_{agent_type}_{hashlib.sha1(session_hint.encode('utf-8')).hexdigest()[:10]}",
        "session_title": f"{agent_type} 历史导入 · {source_file.name}",
        "source_file": str(source_file),
        "source_line_no": source_line_no,
        "source_name": source_file.name,
        "role": role,
        "text": redacted,
        "_archive_text": cleaned,
        "recorded_at": recorded_at,
        "is_explicit_memory": is_explicit_memory,
        "will_extract_memory": will_extract,
        "extract_kind": cand.get("kind", "fact") if will_extract else None,
    }


def _parse_jsonl(path: Path, agent_type: str, max_items: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    mtime = path.stat().st_mtime
    session_hint = str(path.resolve())
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for line_no, line in enumerate(f, start=1):
                if len(out) >= max_items:
                    break
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict) or obj.get("isMeta"):
                    continue
                if any(_private_record(obj.get(k)) for k in ("message", "payload")) or _private_record(obj):
                    return []

                role: Optional[str] = None
                text = ""
                ts = obj.get("timestamp") or obj.get("created_at") or obj.get("recorded_at") or obj.get("time")

                # Antigravity transcript.jsonl (type == USER_INPUT)
                if obj.get("type") == "USER_INPUT" and isinstance(obj.get("content"), str):
                    role = "user"
                    text = obj["content"]
                # Codex sessions JSONL
                elif obj.get("type") == "response_item" and isinstance(obj.get("payload"), dict):
                    pl = obj["payload"]
                    role = _normalize_role(pl.get("role"))
                    text = _extract_text_from_content(pl.get("content"))
                elif obj.get("type") == "event_msg" and isinstance(obj.get("payload"), dict):
                    pl = obj["payload"]
                    if pl.get("type") == "user_message":
                        role = "user"
                        text = _extract_text_from_content(pl.get("message"))
                # Claude Code projects JSONL
                elif obj.get("type") in ("user", "assistant") and isinstance(obj.get("message"), dict):
                    msg = obj["message"]
                    role = _normalize_role(msg.get("role") or obj.get("type"))
                    text = _extract_text_from_content(msg.get("content"))
                # Antigravity / generic JSONL
                elif "role" in obj:
                    role = _normalize_role(obj.get("role"))
                    text = _extract_text_from_content(obj.get("content") or obj.get("text") or obj.get("message") or obj.get("parts"))
                elif "display" in obj and isinstance(obj.get("display"), str):
                    # Claude history.jsonl format
                    role = "user"
                    text = obj["display"]
                elif "prompt" in obj and isinstance(obj.get("prompt"), str):
                    role = "user"
                    text = obj["prompt"]
                elif "text" in obj and isinstance(obj.get("text"), str):
                    role = _normalize_role(obj.get("speaker") or obj.get("actor") or "user")
                    text = obj["text"]

                if role and text:
                    rec = _make_record(agent_type, path, session_hint, role, text, _epoch_or_str_to_iso(ts, mtime), source_line_no=line_no)
                    if rec:
                        out.append(rec)
    except Exception:
        return out
    return out


def _parse_json(path: Path, agent_type: str, max_items: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    mtime = path.stat().st_mtime
    session_hint = str(path.resolve())
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return out

    if _private_record(data):
        return []
    # 1. ChatGPT conversations.json (list of conversation objects with "mapping")
    if isinstance(data, list) and data and isinstance(data[0], dict) and "mapping" in data[0]:
        for conv in data:
            if len(out) >= max_items:
                break
            if not isinstance(conv, dict) or _private_record(conv):
                continue
            cid = str(conv.get("id") or conv.get("title") or session_hint)
            mapping = conv.get("mapping") or {}
            nodes = []
            for node in mapping.values():
                msg = (node or {}).get("message")
                if not isinstance(msg, dict) or _private_record(msg):
                    continue
                ct = msg.get("create_time") or 0
                nodes.append((ct, msg))
            nodes.sort(key=lambda x: x[0] or 0)
            for ct, msg in nodes:
                if len(out) >= max_items:
                    break
                role = _normalize_role((msg.get("author") or {}).get("role"))
                text = _extract_text_from_content(msg.get("content"))
                if role and text:
                    rec = _make_record(agent_type, path, f"{session_hint}#{cid}", role, text, _epoch_or_str_to_iso(ct, mtime))
                    if rec:
                        out.append(rec)
        return out

    # 2. VS Code Copilot chatSessions/*.json ({requests: [...]})
    if isinstance(data, dict) and isinstance(data.get("requests"), list):
        for req in data["requests"]:
            if len(out) >= max_items:
                break
            if not isinstance(req, dict) or _private_record(req):
                continue
            utext = _extract_text_from_content(req.get("message"))
            ts = req.get("timestamp")
            if utext:
                rec = _make_record(agent_type, path, session_hint, "user", utext, _epoch_or_str_to_iso(ts, mtime))
                if rec:
                    out.append(rec)
        return out

    # 3. EDCA export snapshot or generic {messages/turns/history/memories: [...]}
    if isinstance(data, dict):
        if isinstance(data.get("memories"), list):
            for m in data["memories"]:
                if len(out) >= max_items:
                    break
                if not isinstance(m, dict) or _private_record(m):
                    continue
                txt = str(m.get("verbatim_quote") or m.get("summary") or "")
                ts = m.get("recorded_at") or m.get("effective_at")
                rec = _make_record(agent_type, path, session_hint, "user", txt, _epoch_or_str_to_iso(ts, mtime), is_explicit_memory=True)
                if rec:
                    out.append(rec)
        for key in ("messages", "turns", "history", "items", "conversations"):
            arr = data.get(key)
            if isinstance(arr, list):
                for item in arr:
                    if len(out) >= max_items:
                        break
                    if not isinstance(item, dict) or _private_record(item):
                        continue
                    role = _normalize_role(item.get("role") or item.get("type") or item.get("speaker") or "user")
                    txt = _extract_text_from_content(item.get("content") or item.get("text") or item.get("message"))
                    ts = item.get("timestamp") or item.get("recorded_at") or item.get("created_at")
                    if role and txt:
                        rec = _make_record(agent_type, path, session_hint, role, txt, _epoch_or_str_to_iso(ts, mtime))
                        if rec:
                            out.append(rec)
        return out

    # 4. Generic JSON list of turns
    if isinstance(data, list):
        for item in data:
            if len(out) >= max_items:
                break
            if not isinstance(item, dict) or _private_record(item):
                continue
            role = _normalize_role(item.get("role") or item.get("type") or item.get("speaker") or "user")
            txt = _extract_text_from_content(item.get("content") or item.get("text") or item.get("message"))
            ts = item.get("timestamp") or item.get("recorded_at") or item.get("created_at")
            if role and txt:
                rec = _make_record(agent_type, path, session_hint, role, txt, _epoch_or_str_to_iso(ts, mtime))
                if rec:
                    out.append(rec)
    return out


def _parse_markdown_or_text(path: Path, agent_type: str, max_items: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    mtime = path.stat().st_mtime
    iso_ts = _epoch_or_str_to_iso(None, mtime)
    session_hint = str(path.resolve())
    explicit_mem = _is_explicit_memory_path(path)
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return out

    if is_curation_exchange(raw) or REFUSAL.search(raw):
        return []
    # Strip YAML frontmatter and fenced code blocks
    raw = re.sub(r"^---\s*\n[\s\S]*?\n---\s*\n", "", raw)
    raw = _CODE_FENCE_RE.sub("", raw)
    for line in raw.splitlines():
        if len(out) >= max_items:
            break
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("<!--") or s.startswith("|"):
            continue
        s = re.sub(r"^[-*•\d.]+\s+", "", s).strip()
        if len(s) < 10:
            continue
        rec = _make_record(agent_type, path, session_hint, "user", s, iso_ts, is_explicit_memory=explicit_mem)
        if rec:
            out.append(rec)
    return out


def discover_history_files(
    agent_type: str,
    custom_path: Optional[str] = None,
    max_files: int = 30,
    exclude_roots: Iterable[Path] = (),
) -> Tuple[List[str], List[Path]]:
    """Return (checked_patterns, matched_files_sorted_newest_first)."""
    checked: List[str] = []
    found: Dict[str, Path] = {}
    excluded_resolved = [str(p.resolve()).lower() for p in exclude_roots if p]

    def _accept(p: Path) -> bool:
        try:
            if not p.is_file():
                return False
            if p.suffix.lower() not in (".jsonl", ".json", ".md", ".txt"):
                return False
            sz = p.stat().st_size
            if sz <= 0 or sz > MAX_FILE_BYTES:
                return False
            rp = str(p.resolve()).lower()
            for ex in excluded_resolved:
                if rp.startswith(ex):
                    return False
            # Skip obvious config/package files
            if p.name.lower() in ("package.json", "package-lock.json", "tsconfig.json", "settings.json", "mcp_config.json", "mcp.json", "config.json"):
                return False
            return True
        except Exception:
            return False

    if custom_path and custom_path.strip():
        cp = Path(_expand(custom_path.strip()))
        checked.append(str(cp))
        if cp.is_file() and _accept(cp):
            found[str(cp.resolve())] = cp.resolve()
        elif cp.is_dir():
            for ext in ("*.jsonl", "*.json", "*.md", "*.txt"):
                for hit in cp.rglob(ext):
                    if _accept(hit):
                        found[str(hit.resolve())] = hit.resolve()
                        if len(found) >= max_files * 3:
                            break
    else:
        patterns = AGENT_HISTORY_PATTERNS.get(agent_type, [])
        for pat in patterns:
            exp = _expand(pat)
            checked.append(exp)
            for hit_str in glob.glob(exp, recursive=True):
                p = Path(hit_str)
                if _accept(p):
                    found[str(p.resolve())] = p.resolve()

    files = sorted(found.values(), key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]
    return checked, files


def generate_history_sync_prompt(agent_type: str, space_id: str = "personal") -> str:
    spec = get_agent_spec(agent_type) or {"display_name": agent_type}
    return (
        f"请帮我将你在 **{spec['display_name']}** 中记住的、关于我的长期偏好、项目约定、重要决定与过往事实，同步写入本机长期记忆库 **EDCA**（空间：`{space_id}`）：\n\n"
        f"1. 请只整理真实确定、值得跨会话保留的条目（每条一句话，写清主体、结论与时间/上下文），**不要**包含寒暄、敏感密钥/密码、或未经证实的猜测。\n"
        f"2. 对每条重要记忆调用本地 MCP 工具 `edca_save_memory`（参数 `space_id=\"{space_id}\"`，`text=\"...\"`）。\n"
        f"3. 写入完成后，向我列出本次同步的记忆条数与摘要清单。"
    )


def scan_agent_history(
    agent_type: str,
    custom_path: Optional[str] = None,
    max_files: int = 25,
    max_turns: int = 200,
    exclude_roots: Iterable[Path] = (),
) -> Dict[str, Any]:
    """Read-only scan of an agent's local past history/memory files."""
    t0 = time.perf_counter()
    checked, files = discover_history_files(agent_type, custom_path=custom_path, max_files=max_files, exclude_roots=exclude_roots)
    records: List[Dict[str, Any]] = []
    seen_keys = set()
    per_file_cap = max(20, max_turns // max(1, min(len(files), 8)))

    for p in files:
        if len(records) >= max_turns:
            break
        rem = min(per_file_cap, max_turns - len(records))
        suf = p.suffix.lower()
        if suf == ".jsonl":
            parsed = _parse_jsonl(p, agent_type, rem)
        elif suf == ".json":
            parsed = _parse_json(p, agent_type, rem)
        else:
            parsed = _parse_markdown_or_text(p, agent_type, rem)
        blocked = {r["session_id"] for r in parsed if r["role"] == "user" and REFUSAL.search(r["_archive_text"])}
        for rec in parsed:
            if rec["session_id"] not in blocked and rec["turn_key"] not in seen_keys:
                seen_keys.add(rec["turn_key"])
                records.append(rec)

    extractable = [r for r in records if r["will_extract_memory"]]
    # Prioritize extractable items in preview sample
    preview = (extractable[:12] + [r for r in records if not r["will_extract_memory"]][:4])[:15]
    return {
        "agent_type": agent_type,
        "checked_paths": checked,
        "matched_files": [str(p) for p in files],
        "file_count": len(files),
        "total_turns_found": len(records),
        "extractable_memories_estimate": len(extractable),
        "sample_items": [{k: v for k, v in r.items() if not k.startswith("_")} for r in preview],
        "sync_prompt": generate_history_sync_prompt(agent_type),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "_records": records,
    }


def import_agent_history(
    service: RetrievalAndMemoryService,
    connection_id: str,
    agent_type: str,
    space_id: str = "personal",
    custom_path: Optional[str] = None,
    max_files: int = 25,
    max_turns: int = 200,
    only_extractable: bool = True,
    exclude_roots: Iterable[Path] = (),
    archive_only: bool = False,
) -> Dict[str, Any]:
    """Scan and idempotently import an agent's past history into EDCA Desktop."""
    t0 = time.perf_counter()
    scan = scan_agent_history(
        agent_type,
        custom_path=custom_path,
        max_files=max_files,
        max_turns=max_turns,
        exclude_roots=exclude_roots,
    )
    records: List[Dict[str, Any]] = scan.pop("_records", [])
    if archive_only:
        records = [{**r, "text": r["_archive_text"]} for r in records]
    elif only_extractable:
        records = [r for r in records if r["will_extract_memory"]]

    # Ensure connection exists & authorizes target space when triggered by user from desktop UI
    conn = service.db.get_connection(connection_id)
    if conn is None:
        spec = get_agent_spec(agent_type) or {"display_name": agent_type}
        service.db.upsert_connection(
            connection_id=connection_id,
            agent_type=agent_type,
            display_name=spec.get("display_name", agent_type),
            status="connected",
            authorized=True,
            allowed_spaces=[space_id],
        )
    elif space_id not in conn["allowed_spaces"]:
        service.db.upsert_connection(
            connection_id=connection_id,
            agent_type=conn["agent_type"],
            display_name=conn["display_name"],
            client_version=conn.get("client_version", "unknown"),
            status="connected",
            authorized=True,
            allowed_spaces=[*conn["allowed_spaces"], space_id],
            perms=conn.get("perms"),
            capabilities=conn.get("capabilities"),
            config_backup_path=conn.get("config_backup_path"),
        )

    imported_turns = 0
    created_memories = 0
    skipped_existing = 0
    blocked_count = 0
    created_memory_ids: List[str] = []

    for rec in records:
        res = service.ingest_turn_event(
            connection_id=connection_id,
            agent_type=agent_type,
            session_id=rec["session_id"],
            space_id=space_id,
            turn_key=rec["turn_key"],
            role=rec["role"],
            text=rec["text"],
            msg_version=1,
            source_channel="history_import",
            recorded_at=rec["recorded_at"],
            force_extract=bool(rec.get("is_explicit_memory")),
            archive_only=archive_only,
            source_file_path=rec.get("source_file"),
            source_line_no=rec.get("source_line_no"),
        )
        if not res.get("accepted"):
            blocked_count += 1
            continue
        if res.get("duplicate"):
            skipped_existing += 1
        else:
            imported_turns += 1
            if res.get("memory_created"):
                created_memories += 1
                created_memory_ids.append(res["memory_created"])

    return {
        "ok": True,
        "agent_type": agent_type,
        "connection_id": connection_id,
        "space_id": space_id,
        "file_count": scan["file_count"],
        "matched_files": scan["matched_files"],
        "scanned_turns": scan["total_turns_found"],
        "imported_turns": imported_turns,
        "created_memories": created_memories,
        "created_memory_ids": created_memory_ids[:20],
        "skipped_existing": skipped_existing,
        "blocked_count": blocked_count,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
