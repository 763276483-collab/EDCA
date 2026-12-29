"""Multi-Agent Group Chat & Lead/Sub-Agent Orchestration Service for EDCA Desktop.

Supports pulling Codex, Antigravity (agy), and DeepSeek Harness (dsh) — including
binding a specific existing local chat session by session_id/conversation_id — into
a shared group chat with a designated Lead Agent and Sub-Agents, with full
workspace read/write code collaboration and EDCA long-term memory integration.
"""

from __future__ import annotations

import base64
import json
import math
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .db import new_id, now_iso
from .group_collaboration import (
    ANTIGRAVITY_DEFAULT_EFFORTS,
    CODEX_DEFAULT_EFFORTS,
    EFFORT_LABELS_ZH,
    assess_task_difficulty,
    classify_agent_error,
    compute_blocking_wakeup_time,
    evaluate_quota_recovery,
    evaluate_window_budget_with_quota,
    infer_row_pool,
    infer_row_window_key,
    init_budget_state,
    matching_window_budgets_for_call,
    normalize_budget_spec,
    normalize_effort_mode,
    normalize_effort_value,
    extract_model_embedded_effort,
    parse_agy_help_effort_capability,
    parse_member_model_and_effort,
    parse_remaining_pct,
    parse_reset_text_datetime,
    resolve_agent_quota_pool,
    resolve_reasoning_effort,
    validate_and_normalize_budget_spec,
)
from .privacy import AGENT_DATA_BOUNDARY_NOTICE, sanitize_for_agent_boundary
from .semantic import CURATION_STATUS_LABELS
from .voice.agent_runner import (
    _codex_turn,
    extract_session_and_text_from_jsonl,
    kill_process_tree,
    probe_agents as probe_local_agents,
)

TZ8 = timezone(timedelta(hours=8))

_GROUP_AGENT_CONN_TYPES: Dict[str, Tuple[str, ...]] = {
    "codex": ("codex_cli", "codex_desktop", "codex"),
    "antigravity": ("antigravity",),
    "dsh": ("deepseek_harness", "dsh"),
}
_MEMORY_BLOCK_MARKERS = ("<edca_memory_candidates>", "【EDCA 长期记忆参考】")
_GROUP_MEM_INNER_MAX_CHARS = 680


def _sanitize_memory_inline(text: str) -> str:
    safe = sanitize_for_agent_boundary(text or "")
    safe = re.sub(r"</?\s*edca_memory_candidates\s*>", "＜edca_memory_candidates＞", safe, flags=re.IGNORECASE)
    return safe


def _is_valid_non_excluded_space(db: Any, space_id: str) -> bool:
    sid = (space_id or "").strip()
    if not sid or sid == "all":
        return False
    sp_map = {str(s["space_id"]): bool(s.get("excluded")) for s in db.list_spaces()}
    return sid in sp_map and not sp_map[sid]


def _resolve_member_connection(
    db: Any,
    member: Optional[Dict[str, Any]],
    space_id: str,
    *,
    need_read: bool = False,
    need_auto_inject: bool = False,
    need_save_role: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Find an authorized connection matching the group member for the exact group space.

    Never widens to 'personal' or other spaces. Returns (conn_or_None, reason).
    """
    if not _is_valid_non_excluded_space(db, space_id):
        return (None, "invalid_or_excluded_space")
    if not member:
        return (None, "missing_member")

    explicit_cid = str(member.get("connection_id") or "").strip()
    if explicit_cid:
        c = db.get_connection(explicit_cid)
        candidates = [c] if c else []
    else:
        allowed_types = _GROUP_AGENT_CONN_TYPES.get(str(member.get("agent_type") or "").strip().lower(), ())
        if not allowed_types:
            return (None, "unsupported_agent_type")
        all_conns = db.list_connections()
        candidates = [c for c in all_conns if c.get("agent_type") in allowed_types]

    if not candidates:
        return (None, "no_matching_connection")

    # Sort by preferred agent_type order, then deterministic connection_id
    type_order = _GROUP_AGENT_CONN_TYPES.get(str(member.get("agent_type") or "").strip().lower(), ())
    candidates.sort(key=lambda c: (type_order.index(c["agent_type"]) if c.get("agent_type") in type_order else 99, str(c.get("connection_id") or "")))

    last_reason = "unauthorized_or_paused"
    for c in candidates:
        if not c.get("authorized") or c.get("status") in ("paused", "disconnected"):
            last_reason = "unauthorized_or_paused"
            continue
        if space_id not in (c.get("allowed_spaces") or []):
            last_reason = "space_not_authorized_for_connection"
            continue
        perms = c.get("perms") or {}
        if need_read and not perms.get("allow_read", True):
            last_reason = "allow_read_disabled"
            continue
        if need_auto_inject and not perms.get("auto_inject", True):
            last_reason = "auto_inject_disabled"
            continue
        if need_save_role == "user" and not perms.get("save_user", True):
            last_reason = "save_user_disabled"
            continue
        if need_save_role == "assistant" and not perms.get("save_assistant", True):
            last_reason = "save_assistant_disabled"
            continue
        return (c, "ok")
    return (None, last_reason)

SUPPORTED_GROUP_AGENTS: Dict[str, Dict[str, str]] = {
    "codex": {
        "agent_type": "codex",
        "display_name": "Codex",
        "cli_label": "Codex CLI / Desktop",
        "session_flag": "resume <session_id>",
    },
    "antigravity": {
        "agent_type": "antigravity",
        "display_name": "Antigravity",
        "cli_label": "Antigravity (agy)",
        "session_flag": "--conversation <conversation_id>",
    },
    "dsh": {
        "agent_type": "dsh",
        "display_name": "DeepSeek Harness",
        "cli_label": "DeepSeek Harness (dsh)",
        "session_flag": "--session-id <session_id>",
    },
}

_UUID_RE = re.compile(r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}")
_DISPATCH_FENCE_RE = re.compile(r"```(?:edca_dispatch|json)\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)


def _expand_user_pattern(pattern: str) -> List[Path]:
    expanded = os.path.expandvars(os.path.expanduser(pattern))
    p = Path(expanded)
    if "*" not in expanded and "?" not in expanded:
        return [p] if p.exists() else []
    anchor = p.anchor
    rest = expanded[len(anchor):].lstrip("\\/") if anchor else expanded
    base = Path(anchor) if anchor else Path(".")
    try:
        return [x for x in base.glob(rest) if x.exists()]
    except Exception:
        return []


def _iso_from_mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=TZ8).isoformat(timespec="seconds")
    except Exception:
        return now_iso()


def _clean_snippet(text: str, limit: int = 88) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def _extract_codex_session_meta(path: Path) -> Optional[Dict[str, Any]]:
    sid = ""
    cwd = ""
    title = ""
    m = _UUID_RE.search(path.name)
    if m:
        sid = m.group(0)
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for idx, line in enumerate(f):
                if idx > 80:
                    break
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
                    payload = obj["payload"]
                    if not sid and isinstance(payload.get("id"), str):
                        sid = payload["id"].strip()
                    if not cwd and isinstance(payload.get("cwd"), str):
                        cwd = payload["cwd"].strip()
                if not sid:
                    for k in ("session_id", "thread_id"):
                        v = obj.get(k)
                        if isinstance(v, str) and v.strip():
                            sid = v.strip()
                            break
                if not title:
                    # Codex response_item or user message
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
                    role = str(payload.get("role") or obj.get("role") or "").lower()
                    if role == "user":
                        content = payload.get("content") or payload.get("text") or obj.get("text")
                        if isinstance(content, str) and content.strip():
                            title = _clean_snippet(content)
                        elif isinstance(content, list):
                            for part in content:
                                if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
                                    cand = part["text"].strip()
                                    if not cand.startswith("<environment_context>") and not cand.startswith("# AGENTS"):
                                        title = _clean_snippet(cand)
                                        break
                if sid and title and cwd:
                    break
    except Exception:
        return None
    if not sid:
        return None
    return {
        "agent_type": "codex",
        "session_id": sid,
        "title": title or path.stem,
        "cwd": cwd,
        "updated_at": _iso_from_mtime(path),
        "file_path": str(path),
    }


def _extract_antigravity_session_meta(path: Path) -> Optional[Dict[str, Any]]:
    # Expected: ~/.gemini/antigravity/brain/<conversation_id>/.system_generated/logs/transcript.jsonl
    parts = path.parts
    conv_id = ""
    for i, part in enumerate(parts):
        if part.lower() == "brain" and i + 1 < len(parts):
            conv_id = parts[i + 1]
            break
    if not conv_id:
        conv_id = path.parent.name
    title = ""
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for idx, line in enumerate(f):
                if idx > 80:
                    break
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                otype = str(obj.get("type") or "").upper()
                role = str(obj.get("role") or "").lower()
                if otype == "USER_INPUT" or role == "user":
                    text = obj.get("text") or obj.get("content") or obj.get("message") or ""
                    if isinstance(text, dict):
                        text = text.get("text") or ""
                    if isinstance(text, str) and text.strip():
                        title = _clean_snippet(text)
                        break
    except Exception:
        return None
    return {
        "agent_type": "antigravity",
        "session_id": conv_id,
        "title": title or f"Antigravity 会话 {conv_id[:8]}",
        "cwd": "",
        "updated_at": _iso_from_mtime(path),
        "file_path": str(path),
    }


def _extract_dsh_session_meta(path: Path) -> Optional[Dict[str, Any]]:
    sid = ""
    title = ""
    cwd = ""
    # DSH stores sessions under ~/.dsh/sessions/<workspace>/session-<uuid>/...
    for part in reversed(path.parts):
        if part.startswith("session-") and len(part) >= 16:
            sid = part
            break
    try:
        if path.suffix.lower() == ".json":
            raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                if not sid:
                    sid = str(raw.get("session_id") or raw.get("id") or path.stem).strip()
                cwd = str(raw.get("cwd") or raw.get("workspace") or "").strip()
                msgs = raw.get("messages") or raw.get("history") or []
                if isinstance(msgs, list):
                    for m in msgs[:20]:
                        if isinstance(m, dict) and str(m.get("role") or "").lower() == "user":
                            c = m.get("content") or m.get("text") or ""
                            if isinstance(c, str) and c.strip():
                                title = _clean_snippet(c)
                                break
        else:
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for idx, line in enumerate(f):
                    if idx > 60:
                        break
                    line = line.strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if not sid:
                        for k in ("session_id", "sessionId", "thread_id", "conversation_id", "id"):
                            v = obj.get(k)
                            if isinstance(v, str) and v.strip():
                                sid = v.strip()
                                break
                    if not cwd and isinstance(obj.get("cwd"), str):
                        cwd = obj["cwd"].strip()
                    if not title:
                        role = str(obj.get("role") or (obj.get("message") or {}).get("role") if isinstance(obj.get("message"), dict) else obj.get("role") or "").lower()
                        if role == "user":
                            msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                            c = msg_obj.get("content") or msg_obj.get("text") or ""
                            if isinstance(c, list):
                                for part_item in c:
                                    if isinstance(part_item, dict) and isinstance(part_item.get("text"), str) and part_item["text"].strip():
                                        c = part_item["text"]
                                        break
                            if isinstance(c, str) and c.strip():
                                title = _clean_snippet(c)
                    if sid and title:
                        break
            if not sid:
                sid = path.stem
    except Exception:
        return None
    if not sid:
        return None
    return {
        "agent_type": "dsh",
        "session_id": sid,
        "title": title or path.stem,
        "cwd": cwd,
        "updated_at": _iso_from_mtime(path),
        "file_path": str(path),
    }


def _count_local_agent_sessions(agent_type: str, cap: int = 25) -> int:
    """Fast filename-only session count for quota cards (avoids reading/parsing JSONL files)."""
    atype = (agent_type or "").strip().lower()
    home = Path.home()
    count = 0
    if atype == "antigravity":
        root = home / ".gemini" / "antigravity" / "brain"
        if root.is_dir():
            try:
                with os.scandir(str(root)) as it:
                    for entry in it:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        if os.path.isfile(os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")):
                            count += 1
                            if count >= cap:
                                return count
            except OSError:
                pass
        return count
    if atype == "codex":
        roots = [home / ".codex" / "sessions"]
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            roots.append(Path(appdata) / "Codex" / "sessions")
        for r in roots:
            if not r.is_dir():
                continue
            for _d, _subdirs, fnames in os.walk(str(r)):
                for fn in fnames:
                    if fn.endswith(".jsonl"):
                        count += 1
                        if count >= cap:
                            return count
        return count
    if atype == "dsh":
        roots = [home / ".dsh" / "sessions", home / ".deepseek"]
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            roots.append(Path(appdata) / "DeepSeek")
        for r in roots:
            if not r.is_dir():
                continue
            for _d, _subdirs, fnames in os.walk(str(r)):
                for fn in fnames:
                    if fn.endswith((".jsonl", ".json")):
                        count += 1
                        if count >= cap:
                            return count
        return count
    return 0


def discover_local_agent_sessions(agent_type: str, limit: int = 40) -> List[Dict[str, Any]]:
    """Read-only discovery of existing local chat sessions for codex / antigravity / dsh."""
    atype = (agent_type or "").strip().lower()
    patterns: List[str] = []
    extractor: Optional[Callable[[Path], Optional[Dict[str, Any]]]] = None
    if atype == "codex":
        patterns = [
            "~/.codex/sessions/**/*.jsonl",
            "%APPDATA%/Codex/sessions/**/*.jsonl",
        ]
        extractor = _extract_codex_session_meta
    elif atype == "antigravity":
        patterns = [
            "~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl",
        ]
        extractor = _extract_antigravity_session_meta
    elif atype == "dsh":
        patterns = [
            "~/.dsh/sessions/**/*.jsonl",
            "~/.dsh/sessions/**/*.json",
            "~/.deepseek/**/*.jsonl",
            "~/.deepseek/**/*.json",
            "%APPDATA%/DeepSeek/**/*.jsonl",
            "%APPDATA%/DeepSeek/**/*.json",
        ]
        extractor = _extract_dsh_session_meta
    else:
        return []

    seen_files: Dict[str, Path] = {}
    for pat in patterns:
        for p in _expand_user_pattern(pat):
            if p.is_file():
                seen_files[str(p.resolve()).lower()] = p

    # Sort by mtime descending before parsing so scanning stays fast
    files_sorted = sorted(
        seen_files.values(),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    results: List[Dict[str, Any]] = []
    seen_sids: set[str] = set()
    for p in files_sorted[: max(limit * 2, 80)]:
        item = extractor(p)
        if not item:
            continue
        sid = item["session_id"]
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        results.append(item)
        if len(results) >= limit:
            break
    return results


def _notify_windows_toast(title: str, body: str) -> None:
    """Show a non-blocking Windows bottom-right balloon notification without flashing a console."""
    if os.name != "nt" or os.environ.get("EDCA_DISABLE_TOAST") == "1" or "unittest" in sys.modules:
        return
    clean_title = (title or "EDCA 任务完成").replace("\r", " ").replace("\n", " ").strip()[:64]
    clean_body = (body or "群聊任务已结束，请查看结果。").replace("\r", " ").replace("\n", " ").strip()[:220]
    if not clean_body:
        clean_body = "群聊任务已结束，请查看结果。"

    def _worker() -> None:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            "$n.ShowBalloonTip(6000, $env:EDCA_TOAST_TITLE, $env:EDCA_TOAST_BODY, [System.Windows.Forms.ToolTipIcon]::Info); "
            "Start-Sleep -Milliseconds 6500; "
            "$n.Dispose()"
        )
        env = os.environ.copy()
        env["EDCA_TOAST_TITLE"] = clean_title
        env["EDCA_TOAST_BODY"] = clean_body
        try:
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_hidden_win_kwargs(),
            )
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True, name="edca-win-toast").start()


def _hidden_win_kwargs() -> Dict[str, Any]:
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": si,
    }


def _headless_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    env.setdefault("NO_COLOR", "1")
    env.setdefault("CI", "1")
    env.setdefault("TERM", "dumb")
    if extra:
        env.update(extra)
    return env


def _run_model_probe_cmd(argv: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_headless_env(),
            **_hidden_win_kwargs(),
        )
        out_b, err_b = proc.communicate(input=b"", timeout=timeout)
        return (
            int(proc.returncode or 0),
            (out_b or b"").decode("utf-8", errors="ignore").strip(),
            (err_b or b"").decode("utf-8", errors="ignore").strip(),
        )
    except subprocess.TimeoutExpired:
        if proc is not None:
            kill_process_tree(proc.pid)
        return (-1, "", "probe_timeout")
    except Exception as exc:
        if proc is not None:
            kill_process_tree(proc.pid)
        return (-2, "", f"{type(exc).__name__}: {exc}")


_CODEX_EFFORT_OPTIONS: List[Dict[str, str]] = [
    {"id": "", "label": "沿用默认推理强度"},
    {"id": "low", "label": "轻度 (low)"},
    {"id": "medium", "label": "中度 (medium)"},
    {"id": "high", "label": "深度 (high)"},
    {"id": "xhigh", "label": "极深 (xhigh)"},
    {"id": "max", "label": "极限 (max)"},
    {"id": "minimal", "label": "极轻 (minimal)"},
]


def _discover_codex_models(home_override: Optional[Path] = None) -> Dict[str, Any]:
    home = home_override or Path.home()
    codex_dir = home / ".codex"
    models_by_id: Dict[str, Dict[str, Any]] = {}
    default_model = ""
    default_effort = ""
    sources: List[str] = []

    def _add(mid: str, label: str = "", source: str = "", efforts: Optional[List[str]] = None) -> None:
        clean = (mid or "").strip()
        if not clean or len(clean) > 120 or " " in clean:
            return
        if clean not in models_by_id:
            models_by_id[clean] = {
                "id": clean,
                "label": (label or clean).strip(),
                "source": source,
                "efforts": list(efforts) if efforts else [],
            }
        else:
            if label and models_by_id[clean]["label"] == clean:
                models_by_id[clean]["label"] = label.strip()
            if efforts and not models_by_id[clean]["efforts"]:
                models_by_id[clean]["efforts"] = list(efforts)

    # 1. Read ~/.codex/config.toml for default model & reasoning effort
    cfg_path = codex_dir / "config.toml"
    if cfg_path.is_file():
        try:
            txt = cfg_path.read_text(encoding="utf-8", errors="ignore")
            m_mod = re.search(r'(?m)^\s*model\s*=\s*"([^"]+)"', txt)
            if m_mod:
                default_model = m_mod.group(1).strip()
                _add(default_model, f"{default_model}（当前默认）", "config.toml")
                sources.append("config.toml")
            m_eff = re.search(r'(?m)^\s*model_reasoning_effort\s*=\s*"([^"]+)"', txt)
            if m_eff:
                default_effort = m_eff.group(1).strip().lower()
        except Exception:
            pass

    # 2. Read ~/.codex/models_cache.json (and any *model*.json in ~/.codex)
    cache_candidates = [codex_dir / "models_cache.json"]
    if codex_dir.is_dir():
        for p in codex_dir.glob("*model*.json"):
            if p not in cache_candidates:
                cache_candidates.append(p)
    for cpath in cache_candidates:
        if not cpath.is_file():
            continue
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8", errors="ignore"))
            items = raw.get("models") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            if isinstance(items, list) and items:
                sources.append(cpath.name)
                for item in items:
                    if isinstance(item, str):
                        _add(item, item, cpath.name)
                    elif isinstance(item, dict):
                        slug = str(item.get("slug") or item.get("id") or item.get("model") or "").strip()
                        disp = str(item.get("display_name") or item.get("name") or slug).strip()
                        effs: List[str] = []
                        raw_effs = item.get("supported_reasoning_levels") or item.get("reasoning_efforts") or []
                        if isinstance(raw_effs, list):
                            for re_item in raw_effs:
                                if isinstance(re_item, str):
                                    effs.append(re_item.strip().lower())
                                elif isinstance(re_item, dict) and re_item.get("effort"):
                                    effs.append(str(re_item["effort"]).strip().lower())
                        if slug:
                            _add(slug, f"{disp} ({slug})" if disp != slug else slug, cpath.name, effs)
        except Exception:
            pass

    # 3. Scan newest 25 Codex session files for recently used model slugs
    sess_files = sorted(
        [p for p in _expand_user_pattern("~/.codex/sessions/**/*.jsonl") if p.is_file()] if home_override is None else (list((codex_dir / "sessions").glob("**/*.jsonl")) if (codex_dir / "sessions").is_dir() else []),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    found_in_sessions = False
    for sp in sess_files[:25]:
        try:
            with sp.open("r", encoding="utf-8", errors="ignore") as f:
                for idx, line in enumerate(f):
                    if idx > 40:
                        break
                    if '"model"' not in line:
                        continue
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
                    mval = payload.get("model") or obj.get("model")
                    if isinstance(mval, str) and mval.strip():
                        _add(mval.strip(), mval.strip(), "recent_sessions")
                        found_in_sessions = True
                        break
        except Exception:
            continue
    if found_in_sessions:
        sources.append("recent_sessions")

    return {
        "agent_type": "codex",
        "models": list(models_by_id.values()),
        "default_model": default_model,
        "default_effort": default_effort,
        "supports_reasoning_effort": True,
        "effort_options": _CODEX_EFFORT_OPTIONS,
        "sources": sorted(set(sources)),
    }


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _resolve_agy_exe(agent_info: Dict[str, Any]) -> str:
    def _pick(candidate: str) -> str:
        if not candidate:
            return ""
        p = Path(candidate)
        if p.suffix.lower() == ".ps1":
            alt = p.with_suffix(".cmd")
            if alt.exists():
                return str(alt)
        if p.exists():
            return str(p)
        return ""

    explicit = _pick(str(agent_info.get("path") or "").strip())
    if explicit:
        return explicit

    for name in (
        "agy.exe",
        "agy.cmd",
        "agy",
        "antigravity.exe",
        "antigravity.cmd",
        "antigravity",
    ):
        resolved = _pick(shutil.which(name) or "")
        if resolved:
            return resolved
    return ""


def _quick_resolve_agent_info(agent_type: str) -> Dict[str, Any]:
    """Fast executable-only lookup equivalent to probe_local_agents without spawning version/help CLIs."""
    atype = (agent_type or "").strip().lower()
    cmd = ""
    if atype == "codex":
        cmd = shutil.which("codex.cmd") or shutil.which("codex.exe") or shutil.which("codex") or ""
        if cmd and cmd.lower().endswith(".ps1"):
            alt = Path(cmd).with_suffix(".cmd")
            if alt.exists():
                cmd = str(alt)
    elif atype == "antigravity":
        cmd = _resolve_agy_exe({})
    elif atype == "dsh":
        cmd = shutil.which("dsh.cmd") or ""
        if not cmd:
            fallback = Path.home() / ".ai-manager" / "bin" / "dsh.cmd"
            if fallback.exists():
                cmd = str(fallback)
    else:
        return {"agent_type": atype, "installed": False, "path": ""}

    exists = bool(cmd and Path(cmd).exists())
    return {
        "agent_type": atype,
        "installed": exists,
        "path": cmd if exists else "",
    }


def _parse_agy_models_output(raw_text: str) -> List[Dict[str, Any]]:
    cleaned_all = _ANSI_RE.sub("", raw_text or "").strip()
    if not cleaned_all:
        return []
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()

    def _push(mid: str, label: str = "") -> None:
        m = (mid or "").strip().strip("`,'\"()[]")
        if not m or len(m) < 3 or len(m) > 120 or " " in m:
            return
        if m.lower() in ("id", "name", "model", "models", "provider", "status", "available", "default", "none"):
            return
        if m not in seen:
            seen.add(m)
            out.append({"id": m, "label": (label or m).strip(), "source": "agy models", "efforts": []})

    if cleaned_all.startswith(("[", "{")):
        try:
            parsed = json.loads(cleaned_all)
            items = parsed.get("models") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str):
                        _push(item, item)
                    elif isinstance(item, dict):
                        mid = str(item.get("id") or item.get("model") or item.get("slug") or item.get("name") or "").strip()
                        disp = str(item.get("display_name") or item.get("displayName") or item.get("name") or mid).strip()
                        if mid:
                            _push(mid, f"{disp} ({mid})" if disp != mid else mid)
                if out:
                    return out
        except ValueError:
            pass

    for raw_line in cleaned_all.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if re.fullmatch(r"[-=_─━│┃┌┐└┘┼┬┴├┤\s]+", s):
            continue
        s_body = re.sub(r"^(?:[-*•▪▸]+|\d+[.)])\s+", "", s).strip()
        if not s_body:
            continue
        low = s_body.lower()
        if low.startswith(("available models", "models:", "usage:", "id ", "id\t", "name ", "name\t", "model id")):
            continue
        tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]*", s_body)
        if not tokens:
            continue
        cand = ""
        for tok in tokens:
            if ("-" in tok or "/" in tok or "_" in tok) and len(tok) >= 4 and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
                cand = tok
                break
        if not cand and len(tokens) == 1 and len(tokens[0]) >= 4:
            cand = tokens[0]
        if cand:
            _push(cand, _clean_snippet(s_body, 78))
    return out


_AGY_EFFORT_CAP_LOCK = threading.Lock()
_AGY_EFFORT_CAP_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _probe_agy_effort_capability(agent_info: Dict[str, Any], *, force_refresh: bool = False) -> Dict[str, Any]:
    """Detect & cache whether the local Antigravity (`agy`) CLI supports standalone `--effort`."""
    exe = _resolve_agy_exe(agent_info)
    if not exe or not Path(exe).exists():
        return {
            "supported": False,
            "efforts": [],
            "note": "未在本机找到可执行的 Antigravity CLI，无法确认 --effort 支持",
        }
    now_m = time.monotonic()
    with _AGY_EFFORT_CAP_LOCK:
        cached = _AGY_EFFORT_CAP_CACHE.get(exe)
        if not force_refresh and cached is not None and (now_m - cached[0]) < 300.0:
            return dict(cached[1])
    rc, out, err = _run_model_probe_cmd([exe, "--help"], timeout=8.0)
    combined = (out or "") + ("\n" + err if err else "")
    if rc == 0 and combined.strip():
        cap = parse_agy_help_effort_capability(combined)
    elif "--effort" in combined:
        cap = parse_agy_help_effort_capability(combined)
    else:
        cap = {
            "supported": False,
            "efforts": [],
            "note": "无法确认当前 Antigravity CLI 是否支持 --effort，已回退默认设置",
        }
    with _AGY_EFFORT_CAP_LOCK:
        _AGY_EFFORT_CAP_CACHE[exe] = (time.monotonic(), dict(cap))
    return cap


def _build_effort_options_list(efforts: List[str]) -> List[Dict[str, str]]:
    if not efforts:
        return []
    opts = [{"id": "", "label": "沿用默认推理强度"}]
    for lv in efforts:
        opts.append({"id": lv, "label": EFFORT_LABELS_ZH.get(lv, lv)})
    return opts


def _discover_antigravity_models(agent_info: Dict[str, Any], home_override: Optional[Path] = None) -> Dict[str, Any]:
    exe = _resolve_agy_exe(agent_info)
    models_by_id: Dict[str, Dict[str, Any]] = {}
    default_model = ""
    sources: List[str] = []
    error = ""

    def _add(mid: str, label: str = "", source: str = "") -> None:
        clean = (mid or "").strip()
        if not clean or len(clean) < 3 or len(clean) > 120 or " " in clean:
            return
        if clean not in models_by_id:
            models_by_id[clean] = {"id": clean, "label": (label or clean).strip(), "source": source, "efforts": []}

    if exe:
        rc, out, err = _run_model_probe_cmd([exe, "models"], timeout=20.0)
        combined = out or err
        if combined:
            parsed = _parse_agy_models_output(combined)
            if parsed:
                sources.append("agy models")
                for item in parsed:
                    _add(item["id"], item["label"], "agy models")
        if not models_by_id:
            raw_err = _ANSI_RE.sub("", (err or out or "")).strip()
            if "location" in raw_err.lower():
                error = "Antigravity 当前账号所在地区不可用（agy models 返回地区限制）"
            elif raw_err:
                error = f"agy models 返回：{_clean_snippet(raw_err, 120)}"
            elif rc != 0:
                error = f"agy models 执行失败（退出码 {rc}）"
    else:
        error = "未在本机 PATH 中找到 agy / antigravity 命令行工具"

    home = home_override or Path.home()
    cfg_patterns = [
        str(home / ".gemini" / "antigravity" / "*.json"),
        str(home / ".gemini" / "config" / "*.json"),
    ]
    for pat in cfg_patterns:
        for p in _expand_user_pattern(pat)[:20]:
            if not p.is_file() or p.stat().st_size > 2_000_000:
                continue
            try:
                raw = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            for k in ("model", "defaultModel", "default_model", "selectedModel", "selected_model"):
                v = raw.get(k)
                if isinstance(v, str) and v.strip():
                    if not default_model:
                        default_model = v.strip()
                    _add(v.strip(), v.strip(), p.name)
                    sources.append(p.name)
            mlist = raw.get("models")
            if isinstance(mlist, list):
                for item in mlist:
                    if isinstance(item, str):
                        _add(item, item, p.name)
                    elif isinstance(item, dict):
                        mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                        disp = str(item.get("display_name") or item.get("displayName") or item.get("name") or mid).strip()
                        if mid:
                            _add(mid, f"{disp} ({mid})" if disp != mid else mid, p.name)
                if mlist:
                    sources.append(p.name)

    t_glob = str(home / ".gemini" / "antigravity" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")
    t_files = sorted(
        [p for p in _expand_user_pattern(t_glob) if p.is_file()],
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    found_in_t = False
    for tp in t_files[:120]:
        try:
            with tp.open("r", encoding="utf-8", errors="ignore") as f:
                for idx, line in enumerate(f):
                    if idx > 80:
                        break
                    if "model" not in line.lower():
                        continue
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    for mk in ("model", "model_id", "modelId", "modelName", "model_name"):
                        mv = obj.get(mk)
                        if isinstance(mv, str) and mv.strip() and ("-" in mv or "/" in mv or "_" in mv):
                            _add(mv.strip(), mv.strip(), "recent_transcripts")
                            found_in_t = True
        except Exception:
            continue
    if found_in_t:
        sources.append("recent_transcripts")

    # When `agy models` is unavailable (e.g. CLI location check) and discovery fell back to
    # local transcripts/configs, transcripts only record whichever effort suffix happened to be
    # used recently (often high/xhigh). Expand observed Antigravity families across their
    # standard effort suffixes so low/medium/high/xhigh variants (such as gemini-helium-low and
    # gemini-4-hydrogen-low) are selectable too.
    if "agy models" not in sources and models_by_id:
        _family_tiers: Dict[str, Tuple[str, ...]] = {
            "gemini-helium": ("low", "medium", "high", "xhigh"),
            "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
            "gemini-4-neon": ("low", "medium", "high", "xhigh"),
            "gemini-4-carbon": ("low", "medium", "high"),
        }
        observed_families = set()
        for existing_id in list(models_by_id.keys()):
            low_id = existing_id.lower()
            for fam in _family_tiers:
                if low_id == fam or low_id.startswith(fam + "-"):
                    observed_families.add(fam)
        if observed_families:
            for fam, tiers in _family_tiers.items():
                if fam in observed_families:
                    for tier in tiers:
                        cand_id = f"{fam}-{tier}"
                        _add(cand_id, cand_id, "family_effort_variants")
            sources.append("family_effort_variants")

    agy_cap = _probe_agy_effort_capability(agent_info)
    agy_efforts = list(agy_cap.get("efforts") or []) if agy_cap.get("supported") else []
    model_rows = list(models_by_id.values())
    if "agy models" not in sources and model_rows:
        _fam_order = {"gemini-helium": 0, "gemini-4-hydrogen": 1, "gemini-4-neon": 2, "gemini-4-carbon": 3}
        _tier_order = {"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}

        def _agy_sort_key(row: Dict[str, Any]) -> Tuple[int, int, str]:
            mid = str(row.get("id") or "").lower()
            for fam, rank in _fam_order.items():
                if mid.startswith(fam + "-"):
                    suffix = mid[len(fam) + 1:]
                    return (rank, _tier_order.get(suffix, 99), mid)
            return (50, 99, mid)

        model_rows.sort(key=_agy_sort_key)
    if agy_efforts:
        for mr in model_rows:
            if not mr.get("efforts"):
                mr["efforts"] = list(agy_efforts)
    return {
        "agent_type": "antigravity",
        "models": model_rows,
        "default_model": default_model,
        "default_effort": "",
        "supports_reasoning_effort": bool(agy_cap.get("supported")),
        "effort_options": _build_effort_options_list(agy_efforts),
        "effort_capability_note": str(agy_cap.get("note") or ""),
        "sources": sorted(set(sources)),
        **({"error": error} if error and not models_by_id else {}),
    }


def _resolve_codex_command(agent_info: Dict[str, Any]) -> List[str]:
    """Bypass codex.cmd and codex.js wrappers on Windows by launching native codex.exe directly.

    Launching node.exe + codex.js from headless pythonw.exe still spawns codex.exe without
    windowsHide:true, which flashes a visible console window on Windows. Calling codex.exe
    directly with CREATE_NO_WINDOW + SW_HIDE eliminates console popups and reduces startup latency.
    """
    exe = str(agent_info.get("path") or "").strip()
    if not exe or not Path(exe).exists():
        return []
    p = Path(exe)
    if os.name == "nt" and p.suffix.lower() in (".cmd", ".bat"):
        codex_pkg = p.parent / "node_modules" / "@openai" / "codex"
        native_candidates = [
            codex_pkg / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe",
            codex_pkg / "node_modules" / "@openai" / "codex-win32-arm64" / "vendor" / "aarch64-pc-windows-msvc" / "bin" / "codex.exe",
        ]
        for cand in native_candidates:
            if cand.is_file():
                return [str(cand)]
        if codex_pkg.is_dir():
            for found in codex_pkg.glob("**/vendor/*/bin/codex.exe"):
                if found.is_file():
                    return [str(found)]
        node_exe = p.parent / "node.exe"
        codex_js = codex_pkg / "bin" / "codex.js"
        if node_exe.is_file() and codex_js.is_file():
            return [str(node_exe), str(codex_js)]
    return [exe]


def _resolve_dsh_command(agent_info: Dict[str, Any]) -> Tuple[List[str], Optional[Dict[str, str]]]:
    """Bypass chained dsh.cmd wrappers on Windows by launching node.exe + bin.js directly."""
    exe = str(agent_info.get("path") or "").strip()
    if not exe or not Path(exe).exists():
        return ([], None)
    p = Path(exe)
    if os.name == "nt" and p.suffix.lower() in (".cmd", ".bat"):
        ai_mgr = p.parent.parent  # e.g. ~/.ai-manager
        node_candidates = sorted(
            [x for x in (ai_mgr / "runtimes" / "node").glob("*/node.exe") if x.is_file()],
            reverse=True,
        ) if (ai_mgr / "runtimes" / "node").is_dir() else []
        bin_candidates = sorted(
            [x for x in (ai_mgr / "npm-global").glob("*/node_modules/@deepseek-ai/dsh/lib/bin.js") if x.is_file()],
            reverse=True,
        ) if (ai_mgr / "npm-global").is_dir() else []
        if node_candidates and bin_candidates:
            node_exe = node_candidates[0]
            bin_js = bin_candidates[0]
            npm_prefix = bin_js.parents[4]  # .../npm-global/node-v24
            extra_env = {
                "PATH": f"{node_exe.parent};{npm_prefix};{os.environ.get('PATH', '')}",
                "npm_config_prefix": str(npm_prefix),
                "npm_config_cache": str(ai_mgr / "cache"),
            }
            return ([str(node_exe), str(bin_js)], extra_env)
    return ([exe], None)


def _split_yaml_top_list_blocks(text: str) -> List[str]:
    """Split a top-level YAML sequence file (cordis.patch.yml) into raw item blocks."""
    blocks: List[List[str]] = []
    current: List[str] = []
    for line in (text or "").splitlines():
        if line.startswith("- ") or line == "-":
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        blocks.append(current)
    return ["\n".join(b).rstrip() for b in blocks]


def _parse_dsh_llm_pi_ai_block(block: str) -> Dict[str, List[Dict[str, str]]]:
    """Extract {provider_name: [{id, name}, ...]} from a cordis.patch.yml llm-pi-ai block."""
    providers: Dict[str, List[Dict[str, str]]] = {}
    lines = (block or "").splitlines()
    in_providers = False
    prov_indent = -1
    cur_prov = ""
    in_models = False
    models_indent = -1
    cur_model_id = ""
    cur_model_name = ""

    def _flush_model() -> None:
        nonlocal cur_model_id, cur_model_name
        if cur_prov and cur_model_id:
            providers.setdefault(cur_prov, [])
            if not any(m["id"] == cur_model_id for m in providers[cur_prov]):
                providers[cur_prov].append({"id": cur_model_id, "name": cur_model_name or cur_model_id})
        cur_model_id = ""
        cur_model_name = ""

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if not in_providers:
            if re.match(r"^providers\s*:\s*$", stripped):
                in_providers = True
                prov_indent = indent
            continue
        if indent <= prov_indent:
            _flush_model()
            break
        # Provider key line: e.g. "      minimax-cn:"
        m_prov = re.match(r"^([A-Za-z0-9._-]+)\s*:\s*$", stripped)
        if m_prov and (not cur_prov or indent <= prov_indent + 2):
            _flush_model()
            cur_prov = m_prov.group(1)
            providers.setdefault(cur_prov, [])
            in_models = False
            models_indent = -1
            continue
        if not cur_prov:
            continue
        if re.match(r"^models\s*:\s*$", stripped):
            _flush_model()
            in_models = True
            models_indent = indent
            continue
        if in_models and indent <= models_indent:
            _flush_model()
            in_models = False
            models_indent = -1
            continue
        if in_models:
            m_id = re.match(r"^-\s*id\s*:\s*['\"]?([^'\"#]+?)['\"]?\s*$", stripped)
            if m_id:
                _flush_model()
                cur_model_id = m_id.group(1).strip()
                continue
            m_id2 = re.match(r"^id\s*:\s*['\"]?([^'\"#]+?)['\"]?\s*$", stripped)
            if m_id2 and not cur_model_id:
                cur_model_id = m_id2.group(1).strip()
                continue
            m_name = re.match(r"^name\s*:\s*['\"]?([^'\"#]+?)['\"]?\s*$", stripped)
            if m_name and cur_model_id:
                cur_model_name = m_name.group(1).strip()
                continue
    _flush_model()
    return providers


def _load_dsh_desktop_llm_state(home_override: Optional[Path] = None) -> Dict[str, Any]:
    """Read DSH's active desktop/web cordis.patch.yml to inherit providers & default model."""
    home = home_override or Path.home()
    dsh_home = home / ".dsh"
    state: Dict[str, Any] = {
        "default_provider": "",
        "default_model": "",
        "default_reasoning_effort": "",
        "providers": {},
        "llm_pi_ai_raw": "",
        "has_deepseek_account": False,
        "source_file": "",
    }
    cred_path = dsh_home / ".credentials.yaml"
    if cred_path.is_file():
        try:
            cred_txt = cred_path.read_text(encoding="utf-8", errors="ignore")
            if "deepseek-account-platform/default:" in cred_txt:
                state["has_deepseek_account"] = True
        except Exception:
            pass

    for prof_name in ("desktop", "web", "headless"):
        p = dsh_home / "profiles" / prof_name / "cordis.patch.yml"
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        blocks = _split_yaml_top_list_blocks(txt)
        for blk in blocks:
            if re.search(r"(?m)^-\s+id\s*:\s*agent-default-model\b", blk) and not state["default_model"]:
                mp = re.search(r"(?m)^\s+provider\s*:\s*['\"]?([^'\"#\r\n]+?)['\"]?\s*$", blk)
                mm = re.search(r"(?m)^\s+model\s*:\s*['\"]?([^'\"#\r\n]+?)['\"]?\s*$", blk)
                me = re.search(r"(?m)^\s+reasoningEffort\s*:\s*['\"]?([^'\"#\r\n]+?)['\"]?\s*$", blk)
                if mp:
                    state["default_provider"] = mp.group(1).strip()
                if mm:
                    state["default_model"] = mm.group(1).strip()
                if me:
                    state["default_reasoning_effort"] = me.group(1).strip()
                state["source_file"] = f"profiles/{prof_name}/cordis.patch.yml"
            elif re.search(r"(?m)^-\s+id\s*:\s*llm-pi-ai\b", blk) and not state["llm_pi_ai_raw"]:
                state["llm_pi_ai_raw"] = blk
                state["providers"] = _parse_dsh_llm_pi_ai_block(blk)
                if not state["source_file"]:
                    state["source_file"] = f"profiles/{prof_name}/cordis.patch.yml"
    return state


def _create_dsh_headless_patch(model_override: str = "", home_override: Optional[Path] = None) -> Optional[str]:
    """Create a temporary Cordis patch overlay so 'dsh --profile headless' inherits desktop providers & model."""
    import tempfile

    state = _load_dsh_desktop_llm_state(home_override)
    raw = (model_override or "").strip()
    providers: Dict[str, List[Dict[str, str]]] = state.get("providers") or {}
    def_prov = str(state.get("default_provider") or "").strip()
    def_mod = str(state.get("default_model") or "").strip()
    def_eff = str(state.get("default_reasoning_effort") or "").strip()

    target_prov = ""
    target_mod = ""
    if raw:
        if "/" in raw:
            p_part, m_part = raw.split("/", 1)
            target_prov = p_part.strip()
            target_mod = m_part.strip()
        else:
            # Match bare model ID against configured llm-pi-ai providers first
            for pname, mlist in providers.items():
                if any(m["id"] == raw for m in mlist):
                    target_prov = pname
                    target_mod = raw
                    break
            if not target_prov:
                if raw in ("deepseek-chat", "deepseek-reasoner") and "deepseek" in providers:
                    target_prov = "deepseek"
                    target_mod = raw
                elif def_prov:
                    target_prov = def_prov
                    target_mod = raw
                elif state.get("has_deepseek_account"):
                    target_prov = "deepseek-account"
                    target_mod = raw
    else:
        target_prov = def_prov or ("deepseek-account" if state.get("has_deepseek_account") else "")
        target_mod = def_mod or ("deepseek-flash" if target_prov == "deepseek-account" else "")

    parts: List[str] = []
    # Headless profile disables credentials/authorization/deepseek-account by default;
    # re-enable them so DSH can reuse stored .credentials.yaml records and API key refs.
    if state.get("has_deepseek_account") or state.get("llm_pi_ai_raw") or target_prov:
        parts.append("- id: credentials\n  disabled: false")
        parts.append("- id: authorization\n  disabled: false")
    if target_prov == "deepseek-account" or state.get("has_deepseek_account"):
        parts.append("- id: deepseek-account\n  disabled: false")
    if state.get("llm_pi_ai_raw"):
        parts.append(str(state["llm_pi_ai_raw"]).rstrip())
    if target_prov and target_mod:
        eff_line = f"\n    reasoningEffort: {def_eff}" if (def_eff and not raw) else ""
        parts.append(
            "- id: agent-default-model\n"
            "  name: '@deepseek-ai/dsh-agent-default-model'\n"
            "  config:\n"
            f"    provider: {target_prov}\n"
            f"    model: {target_mod}{eff_line}"
        )
    if not parts:
        return None
    content = "\n".join(parts) + "\n"
    fd, tmp_path = tempfile.mkstemp(prefix="edca_dsh_patch_", suffix=".yml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        return tmp_path
    except Exception:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        return None


def _discover_dsh_models(agent_info: Dict[str, Any], home_override: Optional[Path] = None) -> Dict[str, Any]:
    models_by_id: Dict[str, Dict[str, Any]] = {}
    default_model = ""
    sources: List[str] = []

    def _add(mid: str, label: str = "", source: str = "") -> None:
        clean = (mid or "").strip().strip("`,'\"")
        if not clean or len(clean) < 3 or len(clean) > 140 or " " in clean:
            return
        if clean.lower() in ("true", "false", "null", "none", "default", "auto", "headless"):
            return
        if clean not in models_by_id:
            models_by_id[clean] = {"id": clean, "label": (label or clean).strip(), "source": source, "efforts": []}

    # 1. Read DSH desktop/web cordis.patch.yml directly (instant, zero CLI popup!)
    state = _load_dsh_desktop_llm_state(home_override)
    src = state.get("source_file") or "cordis.patch.yml"
    def_prov = str(state.get("default_provider") or "").strip()
    def_mod = str(state.get("default_model") or "").strip()
    if def_prov and def_mod:
        default_model = f"{def_prov}/{def_mod}"
        _add(default_model, f"{def_mod}（DSH 当前默认 · {def_prov}）", src)
        sources.append(src)

    if def_prov == "deepseek-account" or state.get("has_deepseek_account"):
        for m in ("deepseek-flash", "deepseek-chat", "deepseek-reasoner"):
            _add(f"deepseek-account/{m}", f"{m}（deepseek-account）", "deepseek-account")
        sources.append("deepseek-account")

    for pname, mlist in (state.get("providers") or {}).items():
        if mlist:
            for item in mlist:
                mid = item["id"]
                disp = item.get("name") or mid
                _add(f"{pname}/{mid}", f"{disp}（{pname}）", src)
            sources.append(src)
        elif pname == "deepseek":
            _add("deepseek/deepseek-chat", "deepseek-chat（deepseek API Key）", src)
            _add("deepseek/deepseek-reasoner", "deepseek-reasoner（deepseek API Key）", src)
            sources.append(src)

    # 2. Fallback presets if no DSH config found at all
    if not models_by_id:
        _add("deepseek/deepseek-chat", "deepseek-chat（DeepSeek 常用预设）", "preset")
        _add("deepseek/deepseek-reasoner", "deepseek-reasoner（DeepSeek 常用预设）", "preset")
        sources.append("preset")

    return {
        "agent_type": "dsh",
        "models": list(models_by_id.values()),
        "default_model": default_model,
        "default_effort": "",
        "supports_reasoning_effort": False,
        "effort_options": [],
        "sources": sorted(set(sources)),
    }


_CODEX_EFFORT_ALIASES: Dict[str, str] = {
    "minimal": "minimal",
    "极轻": "minimal",
    "最低": "minimal",
    "low": "low",
    "轻度": "low",
    "低": "low",
    "medium": "medium",
    "中度": "medium",
    "中": "medium",
    "high": "high",
    "深度": "high",
    "高": "high",
    "xhigh": "xhigh",
    "极深": "xhigh",
    "超高": "xhigh",
    "max": "max",
    "极限": "max",
}


def _parse_codex_model_and_effort(raw: str) -> Tuple[str, str]:
    """Parse 'gpt-6.3-astra@low', 'gpt-6.3-astra:low', or 'gpt-6.3-astra 轻度'."""
    s = (raw or "").strip()
    if not s:
        return ("", "")
    # Pure effort token like '@low' or '轻度'
    pure = s.lstrip("@:").strip().lower()
    if pure in _CODEX_EFFORT_ALIASES:
        return ("", _CODEX_EFFORT_ALIASES[pure])
    # Split trailing @effort, :effort, or whitespace + effort
    m = re.match(r"^(.*?)(?:[@:]|\s+)([a-zA-Z]+|极轻|最低|轻度|低|中度|中|深度|高|极深|超高)$", s)
    if m:
        eff_key = m.group(2).strip().lower()
        if eff_key in _CODEX_EFFORT_ALIASES:
            return (m.group(1).strip(), _CODEX_EFFORT_ALIASES[eff_key])
    return (s, "")


def build_group_agent_argv(
    agent_type: str,
    agent_info: Dict[str, Any],
    prompt: str,
    cwd: str,
    access_mode: str = "workspace_write",
    session_id: Optional[str] = None,
    model_override: str = "",
    dsh_patch_path: Optional[str] = None,
    extra_workspaces: Optional[List[str]] = None,
    effort_override: Optional[str] = None,
) -> Tuple[Optional[List[str]], Optional[bytes], str]:
    """Build CLI argv for group chat execution (supports read/write code mode, session resume & reasoning effort)."""
    if agent_type == "dsh":
        dsh_base, _ = _resolve_dsh_command(agent_info)
        if not dsh_base:
            return (None, None, "DeepSeek Harness 未在本机安装或可执行路径无效。")
        argv = [*dsh_base, "--profile", "headless"]
        if dsh_patch_path:
            argv.extend(["--patch", dsh_patch_path])
        argv.append("--json")
        sid = (session_id or "").strip()
        if sid:
            argv.extend(["--session-id", sid])
        argv.append("-")
        return (argv, prompt.encode("utf-8"), "")

    exe = _resolve_agy_exe(agent_info) if agent_type == "antigravity" else str(agent_info.get("path") or "").strip()
    if not exe or not Path(exe).exists():
        label = SUPPORTED_GROUP_AGENTS.get(agent_type, {}).get("display_name", agent_type)
        return (None, None, f"{label} 未在本机安装或可执行路径无效。")

    read_only = access_mode == "read_only"
    full_access = access_mode == "full_access"
    sid = (session_id or "").strip()
    model = (model_override or "").strip()
    clean_extras = [str(x).strip() for x in (extra_workspaces or []) if str(x).strip() and Path(str(x).strip()).exists()]

    if agent_type == "codex":
        codex_base = _resolve_codex_command(agent_info)
        if not codex_base:
            return (None, None, "Codex 未在本机安装或可执行路径无效。")
        sandbox = "read-only" if read_only else ("danger-full-access" if full_access else "workspace-write")
        argv = [*codex_base, "exec", "--json", "-s", sandbox, "-C", cwd, "--skip-git-repo-check"]
        for extra_dir in clean_extras:
            argv.extend(["--add-dir", extra_dir])
        base_model, member_effort = _parse_codex_model_and_effort(model)
        if effort_override is not None:
            effort = "" if effort_override == "__default__" else normalize_effort_value(effort_override)
        else:
            effort = member_effort
        if base_model:
            argv.extend(["--model", base_model])
        if effort:
            argv.extend(["-c", f"model_reasoning_effort={effort}"])
        if sid:
            argv.extend(["resume", sid])
        argv.append("-")
        return (argv, prompt.encode("utf-8"), "")

    if agent_type == "antigravity":
        argv = [exe, "--output-format", "stream-json"]
        if read_only:
            argv.append("--sandbox")
            argv.extend(["--settings", '{"permissions":{"allow":["mcp(*)"]}}'])
        else:
            argv.append("--dangerously-skip-permissions")
        # NEVER concatenate effort into --model; always split base model and pass standalone --effort!
        base_model, member_effort = parse_member_model_and_effort("antigravity", model)
        if effort_override is not None:
            effort = "" if effort_override == "__default__" else normalize_effort_value(effort_override)
        else:
            effort = member_effort
        # Guard against Antigravity model IDs with embedded effort suffix (e.g. `gemini-helium-high`)
        # which reject conflicting standalone `--effort` flags. Preserve the explicit model selection.
        if effort and extract_model_embedded_effort("antigravity", base_model):
            effort = ""
        if base_model:
            argv.extend(["--model", base_model])
        if effort:
            argv.extend(["--effort", effort])
        if sid:
            argv.extend(["--conversation", sid])
        if cwd:
            argv.extend(["--add-dir", cwd])
        for extra_dir in clean_extras:
            argv.extend(["--add-dir", extra_dir])
        argv.extend(["-p", prompt])
        return (argv, b"", "")

    return (None, None, f"暂不支持的群聊 Agent 类型：{agent_type}")


def parse_lead_dispatch(raw_text: str) -> Tuple[str, List[Dict[str, str]], bool]:
    """Extract optional ```edca_dispatch {...}``` JSON block from Lead Agent output.

    Returns (clean_display_text, tasks_list, parallel_flag).
    """
    text = (raw_text or "").strip()
    matches = list(_DISPATCH_FENCE_RE.finditer(text))
    for m in reversed(matches):
        try:
            payload = json.loads(m.group(1))
        except ValueError:
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
            continue
        tasks: List[Dict[str, str]] = []
        for item in payload["tasks"]:
            if not isinstance(item, dict):
                continue
            assignee = str(
                item.get("assignee")
                or item.get("assignee_member_id")
                or item.get("member_id")
                or item.get("member")
                or ""
            ).strip()
            instruction = str(item.get("instruction") or item.get("prompt") or item.get("task") or "").strip()
            title = str(item.get("title") or instruction[:40] or "子任务").strip()
            if assignee and instruction:
                tasks.append({"assignee": assignee, "title": title, "instruction": instruction})
        if tasks:
            parallel = bool(payload.get("parallel", True))
            cleaned = (text[: m.start()] + text[m.end():]).strip()
            if not cleaned:
                cleaned = f"已拆分 {len(tasks)} 项子任务并派发给对应子 Agent 执行。"
            return (cleaned, tasks, parallel)
    return (text, [], True)


class _ActiveRun:
    def __init__(self, run_id: str, group_id: str, mission_id: str = "", trigger: str = "user") -> None:
        self.run_id = run_id
        self.group_id = group_id
        self.mission_id = mission_id
        self.trigger = trigger
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()
        self.procs: List[subprocess.Popen[bytes]] = []
        self.phase: str = "starting"
        self.active_members: List[str] = []
        self.round_index: int = 1
        self.started_at: float = time.time()
        self.followups: List[str] = []
        self.followup_count: int = 0
        self.quota_paused: bool = False
        self.budget_paused: bool = False
        self.failed: bool = False
        self.failure_reason: str = ""
        self.pause_kind: str = ""
        self.pause_reason: str = ""
        self.current_effort: Optional[Dict[str, Any]] = None
        self.logs: List[Dict[str, str]] = []

    def register_proc(self, proc: subprocess.Popen[bytes]) -> None:
        with self.lock:
            self.procs.append(proc)

    def unregister_proc(self, proc: subprocess.Popen[bytes]) -> None:
        with self.lock:
            self.procs = [p for p in self.procs if p is not proc]

    def add_log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.logs.append({"time": ts, "text": text})
            if len(self.logs) > 80:
                self.logs = self.logs[-80:]

    def enqueue_followup(self, text: str) -> int:
        with self.lock:
            self.followups.append(text)
            self.followup_count += 1
            return self.followup_count

    def peek_followups(self) -> List[str]:
        with self.lock:
            return list(self.followups)

    def ack_followups(self, count: int) -> None:
        n = max(0, int(count or 0))
        if n <= 0:
            return
        with self.lock:
            del self.followups[:n]

    def pop_followups(self) -> List[str]:
        with self.lock:
            items = list(self.followups)
            self.followups.clear()
            return items

    def set_status(self, phase: str, active_members: Optional[List[str]] = None, round_index: Optional[int] = None) -> None:
        with self.lock:
            self.phase = phase
            if active_members is not None:
                self.active_members = list(active_members)
            if round_index is not None:
                self.round_index = round_index

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "run_id": self.run_id,
                "mission_id": self.mission_id,
                "phase": self.phase,
                "active_members": list(self.active_members),
                "round_index": self.round_index,
                "cancelled": self.cancel_event.is_set(),
                "quota_paused": self.quota_paused,
                "budget_paused": self.budget_paused,
                "pause_kind": self.pause_kind,
                "pause_reason": self.pause_reason,
                "elapsed_sec": max(0, int(time.time() - self.started_at)),
                "followup_count": self.followup_count,
                "pending_followups": len(self.followups),
                "logs": list(self.logs[-20:]),
            }

    def cancel(self) -> None:
        self.cancel_event.set()
        with self.lock:
            procs = list(self.procs)
            self.procs.clear()
        for p in procs:
            try:
                if p.poll() is None:
                    kill_process_tree(p.pid)
            except Exception:
                pass


def _codex_window_label(minutes: Any) -> str:
    try:
        m = int(round(float(minutes)))
    except Exception:
        return "窗口"
    if m <= 0:
        return "窗口"
    if m == 10080:
        return "周"
    if m == 300:
        return "5h"
    if m % 1440 == 0:
        return f"{m // 1440}天"
    if m % 60 == 0:
        return f"{m // 60}h"
    return f"{m}m"


def _format_quota_reset(reset_sec: Any) -> str:
    try:
        val = float(reset_sec)
        if not math.isfinite(val) or val <= 0:
            return ""
        return datetime.fromtimestamp(val).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _parse_iso_ms(ts: Any) -> int:
    if not isinstance(ts, str) or not ts.strip():
        return 0
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _classify_codex_rpc_error(err: Any) -> str:
    if isinstance(err, dict):
        code = str(err.get("code") or "")
        msg = str(err.get("message") or "")
    else:
        code = ""
        msg = str(err or "")
    low = msg.lower()
    if code == "401" or re.search(r"\b401\b|unauthorized|refresh.token|authentication", low):
        return "登录状态失效，请在 Codex 重新登录"
    if code == "429" or re.search(r"\b429\b|too many requests|rate.limit.(?:exceeded|reached)|rate_limited", low):
        return "查询被限流，稍后重试"
    if code == "-32601" or re.search(r"method not found|-32601", low):
        return "当前 Codex 版本不支持额度查询"
    if re.search(r"timeout|timed out|deadline|sending request|connect|network", low):
        return "连接超时或网络不可用"
    return "Codex 额度查询失败"


def _normalize_codex_quota_payload(
    result: Any,
    *,
    source: str,
    captured_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(result, dict):
        return None
    buckets = result.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict):
        rl = result.get("rateLimits")
        if isinstance(rl, dict):
            bid = str(rl.get("limitId") or rl.get("limit_id") or "codex")
            buckets = {bid: rl}
        else:
            return None
    rows: List[Dict[str, str]] = []
    plan_type = ""
    reached_any = False
    multi_bucket = len([v for v in buckets.values() if isinstance(v, dict)]) > 1
    for bid, b in buckets.items():
        if not isinstance(b, dict):
            continue
        if not plan_type:
            plan_type = str(b.get("planType") or b.get("plan_type") or "").strip()
        if b.get("rateLimitReachedType") or b.get("rate_limit_reached_type"):
            reached_any = True
        b_name = str(b.get("limitName") or b.get("limit_name") or "").strip()
        if not b_name or b_name.lower() == "codex" or str(bid).lower() == "codex":
            prefix = "GPT" if not multi_bucket else "Codex"
        else:
            prefix = b_name[:12]
        for slot in ("primary", "secondary"):
            w = b.get(slot)
            if not isinstance(w, dict):
                continue
            raw_used = w.get("usedPercent") if w.get("usedPercent") is not None else w.get("used_percent")
            try:
                used = float(raw_used)
            except Exception:
                continue
            if not math.isfinite(used):
                continue
            remaining_exact = max(0.0, min(100.0, 100.0 - used))
            remaining = int(round(remaining_exact))
            raw_mins = w.get("windowDurationMins") if w.get("windowDurationMins") is not None else w.get("window_minutes")
            win_label = _codex_window_label(raw_mins)
            reset_raw = w.get("resetsAt") if w.get("resetsAt") is not None else w.get("resets_at")
            reset_ts: Optional[float] = None
            reset_iso = ""
            try:
                if reset_raw is not None and math.isfinite(float(reset_raw)) and float(reset_raw) > 0:
                    reset_ts = float(reset_raw)
                    reset_iso = datetime.fromtimestamp(reset_ts).astimezone().isoformat(timespec="seconds")
            except Exception:
                reset_ts = None
            pool_id = "codex_spark" if "spark" in f"{bid} {b_name}".lower() else "codex"
            try:
                win_mins_int = int(round(float(raw_mins))) if raw_mins is not None else None
            except Exception:
                win_mins_int = None
            win_key = infer_row_window_key({"window_minutes": win_mins_int, "label": win_label})
            rows.append({
                "agent_type": "codex",
                "pool": pool_id,
                "pool_label": "Codex Spark" if pool_id == "codex_spark" else "Codex 主池",
                "window_key": win_key,
                "window_minutes": win_mins_int,
                "label": f"{prefix} {win_label}",
                "remaining": f"{remaining}%",
                "remaining_pct": round(remaining_exact, 4),
                "used_pct": round(max(0.0, min(100.0, used)), 4),
                "reset_at": _format_quota_reset(reset_raw),
                "reset_ts": reset_ts,
                "reset_iso": reset_iso,
                "exhausted": remaining_exact <= 0.0,
            })
    if not rows:
        return None
    reset_credits = result.get("rateLimitResetCredits")
    available_credits = 0
    if isinstance(reset_credits, dict):
        try:
            ac = reset_credits.get("availableCount")
            if ac is not None and math.isfinite(float(ac)):
                available_credits = max(0, int(ac))
        except Exception:
            available_credits = 0
    return {
        "rows": rows,
        "plan_type": plan_type,
        "source": source,
        "captured_ms": captured_ms if captured_ms is not None else int(time.time() * 1000),
        "reached": reached_any,
        "available_credits": available_credits,
    }


def _resolve_codex_quota_command(agent_info: Dict[str, Any]) -> List[str]:
    base = _resolve_codex_command(agent_info)
    if base:
        return base
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cache_dir = Path(local_app) / "OpenAI" / "Codex" / "bin"
            if cache_dir.is_dir():
                cands = [p for p in cache_dir.glob("*/codex.exe") if p.is_file()]
                cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                if cands:
                    return [str(cands[0])]
            for p in (
                Path(local_app) / "Programs" / "Codex" / "resources" / "codex.exe",
                Path(local_app) / "Programs" / "Codex" / "resources" / "codex-cli" / "bin" / "codex.exe",
            ):
                if p.is_file():
                    return [str(p)]
    return []


def _probe_codex_quota_rpc(agent_info: Dict[str, Any], timeout: float = 10.0) -> Tuple[Optional[Dict[str, Any]], str]:
    """Query live Codex membership quota via `codex app-server --stdio` JSON-RPC."""
    cmd = _resolve_codex_quota_command(agent_info)
    if not cmd:
        return (None, "未找到可运行的 Codex CLI")
    proc: Optional[subprocess.Popen[str]] = None
    try:
        proc = subprocess.Popen(
            [*cmd, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_headless_env(),
            **_hidden_win_kwargs(),
        )
        line_q: queue.Queue[Optional[str]] = queue.Queue()

        def _reader() -> None:
            try:
                assert proc is not None and proc.stdout is not None
                for raw_line in proc.stdout:
                    line_q.put(raw_line)
            except Exception:
                pass
            finally:
                line_q.put(None)

        threading.Thread(target=_reader, daemon=True).start()

        def _send(msg: Dict[str, Any]) -> None:
            assert proc is not None and proc.stdin is not None
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        _send({
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "edca-desktop", "title": "EDCA Desktop", "version": "0.9.0"},
                "capabilities": {"experimentalApi": False},
            },
        })

        deadline = time.monotonic() + max(2.0, float(timeout))
        initialized = False
        quota_req_id = 3
        replies: Dict[int, Dict[str, Any]] = {}
        while time.monotonic() < deadline:
            wait_s = max(0.05, deadline - time.monotonic())
            try:
                raw_line = line_q.get(timeout=wait_s)
            except queue.Empty:
                return (None, "Codex 额度查询超时")
            if raw_line is None:
                break
            try:
                msg = json.loads(raw_line)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            mid = msg.get("id")
            if mid == 1 and not initialized:
                if msg.get("error"):
                    return (None, _classify_codex_rpc_error(msg.get("error")))
                initialized = True
                _send({"method": "initialized", "params": {}})
                _send({"id": 2, "method": "account/read", "params": {"refreshToken": False}})
                _send({
                    "id": 3,
                    "method": "account/rateLimits/read",
                    "params": {"excludeResetCreditDetails": True},
                })
            elif mid == 2:
                replies[2] = msg
            elif mid == quota_req_id:
                err = msg.get("error")
                if quota_req_id == 3 and isinstance(err, dict) and err.get("code") in (-32600, -32602):
                    quota_req_id = 4
                    _send({"id": 4, "method": "account/rateLimits/read", "params": None})
                else:
                    replies[3] = msg
            if 2 in replies and 3 in replies:
                break

        q_msg = replies.get(3)
        if not q_msg:
            return (None, "Codex 查询服务未返回额度数据")
        if q_msg.get("error"):
            return (None, _classify_codex_rpc_error(q_msg.get("error")))
        parsed = _normalize_codex_quota_payload(q_msg.get("result"), source="实时账户")
        if not parsed:
            return (None, "服务未返回有效额度窗口")
        acct = (replies.get(2) or {}).get("result") or {}
        if isinstance(acct, dict) and isinstance(acct.get("account"), dict):
            acct_plan = str(acct["account"].get("planType") or "").strip()
            if acct_plan and not parsed.get("plan_type"):
                parsed["plan_type"] = acct_plan
        return (parsed, "")
    except Exception as exc:
        return (None, _classify_codex_rpc_error(exc))
    finally:
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                kill_process_tree(proc.pid)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _read_recent_codex_quota_from_logs(
    max_files: int = 12,
    tail_bytes: int = 512 * 1024,
) -> Optional[Dict[str, Any]]:
    """Fallback: read latest `token_count.rate_limits` snapshot from recent Codex session JSONLs."""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    roots = [Path(codex_home) / "sessions"] if codex_home else []
    roots.append(Path.home() / ".codex" / "sessions")
    files: List[Tuple[float, Path]] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for p in root.rglob("*.jsonl"):
                key = str(p)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    st = p.stat()
                    if st.st_size > 0:
                        files.append((st.st_mtime, p))
                except Exception:
                    continue
        except Exception:
            continue
    files.sort(key=lambda x: x[0], reverse=True)
    best: Optional[Dict[str, Any]] = None
    for _, fp in files[:max_files]:
        try:
            size = fp.stat().st_size
            read_len = min(size, tail_bytes)
            with fp.open("rb") as f:
                if size > read_len:
                    f.seek(size - read_len)
                data = f.read(read_len)
            text = data.decode("utf-8", errors="ignore")
            if size > read_len and "\n" in text:
                text = text.split("\n", 1)[1]
            for line in reversed(text.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except Exception:
                    continue
                payload = event.get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                rl = payload.get("rate_limits")
                if not isinstance(rl, dict):
                    continue
                cap_ms = _parse_iso_ms(event.get("timestamp"))
                parsed = _normalize_codex_quota_payload(
                    {"rateLimits": rl},
                    source="会话快照",
                    captured_ms=cap_ms or int(fp.stat().st_mtime * 1000),
                )
                if parsed and (best is None or parsed["captured_ms"] > best["captured_ms"]):
                    best = parsed
                break
        except Exception:
            continue
    return best


def _is_quota_exhausted_error(error_text: str) -> bool:
    """Return True ONLY for genuine subscription quota exhaustion (excluding auth/probe/transient/budget errors)."""
    return classify_agent_error(error_text) == "quota_exhausted"


def _parse_wakeup_hint_from_error(error_text: str, now_dt: datetime) -> Optional[datetime]:
    s = str(error_text or "")
    if not s:
        return None
    # e.g. "try again in 2h 15m" / "retry after 30 minutes" / "in 120 seconds"
    m_dur = re.search(
        r"(?:try again|retry|wait|reset\w*)\s+(?:in|after)\s+(?:(\d+)\s*(?:h|hr|hour|hours|小时)\s*)?(?:(\d+)\s*(?:m|min|minute|minutes|分钟)\s*)?(?:(\d+)\s*(?:s|sec|second|seconds|秒))?",
        s,
        re.IGNORECASE,
    )
    if m_dur and any(m_dur.groups()):
        hrs = int(m_dur.group(1) or 0)
        mins = int(m_dur.group(2) or 0)
        secs = int(m_dur.group(3) or 0)
        delta_s = hrs * 3600 + mins * 60 + secs
        if 30 <= delta_s <= 7 * 86400:
            return now_dt + timedelta(seconds=delta_s)
    # e.g. ISO datetime
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)", s)
    if m_iso:
        try:
            dt = datetime.fromisoformat(m_iso.group(1).replace(" ", "T").replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now_dt.tzinfo)
            dt = dt.astimezone(now_dt.tzinfo)
            if now_dt < dt <= now_dt + timedelta(days=8):
                return dt
        except Exception:
            pass
    # e.g. "resets at 22:03"
    m_hm = re.search(r"(?:reset\w*|恢复|重试)\s*(?:at|于)?\s*(\d{1,2}):(\d{2})", s, re.IGNORECASE)
    if m_hm:
        hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            cand = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if cand <= now_dt:
                cand += timedelta(days=1)
            return cand
    return None


def _parse_agy_usage_rows(raw_out: str, now: datetime) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line in str(raw_out or "").splitlines():
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) < 3:
            continue
        group_name, metric, value = parts[0], parts[1], parts[2]
        reset_at = parts[3] if len(parts) >= 4 else ""
        low_grp = group_name.lower()
        pool = "claude_gpt" if any(t in low_grp for t in ("claude", "gpt", "anthropic", "openai")) else "gemini"
        short_group = "Gemini" if pool == "gemini" else ("Claude/GPT" if pool == "claude_gpt" else group_name)
        low_m = metric.lower()
        short_metric = "5h" if ("five" in low_m or "5h" in low_m or "5-hour" in low_m) else ("周" if "week" in low_m else metric)
        win_key = "5h" if short_metric == "5h" else ("weekly" if short_metric == "周" else infer_row_window_key({"label": metric}))
        rem_pct = parse_remaining_pct({"remaining": value})
        dt = parse_reset_text_datetime(reset_at, now) if reset_at else None
        rows.append({
            "agent_type": "antigravity",
            "pool": pool,
            "pool_label": group_name,
            "window_key": win_key,
            "label": f"{short_group} {short_metric}",
            "remaining": value,
            "remaining_pct": round(rem_pct, 4) if rem_pct is not None else None,
            "used_pct": round(100.0 - rem_pct, 4) if rem_pct is not None else None,
            "reset_at": reset_at,
            "reset_ts": dt.timestamp() if dt is not None else None,
            "reset_iso": dt.isoformat(timespec="seconds") if dt is not None else "",
            "exhausted": rem_pct is not None and rem_pct <= 0.0,
        })
    return rows


def _resolve_quota_wakeup_details(
    agent_type: str,
    agent_info: Dict[str, Any],
    error_text: str,
    policy: Dict[str, Any],
    now_dt: Optional[datetime] = None,
    *,
    model_override: str = "",
    quota_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    now = now_dt or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    try:
        raw_buf = policy.get("quota_wakeup_buffer_minutes")
        buffer_mins = max(0, min(60, int(3 if raw_buf is None else raw_buf)))
    except Exception:
        buffer_mins = 3
    try:
        raw_fb = policy.get("quota_fallback_wait_minutes")
        fallback_mins = max(5, min(720, int(60 if raw_fb is None else raw_fb)))
    except Exception:
        fallback_mins = 60

    atype = (agent_type or "").strip().lower()
    rows: List[Dict[str, Any]] = []
    src_note = ""

    if quota_info is not None:
        if quota_info.get("quota_available") and not quota_info.get("quota_stale"):
            rows = list(quota_info.get("quota_rows") or [])
            src_note = str(quota_info.get("quota_source") or f"{atype} 实时额度")
    elif atype == "codex":
        q_data, _ = _probe_codex_quota_rpc(agent_info, timeout=8.0)
        src_note = "Codex 官方实时额度"
        if not q_data:
            q_data = _read_recent_codex_quota_from_logs()
            src_note = "Codex 会话日志快照"
        if q_data and q_data.get("rows"):
            rows = list(q_data["rows"])
    elif atype == "antigravity":
        exe = _resolve_agy_exe(agent_info)
        if exe and Path(exe).exists():
            rc, out, _ = _run_model_probe_cmd([exe, "usage"], timeout=10.0)
            if rc == 0 and out:
                rows = _parse_agy_usage_rows(out, now)
                src_note = "Antigravity 官方额度"

    if rows:
        calc = compute_blocking_wakeup_time(
            agent_type=atype,
            model_override=model_override,
            quota_rows=rows,
            now=now,
            buffer_minutes=buffer_mins,
            fallback_wait_minutes=fallback_mins,
            exhausted_threshold_pct=5.0,
        )
        if calc.get("known_reset") or calc.get("blocking_windows"):
            reason = f"{src_note}：{calc['reason']}" if src_note else calc["reason"]
            return {
                "wakeup_at": calc["wakeup_at"],
                "reason": reason,
                "known_reset": bool(calc.get("known_reset")),
                "pool": calc.get("pool") or resolve_agent_quota_pool(atype, model_override),
                "blocking_windows": list(calc.get("blocking_windows") or []),
            }

    hint_dt = _parse_wakeup_hint_from_error(error_text, now)
    if hint_dt:
        wake_dt = max(now + timedelta(minutes=1), hint_dt + timedelta(minutes=buffer_mins))
        return {
            "wakeup_at": wake_dt,
            "reason": f"错误提示预计 {hint_dt.strftime('%m-%d %H:%M')} 恢复（+{buffer_mins} 分钟缓冲）",
            "known_reset": True,
            "pool": resolve_agent_quota_pool(atype, model_override),
            "blocking_windows": [],
        }

    wake_dt = now + timedelta(minutes=fallback_mins)
    return {
        "wakeup_at": wake_dt,
        "reason": f"未检测到精确重置时间，按策略将在 {fallback_mins} 分钟后复查额度",
        "known_reset": False,
        "pool": resolve_agent_quota_pool(atype, model_override),
        "blocking_windows": [],
    }


def _resolve_quota_wakeup_time(
    agent_type: str,
    agent_info: Dict[str, Any],
    error_text: str,
    policy: Dict[str, Any],
    now_dt: Optional[datetime] = None,
    *,
    model_override: str = "",
    quota_info: Optional[Dict[str, Any]] = None,
) -> Tuple[datetime, str]:
    details = _resolve_quota_wakeup_details(
        agent_type,
        agent_info,
        error_text,
        policy,
        now_dt,
        model_override=model_override,
        quota_info=quota_info,
    )
    return (details["wakeup_at"], details["reason"])


class GroupChatService:
    """Orchestrates multi-agent group chats with Lead/Sub-Agent delegation."""

    def __init__(
        self,
        app: Any,
        custom_executor: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.app = app
        self._custom_executor = custom_executor
        self._now_fn: Callable[[], datetime] = lambda: datetime.now().astimezone()
        self._quota_provider: Optional[Callable[[str, bool], Dict[str, Any]]] = None
        self._cli_capability_provider: Optional[Callable[[str, str], Dict[str, Any]]] = None
        self._lock = threading.RLock()
        self._active_runs: Dict[str, _ActiveRun] = {}
        self._queued_messages: Dict[str, List[Dict[str, Any]]] = {}
        self._dispatching_mission_ids: set[str] = set()
        self._session_locks: Dict[str, threading.Lock] = {}
        # A final response is visible before the Codex CLI has released its writer.
        self._finishing_codex: Dict[str, subprocess.Popen] = {}
        self._budget_pool_locks: Dict[Tuple[str, str], threading.Lock] = {}
        self._schedule_locks: Dict[str, threading.Lock] = {}
        self._tls = threading.local()
        self._agent_cache: Optional[Dict[str, Dict[str, Any]]] = None
        self._agent_cache_at: float = 0.0
        self._probe_lock = threading.Lock()
        self._probe_inflight: Optional[threading.Event] = None
        self._fast_probe_lock = threading.Lock()
        self._fast_agent_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._model_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._codex_cap_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._quota_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._quota_lock = threading.Lock()
        self._reconcile_startup_missions()
        self._sched_stop = threading.Event()
        self._sched_thread = threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name="edca-group-scheduler",
        )
        self._sched_thread.start()

    def _reconcile_startup_missions(self) -> None:
        """Reconcile orphaned `queued` DB rows ONLY once at service startup (never on read-path GET)."""
        try:
            for attr in ("main_db", "demo_db"):
                db = getattr(self.app, attr, None)
                if db is not None and hasattr(db, "reconcile_orphaned_queued_missions_on_startup"):
                    db.reconcile_orphaned_queued_missions_on_startup()
        except Exception:
            pass

    @staticmethod
    def _merge_ordered_unique_followups(*lists: Any) -> List[str]:
        out: List[str] = []
        for seq in lists:
            if not isinstance(seq, list):
                continue
            for item in seq:
                s = str(item or "").strip()
                if s and s not in out:
                    out.append(s)
        return out

    def _append_mission_pending_followup(self, mission_id: str, followup_text: str) -> None:
        mid = str(mission_id or "").strip()
        txt = str(followup_text or "").strip()
        if not mid or not txt:
            return
        try:
            db = self.app.active_db
            m = db.get_group_mission(mid)
            if not m:
                return
            cp = dict(m.get("checkpoint") or {})
            merged = self._merge_ordered_unique_followups(cp.get("pending_followups") or [], [txt])
            cp["pending_followups"] = merged
            db.update_group_mission(mid, {"checkpoint": cp})
        except Exception:
            pass

    def _ack_mission_pending_followups(self, mission_id: str, consumed_items: List[str]) -> None:
        mid = str(mission_id or "").strip()
        if not mid or not consumed_items:
            return
        try:
            db = self.app.active_db
            m = db.get_group_mission(mid)
            if not m:
                return
            cp = dict(m.get("checkpoint") or {})
            cur = [str(x or "").strip() for x in (cp.get("pending_followups") or []) if str(x or "").strip()]
            if not cur:
                return
            rem = list(cur)
            for c in consumed_items:
                cs = str(c or "").strip()
                if cs in rem:
                    rem.remove(cs)
            if rem != cur:
                cp["pending_followups"] = rem
                db.update_group_mission(mid, {"checkpoint": cp})
        except Exception:
            pass

    def _attach_unconsumed_followups_to_checkpoint(
        self,
        mission_id: str,
        run: Optional[_ActiveRun],
        base_checkpoint: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Coexist unconsumed interjects alongside step checkpoint without overwriting step progress."""
        existing_cp: Dict[str, Any] = {}
        if mission_id:
            try:
                m = self.app.active_db.get_group_mission(mission_id)
                if m and isinstance(m.get("checkpoint"), dict):
                    existing_cp = dict(m["checkpoint"])
            except Exception:
                existing_cp = {}
        merged = dict(base_checkpoint) if isinstance(base_checkpoint, dict) else dict(existing_cp)
        if "wakeup_step_retries" in existing_cp and "wakeup_step_retries" not in merged:
            merged["wakeup_step_retries"] = dict(existing_cp.get("wakeup_step_retries") or {})
        run_fus = run.peek_followups() if run is not None else []
        merged_fus = self._merge_ordered_unique_followups(
            existing_cp.get("pending_followups") or [],
            merged.get("pending_followups") or [],
            run_fus,
        )
        if merged_fus:
            merged["pending_followups"] = merged_fus
        return merged

    def _now(self) -> datetime:
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.astimezone()
        return now

    def _get_budget_pool_lock(self, agent_type: str, pool: str) -> threading.Lock:
        key = (str(agent_type or "").strip().lower(), str(pool or "").strip().lower())
        with self._lock:
            lk = self._budget_pool_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._budget_pool_locks[key] = lk
            return lk

    def _get_schedule_lock(self, schedule_id: str) -> threading.Lock:
        key = str(schedule_id or "").strip()
        with self._lock:
            lk = self._schedule_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._schedule_locks[key] = lk
            return lk

    @staticmethod
    def _norm_dir_key(path_str: str) -> str:
        s = str(path_str or "").strip()
        if not s:
            return ""
        try:
            return os.path.normcase(os.path.normpath(os.path.abspath(s)))
        except Exception:
            return os.path.normcase(s)

    @classmethod
    def _norm_dir_list(cls, items: Any) -> List[str]:
        if not isinstance(items, list):
            return []
        return sorted({cls._norm_dir_key(str(x)) for x in items if str(x or "").strip()})

    def _get_live_quota_for_agent(self, agent_type: str, *, refresh: bool = True) -> Dict[str, Any]:
        atype = str(agent_type or "").strip().lower()
        if self._quota_provider is not None:
            try:
                res = self._quota_provider(atype, refresh)
                if isinstance(res, dict):
                    return res
            except Exception as exc:
                return {
                    "agent_type": atype,
                    "quota_available": False,
                    "quota_stale": False,
                    "quota_status": f"quota probe unavailable: {type(exc).__name__}: {exc}",
                    "quota_rows": [],
                }
        meta = SUPPORTED_GROUP_AGENTS.get(atype) or {"display_name": atype}
        info = self._resolve_agent_info_fast(atype)
        now_ms = int(self._now().timestamp() * 1000)
        return self._probe_single_agent_quota(atype, meta, info, now_ms)

    def _get_effort_capability(self, agent_type: str, model_override: str = "") -> Dict[str, Any]:
        atype = str(agent_type or "").strip().lower()
        if self._cli_capability_provider is not None:
            try:
                cap = self._cli_capability_provider(atype, model_override)
                if isinstance(cap, dict):
                    return cap
            except Exception:
                pass
        if atype == "codex":
            now_m = time.monotonic()
            cached = self._codex_cap_cache
            if cached is None or (now_m - cached[0]) >= 300.0:
                try:
                    disc = _discover_codex_models()
                except Exception:
                    disc = {}
                self._codex_cap_cache = (now_m, disc)
            else:
                disc = cached[1]
            base_model, _ = parse_member_model_and_effort("codex", model_override)
            target_model = base_model or str(disc.get("default_model") or "")
            models = disc.get("models") or []
            if target_model:
                for m in models:
                    if isinstance(m, dict) and m.get("id") == target_model and m.get("efforts"):
                        return {
                            "supported": True,
                            "efforts": list(m["efforts"]),
                            "note": "",
                        }
            return {
                "supported": True,
                "efforts": list(CODEX_DEFAULT_EFFORTS),
                "note": "",
            }
        if atype == "antigravity":
            embedded = extract_model_embedded_effort("antigravity", model_override)
            if embedded:
                base_m, _ = parse_member_model_and_effort("antigravity", model_override)
                return {
                    "supported": False,
                    "efforts": [embedded],
                    "embedded_effort": embedded,
                    "note": f"模型 {base_m} 已内置思考强度 {embedded}，不再额外传递 --effort",
                }
            info = self._resolve_agent_info_fast("antigravity")
            return _probe_agy_effort_capability(info)
        return {
            "supported": False,
            "efforts": [],
            "note": f"{atype} 暂不支持动态思考强度参数，已沿用默认设置",
        }

    def shutdown(self) -> None:
        self._sched_stop.set()
        with self._lock:
            runs = list(self._active_runs.values())
        for r in runs:
            r.cancel()

    @staticmethod
    def _normalize_daily_time(raw: str) -> str:
        text = str(raw or "").strip()
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
        if not m:
            return "09:00"
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return "09:00"
        return f"{hh:02d}:{mm:02d}"

    @classmethod
    def compute_next_run(
        cls,
        schedule_type: str,
        daily_time: str = "09:00",
        interval_minutes: int = 180,
        now_dt: Optional[datetime] = None,
    ) -> str:
        now = now_dt or datetime.now().astimezone()
        if now.tzinfo is None:
            now = now.astimezone()
        if schedule_type == "daily":
            hhmm = cls._normalize_daily_time(daily_time)
            hh, mm = int(hhmm[:2]), int(hhmm[3:])
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now:
                target = target + timedelta(days=1)
            return target.isoformat(timespec="seconds")
        if schedule_type == "once":
            return (now + timedelta(minutes=60)).isoformat(timespec="seconds")
        mins = max(5, min(10080, int(interval_minutes or 180)))
        return (now + timedelta(minutes=mins)).isoformat(timespec="seconds")

    def _scheduler_loop(self) -> None:
        # Initial short wait so daemon finishes booting before first poll.
        if self._sched_stop.wait(5.0):
            return
        while not self._sched_stop.is_set():
            try:
                self.poll_due_schedules()
            except Exception:
                pass
            if self._sched_stop.wait(15.0):
                return

    def poll_due_schedules(self, now_dt: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Check and trigger any enabled group schedules whose next_run_at <= now."""
        now = now_dt or self._now()
        if now.tzinfo is None:
            now = now.astimezone()
        db = getattr(self.app, "active_db", None)
        if db is None:
            return []
        triggered: List[Dict[str, Any]] = []
        for sched in db.list_group_schedules():
            if not sched.get("enabled"):
                continue
            raw_next = str(sched.get("next_run_at") or "").strip()
            if not raw_next:
                next_iso = self.compute_next_run(
                    sched.get("schedule_type", "interval"),
                    sched.get("daily_time", "09:00"),
                    int(sched.get("interval_minutes") or 180),
                    now,
                )
                db.update_group_schedule(sched["schedule_id"], {"next_run_at": next_iso})
                continue
            try:
                due_dt = datetime.fromisoformat(raw_next)
                if due_dt.tzinfo is None:
                    due_dt = due_dt.replace(tzinfo=now.tzinfo)
            except ValueError:
                next_iso = self.compute_next_run(
                    sched.get("schedule_type", "interval"),
                    sched.get("daily_time", "09:00"),
                    int(sched.get("interval_minutes") or 180),
                    now,
                )
                db.update_group_schedule(sched["schedule_id"], {"next_run_at": next_iso})
                continue
            if due_dt <= now:
                res = self._execute_schedule(sched, now, advance_next=True)
                triggered.append(res)
        return triggered

    def _validate_wakeup_environment(
        self,
        *,
        schedule_id: str,
        group_id: str,
        mission_id: str,
        wmeta: Dict[str, Any],
        now: datetime,
        check_schedule: bool = True,
        check_due: bool = True,
    ) -> Dict[str, Any]:
        """Re-read live schedule, policy, group, mission, workspace, extra dirs, permissions & member pool."""
        db = self.app.active_db
        live_sched = None
        if check_schedule:
            live_sched = db.get_group_schedule(schedule_id)
            if not live_sched or live_sched.get("group_id") != group_id:
                return {"ok": False, "code": "schedule_deleted", "error": "唤醒预约已被删除，终止自动唤醒。", "disable": False}
            if not live_sched.get("enabled"):
                return {"ok": False, "code": "schedule_disabled", "error": "唤醒预约已停用或已被其他调度消费，终止自动唤醒。", "disable": False}
            if str(live_sched.get("schedule_kind") or "") != "quota_wakeup":
                return {"ok": False, "code": "schedule_kind_changed", "error": "预约类型已变更，终止自动唤醒。", "disable": False}
            if check_due:
                raw_n = str(live_sched.get("next_run_at") or "").strip()
                if raw_n:
                    try:
                        due_dt = datetime.fromisoformat(raw_n)
                        if due_dt.tzinfo is None:
                            due_dt = due_dt.replace(tzinfo=now.tzinfo)
                        if due_dt > now:
                            return {"ok": False, "code": "not_due_yet", "error": "唤醒预约已延期尚未到期。", "disable": False}
                    except Exception:
                        pass

        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "code": "group_deleted", "error": "群组已不存在，自动唤醒已失效。", "disable": True}

        policy = self.get_group_policy(group_id)
        if not policy.get("quota_auto_wakeup", True):
            return {"ok": False, "code": "cancelled_policy", "error": "群聊已关闭额度恢复自动唤醒策略，取消本次唤醒。", "disable": True}

        mission = db.get_group_mission(mission_id) if mission_id else None
        if not mission or mission.get("group_id") != group_id:
            return {"ok": False, "code": "mission_missing", "error": "对应任务记录不存在，自动唤醒已作废。", "disable": True}

        mstatus = str(mission.get("status") or "")
        if mstatus in ("paused_budget", "paused_untrackable"):
            return {"ok": False, "code": "blocked_task_budget", "error": "任务因用户设定的任务预算上限/无法核算暂停，禁止通过额度唤醒绕过。", "disable": True}
        if mstatus in ("cancelled", "completed"):
            return {"ok": False, "code": f"mission_{mstatus}", "error": f"任务已处于 {mstatus} 状态，旧唤醒已失效。", "disable": True}
        if mstatus != "paused_quota":
            return {"ok": False, "code": "mission_not_waiting_quota", "error": f"任务当前状态为 {mstatus}，无需执行额度唤醒。", "disable": True}

        max_calls = mission.get("max_calls")
        if max_calls is not None and int(mission.get("calls_used") or 0) >= int(max_calls):
            msg = f"用户设定的任务调用次数上限已耗尽（{mission['calls_used']}/{max_calls} 次），禁止自动唤醒绕过。"
            db.update_group_mission(mission_id, {"status": "paused_budget", "pause_kind": "budget_calls", "pause_reason": msg})
            return {"ok": False, "code": "blocked_task_budget", "error": msg, "disable": True}

        # Check workspace_dir & extra_workspaces unchanged since schedule snapshot
        orig_ws = self._norm_dir_key(str(wmeta.get("workspace_dir") or ""))
        cur_ws = self._norm_dir_key(str(group.get("workspace_dir") or ""))
        if orig_ws and cur_ws != orig_ws:
            return {
                "ok": False,
                "code": "workspace_changed",
                "error": f"群聊工作目录已变更（原：{wmeta.get('workspace_dir')} → 现：{group.get('workspace_dir')}），已停止自动唤醒，请人工确认后手动继续。",
                "disable": True,
                "notify_user": True,
            }
        if "extra_workspaces" in wmeta:
            orig_extras = self._norm_dir_list(wmeta.get("extra_workspaces"))
            cur_extras = self._norm_dir_list(policy.get("extra_workspaces"))
            if cur_extras != orig_extras:
                return {
                    "ok": False,
                    "code": "extra_workspaces_changed",
                    "error": "群聊附加工作目录已变更，为安全起见已停止自动唤醒，请人工确认后手动继续。",
                    "disable": True,
                    "notify_user": True,
                }

        orig_access = str(wmeta.get("access_mode") or "").strip()
        cur_access = str(group.get("access_mode") or "").strip()
        if orig_access and cur_access != orig_access:
            if not (orig_access != "read_only" and cur_access == "read_only"):
                return {
                    "ok": False,
                    "code": "permission_changed",
                    "error": f"群聊执行权限已变更（{orig_access} → {cur_access}），已停止自动唤醒，请人工确认。",
                    "disable": True,
                    "notify_user": True,
                }

        members = [m for m in db.list_group_members(group_id) if m.get("enabled")]
        if not members:
            return {"ok": False, "code": "no_enabled_members", "error": "群聊已无可用成员，取消自动唤醒。", "disable": True}
        exhausted_mid = str(wmeta.get("exhausted_member_id") or (live_sched or {}).get("target_member_id") or "").strip()
        check_member = next((m for m in members if m["member_id"] == exhausted_mid), None)
        if exhausted_mid and check_member is None:
            return {"ok": False, "code": "member_removed", "error": "原受限成员已移除或停用，取消自动唤醒。", "disable": True, "notify_user": True}
        if check_member is None:
            check_member = next((m for m in members if m.get("role") == "lead"), members[0])

        orig_atype = str(wmeta.get("agent_type") or "").strip().lower()
        cur_atype = str(check_member.get("agent_type") or "").strip().lower()
        if orig_atype and cur_atype and cur_atype != orig_atype:
            return {
                "ok": False,
                "code": "member_agent_changed",
                "error": "目标成员的 Agent 类型已变更，已停止自动唤醒，请人工确认。",
                "disable": True,
                "notify_user": True,
            }
        orig_pool = str(wmeta.get("pool") or "").strip().lower()
        cur_pool = resolve_agent_quota_pool(cur_atype or orig_atype, str(check_member.get("model_override") or ""))
        if orig_pool and cur_pool != orig_pool:
            return {
                "ok": False,
                "code": "member_pool_changed",
                "error": f"成员模型池已变更（{orig_pool} → {cur_pool}），已停止自动唤醒，请人工确认。",
                "disable": True,
                "notify_user": True,
            }

        return {
            "ok": True,
            "schedule": live_sched,
            "group": group,
            "policy": policy,
            "mission": mission,
            "member": check_member,
        }

    def _execute_quota_wakeup_schedule(
        self,
        sched: Dict[str, Any],
        now: datetime,
    ) -> Dict[str, Any]:
        """Re-verify quota, policy, mission budget, cancel status, workspace, members & permissions before AND after probe."""
        db = self.app.active_db
        sid = sched["schedule_id"]
        gid = sched["group_id"]
        mid = str(sched.get("mission_id") or "").strip()
        wmeta = dict(sched.get("wakeup_meta") or {})
        sched_lock = self._get_schedule_lock(sid)

        if not sched_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "reason": "concurrent_wakeup_inflight", "schedule": sched}

        try:
            def _stop_sched(ver: Dict[str, Any]) -> Dict[str, Any]:
                code = str(ver.get("code") or "invalidated")
                err_msg = str(ver.get("error") or "自动唤醒已取消。")
                upd = sched
                if ver.get("disable"):
                    live_s = db.get_group_schedule(sid)
                    if live_s:
                        upd = db.update_group_schedule(sid, {
                            "enabled": False,
                            "next_run_at": "",
                            "last_run_at": now.isoformat(timespec="seconds"),
                            "last_status": code,
                            "last_error": err_msg,
                        }) or live_s
                if ver.get("notify_user"):
                    try:
                        if mid and db.get_group_mission(mid):
                            db.update_group_mission(mid, {"pause_reason": err_msg})
                        if db.get_group(gid):
                            db.add_group_message(
                                group_id=gid,
                                sender_type="system",
                                sender_name="系统",
                                content=f"🛑 {err_msg}",
                                meta={"quota_wakeup_stopped": True, "reason": code, "mission_id": mid, "schedule_id": sid},
                            )
                    except Exception:
                        pass
                return {"ok": False, "skipped": True, "reason": code, "error": err_msg, "schedule": upd, "model_invoked": False}

            # Step A: Pre-probe validation
            pre = self._validate_wakeup_environment(
                schedule_id=sid, group_id=gid, mission_id=mid, wmeta=wmeta, now=now, check_schedule=True, check_due=True
            )
            if not pre["ok"]:
                return _stop_sched(pre)

            live_sched = pre["schedule"]
            policy = pre["policy"]
            check_member = pre["member"]
            expected_next = str(live_sched.get("next_run_at") or "")

            # Defer cleanly if group is busy (do NOT burn retry count)
            with self._lock:
                is_busy = gid in self._active_runs
            if is_busy:
                next_iso = (now + timedelta(minutes=5)).isoformat(timespec="seconds")
                upd = db.update_group_schedule(sid, {
                    "enabled": True,
                    "next_run_at": next_iso,
                    "last_status": "deferred_busy",
                    "last_error": "到点时群聊正忙，已自动顺延 5 分钟等待复核",
                }) or live_sched
                return {"ok": False, "skipped": True, "reason": "deferred_busy", "error": upd["last_error"], "schedule": upd, "model_invoked": False}

            # Step B: Live quota probe (may take seconds; state may change concurrently!)
            atype = str(wmeta.get("agent_type") or check_member.get("agent_type") or "").strip().lower()
            model_ov = str(wmeta.get("model_override") or check_member.get("model_override") or "")
            try:
                buf_mins = max(0, min(60, int(policy.get("quota_wakeup_buffer_minutes") if policy.get("quota_wakeup_buffer_minutes") is not None else 3)))
            except Exception:
                buf_mins = 3
            try:
                fb_mins = max(5, min(720, int(policy.get("quota_fallback_wait_minutes") or 60)))
            except Exception:
                fb_mins = 60

            q_info = self._get_live_quota_for_agent(atype, refresh=True)

            # Step C: Post-probe FULL re-validation (catches policy off, schedule deleted/disabled, workspace/member changed during probe!)
            post = self._validate_wakeup_environment(
                schedule_id=sid, group_id=gid, mission_id=mid, wmeta=wmeta, now=now, check_schedule=True, check_due=True
            )
            if not post["ok"]:
                return _stop_sched(post)

            live_sched = post["schedule"]
            live_mission = post["mission"]
            policy = post["policy"]

            rec = evaluate_quota_recovery(
                agent_type=atype,
                model_override=model_ov,
                quota_info=q_info,
                now=now,
                buffer_minutes=buf_mins,
                fallback_wait_minutes=fb_mins,
            )
            skey = str(live_sched.get("step_key") or wmeta.get("step_key") or "default")
            cp = dict(live_mission.get("checkpoint") or {})
            step_retries = dict(cp.get("wakeup_step_retries") or {})
            cur_retries = max(
                int(live_sched.get("retry_count") or 0),
                int(live_mission.get("wakeup_retries_used") or 0),
                int(step_retries.get(skey) or 0),
            )
            max_retries = max(1, int(live_sched.get("max_retries") or live_mission.get("wakeup_max_retries") or policy.get("quota_max_retries") or 6))

            if not rec.get("recovered"):
                retry_used = cur_retries + 1
                step_retries[skey] = retry_used
                cp["wakeup_step_retries"] = step_retries
                if retry_used >= max_retries:
                    exhausted_msg = f"额度复核已达到最大重试次数（{retry_used}/{max_retries}），仍未恢复（{rec['reason']}），已停止自动唤醒，请稍后手动继续。"
                    db.update_group_mission(mid, {
                        "wakeup_retries_used": retry_used,
                        "checkpoint": cp,
                        "pause_reason": exhausted_msg,
                    })
                    db.update_group_schedule(sid, {
                        "enabled": False,
                        "next_run_at": "",
                        "retry_count": retry_used,
                        "last_run_at": now.isoformat(timespec="seconds"),
                        "last_status": "retries_exhausted",
                        "last_error": exhausted_msg,
                    })
                    db.add_group_message(
                        group_id=gid,
                        sender_type="system",
                        sender_name="系统",
                        content=f"⏸️ {exhausted_msg}",
                        meta={"quota_wakeup_exhausted": True, "mission_id": mid, "schedule_id": sid},
                    )
                    return {"ok": False, "skipped": True, "reason": "retries_exhausted", "error": exhausted_msg, "schedule": db.get_group_schedule(sid) or live_sched, "model_invoked": False}
                next_dt = rec.get("next_wakeup_at") or (now + timedelta(minutes=fb_mins))
                if next_dt <= now:
                    next_dt = now + timedelta(minutes=fb_mins)
                next_iso = next_dt.isoformat(timespec="seconds")
                wmeta["last_check_reason"] = rec["reason"]
                wmeta["remaining_retries"] = max(0, max_retries - retry_used)
                upd = db.update_group_schedule(sid, {
                    "enabled": True,
                    "next_run_at": next_iso,
                    "retry_count": retry_used,
                    "last_run_at": now.isoformat(timespec="seconds"),
                    "last_status": "waiting_quota",
                    "last_error": rec["reason"],
                    "wakeup_meta": wmeta,
                }) or live_sched
                db.update_group_mission(mid, {
                    "wakeup_retries_used": retry_used,
                    "checkpoint": cp,
                    "pause_reason": f"{rec['reason']}（下次复查：{next_dt.strftime('%Y-%m-%d %H:%M')}，剩余重试 {max_retries - retry_used} 次）",
                })
                return {
                    "ok": False,
                    "skipped": True,
                    "reason": "quota_not_recovered",
                    "error": rec["reason"],
                    "schedule": upd,
                    "model_invoked": False,
                }

            # Atomic DB claim (prevents deleted/disabled schedule or concurrent poller double launch, and increments cumulative retry!)
            claimed = db.claim_quota_wakeup_schedule(
                schedule_id=sid,
                group_id=gid,
                mission_id=mid,
                now_iso_str=now.isoformat(timespec="seconds"),
                expected_next_run_at=expected_next,
                increment_retry=True,
            )
            if not claimed:
                return {"ok": False, "skipped": True, "reason": "claim_rejected", "error": "预约已被删除、停用或已由其他调度执行。", "schedule": sched, "model_invoked": False}

            res = self.resume_mission(gid, mid, trigger="quota_wakeup", expected_wakeup_meta=wmeta)
            if not res.get("ok"):
                if res.get("busy"):
                    # Group turned busy between check and launch -> defer without losing schedule
                    db.update_group_schedule(sid, {
                        "enabled": True,
                        "next_run_at": (now + timedelta(minutes=5)).isoformat(timespec="seconds"),
                        "retry_count": cur_retries,
                        "last_status": "deferred_busy",
                        "last_error": str(res.get("error") or "群聊正忙，已顺延 5 分钟"),
                    })
                    db.update_group_mission(mid, {"wakeup_retries_used": cur_retries})
                else:
                    db.update_group_schedule(sid, {"last_status": "error", "last_error": str(res.get("error") or "恢复任务失败")})
            return {"ok": bool(res.get("ok")), "run_id": res.get("run_id"), "mission_id": mid, "error": res.get("error"), "schedule": db.get_group_schedule(sid) or claimed}
        finally:
            sched_lock.release()

    def _execute_schedule(
        self,
        sched: Dict[str, Any],
        now_dt: Optional[datetime] = None,
        *,
        advance_next: bool = True,
    ) -> Dict[str, Any]:
        now = now_dt or self._now()
        if now.tzinfo is None:
            now = now.astimezone()
        if str(sched.get("schedule_kind") or "manual") == "quota_wakeup" and str(sched.get("mission_id") or "").strip():
            return self._execute_quota_wakeup_schedule(sched, now)
        db = self.app.active_db
        sid = sched["schedule_id"]
        gid = sched["group_id"]
        stype_cur = str(sched.get("schedule_type") or "interval").strip().lower()
        is_once = stype_cur == "once"
        patch: Dict[str, Any] = {}
        if advance_next:
            if is_once:
                patch["enabled"] = False
                patch["next_run_at"] = ""
            else:
                patch["next_run_at"] = self.compute_next_run(
                    stype_cur,
                    sched.get("daily_time", "09:00"),
                    int(sched.get("interval_minutes") or 180),
                    now,
                )
        with self._lock:
            is_busy = gid in self._active_runs
        if is_busy:
            if is_once:
                # Never drop a one-shot wakeup when the group is momentarily busy
                patch["enabled"] = True
                patch["next_run_at"] = (now + timedelta(minutes=5)).isoformat(timespec="seconds")
                patch["last_status"] = "deferred_busy"
                patch["last_error"] = "唤醒时群聊正忙，已自动顺延 5 分钟重试"
            else:
                patch["last_status"] = "skipped_busy"
                patch["last_error"] = "触发时群聊正在执行其他任务，已跳过本次执行"
            updated = db.update_group_schedule(sid, patch) or sched
            return {"ok": False, "skipped": True, "error": patch["last_error"], "schedule": updated}
        title = str(sched.get("title") or "定时任务").strip()
        prompt = str(sched.get("prompt") or "").strip()
        target_mid = str(sched.get("target_member_id") or "").strip() or None
        advance_goals = bool(sched.get("advance_goals", False))
        if advance_goals:
            goals = db.list_group_goals(gid)
            remaining = [g for g in goals if g.get("status") in ("todo", "in_progress")]
            if goals and not remaining:
                patch["enabled"] = False
                patch["next_run_at"] = ""
                patch["last_status"] = "ok"
                patch["last_error"] = "所有长期目标已完成，已自动暂停定时任务"
                updated = db.update_group_schedule(sid, patch) or sched
                db.add_group_message(
                    group_id=gid,
                    sender_type="system",
                    sender_name="系统",
                    content=f"定时任务「{title}」检测到长期目标清单已全部完成，已自动暂停调度。",
                )
                return {"ok": True, "skipped": True, "schedule": updated}
            content = f"【定时接力 · {title}】\n{prompt}" if prompt else f"【定时接力 · {title}】自动推进未完成的长期目标清单。"
            res = self.send_user_message(gid, content, target_member_id=target_mid, mode="goal", max_steps=3)
        else:
            content = f"【定时任务 · {title}】\n{prompt}" if prompt else f"【定时任务 · {title}】"
            res = self.send_user_message(gid, content, target_member_id=target_mid)
        patch["last_run_at"] = now.isoformat(timespec="seconds")
        if res.get("ok"):
            patch["last_status"] = "ok"
            patch["last_error"] = ""
            patch["run_count"] = int(sched.get("run_count") or 0) + 1
        else:
            patch["last_status"] = "error"
            patch["last_error"] = str(res.get("error") or "触发失败")
        updated = db.update_group_schedule(sid, patch) or sched
        return {"ok": bool(res.get("ok")), "run_id": res.get("run_id"), "error": res.get("error"), "schedule": updated}

    def list_group_schedules(self, group_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        if not db.get_group(group_id):
            return {"ok": False, "error": "群聊不存在。", "schedules": []}
        return {"ok": True, "schedules": db.list_group_schedules(group_id)}

    def create_group_schedule(self, group_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        if not db.get_group(group_id):
            return {"ok": False, "error": "群聊不存在。"}
        title = str(body.get("title") or "").strip()
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "error": "定时任务指令内容不能为空。"}
        if not title:
            title = prompt[:24]
        stype = str(body.get("schedule_type") or "interval").strip().lower()
        if stype not in ("daily", "interval", "once"):
            return {"ok": False, "error": "schedule_type 必须为 daily、interval 或 once。"}
        daily_time = self._normalize_daily_time(str(body.get("daily_time") or "09:00"))
        try:
            interval_minutes = max(5, min(10080, int(body.get("interval_minutes") or 180)))
        except (TypeError, ValueError):
            interval_minutes = 180
        enabled = bool(body.get("enabled", True))
        advance_goals = bool(body.get("advance_goals", False))
        target_mid = str(body.get("target_member_id") or "").strip()
        if target_mid and not any(m["member_id"] == target_mid for m in db.list_group_members(group_id)):
            target_mid = ""
        if stype == "once":
            raw_at = str(body.get("next_run_at") or "").strip()
            next_run_at = ""
            if enabled:
                if raw_at:
                    try:
                        dt = datetime.fromisoformat(raw_at.replace(" ", "T").replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
                        dt = dt.astimezone()
                        next_run_at = dt.isoformat(timespec="seconds")
                    except Exception:
                        next_run_at = ""
                if not next_run_at:
                    next_run_at = self.compute_next_run("once", daily_time, interval_minutes)
        else:
            next_run_at = self.compute_next_run(stype, daily_time, interval_minutes) if enabled else ""
        created = db.create_group_schedule(
            group_id=group_id,
            title=title,
            prompt=prompt,
            schedule_type=stype,
            daily_time=daily_time,
            interval_minutes=interval_minutes,
            target_member_id=target_mid,
            enabled=enabled,
            advance_goals=advance_goals,
            next_run_at=next_run_at,
        )
        return {"ok": True, "schedule": created}

    def update_group_schedule(self, group_id: str, schedule_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_schedule(schedule_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "定时任务不存在。"}
        patch: Dict[str, Any] = {}
        if "title" in body:
            t = str(body.get("title") or "").strip()
            if t:
                patch["title"] = t
        if "prompt" in body:
            p = str(body.get("prompt") or "").strip()
            if not p:
                return {"ok": False, "error": "定时任务指令内容不能为空。"}
            patch["prompt"] = p
        if "schedule_type" in body:
            st = str(body.get("schedule_type") or "").strip().lower()
            if st not in ("daily", "interval", "once"):
                return {"ok": False, "error": "schedule_type 必须为 daily、interval 或 once。"}
            patch["schedule_type"] = st
        if "next_run_at" in body and (patch.get("schedule_type", cur["schedule_type"]) == "once"):
            raw_at = str(body.get("next_run_at") or "").strip()
            if raw_at:
                try:
                    dt = datetime.fromisoformat(raw_at.replace(" ", "T").replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
                    patch["next_run_at"] = dt.astimezone().isoformat(timespec="seconds")
                except Exception:
                    pass
        if "daily_time" in body:
            patch["daily_time"] = self._normalize_daily_time(str(body.get("daily_time") or "09:00"))
        if "interval_minutes" in body:
            try:
                patch["interval_minutes"] = max(5, min(10080, int(body.get("interval_minutes") or 180)))
            except (TypeError, ValueError):
                pass
        if "target_member_id" in body:
            tmid = str(body.get("target_member_id") or "").strip()
            if tmid and not any(m["member_id"] == tmid for m in db.list_group_members(group_id)):
                tmid = ""
            patch["target_member_id"] = tmid
        if "enabled" in body:
            patch["enabled"] = bool(body.get("enabled"))
        if "advance_goals" in body:
            patch["advance_goals"] = bool(body.get("advance_goals"))

        final_enabled = patch.get("enabled", cur["enabled"])
        final_type = patch.get("schedule_type", cur["schedule_type"])
        timing_changed = any(k in patch for k in ("schedule_type", "daily_time", "interval_minutes", "enabled"))
        if timing_changed:
            if final_enabled:
                if final_type == "once" and patch.get("next_run_at"):
                    pass
                else:
                    patch["next_run_at"] = self.compute_next_run(
                        final_type,
                        patch.get("daily_time", cur["daily_time"]),
                        int(patch.get("interval_minutes", cur["interval_minutes"])),
                    )
            else:
                patch["next_run_at"] = ""
        updated = db.update_group_schedule(schedule_id, patch)
        return {"ok": True, "schedule": updated}

    def delete_group_schedule(self, group_id: str, schedule_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_schedule(schedule_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "定时任务不存在。"}
        ok = db.delete_group_schedule(schedule_id)
        return {"ok": ok, "schedule_id": schedule_id}

    def run_group_schedule_now(self, group_id: str, schedule_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_schedule(schedule_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "定时任务不存在。"}
        return self._execute_schedule(cur, advance_next=bool(cur.get("enabled")))

    # ---- Persistent Group Goals CRUD ----

    def list_group_goals(self, group_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        if not db.get_group(group_id):
            return {"ok": False, "error": "群聊不存在。", "goals": []}
        return {"ok": True, "goals": db.list_group_goals(group_id)}

    def create_group_goal(self, group_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        if not db.get_group(group_id):
            return {"ok": False, "error": "群聊不存在。"}
        valid_mids = {m["member_id"] for m in db.list_group_members(group_id)}
        # Support batch creation via {"items": [{title, acceptance, ...}, ...]}
        if isinstance(body.get("items"), list):
            created_list: List[Dict[str, Any]] = []
            for item in body["items"][:30]:
                if isinstance(item, str):
                    t = item.strip()
                    acc = ""
                    amid = ""
                elif isinstance(item, dict):
                    t = str(item.get("title") or "").strip()
                    acc = str(item.get("acceptance") or "").strip()
                    amid = str(item.get("assignee_member_id") or "").strip()
                else:
                    continue
                if not t:
                    continue
                if amid not in valid_mids:
                    amid = ""
                created_list.append(db.create_group_goal(group_id, t, acceptance=acc, assignee_member_id=amid))
            if not created_list:
                return {"ok": False, "error": "没有有效的目标条目。"}
            return {"ok": True, "goals": created_list}
        title = str(body.get("title") or "").strip()
        if not title:
            return {"ok": False, "error": "目标标题不能为空。"}
        acceptance = str(body.get("acceptance") or "").strip()
        amid = str(body.get("assignee_member_id") or "").strip()
        if amid not in valid_mids:
            amid = ""
        status = str(body.get("status") or "todo").strip()
        created = db.create_group_goal(group_id, title, acceptance=acceptance, assignee_member_id=amid, status=status)
        return {"ok": True, "goal": created}

    def update_group_goal(self, group_id: str, goal_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_goal(goal_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "目标不存在。"}
        patch: Dict[str, Any] = {}
        if "title" in body and str(body.get("title") or "").strip():
            patch["title"] = str(body["title"]).strip()
        if "acceptance" in body:
            patch["acceptance"] = str(body.get("acceptance") or "").strip()
        if "status" in body and body.get("status") in ("todo", "in_progress", "blocked", "done"):
            patch["status"] = body["status"]
        if "progress_note" in body:
            patch["progress_note"] = str(body.get("progress_note") or "").strip()
        if "assignee_member_id" in body:
            amid = str(body.get("assignee_member_id") or "").strip()
            if amid and not any(m["member_id"] == amid for m in db.list_group_members(group_id)):
                amid = ""
            patch["assignee_member_id"] = amid
        updated = db.update_group_goal(goal_id, patch)
        return {"ok": True, "goal": updated}

    def delete_group_goal(self, group_id: str, goal_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_goal(goal_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "目标不存在。"}
        ok = db.delete_group_goal(goal_id)
        return {"ok": ok, "goal_id": goal_id}

    # ---- Auto Context Compaction (60% threshold) ----

    AUTO_COMPACT_THRESHOLD_PCT: float = 60.0

    def _maybe_auto_compact_members(
        self,
        group_id: str,
        members: List[Dict[str, Any]],
        run: _ActiveRun,
        threshold_pct: float = 60.0,
    ) -> List[str]:
        """Auto-compact any member whose estimated context usage >= threshold_pct (default 60%)."""
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return []
        policy = self.get_group_policy(group_id)
        messages = db.list_group_messages(group_id, limit=300)
        compacted_names: List[str] = []
        synced_names: List[str] = []
        skipped_notes: List[str] = []
        exp_space_id = str(group.get("space_id") or "").strip()
        for m in members:
            stats = self._estimate_member_context(m, messages, policy)
            pct = float(stats.get("usage_pct") or 0.0)
            if pct >= threshold_pct:
                orig_sid = str(m.get("session_id") or "").strip()
                res = self.compact_member_context(group_id, m["member_id"], persist_memory=False, is_auto=True)
                if res.get("ok"):
                    compacted_names.append(m["display_name"])
                    run.add_log(f"上下文达 {pct:.1f}% (≥{int(threshold_pct)}%)，已自动压缩 {m['display_name']} 上下文")
                    digest = str(res.get("digest") or "").strip()
                    if digest:
                        allowed_types = _GROUP_AGENT_CONN_TYPES.get(str(m.get("agent_type") or "").strip().lower(), ())
                        try:
                            out_c = db.commit_group_memory_if_authorized(
                                group_id=group_id,
                                expected_space_id=exp_space_id,
                                member_id=str(m["member_id"]),
                                allowed_agent_types=allowed_types,
                                bound_real_session_id=orig_sid,
                                msg_sender_type="agent",
                                is_auto=True,
                                require_group_auto_save_flag=False,
                                summary="",
                                summary_template=f"[群聊自动压缩摘要 · {{group_name}}] {m['display_name']} 阶段进展",
                                verbatim_quote=digest,
                                source_agent="group_chat",
                                speaker="system",
                                kind="experience",
                                keywords=["上下文自动压缩", m["display_name"]],
                                keyword_include_group_name=True,
                                category="项目进展",
                                curation_status="local_auto",
                            )
                            if out_c.get("committed"):
                                synced_names.append(m["display_name"])
                            else:
                                r_txt = str(out_c.get("reason") or "skipped")
                                skipped_notes.append(f"{m['display_name']}({r_txt})")
                                run.add_log(f"自动压缩摘要未写入长期记忆（{m['display_name']}: {r_txt}）")
                        except Exception as exc:
                            skipped_notes.append(f"{m['display_name']}(write_error:{type(exc).__name__})")
                            run.add_log(f"自动压缩摘要写入异常（{m['display_name']}: {type(exc).__name__}）")
        if compacted_names:
            if synced_names and not skipped_notes:
                tail = f"摘要已同步至 EDCA 长期记忆（{', '.join(synced_names)}）。"
            elif synced_names and skipped_notes:
                tail = f"已同步：{', '.join(synced_names)}；未同步：{', '.join(skipped_notes)}。"
            elif skipped_notes:
                tail = f"未写入 EDCA 长期记忆（{', '.join(skipped_notes)}）。"
            else:
                tail = "无可写入摘要。"
            db.add_group_message(
                group_id=group_id,
                sender_type="system",
                sender_name="系统",
                run_id=run.run_id,
                content=f"上下文使用率达到 {int(threshold_pct)}% 阈值，已自动为 {', '.join(compacted_names)} 压缩上下文；{tail}",
                meta={
                    "auto_compact": True,
                    "threshold_pct": threshold_pct,
                    "memory_synced": synced_names,
                    "memory_skipped": skipped_notes,
                },
            )
        return compacted_names

    def _remember_codex_writer(self, proc, sid: str, stdout: bytes) -> None:
        if proc.poll() is not None:
            return
        actual_sid, _ = extract_session_and_text_from_jsonl("codex", stdout.decode("utf8", "replace"))
        with self._lock:
            for key, previous in list(self._finishing_codex.items()):
                if previous.poll() is not None:
                    self._finishing_codex.pop(key, None)
            for key in {sid, actual_sid}:
                if key:
                    self._finishing_codex[key] = proc

    def _wait_codex_writer(self, sid, run, timeout):
        with self._lock:
            previous = self._finishing_codex.get(sid)
        if previous is None:
            return True
        end = time.monotonic() + min(20, timeout)
        while previous.poll() is None:
            if time.monotonic() >= end or run.cancel_event.wait(.05):
                return False
        with self._lock:
            if self._finishing_codex.get(sid) is previous:
                self._finishing_codex.pop(sid, None)
        return True

    @staticmethod
    def _writer_rejected(sid, rc, stdout, stderr):
        # Only a failed session initialization for this exact thread can be retried.
        # Unknown events, tool/turn activity and ordinary timeouts are never replayed.
        if not sid or not rc:
            return False
        marker = "thread-store conflict: thread " + sid + " already has an active writer"
        for line in stdout.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                return False
            if not isinstance(event, dict) or event.get("type") != "error":
                return False
        diagnostic = stderr.decode("utf8", "replace")
        return any(marker in line and ("Failed to create session" in line or
                   "failed to initialize thread persistence" in line) for line in diagnostic.splitlines())

    def _get_session_lock(
        self,
        agent_type: str,
        session_id: str,
        *,
        member_id: str = "",
        access_mode: str = "workspace_write",
    ) -> threading.Lock:
        atype = (agent_type or "").strip().lower()
        clean_sid = (session_id or "").strip()
        clean_mid = (member_id or "").strip()
        if clean_sid:
            key = f"{atype}::{clean_sid}"
        elif (
            access_mode == "read_only"
            and atype in ("codex", "antigravity")
            and clean_mid
        ):
            key = f"{atype}::ephemeral::ro::{clean_mid}"
        else:
            key = f"{atype}::ephemeral"
        with self._lock:
            lk = self._session_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._session_locks[key] = lk
            return lk

    @staticmethod
    def _acquire_session_lock(
        sess_lock: threading.Lock,
        run: _ActiveRun,
        poll_interval: float = 0.05,
    ) -> bool:
        """Acquire session lock while remaining cancellable via run.cancel_event."""
        if run.cancel_event.is_set():
            return False
        if sess_lock.acquire(blocking=False):
            return True
        while not run.cancel_event.is_set():
            if sess_lock.acquire(timeout=poll_interval):
                if run.cancel_event.is_set():
                    sess_lock.release()
                    return False
                return True
        return False

    def _get_full_agent_cache(self, refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """Single-flight full agent probe with 45s TTL to avoid concurrent duplicate probes."""
        while True:
            wait_ev: Optional[threading.Event] = None
            with self._probe_lock:
                now = time.monotonic()
                if not refresh and self._agent_cache is not None and (now - self._agent_cache_at) < 45:
                    return self._agent_cache
                if self._probe_inflight is not None:
                    wait_ev = self._probe_inflight
                else:
                    ev = threading.Event()
                    self._probe_inflight = ev
                    break
            wait_ev.wait()
            with self._probe_lock:
                if self._agent_cache is not None:
                    return self._agent_cache

        try:
            raw = probe_local_agents()
            now_done = time.monotonic()
            with self._probe_lock:
                self._agent_cache = raw
                self._agent_cache_at = now_done
            with self._fast_probe_lock:
                for key in SUPPORTED_GROUP_AGENTS:
                    info = dict(raw.get(key) or {})
                    if info:
                        self._fast_agent_cache[key] = (now_done, info)
            return raw
        finally:
            with self._probe_lock:
                ev.set()
                if self._probe_inflight is ev:
                    self._probe_inflight = None

    def _resolve_agent_info_fast(self, agent_type: str) -> Dict[str, Any]:
        """Resolve executable info for a single agent without triggering full version/help probes."""
        atype = (agent_type or "").strip().lower()
        now = time.monotonic()
        with self._probe_lock:
            if self._agent_cache and atype in self._agent_cache:
                if self._agent_cache_at == 0.0 or (now - self._agent_cache_at) < 45:
                    return dict(self._agent_cache[atype] or {})
        with self._fast_probe_lock:
            now = time.monotonic()
            fast_entry = self._fast_agent_cache.get(atype)
            if fast_entry and (now - fast_entry[0]) < 45:
                cached_info = dict(fast_entry[1] or {})
                cached_path = str(cached_info.get("path") or "").strip()
                if not cached_path or Path(cached_path).exists():
                    return cached_info
            resolved = _quick_resolve_agent_info(atype)
            self._fast_agent_cache[atype] = (time.monotonic(), dict(resolved))
            return resolved

    def probe_agents(self, refresh: bool = False) -> Dict[str, Any]:
        raw = self._get_full_agent_cache(refresh=refresh)
        agents: List[Dict[str, Any]] = []
        for key, meta in SUPPORTED_GROUP_AGENTS.items():
            info = dict(raw.get(key) or {})
            agents.append({
                "agent_type": key,
                "display_name": meta["display_name"],
                "cli_label": meta["cli_label"],
                "session_flag": meta["session_flag"],
                "installed": bool(info.get("installed")),
                "path": info.get("path") or "",
                "version": info.get("version") or "",
                "session_resume_supported": bool((info.get("capabilities") or {}).get("session_resume_by_id", True)),
                "read_write_supported": bool(info.get("installed")),
            })
        return {"agents": agents}

    def list_agent_models(self, agent_type: str, refresh: bool = False) -> Dict[str, Any]:
        atype = (agent_type or "").strip().lower()
        if atype not in SUPPORTED_GROUP_AGENTS:
            return {"agent_type": atype, "models": [], "supports_reasoning_effort": False, "effort_options": [], "error": "仅支持 codex / antigravity / dsh"}
        now = time.monotonic()
        cached = self._model_cache.get(atype)
        if not refresh and cached and (now - cached[0]) < 120:
            return cached[1]
        if not self._agent_cache:
            self.probe_agents(refresh=False)
        agent_info = (self._agent_cache or {}).get(atype) or {}
        if atype == "codex":
            res = _discover_codex_models()
        elif atype == "antigravity":
            res = _discover_antigravity_models(agent_info)
        else:
            res = _discover_dsh_models(agent_info)
        if res.get("models"):
            self._model_cache[atype] = (now, res)
        else:
            self._model_cache.pop(atype, None)
        return res

    def list_local_sessions(self, agent_type: str, limit: int = 40) -> Dict[str, Any]:
        atype = (agent_type or "").strip().lower()
        if atype not in SUPPORTED_GROUP_AGENTS:
            return {"agent_type": atype, "sessions": [], "error": "仅支持 codex / antigravity / dsh"}
        sessions = discover_local_agent_sessions(atype, limit=limit)
        return {"agent_type": atype, "sessions": sessions}

    def list_groups(self) -> Dict[str, Any]:
        groups = self.app.active_db.list_groups()
        with self._lock:
            for g in groups:
                run = self._active_runs.get(g["group_id"])
                g["active_run"] = run.snapshot() if run else None
                if run:
                    g["status"] = "running"
        return {"groups": groups}

    def _policy_file(self, group_id: str) -> Path:
        root = Path(self.app.paths.root_data_dir) / "group_policies"
        root.mkdir(parents=True, exist_ok=True)
        safe_gid = re.sub(r"[^a-zA-Z0-9_-]", "_", group_id or "default")
        return root / f"{safe_gid}.json"

    def get_group_policy(self, group_id: str) -> Dict[str, Any]:
        default_policy: Dict[str, Any] = {
            "extra_workspaces": [],
            "allow_network": False,
            "confirm_tool_install": True,
            "agent_timeout_minutes": 240,
            "watchdog_check_minutes": 20,
            "full_access_confirmed": False,
            "member_digests": {},
            "auto_effort_enabled": False,
            "quota_auto_wakeup": True,
            "quota_wakeup_buffer_minutes": 3,
            "quota_fallback_wait_minutes": 60,
            "quota_max_retries": 6,
        }
        fp = self._policy_file(group_id)
        if fp.is_file():
            try:
                loaded = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    default_policy.update(loaded)
            except Exception:
                pass
        if not isinstance(default_policy.get("extra_workspaces"), list):
            default_policy["extra_workspaces"] = []
        if not isinstance(default_policy.get("member_digests"), dict):
            default_policy["member_digests"] = {}
        try:
            default_policy["agent_timeout_minutes"] = max(20, min(720, int(default_policy.get("agent_timeout_minutes") or 240)))
        except Exception:
            default_policy["agent_timeout_minutes"] = 240
        try:
            raw_buf = default_policy.get("quota_wakeup_buffer_minutes")
            default_policy["quota_wakeup_buffer_minutes"] = max(0, min(60, int(3 if raw_buf is None else raw_buf)))
        except Exception:
            default_policy["quota_wakeup_buffer_minutes"] = 3
        try:
            default_policy["quota_fallback_wait_minutes"] = max(5, min(720, int(default_policy.get("quota_fallback_wait_minutes") or 60)))
        except Exception:
            default_policy["quota_fallback_wait_minutes"] = 60
        try:
            default_policy["quota_max_retries"] = max(1, min(30, int(default_policy.get("quota_max_retries") or 6)))
        except Exception:
            default_policy["quota_max_retries"] = 6
        default_policy["auto_effort_enabled"] = bool(default_policy.get("auto_effort_enabled", False))
        return default_policy

    def update_group_policy(self, group_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.get_group_policy(group_id)
        prev_wakeup = bool(cur.get("quota_auto_wakeup", True))
        if "extra_workspaces" in patch and isinstance(patch["extra_workspaces"], list):
            cur["extra_workspaces"] = [str(x).strip() for x in patch["extra_workspaces"] if str(x).strip()]
        if "allow_network" in patch:
            cur["allow_network"] = bool(patch["allow_network"])
        if "confirm_tool_install" in patch:
            cur["confirm_tool_install"] = bool(patch["confirm_tool_install"])
        if "agent_timeout_minutes" in patch:
            try:
                cur["agent_timeout_minutes"] = max(20, min(720, int(patch["agent_timeout_minutes"])))
            except Exception:
                pass
        if "watchdog_check_minutes" in patch:
            try:
                cur["watchdog_check_minutes"] = max(1, min(120, int(patch["watchdog_check_minutes"])))
            except Exception:
                pass
        if "full_access_confirmed" in patch:
            cur["full_access_confirmed"] = bool(patch["full_access_confirmed"])
        if "member_digests" in patch and isinstance(patch["member_digests"], dict):
            cur["member_digests"] = patch["member_digests"]
        if "auto_effort_enabled" in patch:
            cur["auto_effort_enabled"] = bool(patch["auto_effort_enabled"])
        if "quota_auto_wakeup" in patch:
            cur["quota_auto_wakeup"] = bool(patch["quota_auto_wakeup"])
        if "quota_wakeup_buffer_minutes" in patch:
            try:
                cur["quota_wakeup_buffer_minutes"] = max(0, min(60, int(patch["quota_wakeup_buffer_minutes"])))
            except Exception:
                pass
        if "quota_fallback_wait_minutes" in patch:
            try:
                cur["quota_fallback_wait_minutes"] = max(5, min(720, int(patch["quota_fallback_wait_minutes"])))
            except Exception:
                pass
        if "quota_max_retries" in patch:
            try:
                cur["quota_max_retries"] = max(1, min(30, int(patch["quota_max_retries"])))
            except Exception:
                pass
        fp = self._policy_file(group_id)
        fp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        if prev_wakeup and not cur.get("quota_auto_wakeup", True):
            try:
                self.app.active_db.invalidate_quota_wakeups(group_id=group_id, reason="disabled_by_policy")
            except Exception:
                pass
        return {"ok": True, "policy": cur}

    def _estimate_member_context(
        self,
        member: Dict[str, Any],
        messages: List[Dict[str, Any]],
        policy: Dict[str, Any],
    ) -> Dict[str, Any]:
        mid = member.get("member_id") or ""
        rel_msgs = [m for m in messages if m.get("member_id") == mid or m.get("sender_type") == "user"]
        total_chars = sum(len(str(m.get("content") or "")) for m in rel_msgs)
        est_tokens = max(0, round(total_chars / 2.6))
        digest = str((policy.get("member_digests") or {}).get(mid) or "")
        # Default reference window (128K tokens)
        window_tokens = 128000
        pct = min(100, round((est_tokens / window_tokens) * 100, 1)) if est_tokens > 0 else 0.0
        return {
            "turns": len([m for m in rel_msgs if m.get("member_id") == mid]),
            "chars": total_chars,
            "est_tokens": est_tokens,
            "window_tokens": window_tokens,
            "percent": pct,
            "has_digest": bool(digest),
            "digest_chars": len(digest),
        }

    def _probe_single_agent_quota(self, atype: str, meta: Dict[str, Any], info: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
        installed = bool(info.get("installed"))
        session_count = _count_local_agent_sessions(atype, cap=25) if installed else 0
        quota_rows: List[Dict[str, str]] = []
        quota_available = False
        quota_source = ""
        quota_stale = False
        plan_type = ""
        quota_status = (
            "未检测到本机 CLI"
            if not installed
            else "该 CLI 暂未提供本机额度查询命令"
        )
        if installed and atype == "codex":
            live_q, rpc_err = _probe_codex_quota_rpc(info, timeout=10.0)
            chosen = live_q
            if not chosen:
                snap_q = _read_recent_codex_quota_from_logs()
                if snap_q:
                    chosen = snap_q
                    age_ms = max(0, now_ms - int(snap_q.get("captured_ms") or 0))
                    quota_stale = age_ms > 120000
                    snap_time = _format_quota_reset((snap_q.get("captured_ms") or 0) / 1000.0)
                    quota_source = (
                        f"会话快照 · {snap_time}" if quota_stale and snap_time else "会话快照"
                    )
                    quota_status = (
                        f"{quota_source}（实时查询未成功：{rpc_err}）"
                        if rpc_err
                        else f"已从会话日志读取 {quota_source}"
                    )
            else:
                quota_source = "实时账户"
                quota_stale = False
            if chosen:
                quota_rows = list(chosen.get("rows") or [])
                plan_type = str(chosen.get("plan_type") or "")
                if quota_rows:
                    quota_available = True
                    if quota_source == "实时账户":
                        plan_hint = f" · {plan_type.capitalize()}" if plan_type else ""
                        quota_status = f"已读取 Codex 官方实时订阅额度{plan_hint}"
            elif rpc_err:
                quota_status = rpc_err
        elif installed and atype == "antigravity":
            exe = _resolve_agy_exe(info)
            if exe and Path(exe).exists():
                rc, out, _ = _run_model_probe_cmd([exe, "usage"], timeout=12.0)
                if rc == 0 and out:
                    quota_rows = _parse_agy_usage_rows(out, self._now())
                    if quota_rows:
                        quota_available = True
                        quota_source = "实时账户"
                        quota_status = "已读取官方实时订阅额度"
        return {
            "agent_type": atype,
            "display_name": meta["display_name"],
            "installed": installed,
            "version": str(info.get("version") or ""),
            "local_session_count": session_count,
            "quota_available": quota_available,
            "quota_status": quota_status,
            "quota_source": quota_source,
            "quota_stale": quota_stale,
            "plan_type": plan_type,
            "quota_rows": quota_rows,
        }

    def get_account_quotas(self, refresh: bool = False) -> Dict[str, Any]:
        now_m = time.monotonic()
        if not refresh and self._quota_cache is not None and (now_m - self._quota_cache[0]) < 60.0:
            return self._quota_cache[1]
        with self._quota_lock:
            now_m = time.monotonic()
            if not refresh and self._quota_cache is not None and (now_m - self._quota_cache[0]) < 60.0:
                return self._quota_cache[1]
            if not self._agent_cache:
                self.probe_agents(refresh=False)
            now_ms = int(time.time() * 1000)
            agent_items = list(SUPPORTED_GROUP_AGENTS.items())
            cache_snap = dict(self._agent_cache or {})
            results_by_type: Dict[str, Dict[str, Any]] = {}
            with ThreadPoolExecutor(max_workers=max(1, min(4, len(agent_items)))) as pool:
                futs = {
                    pool.submit(self._probe_single_agent_quota, atype, meta, cache_snap.get(atype) or {}, now_ms): atype
                    for atype, meta in agent_items
                }
                for fut in as_completed(futs):
                    atype = futs[fut]
                    try:
                        results_by_type[atype] = fut.result()
                    except Exception:
                        meta = SUPPORTED_GROUP_AGENTS[atype]
                        results_by_type[atype] = {
                            "agent_type": atype,
                            "display_name": meta["display_name"],
                            "installed": False,
                            "version": "",
                            "local_session_count": 0,
                            "quota_available": False,
                            "quota_status": "查询额度异常",
                            "quota_source": "",
                            "quota_stale": False,
                            "plan_type": "",
                            "quota_rows": [],
                        }
            items = [results_by_type[atype] for atype, _ in agent_items if atype in results_by_type]
            payload = {"quotas": items, "updated_at": now_iso()}
            self._quota_cache = (time.monotonic(), payload)
            return payload

    def compact_member_context(
        self,
        group_id: str,
        member_id: str,
        *,
        persist_memory: bool = True,
        is_auto: bool = False,
    ) -> Dict[str, Any]:
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "群聊不存在。"}
        member = db.get_group_member(member_id)
        if not member or member.get("group_id") != group_id:
            return {"ok": False, "error": "群成员不存在。"}
        msgs = db.list_group_messages(group_id, limit=200)
        rel = [m for m in msgs if m.get("member_id") == member_id or m.get("sender_type") == "user"][-12:]
        lines: List[str] = []
        for m in rel:
            who = "用户" if m.get("sender_type") == "user" else m.get("sender_name") or member.get("display_name")
            body = str(m.get("content") or "").replace("\n", " ").strip()[:220]
            if body:
                lines.append(f"- {who}: {body}")
        digest = "\n".join(lines)[:2400] or "（暂无历史消息）"
        policy = self.get_group_policy(group_id)
        digests = dict(policy.get("member_digests") or {})
        digests[member_id] = digest
        self.update_group_policy(group_id, {"member_digests": digests})
        # Reset bound session so next call uses the compact digest cleanly
        old_sid = str(member.get("session_id") or "")
        orig_space = str(group.get("space_id") or "").strip()
        db.update_group_member(member_id, {"session_id": "", "session_title": ""})

        save_status = "deferred"
        save_reason = ""
        saved_memory_id = ""
        if persist_memory:
            allowed_types = _GROUP_AGENT_CONN_TYPES.get(str(member.get("agent_type") or "").strip().lower(), ())
            try:
                out_cmp = db.commit_group_memory_if_authorized(
                    group_id=group_id,
                    expected_space_id=orig_space,
                    member_id=member_id,
                    allowed_agent_types=allowed_types,
                    bound_real_session_id=old_sid,
                    msg_sender_type="agent",
                    is_auto=is_auto,
                    require_group_auto_save_flag=False,
                    summary="",
                    summary_template=f"群聊「{{group_name}}」成员「{member.get('display_name')}」上下文压缩摘要",
                    verbatim_quote=digest,
                    source_agent="edca_group",
                    speaker="assistant",
                    kind="experience",
                    keywords=[member.get("display_name") or "Agent", "上下文压缩"],
                    keyword_include_group_name=True,
                    category="项目进展",
                    curation_status="local_auto" if is_auto else "user_confirmed",
                )
                if out_cmp.get("committed") and out_cmp.get("memory"):
                    saved_memory_id = str(out_cmp["memory"].get("memory_id") or "")
                    save_status = "saved" if saved_memory_id else "failed"
                    save_reason = "ok" if saved_memory_id else "empty_memory_id"
                else:
                    save_status = "skipped"
                    save_reason = str(out_cmp.get("reason") or "blocked")
            except Exception as exc:
                save_status = "failed"
                save_reason = f"{type(exc).__name__}"

        if save_status == "saved":
            mem_note = "已同步摘要至 EDCA 记忆库。"
        elif save_status == "skipped":
            mem_note = f"摘要未存入记忆库（{save_reason}）。"
        elif save_status == "failed":
            mem_note = f"摘要写入记忆库失败（{save_reason}）。"
        else:
            mem_note = ""
        db.add_group_message(
            group_id=group_id,
            sender_type="system",
            sender_name="系统",
            content=f"已一键压缩「{member['display_name']}」的上下文（保留 {len(lines)} 条关键交接要点，已切换新会话承载）。{mem_note}",
            meta={
                "old_session_id": old_sid,
                "action": "compact_context",
                "memory_id": saved_memory_id,
                "save_status": save_status,
                "save_reason": save_reason,
            },
        )
        return {
            "ok": True,
            "digest": digest,
            "old_session_id": old_sid,
            "memory_id": saved_memory_id,
            "save_status": save_status,
            "save_reason": save_reason,
        }

    def replace_member_session(self, group_id: str, member_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "群聊不存在。"}
        member = db.get_group_member(member_id)
        if not member or member.get("group_id") != group_id:
            return {"ok": False, "error": "群成员不存在。"}
        old_sid = str(member.get("session_id") or "")
        # Preserve exact same spec (agent_type, display_name, role, specialty, model_override)
        # Clear session_id so next turn creates a brand new session automatically.
        updated = db.update_group_member(member_id, {"session_id": "", "session_title": ""})
        policy = self.get_group_policy(group_id)
        digests = dict(policy.get("member_digests") or {})
        digests.pop(member_id, None)
        self.update_group_policy(group_id, {"member_digests": digests})
        db.add_group_message(
            group_id=group_id,
            sender_type="system",
            sender_name="系统",
            content=f"已将「{member['display_name']}」替换为同规格新对话（保留角色 {member.get('role')} / 模型 {member.get('model_override') or '默认'}），下次发言将自动开启新会话。",
            meta={"old_session_id": old_sid, "action": "replace_session"},
        )
        return {"ok": True, "member": updated, "old_session_id": old_sid}

    def summarize_group_handoff(
        self,
        group_id: str,
        member_id: str,
        new_lead_member_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "群聊不存在。"}
        member = db.get_group_member(member_id)
        if not member or member.get("group_id") != group_id:
            return {"ok": False, "error": "未找到所选的总结成员。"}
        new_lead_id = (new_lead_member_id or "").strip() or None
        if new_lead_id:
            nl = db.get_group_member(new_lead_id)
            if not nl or nl.get("group_id") != group_id:
                new_lead_id = None

        with self._lock:
            if group_id in self._active_runs:
                return {"ok": False, "error": "当前群聊正在执行协作，请等本轮结束或先停止后再总结交接。"}
            run_id = new_id("grun")
            run = _ActiveRun(run_id, group_id)
            run.set_status("summarizing", [member["display_name"]], 1)
            run.add_log(f"由「{member['display_name']}」总结群聊工作并存入记忆库")
            self._active_runs[group_id] = run

        db.update_group(group_id, {"status": "running"})

        def _worker() -> None:
            try:
                msgs = db.list_group_messages(group_id, limit=80)
                tasks = db.list_group_tasks(group_id, limit=30)
                msg_lines: List[str] = []
                for m in msgs[-50:]:
                    if m.get("sender_type") == "system":
                        continue
                    who = "用户" if m.get("sender_type") == "user" else (m.get("sender_name") or "Agent")
                    body = str(m.get("content") or "").strip()
                    if len(body) > 900:
                        body = body[:900] + "…"
                    if body:
                        msg_lines.append(f"【{who}】{body}")
                task_lines: List[str] = []
                for t in tasks[-20:]:
                    task_lines.append(f"- [{t.get('status')}] {t.get('title')}（负责：{t.get('assignee_name')}）")

                prompt = (
                    f"请作为群聊「{group.get('name')}」的总结交接人，根据以下协作记录整理一份清晰、结构化、可直接交给下一任主 Agent 接手继续工作的中文交接总结。\n"
                    "要求包含：\n"
                    "1. 已完成工作与关键改动文件（保留真实绝对路径）\n"
                    "2. 当前进度与已验证结果\n"
                    "3. 已知问题 / 未完成待办 / 注意事项\n"
                    "4. 建议下一任主 Agent 接手后的第一步行动\n"
                    "不要输出多余寒暄或修改文件，直接输出总结正文。\n\n"
                    f"工作目录：{group.get('workspace_dir') or ''}\n\n"
                    "【分工任务清单】\n" + ("\n".join(task_lines) or "（无）") + "\n\n"
                    "【近期对话记录】\n" + ("\n\n".join(msg_lines) or "（无）")
                )

                orig_ho_space = str(group.get("space_id") or "").strip()
                orig_ho_sid = str(member.get("session_id") or "").strip()
                res = self._invoke_member(group, member, prompt, run)
                if run.cancel_event.is_set():
                    db.add_group_message(group_id, "system", "系统", "已取消群聊交接总结。", run_id=run_id)
                    return
                if not res.get("ok"):
                    db.add_group_message(
                        group_id,
                        "system",
                        "系统",
                        f"总结失败：{res.get('error') or '未知错误'}",
                        run_id=run_id,
                    )
                    return

                summary_text = str(res.get("text") or "").strip()
                if not summary_text:
                    db.add_group_message(group_id, "system", "系统", "总结结果为空，未写入记忆库。", run_id=run_id)
                    return

                # Save to EDCA long-term memory atomically with real commit_group_memory_if_authorized signature
                # and strictly report the true outcome (saved / skipped / failed). Never claim saved when 0 created.
                saved_memory_id = ""
                save_status = "skipped"
                save_reason = "unknown"
                allowed_ho_types = _GROUP_AGENT_CONN_TYPES.get(str(member.get("agent_type") or "").strip().lower(), ())
                try:
                    out_ho = db.commit_group_memory_if_authorized(
                        group_id=group_id,
                        expected_space_id=orig_ho_space,
                        member_id=str(member["member_id"]),
                        allowed_agent_types=allowed_ho_types,
                        bound_real_session_id=orig_ho_sid,
                        msg_sender_type="agent",
                        is_auto=False,
                        require_group_auto_save_flag=False,
                        summary="",
                        summary_template=f"【群聊交接总结】{{group_name}}（由 {member['display_name']} 整理）",
                        verbatim_quote=summary_text,
                        source_agent="edca_group",
                        speaker="assistant",
                        kind="experience",
                        keywords=["群聊交接", "工作总结", member["display_name"]],
                        keyword_include_group_name=True,
                        category="项目进展",
                        curation_status="user_confirmed",
                    )
                    if out_ho.get("committed") and out_ho.get("memory"):
                        saved_memory_id = str(out_ho["memory"].get("memory_id") or "")
                        if saved_memory_id:
                            save_status = "saved"
                            save_reason = "ok"
                        else:
                            save_status = "failed"
                            save_reason = "empty_memory_id"
                    else:
                        save_status = "skipped"
                        save_reason = str(out_ho.get("reason") or "blocked")
                except Exception as exc:
                    save_status = "failed"
                    save_reason = f"{type(exc).__name__}"

                db.add_group_message(
                    group_id=group_id,
                    sender_type="agent",
                    sender_name=member["display_name"],
                    content=summary_text,
                    run_id=run_id,
                    member_id=member["member_id"],
                    agent_type=member["agent_type"],
                    role_badge="交接总结",
                    meta={
                        "action": "handoff_summary",
                        "summary_ok": True,
                        "memory_id": saved_memory_id,
                        "save_status": save_status,
                        "save_reason": save_reason,
                    },
                )

                if save_status == "saved":
                    note_parts = ["已将群聊工作总结存入 EDCA 记忆库"]
                elif save_status == "skipped":
                    note_parts = [f"群聊交接总结已生成，但因权限或隐私限制未存入记忆库（{save_reason}）"]
                else:
                    note_parts = [f"群聊交接总结已生成，但写入 EDCA 记忆库失败（{save_reason}）"]
                if new_lead_id:
                    nl_updated = db.update_group_member(new_lead_id, {"role": "lead"})
                    if nl_updated:
                        note_parts.append(f"并已将「{nl_updated['display_name']}」切换为新主 Agent 领导，可直接继续派发任务")
                db.add_group_message(
                    group_id=group_id,
                    sender_type="system",
                    sender_name="系统",
                    content="，".join(note_parts) + "。",
                    run_id=run_id,
                    meta={
                        "action": "handoff_complete",
                        "summary_ok": True,
                        "memory_id": saved_memory_id,
                        "save_status": save_status,
                        "save_reason": save_reason,
                        "new_lead_member_id": new_lead_id or "",
                    },
                )
            finally:
                with self._lock:
                    if self._active_runs.get(group_id) is run:
                        self._active_runs.pop(group_id, None)
                db.update_group(group_id, {"status": "idle"})

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "run_id": run_id}

    def get_group_detail(self, group_id: str) -> Optional[Dict[str, Any]]:
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return None
        policy = self.get_group_policy(group_id)
        group["policy"] = policy
        members = db.list_group_members(group_id)
        messages = db.list_group_messages(group_id, limit=300)
        tasks = db.list_group_tasks(group_id, limit=120)
        for m in members:
            m["context_stats"] = self._estimate_member_context(m, messages, policy)
        with self._lock:
            run = self._active_runs.get(group_id)
            active_run = run.snapshot() if run else None
        if active_run:
            group["status"] = "running"
        elif group.get("status") == "running":
            # Stale status from previous daemon restart (NEVER touch `queued` missions on read-path GET!)
            db.update_group(group_id, {"status": "idle"})
            group["status"] = "idle"
        return {
            "group": group,
            "members": members,
            "messages": messages,
            "tasks": tasks,
            "schedules": db.list_group_schedules(group_id),
            "goals": db.list_group_goals(group_id),
            "missions": db.list_group_missions_for_detail(group_id, recent_limit=25),
            "active_run": active_run,
            "queued_messages": self.list_queued_messages(group_id),
        }

    def list_queued_messages(self, group_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(x) for x in self._queued_messages.get(group_id, [])]

    def delete_queued_message(self, group_id: str, queue_id: str) -> Dict[str, Any]:
        removed_item: Optional[Dict[str, Any]] = None
        with self._lock:
            items = self._queued_messages.get(group_id, [])
            kept: List[Dict[str, Any]] = []
            for x in items:
                if removed_item is None and x.get("queue_id") == queue_id:
                    removed_item = x
                else:
                    kept.append(x)
            if kept:
                self._queued_messages[group_id] = kept
            else:
                self._queued_messages.pop(group_id, None)
        if removed_item is None:
            return {"ok": False, "error": "队列消息不存在或已发送。"}
        q_mid = str(removed_item.get("mission_id") or "").strip()
        if q_mid:
            try:
                self.app.active_db.cancel_group_mission(q_mid, "用户已撤回排队消息")
            except Exception:
                pass
        return {"ok": True, "queued_messages": self.list_queued_messages(group_id)}

    def clear_queued_messages(self, group_id: str) -> Dict[str, Any]:
        with self._lock:
            popped = self._queued_messages.pop(group_id, [])
        try:
            self.app.active_db.cancel_queued_missions_for_group(group_id, "用户已清空待发送队列")
        except Exception:
            pass
        return {"ok": True, "removed": len(popped), "queued_messages": []}

    def promote_queued_message(self, group_id: str, queue_id: str) -> Dict[str, Any]:
        """Promote a queued mission to priority front (while busy) or run immediately (when idle),
        strictly preserving its original mission_id, budget, target, attachments and effort."""
        db = self.app.active_db
        with self._lock:
            items = self._queued_messages.get(group_id, [])
            target_idx = next((i for i, x in enumerate(items) if x.get("queue_id") == queue_id), -1)
            if target_idx < 0:
                return {"ok": False, "error": "队列消息不存在或已发送。"}
            target_item = items[target_idx]
            q_mid = str(target_item.get("mission_id") or "").strip()
            # Verify persisted mission is still validly queued (not cancelled/expired)
            if q_mid:
                m_row = db.get_group_mission(q_mid)
                if not m_row or m_row.get("group_id") != group_id or m_row.get("status") != "queued":
                    items.pop(target_idx)
                    if not items:
                        self._queued_messages.pop(group_id, None)
                    return {"ok": False, "error": "该排队任务已取消或已失效。"}
            if group_id in self._active_runs:
                # Move to front of queue preserving mission_id, budget, effort, attachments & target!
                if target_idx > 0:
                    items.pop(target_idx)
                    items.insert(0, target_item)
                target_item["promoted"] = True
                active_run = self._active_runs.get(group_id)
                if active_run:
                    active_run.add_log(f"已将排队任务（{q_mid[-6:] if q_mid else queue_id}）置顶为下一优先执行项（保留原预算与档位）")
                return {
                    "ok": True,
                    "promoted": True,
                    "priority_queued": True,
                    "delivery_mode": "priority_queue",
                    "mission_id": q_mid,
                    "queued_messages": [dict(x) for x in items],
                }
            # Group is idle -> pop and activate immediately!
            items.pop(target_idx)
            if not items:
                self._queued_messages.pop(group_id, None)

        return self.send_user_message(
            group_id,
            str(target_item.get("content") or ""),
            target_member_id=target_item.get("target_member_id") or None,
            attachments=target_item.get("attachments") or None,
            mode=str(target_item.get("mode") or "dev"),
            council_rounds=int(target_item.get("council_rounds") or 2),
            max_steps=int(target_item.get("max_steps") or 5),
            budget_minutes=int(target_item.get("budget_minutes") or 40),
            delivery_mode="queue",
            effort_mode=str(target_item.get("effort_mode") or "follow_group"),
            manual_effort=str(target_item.get("manual_effort") or ""),
            budget=target_item.get("budget"),
            mission_id=q_mid or None,
        )

    def _dispatch_next_queued_if_any(self, group_id: str) -> None:
        db = self.app.active_db
        while True:
            next_item: Optional[Dict[str, Any]] = None
            q_mid = ""
            with self._lock:
                if group_id in self._active_runs:
                    return
                items = self._queued_messages.get(group_id) or []
                if items:
                    next_item = items.pop(0)
                    if not items:
                        self._queued_messages.pop(group_id, None)
                    q_mid = str(next_item.get("mission_id") or "").strip()
                    if q_mid:
                        self._dispatching_mission_ids.add(q_mid)
            if not next_item:
                return
            try:
                if q_mid:
                    m_row = db.get_group_mission(q_mid)
                    if not m_row or m_row.get("group_id") != group_id or m_row.get("status") != "queued":
                        # Stale / cancelled head must NEVER block subsequent valid queued items!
                        continue
                res = self.send_user_message(
                    group_id,
                    str(next_item.get("content") or ""),
                    target_member_id=next_item.get("target_member_id") or None,
                    attachments=next_item.get("attachments") or None,
                    mode=str(next_item.get("mode") or "dev"),
                    council_rounds=int(next_item.get("council_rounds") or 2),
                    max_steps=int(next_item.get("max_steps") or 5),
                    budget_minutes=int(next_item.get("budget_minutes") or 40),
                    delivery_mode="queue",
                    effort_mode=str(next_item.get("effort_mode") or "follow_group"),
                    manual_effort=str(next_item.get("manual_effort") or ""),
                    budget=next_item.get("budget"),
                    mission_id=q_mid or None,
                )
                if res.get("skipped"):
                    continue
                return
            except Exception:
                return
            finally:
                if q_mid:
                    with self._lock:
                        self._dispatching_mission_ids.discard(q_mid)

    def _pause_mission_for_budget(
        self,
        group: Dict[str, Any],
        run: _ActiveRun,
        pause_kind: str,
        pause_reason: str,
        *,
        checkpoint: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Pause mission due to user task-budget cap or untrackable quota; NEVER schedule auto-wakeup."""
        gid = str(group.get("group_id") or "")
        mid = str(run.mission_id or "").strip()
        db = self.app.active_db
        pk = "paused_untrackable" if pause_kind == "paused_untrackable" else "paused_budget"
        run.budget_paused = True
        run.pause_kind = pk
        run.pause_reason = pause_reason
        if mid:
            merged_cp = self._attach_unconsumed_followups_to_checkpoint(mid, run, checkpoint)
            patch: Dict[str, Any] = {
                "status": pk,
                "pause_kind": "untrackable_quota" if pk == "paused_untrackable" else "budget_exhausted",
                "pause_reason": pause_reason,
                "checkpoint": merged_cp,
            }
            db.update_group_mission(mid, patch)
            db.invalidate_quota_wakeups(group_id=gid, mission_id=mid, reason=pk)
        # Emit at most one budget pause system card per run
        if not getattr(run, "_budget_notice_emitted", False):
            setattr(run, "_budget_notice_emitted", True)
            title = "⏸️ 用户设定的任务预算已暂停" if pk == "paused_budget" else "⏸️ 任务预算暂停（订阅额度无法可靠续算）"
            action_hint = (
                "该暂停属于**用户设定的任务预算上限**（非个人订阅额度耗尽），不会自动突破或通过额度唤醒绕过。\n"
                "可在群聊顶部/右侧「任务资金」面板查看用量，手动追加次数/百分点后继续，或取消任务。"
            )
            db.add_group_message(
                group_id=gid,
                sender_type="system",
                sender_name="系统",
                run_id=run.run_id,
                content=f"{title}：{pause_reason}\n{action_hint}",
                meta={
                    "budget_paused": True,
                    "pause_kind": pk,
                    "pause_reason": pause_reason,
                    "mission_id": mid,
                },
            )
            run.add_log(f"任务预算暂停：{pause_reason}")

    def _maybe_schedule_quota_wakeup(
        self,
        group: Dict[str, Any],
        member: Dict[str, Any],
        error_text: str,
        run: _ActiveRun,
        *,
        mode: str = "dev",
        user_text: str = "",
        goal_title: str = "",
        step_key: str = "",
        checkpoint: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        err_kind = classify_agent_error(error_text, is_budget_error=bool(run.budget_paused))
        if err_kind != "quota_exhausted":
            return None
        gid = str(group.get("group_id") or "")
        if not gid:
            return None
        db = self.app.active_db
        mid = str(run.mission_id or "").strip()
        mission = db.get_group_mission(mid) if mid else None
        if mission and mission.get("status") in ("paused_budget", "paused_untrackable", "cancelled", "completed"):
            return None
        policy = self.get_group_policy(gid)
        now = self._now()
        atype = str(member.get("agent_type") or "").strip().lower()
        model_ov = str(member.get("model_override") or "")
        mname = str(member.get("display_name") or atype or "Agent")

        # Preserve cumulative per-step wakeup retries AND unconsumed followups alongside step checkpoint!
        skey = (step_key or f"{mode}:{member.get('member_id') or 'default'}").strip()
        existing_cp = dict((mission or {}).get("checkpoint") or {})
        existing_step_retries = dict(existing_cp.get("wakeup_step_retries") or {})
        merged_cp = self._attach_unconsumed_followups_to_checkpoint(mid, run, checkpoint)
        merged_cp["wakeup_step_retries"] = existing_step_retries

        retries_used = max(
            int((mission or {}).get("wakeup_retries_used") or 0),
            int(existing_step_retries.get(skey) or 0),
        )
        max_retries = max(1, int((mission or {}).get("wakeup_max_retries") or policy.get("quota_max_retries") or 6))

        # Persist checkpoint regardless of whether auto-wakeup is enabled or retries remain
        if mid:
            m_patch: Dict[str, Any] = {
                "status": "paused_quota",
                "pause_kind": "quota_exhausted",
                "pause_reason": f"「{mname}」个人订阅额度耗尽：{error_text[:200]}",
                "checkpoint": merged_cp,
                "wakeup_retries_used": retries_used,
                "wakeup_max_retries": max_retries,
            }
            db.update_group_mission(mid, m_patch)

        run.quota_paused = True
        run.pause_kind = "paused_quota"
        run.pause_reason = f"「{mname}」个人订阅额度耗尽"

        if not policy.get("quota_auto_wakeup", True):
            db.add_group_message(
                group_id=gid,
                sender_type="system",
                sender_name="系统",
                run_id=run.run_id,
                content=f"⏳ 检测到「{mname}」个人订阅额度耗尽，已保存任务进度（当前未开启自动唤醒，可在恢复后手动继续）。",
                meta={"quota_paused": True, "mission_id": mid, "auto_wakeup_disabled": True},
            )
            return None

        # CRITICAL: Do NOT reset retry_count or re-enable schedule once cumulative retries hit max_retries!
        if retries_used >= max_retries:
            exhausted_msg = f"「{mname}」自动唤醒已达最大重试次数（{retries_used}/{max_retries}），仍持续触发个人订阅额度耗尽，已停止自动预约，请稍后手动继续。"
            if mid:
                db.update_group_mission(mid, {
                    "pause_kind": "quota_retries_exhausted",
                    "pause_reason": exhausted_msg,
                    "wakeup_retries_used": retries_used,
                    "wakeup_max_retries": max_retries,
                    "checkpoint": merged_cp,
                })
                db.invalidate_quota_wakeups(group_id=gid, mission_id=mid, reason="retries_exhausted")
            db.add_group_message(
                group_id=gid,
                sender_type="system",
                sender_name="系统",
                run_id=run.run_id,
                content=f"⏸️ {exhausted_msg}",
                meta={"quota_wakeup_exhausted": True, "mission_id": mid, "retries_used": retries_used, "max_retries": max_retries},
            )
            run.add_log(exhausted_msg)
            return None

        q_info: Optional[Dict[str, Any]] = None
        if self._quota_provider is not None:
            q_info = self._get_live_quota_for_agent(atype, refresh=True)
        info = self._resolve_agent_info_fast(atype) if q_info is None else {}
        details = _resolve_quota_wakeup_details(
            atype,
            info,
            error_text,
            policy,
            now,
            model_override=model_ov,
            quota_info=q_info,
        )
        wake_dt = details["wakeup_at"]
        reason = details["reason"]
        wake_iso = wake_dt.isoformat(timespec="seconds")
        remaining_retries = max(0, max_retries - retries_used)

        full_prompt = str((mission or {}).get("user_prompt") or user_text or "").strip()
        if goal_title:
            summary_prompt = f"接续长期目标「{goal_title}」（任务 ID：{mid or 'N/A'}）"
        elif full_prompt:
            summary_prompt = f"接续任务 {mid or ''}：{full_prompt[:120]}" + ("…" if len(full_prompt) > 120 else "")
        else:
            summary_prompt = f"接续任务 {mid or ''}"

        wmeta = {
            "mission_id": mid,
            "step_key": skey,
            "mode": mode,
            "agent_type": atype,
            "model_override": model_ov,
            "exhausted_member_id": str(member.get("member_id") or ""),
            "exhausted_member_name": mname,
            "pool": details.get("pool") or resolve_agent_quota_pool(atype, model_ov),
            "blocking_windows": list(details.get("blocking_windows") or []),
            "known_reset": bool(details.get("known_reset")),
            "reason": reason,
            "remaining_retries": remaining_retries,
            "access_mode": str(group.get("access_mode") or "workspace_write"),
            "workspace_dir": str(group.get("workspace_dir") or "").strip(),
            "extra_workspaces": list(policy.get("extra_workspaces") or []),
            "source_message_id": str((mission or {}).get("source_message_id") or ""),
        }
        sched = db.upsert_quota_wakeup_schedule(
            group_id=gid,
            mission_id=mid or new_id("gmis"),
            step_key=skey,
            title=f"额度恢复唤醒（{mname} · {(mid or '')[-6:]}）" if mid else f"额度恢复唤醒（{mname}）",
            prompt=summary_prompt,
            next_run_at=wake_iso,
            daily_time=wake_dt.strftime("%H:%M"),
            target_member_id=str((mission or {}).get("target_member_id") or ("" if mode in ("dev", "goal", "council") else str(member.get("member_id") or ""))),
            advance_goals=(mode == "goal"),
            retry_count=retries_used,
            max_retries=max_retries,
            wakeup_meta=wmeta,
        )
        if mid:
            db.update_group_mission(mid, {
                "wakeup_schedule_id": sched.get("schedule_id", ""),
                "wakeup_retries_used": retries_used,
                "wakeup_max_retries": max_retries,
                "pause_reason": f"个人订阅额度耗尽，已预约 {wake_dt.strftime('%Y-%m-%d %H:%M')} 自动复核唤醒（{reason}，剩余自动重试 {remaining_retries}/{max_retries} 次）",
            })
        wake_fmt = wake_dt.strftime("%Y-%m-%d %H:%M")
        run.add_log(f"检测到个人订阅额度耗尽，已预约 {wake_fmt} 定点复核唤醒（剩余 {remaining_retries}/{max_retries} 次）")
        db.add_group_message(
            group_id=gid,
            sender_type="system",
            sender_name="系统",
            run_id=run.run_id,
            content=(
                f"⏳ 检测到「{mname}」**个人订阅额度耗尽**（非任务预算上限），已保存任务进度并预约 **{wake_fmt}** 自动复核唤醒。\n"
                f"原因：{reason} · 剩余重试：{remaining_retries}/{max_retries} 次。\n"
                f"提示：如到点时 EDCA 应用已关闭，将在下次启动时自动补查并按需恢复；可在右侧「定时」或顶部任务栏随时取消。"
            ),
            meta={
                "quota_wakeup": True,
                "mission_id": mid,
                "schedule_id": sched.get("schedule_id", ""),
                "wake_at": wake_iso,
                "reason": reason,
                "retries_used": retries_used,
                "max_retries": max_retries,
                "remaining_retries": remaining_retries,
            },
        )
        try:
            _notify_windows_toast(
                f"EDCA · {group.get('name', '群聊')} 已暂停等待额度恢复",
                f"预计 {wake_fmt} 自动复核唤醒「{mname}」（已完成步骤已保留）",
            )
        except Exception:
            pass
        return sched

    def create_group(self, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        name = str(body.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "请填写群聊名称。"}
        workspace_dir = str(body.get("workspace_dir") or "").strip()
        if not workspace_dir:
            workspace_dir = str(Path(__file__).resolve().parent.parent)
        group = db.create_group(
            name=name,
            description=str(body.get("description") or ""),
            workspace_dir=workspace_dir,
            space_id=str(body.get("space_id") or "personal"),
            access_mode=str(body.get("access_mode") or "workspace_write"),
            max_rounds=int(body.get("max_rounds") or 3),
            auto_save_memory=bool(body.get("auto_save_memory", False)),
        )
        initial_members = body.get("members") or []
        if isinstance(initial_members, list):
            for idx, m in enumerate(initial_members):
                if not isinstance(m, dict):
                    continue
                atype = str(m.get("agent_type") or "").strip().lower()
                if atype not in SUPPORTED_GROUP_AGENTS:
                    continue
                db.add_group_member(
                    group_id=group["group_id"],
                    agent_type=atype,
                    display_name=str(m.get("display_name") or SUPPORTED_GROUP_AGENTS[atype]["display_name"]),
                    role=str(m.get("role") or ("lead" if idx == 0 else "worker")),
                    specialty=str(m.get("specialty") or ""),
                    session_id=str(m.get("session_id") or ""),
                    session_title=str(m.get("session_title") or ""),
                    model_override=str(m.get("model_override") or ""),
                )
        return {"ok": True, **(self.get_group_detail(group["group_id"]) or {"group": group})}

    def update_group(self, group_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        updated = self.app.active_db.update_group(group_id, patch)
        if not updated:
            return {"ok": False, "error": "群聊不存在。"}
        return {"ok": True, "group": updated}

    def delete_group(self, group_id: str) -> Dict[str, Any]:
        self.cancel_run(group_id)
        ok = self.app.active_db.delete_group(group_id)
        return {"ok": ok}

    def add_member(self, group_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        if not db.get_group(group_id):
            return {"ok": False, "error": "群聊不存在。"}
        atype = str(body.get("agent_type") or "").strip().lower()
        if atype not in SUPPORTED_GROUP_AGENTS:
            return {"ok": False, "error": "目前支持拉入 codex、antigravity 或 dsh（DeepSeek Harness）。"}
        existing = db.list_group_members(group_id)
        default_role = "lead" if not any(m.get("role") == "lead" for m in existing) else "worker"
        role = str(body.get("role") or default_role)
        display_name = str(body.get("display_name") or "").strip() or SUPPORTED_GROUP_AGENTS[atype]["display_name"]
        member = db.add_group_member(
            group_id=group_id,
            agent_type=atype,
            display_name=display_name,
            role=role,
            specialty=str(body.get("specialty") or ""),
            session_id=str(body.get("session_id") or ""),
            session_title=str(body.get("session_title") or ""),
            model_override=str(body.get("model_override") or ""),
        )
        return {"ok": True, "member": member, "members": db.list_group_members(group_id)}

    def update_member(self, group_id: str, member_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_member(member_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "群成员不存在。"}
        updated = db.update_group_member(member_id, patch)
        return {"ok": True, "member": updated, "members": db.list_group_members(group_id)}

    def remove_member(self, group_id: str, member_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        cur = db.get_group_member(member_id)
        if not cur or cur.get("group_id") != group_id:
            return {"ok": False, "error": "群成员不存在。"}
        db.delete_group_member(member_id)
        remaining = db.list_group_members(group_id)
        # If the lead was removed, promote the first remaining member to lead
        if remaining and not any(m.get("role") == "lead" for m in remaining):
            db.update_group_member(remaining[0]["member_id"], {"role": "lead"})
            remaining = db.list_group_members(group_id)
        return {"ok": True, "members": remaining}

    def cancel_run(self, group_id: str) -> Dict[str, Any]:
        with self._lock:
            run = self._active_runs.get(group_id)
        if not run:
            self.app.active_db.update_group(group_id, {"status": "idle"})
            return {"ok": True, "cancelled": False}
        run.cancel()
        if run.mission_id:
            try:
                self.app.active_db.cancel_group_mission(run.mission_id, "用户手动停止当前协作")
            except Exception:
                pass
        return {"ok": True, "cancelled": True, "run_id": run.run_id, "mission_id": run.mission_id}

    def list_group_missions(self, group_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        if not db.get_group(group_id):
            return {"ok": False, "error": "群聊不存在。", "missions": []}
        return {"ok": True, "missions": db.list_group_missions(group_id, limit=30)}

    def cancel_mission(self, group_id: str, mission_id: str) -> Dict[str, Any]:
        db = self.app.active_db
        m = db.get_group_mission(mission_id)
        if not m or m.get("group_id") != group_id:
            return {"ok": False, "error": "任务不存在。"}
        with self._lock:
            run = self._active_runs.get(group_id)
            if run and run.mission_id == mission_id:
                run.cancel()
            # Synchronously purge matching queued item(s) from in-memory queue!
            q_items = self._queued_messages.get(group_id)
            if q_items:
                kept = [x for x in q_items if str(x.get("mission_id") or "") != mission_id]
                if kept:
                    self._queued_messages[group_id] = kept
                else:
                    self._queued_messages.pop(group_id, None)
        updated = db.cancel_group_mission(mission_id, "用户手动取消任务")
        db.add_group_message(
            group_id=group_id,
            sender_type="system",
            sender_name="系统",
            content=f"已取消任务（ID：{mission_id[-8:]}），关联的排队项与自动唤醒预约已同步作废。",
            meta={"mission_cancelled": True, "mission_id": mission_id},
        )
        return {"ok": True, "mission": updated}

    def topup_mission_budget(self, group_id: str, mission_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        db = self.app.active_db
        m = db.get_group_mission(mission_id)
        if not m or m.get("group_id") != group_id:
            return {"ok": False, "error": "任务不存在。"}
        if m.get("status") in ("cancelled", "completed"):
            return {"ok": False, "error": f"任务已处于 {m.get('status')} 状态，无法追加预算。"}
        add_calls = 0
        if "add_calls" in body and body.get("add_calls") is not None and str(body.get("add_calls")).strip() != "":
            raw_ac = body.get("add_calls")
            if isinstance(raw_ac, bool):
                return {"ok": False, "error": "追加调用次数必须为正整数。"}
            try:
                f_ac = float(raw_ac)
                if not math.isfinite(f_ac) or not f_ac.is_integer() or int(f_ac) < 0:
                    return {"ok": False, "error": f"追加调用次数无效：{raw_ac}，必须为非负整数。"}
                add_calls = int(f_ac)
            except Exception:
                return {"ok": False, "error": f"追加调用次数无效：{raw_ac}。"}
        add_window_pct: Optional[Dict[str, float]] = None
        if "add_window_pct" in body and body.get("add_window_pct") is not None:
            if not isinstance(body.get("add_window_pct"), dict):
                return {"ok": False, "error": "追加窗口百分点参数必须为对象。"}
            clean_wp: Dict[str, float] = {}
            for k, v in body["add_window_pct"].items():
                if isinstance(v, bool):
                    return {"ok": False, "error": f"窗口 {k} 追加百分点无效。"}
                try:
                    fv = float(v)
                    if not math.isfinite(fv) or fv <= 0.0 or fv > 100.0:
                        return {"ok": False, "error": f"窗口 {k} 追加百分点必须大于 0 且不超过 100。"}
                    clean_wp[str(k)] = fv
                except Exception:
                    return {"ok": False, "error": f"窗口 {k} 追加百分点无效：{v}。"}
            add_window_pct = clean_wp or None
        rebase_windows = bool(body.get("rebase_windows", False))
        if add_calls <= 0 and not add_window_pct and not rebase_windows:
            return {"ok": False, "error": "请指定要追加的调用次数、窗口百分点或确认重新建立窗口基线。"}
        updated = db.topup_group_mission(
            mission_id,
            add_calls=add_calls,
            add_window_pct=add_window_pct,
            rebase_windows=rebase_windows,
            note=str(body.get("note") or ""),
        )
        if not updated:
            return {"ok": False, "error": "追加任务预算失败。"}
        parts: List[str] = []
        if add_calls > 0:
            parts.append(f"+{add_calls} 次调用（新上限 {updated.get('max_calls')} 次）")
        if add_window_pct:
            parts.append("窗口百分点预算已追加")
        if rebase_windows:
            parts.append("已保留历史用量并确认按当前窗口重定基线")
        db.add_group_message(
            group_id=group_id,
            sender_type="system",
            sender_name="系统",
            content=f"已手动为任务（{mission_id[-8:]}）追加预算：{'，'.join(parts)}。",
            meta={"mission_topup": True, "mission_id": mission_id},
        )
        auto_resume = bool(body.get("auto_resume", True))
        resume_res = None
        if auto_resume and updated.get("status") == "paused_ready":
            resume_res = self.resume_mission(group_id, mission_id, trigger="manual_topup")
        return {
            "ok": True,
            "mission": db.get_group_mission(mission_id) or updated,
            "resumed": bool(resume_res and resume_res.get("ok")),
            "run_id": (resume_res or {}).get("run_id"),
            "resume_error": (resume_res or {}).get("error") if resume_res and not resume_res.get("ok") else "",
        }

    def resume_mission(
        self,
        group_id: str,
        mission_id: str,
        *,
        trigger: str = "manual",
        expected_wakeup_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Resume a paused mission from its persisted checkpoint without losing identity, prompt or budget."""
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "群聊不存在。"}
        mission = db.get_group_mission(mission_id)
        if not mission or mission.get("group_id") != group_id:
            return {"ok": False, "error": "任务不存在。"}
        if trigger == "quota_wakeup" and isinstance(expected_wakeup_meta, dict):
            ver = self._validate_wakeup_environment(
                schedule_id="",
                group_id=group_id,
                mission_id=mission_id,
                wmeta=expected_wakeup_meta,
                now=self._now(),
                check_schedule=False,
                check_due=False,
            )
            if not ver["ok"]:
                return {"ok": False, "error": str(ver.get("error") or "唤醒前二次环境核验未通过。"), "reason": ver.get("code")}
        mstatus = str(mission.get("status") or "")
        if mstatus == "paused_budget":
            return {"ok": False, "error": "任务已达到用户设定的预算上限，请先手动追加预算后再继续。"}
        if mstatus == "paused_untrackable":
            return {"ok": False, "error": "当前窗口预算基线不可续算，请确认重定基线或追加后再继续。"}
        if mstatus in ("cancelled", "completed"):
            return {"ok": False, "error": f"任务已处于 {mstatus} 状态，不能继续。"}
        max_calls = mission.get("max_calls")
        if max_calls is not None and int(mission.get("calls_used") or 0) >= int(max_calls):
            msg = f"任务调用次数上限已耗尽（{mission['calls_used']}/{max_calls} 次），请先手动追加次数。"
            db.update_group_mission(mission_id, {"status": "paused_budget", "pause_kind": "budget_calls", "pause_reason": msg})
            return {"ok": False, "error": msg}

        members = [m for m in db.list_group_members(group_id) if m.get("enabled")]
        if not members:
            return {"ok": False, "error": "群聊已无可用成员。"}

        with self._lock:
            if group_id in self._active_runs:
                return {"ok": False, "busy": True, "error": "群聊当前正在运行其他任务，请稍后再继续。"}
            run_id = new_id("grun")
            run = _ActiveRun(run_id, group_id, mission_id=mission_id, trigger=trigger)
            saved_cp = dict(mission.get("checkpoint") or {})
            # Seed unconsumed interjects back into the resumed run (unless checkpoint itself IS a standalone followup step)
            if saved_cp.get("kind") != "followup":
                for pfu in (saved_cp.get("pending_followups") or []):
                    s_fu = str(pfu or "").strip()
                    if s_fu:
                        run.enqueue_followup(s_fu)
            run.add_log(f"恢复任务 {mission_id[-8:]}（触发来源：{trigger}）")
            self._active_runs[group_id] = run

        db.update_group_mission(mission_id, {
            "status": "running",
            "pause_kind": "",
            "pause_reason": "",
            "calls_reserved": 0,
        })
        db.update_group(group_id, {"status": "running"})

        if trigger == "quota_wakeup":
            db.add_group_message(
                group_id=group_id,
                sender_type="system",
                sender_name="系统",
                run_id=run_id,
                content=f"🔄 额度已复核恢复，正在自动接续任务（ID：{mission_id[-8:]}，已完成步骤不会重复执行）。",
                meta={"quota_wakeup_resumed": True, "mission_id": mission_id},
            )

        prompt_text = str(mission.get("user_prompt") or "")
        clean_atts = list(mission.get("attachments") or [])
        if clean_atts:
            att_lines = ["", "[本条消息附带本地文件/图片，可直接读取路径]"]
            for a in clean_atts:
                kind = "图片" if a.get("is_image") else "文件"
                sz_kb = round(max(1, int(a.get("size") or 0)) / 1024, 1)
                att_lines.append(f"- [{kind}] {a['name']} ({a['mime_type']}, {sz_kb} KB) -> {a['path']}")
            prompt_text = prompt_text + "\n" + "\n".join(att_lines)

        worker = threading.Thread(
            target=self._run_orchestration_loop,
            args=(
                group_id,
                run,
                prompt_text,
                str(mission.get("target_member_id") or "") or None,
                str(mission.get("mode") or "dev"),
                int(mission.get("council_rounds") or 2),
                int(mission.get("max_steps") or 5),
                int(mission.get("budget_minutes") or 40),
            ),
            kwargs={"resume_checkpoint": dict(mission.get("checkpoint") or {})},
            daemon=True,
        )
        worker.start()
        return {"ok": True, "run_id": run_id, "mission_id": mission_id}

    def _can_write_group_memory(
        self,
        db: Any,
        group_id: str,
        *,
        member: Optional[Dict[str, Any]] = None,
        msg_sender_type: str = "agent",
        is_auto: bool = False,
        require_group_auto_save_flag: bool = False,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        st = db.get_settings()
        if st.get("private_mode"):
            return (False, "blocked_private_mode", None)
        if is_auto and st.get("is_paused"):
            return (False, "paused_or_private_mode", None)
        live_group = db.get_group(group_id)
        if not live_group:
            return (False, "group_not_found", None)
        if require_group_auto_save_flag and not live_group.get("auto_save_memory"):
            return (False, "auto_save_disabled", None)
        space_id = str(live_group.get("space_id") or "").strip()
        if not _is_valid_non_excluded_space(db, space_id):
            return (False, "invalid_or_excluded_space", None)
        if is_auto:
            if not member or not member.get("member_id"):
                return (False, "member_missing_or_disabled", None)
            live_m = db.get_group_member(str(member["member_id"]))
            if not live_m or live_m.get("group_id") != group_id or not live_m.get("enabled"):
                return (False, "member_missing_or_disabled", None)
            role_needed = "assistant" if msg_sender_type == "agent" else "user"
            conn, reason = _resolve_member_connection(
                db, live_m, space_id, need_save_role=role_needed
            )
            if conn is None:
                return (False, reason, None)
            check_sids = [
                s for s in (
                    f"group_{group_id}_{member['member_id']}",
                    str(member.get("session_id") or "").strip(),
                    str(live_m.get("session_id") or "").strip(),
                )
                if s
            ]
            if check_sids and db.has_excluded_session(
                check_sids,
                space_id=space_id,
                connection_id=conn["connection_id"],
                primary_session_ref=f"group_{group_id}_{member['member_id']}",
            ):
                return (False, "session_excluded_or_deleted", None)
        return (True, "ok", live_group)

    def save_message_to_memory(
        self,
        group_id: str,
        message_id: str,
        *,
        is_auto: bool = False,
        expected_space_id: Optional[str] = None,
        bound_real_session_id: str = "",
    ) -> Dict[str, Any]:
        db = self.app.active_db
        msg = db.get_group_message(message_id)
        if not msg or msg.get("group_id") != group_id:
            return {"ok": False, "error": "消息或群聊不存在。", "status": "source_message_missing"}
        msg_sender_type = str(msg.get("sender_type") or "agent")
        msg_member_id = str(msg.get("member_id") or "").strip()
        msg_agent_type = str(msg.get("agent_type") or "").strip().lower()
        if not msg_agent_type and msg_member_id:
            m_row = db.get_group_member(msg_member_id)
            if m_row:
                msg_agent_type = str(m_row.get("agent_type") or "").strip().lower()
        allowed_types = _GROUP_AGENT_CONN_TYPES.get(msg_agent_type, ())
        out = db.commit_group_memory_if_authorized(
            group_id=group_id,
            expected_space_id=expected_space_id,
            member_id=msg_member_id or None,
            allowed_agent_types=allowed_types,
            bound_real_session_id=bound_real_session_id,
            source_group_message_id=message_id,
            msg_sender_type=msg_sender_type,
            is_auto=is_auto,
            require_group_auto_save_flag=is_auto,
            summary="",
            summary_template=f"【群聊协作·{{group_name}}】{msg['sender_name']}：{msg['content'][:450]}",
            verbatim_quote=msg["content"][:1200],
            source_agent=f"group:{msg.get('agent_type') or 'user'}",
            speaker="assistant" if msg_sender_type == "agent" else "user",
            kind="decision",
            modality="actual",
            keywords=["群聊协作", msg["sender_name"]],
            keyword_include_group_name=True,
            category="项目进展",
            importance=0.78,
            curation_status="local_auto" if is_auto else "user_confirmed",
        )
        if not out.get("committed"):
            reason = str(out.get("reason") or "blocked")
            return {"ok": False, "error": f"当前状态禁止写入长期记忆（{reason}）。", "status": reason}
        mem = out.get("memory")
        if mem:
            mem.pop("_vector", None)
        return {"ok": True, "memory": mem, "status": "ok"}

    def _attachments_dir(self, group_id: str) -> Path:
        root = Path(self.app.paths.root_data_dir) / "group_attachments" / re.sub(r"[^a-zA-Z0-9_-]", "_", group_id)
        root.mkdir(parents=True, exist_ok=True)
        return root

    def save_attachment(
        self,
        group_id: str,
        filename: str,
        data_base64: str,
        mime_type: str = "",
    ) -> Dict[str, Any]:
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "群聊不存在。"}
        raw_name = Path(str(filename or "file")).name
        safe_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", raw_name).strip(" .") or "attachment"
        b64 = (data_base64 or "").strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        if not b64:
            return {"ok": False, "error": "附件内容为空。"}
        try:
            payload = base64.b64decode(b64, validate=False)
        except Exception:
            return {"ok": False, "error": "附件编码无效。"}
        if len(payload) > 15 * 1024 * 1024:
            return {"ok": False, "error": "单个附件不能超过 15 MB。"}
        att_id = new_id("gatt")
        stored_name = f"{att_id}_{safe_name}"
        dest = self._attachments_dir(group_id) / stored_name
        dest.write_bytes(payload)
        guessed_mime = (mime_type or "").strip() or (mimetypes.guess_type(safe_name)[0] or "application/octet-stream")
        is_image = guessed_mime.lower().startswith("image/")
        att = {
            "id": att_id,
            "name": raw_name,
            "stored_name": stored_name,
            "path": str(dest),
            "mime_type": guessed_mime,
            "size": len(payload),
            "is_image": is_image,
        }
        return {"ok": True, "attachment": att}

    def get_attachment(self, group_id: str, att_id: str) -> Dict[str, Any]:
        clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", att_id or "")
        if not clean_id:
            return {"ok": False, "error": "invalid_attachment_id"}
        folder = self._attachments_dir(group_id)
        matches = sorted(folder.glob(f"{clean_id}_*"))
        if not matches:
            return {"ok": False, "error": "attachment_not_found"}
        target = matches[0]
        raw = target.read_bytes()
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return {
            "ok": True,
            "id": clean_id,
            "name": target.name[len(clean_id) + 1 :],
            "mime_type": mime,
            "size": len(raw),
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }

    def send_user_message(
        self,
        group_id: str,
        content: str,
        target_member_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        mode: str = "dev",
        council_rounds: int = 2,
        max_steps: int = 5,
        budget_minutes: int = 40,
        delivery_mode: str = "queue",
        effort_mode: str = "follow_group",
        manual_effort: str = "",
        budget: Optional[Dict[str, Any]] = None,
        mission_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        db = self.app.active_db
        group = db.get_group(group_id)
        if not group:
            return {"ok": False, "error": "群聊不存在。"}
        clean_atts: List[Dict[str, Any]] = []
        for a in (attachments or []):
            if not isinstance(a, dict):
                continue
            p = str(a.get("path") or "").strip()
            name = str(a.get("name") or Path(p).name or "附件").strip()
            if not p and not name:
                continue
            clean_atts.append({
                "id": str(a.get("id") or ""),
                "name": name,
                "stored_name": str(a.get("stored_name") or ""),
                "path": p,
                "mime_type": str(a.get("mime_type") or "application/octet-stream"),
                "size": int(a.get("size") or 0),
                "is_image": bool(a.get("is_image")),
            })
        text = (content or "").strip()
        if not text and not clean_atts:
            return {"ok": False, "error": "请输入要发送的消息内容或拖入图片/文件。"}
        if not text and clean_atts:
            text = "请查看以下附件并协助处理。"
        members = [m for m in db.list_group_members(group_id) if m.get("enabled")]
        if not members:
            return {"ok": False, "error": "请先在右侧拉入至少一个 Agent 聊天（Codex / Antigravity / DeepSeek Harness）。"}

        clean_delivery = (delivery_mode or "queue").strip().lower()
        if clean_delivery not in ("queue", "interject"):
            clean_delivery = "queue"

        clean_mode = (mode or "dev").strip().lower()
        if clean_mode not in ("dev", "council", "goal"):
            clean_mode = "dev"
        clean_effort_mode = normalize_effort_mode(effort_mode)
        clean_manual_effort = normalize_effort_value(manual_effort)
        if clean_effort_mode == "manual" and not clean_manual_effort:
            return {"ok": False, "error": f"无效的手动思考强度档位：{manual_effort!r}。"}
        budget_spec, budget_err = validate_and_normalize_budget_spec(budget)
        if budget_err:
            return {"ok": False, "error": budget_err}
        policy = self.get_group_policy(group_id)

        # Resolve @mention if user typed "@成员名 ..." without explicit target_member_id
        resolved_target_id = (target_member_id or "").strip() or None
        if not resolved_target_id and text.startswith("@"):
            for m in members:
                prefix = f"@{m['display_name']}"
                if text.lower().startswith(prefix.lower()):
                    resolved_target_id = m["member_id"]
                    break

        # Assess difficulty strictly from raw user request & mode (never templates/history/memory)
        difficulty = assess_task_difficulty(text, work_mode=clean_mode, has_workers=len(members) > 1)

        with self._lock:
            active_run = self._active_runs.get(group_id)
            if active_run is not None:
                explicit_independent_opts = bool(
                    budget_spec.get("enabled")
                    or clean_effort_mode != "follow_group"
                    or clean_manual_effort
                    or (mission_id and mission_id != active_run.mission_id)
                )
                if clean_delivery == "queue" or explicit_independent_opts:
                    # Explicit independent budget/effort on interject becomes a priority queued mission at front!
                    is_priority = clean_delivery == "interject" and explicit_independent_opts
                    q_mid = (mission_id or "").strip()
                    if not q_mid:
                        q_mission = db.create_group_mission(
                            group_id=group_id,
                            user_prompt=text,
                            mode=clean_mode,
                            target_member_id=resolved_target_id or "",
                            attachments=clean_atts,
                            council_rounds=int(council_rounds or 2),
                            max_steps=int(max_steps or 5),
                            budget_minutes=int(budget_minutes or 40),
                            effort_mode=clean_effort_mode,
                            manual_effort=clean_manual_effort,
                            difficulty=difficulty,
                            budget_spec=budget_spec,
                            budget_state=init_budget_state(budget_spec),
                            wakeup_max_retries=int(policy.get("quota_max_retries") or 6),
                            status="queued",
                        )
                        q_mid = str(q_mission.get("mission_id") or "")
                    q_item: Dict[str, Any] = {
                        "queue_id": new_id("gq"),
                        "mission_id": q_mid,
                        "content": text,
                        "target_member_id": resolved_target_id or "",
                        "attachments": clean_atts,
                        "mode": clean_mode,
                        "council_rounds": int(council_rounds or 2),
                        "max_steps": int(max_steps or 5),
                        "budget_minutes": int(budget_minutes or 40),
                        "effort_mode": clean_effort_mode,
                        "manual_effort": clean_manual_effort,
                        "budget": budget_spec if budget_spec.get("enabled") else None,
                        "promoted": is_priority,
                        "created_at": now_iso(),
                    }
                    q_list = self._queued_messages.setdefault(group_id, [])
                    if is_priority:
                        q_list.insert(0, q_item)
                        active_run.add_log("收到附带独立预算/思考档位的插话，已置顶为优先排队任务（保留独立预算与档位）")
                    else:
                        q_list.append(q_item)
                        active_run.add_log(f"已加入待发送队列（第 {len(q_list)} 条），将在当前任务结束后自动发送")
                    return {
                        "ok": True,
                        "queued": True,
                        "priority_queued": is_priority,
                        "mission_id": q_mid,
                        "delivery_mode": "priority_queue" if is_priority else "queue",
                        "queue_item": q_item,
                        "queue_length": len(q_list),
                        "queued_messages": [dict(x) for x in q_list],
                    }

                # Plain interject inherits the currently running mission's ID, remaining budget & settled calls!
                followup_text = text
                if clean_atts:
                    att_lines = ["", "[本条插话消息附带本地文件/图片，可直接读取路径]"]
                    for a in clean_atts:
                        kind = "图片" if a.get("is_image") else "文件"
                        sz_kb = round(max(1, int(a.get("size") or 0)) / 1024, 1)
                        att_lines.append(f"- [{kind}] {a['name']} ({a['mime_type']}, {sz_kb} KB) -> {a['path']}")
                    followup_text = text + "\n" + "\n".join(att_lines)
                meta_f: Dict[str, Any] = {
                    "target_member_id": resolved_target_id or "",
                    "is_followup": True,
                    "delivery_mode": "interject",
                    "mission_id": active_run.mission_id,
                }
                if clean_atts:
                    meta_f["attachments"] = clean_atts
                user_msg = db.add_group_message(
                    group_id=group_id,
                    sender_type="user",
                    sender_name="我",
                    content=text,
                    run_id=active_run.run_id,
                    role_badge="插话",
                    meta=meta_f,
                )
                cnt = active_run.enqueue_followup(followup_text)
                if active_run.mission_id:
                    self._append_mission_pending_followup(active_run.mission_id, followup_text)
                active_run.add_log(f"收到用户插话（第 {cnt} 条，沿用当前任务预算），将在下一步立即注入")
                return {
                    "ok": True,
                    "run_id": active_run.run_id,
                    "mission_id": active_run.mission_id,
                    "message": user_msg,
                    "queued_followup": True,
                    "delivery_mode": "interject",
                }

            # Create or atomically activate persistent mission record for this user task
            explicit_mid = (mission_id or "").strip()
            if explicit_mid:
                # CRITICAL: When explicit mission_id is supplied, ONLY atomically activate valid same-group `queued` mission!
                # NEVER fall back to creating a new mission if the queued mission was cancelled/deleted/expired.
                mission = db.activate_queued_mission(group_id, explicit_mid)
                if not mission:
                    return {
                        "ok": False,
                        "skipped": True,
                        "reason": "mission_not_queued",
                        "error": "该排队任务已取消或失效，已跳过执行。",
                    }
                # Strictly preserve the queued mission's persisted prompt, target, attachments, mode & budget!
                text = str(mission.get("user_prompt") or text)
                resolved_target_id = str(mission.get("target_member_id") or "") or None
                clean_atts = list(mission.get("attachments") or clean_atts)
                clean_mode = str(mission.get("mode") or clean_mode)
                council_rounds = int(mission.get("council_rounds") or council_rounds or 2)
                max_steps = int(mission.get("max_steps") or max_steps or 5)
                budget_minutes = int(mission.get("budget_minutes") or budget_minutes or 40)
                clean_effort_mode = str(mission.get("effort_mode") or clean_effort_mode)
                clean_manual_effort = str(mission.get("manual_effort") or clean_manual_effort)
                difficulty = dict(mission.get("difficulty") or difficulty)
                budget_spec = dict(mission.get("budget_spec") or budget_spec)
            else:
                mission = db.create_group_mission(
                    group_id=group_id,
                    user_prompt=text,
                    mode=clean_mode,
                    target_member_id=resolved_target_id or "",
                    attachments=clean_atts,
                    council_rounds=int(council_rounds or 2),
                    max_steps=int(max_steps or 5),
                    budget_minutes=int(budget_minutes or 40),
                    effort_mode=clean_effort_mode,
                    manual_effort=clean_manual_effort,
                    difficulty=difficulty,
                    budget_spec=budget_spec,
                    budget_state=init_budget_state(budget_spec),
                    wakeup_max_retries=int(policy.get("quota_max_retries") or 6),
                    status="running",
                )
            active_mid = str(mission.get("mission_id") or "")
            run_id = new_id("grun")
            run = _ActiveRun(run_id, group_id, mission_id=active_mid)
            run.add_log("启动新一轮群聊协作")
            self._active_runs[group_id] = run

        meta: Dict[str, Any] = {
            "target_member_id": resolved_target_id or "",
            "mode": clean_mode,
            "mission_id": active_mid,
            "effort_mode": clean_effort_mode,
            "manual_effort": clean_manual_effort,
            "difficulty": difficulty,
            "budget_enabled": bool(budget_spec.get("enabled")),
        }
        if clean_atts:
            meta["attachments"] = clean_atts

        user_msg = db.add_group_message(
            group_id=group_id,
            sender_type="user",
            sender_name="我",
            content=text,
            run_id=run_id,
            meta=meta,
        )
        if active_mid and user_msg.get("message_id"):
            db.update_group_mission(active_mid, {"source_message_id": str(user_msg["message_id"])})
        db.update_group(group_id, {"status": "running"})

        prompt_text = text
        if clean_atts:
            att_lines = ["", "[本条消息附带本地文件/图片，可直接读取路径]"]
            for a in clean_atts:
                kind = "图片" if a.get("is_image") else "文件"
                sz_kb = round(max(1, int(a.get("size") or 0)) / 1024, 1)
                att_lines.append(f"- [{kind}] {a['name']} ({a['mime_type']}, {sz_kb} KB) -> {a['path']}")
            prompt_text = text + "\n" + "\n".join(att_lines)

        worker = threading.Thread(
            target=self._run_orchestration_loop,
            args=(group_id, run, prompt_text, resolved_target_id, clean_mode, int(council_rounds or 2), int(max_steps or 5), int(budget_minutes or 40)),
            daemon=True,
        )
        worker.start()
        return {
            "ok": True,
            "run_id": run_id,
            "mission_id": active_mid,
            "mission": db.get_group_mission(active_mid) or mission,
            "message": user_msg,
            "mode": clean_mode,
        }

    # ------------------------------------------------------------------
    # Orchestration execution engine
    # ------------------------------------------------------------------

    def _run_orchestration_loop(
        self,
        group_id: str,
        run: _ActiveRun,
        user_text: str,
        target_member_id: Optional[str],
        mode: str = "dev",
        council_rounds: int = 2,
        max_steps: int = 5,
        budget_minutes: int = 40,
        resume_checkpoint: Optional[Dict[str, Any]] = None,
    ) -> None:
        db = self.app.active_db
        mid = str(run.mission_id or "").strip()
        completed_cleanly = False
        try:
            group = db.get_group(group_id)
            if not group:
                return
            members = [m for m in db.list_group_members(group_id) if m.get("enabled")]
            if not members:
                return

            # Auto-compact any member >= 60% context usage before starting
            self._maybe_auto_compact_members(group_id, members, run, threshold_pct=self.AUTO_COMPACT_THRESHOLD_PCT)

            # Long-term EDCA memories are fetched dynamically per member right before send
            # (never once at run start), enforcing privacy/auth/space/auto_inject live.
            if mode == "council" and not target_member_id:
                completed_cleanly = bool(
                    self._run_council_discussion(
                        group,
                        members,
                        run,
                        user_text,
                        "",
                        council_rounds=council_rounds,
                        resume_checkpoint=resume_checkpoint,
                    )
                )
                return

            # Mode B: Long-Running Goal Advancement Loop
            if mode == "goal" and not target_member_id:
                completed_cleanly = bool(
                    self._run_goal_loop(
                        group,
                        members,
                        run,
                        user_text,
                        "",
                        max_steps=max(1, min(12, max_steps)),
                        budget_minutes=max(5, min(240, budget_minutes)),
                        resume_checkpoint=resume_checkpoint,
                    )
                )
                return

            # Resuming pending plain-interject followups under the SAME mission_id & budget (never re-runs completed steps!)
            if isinstance(resume_checkpoint, dict) and resume_checkpoint.get("kind") == "followup":
                pending_fus = [str(x).strip() for x in (resume_checkpoint.get("pending_followups") or []) if str(x).strip()]
                if pending_fus:
                    fu_merged = "\n\n".join(pending_fus)
                    fu_target_id = str(resume_checkpoint.get("target_member_id") or target_member_id or "").strip()
                    fu_member = next((m for m in members if m["member_id"] == fu_target_id), None)
                    if fu_member is None:
                        fu_member = next((m for m in members if m.get("role") == "lead"), members[0])
                    run.set_status("direct_member", [fu_member["display_name"]], 1)
                    fu_cp = {"kind": "followup", "pending_followups": pending_fus, "target_member_id": fu_member["member_id"], "mode": mode}
                    res = self._invoke_member_with_memory(
                        group,
                        fu_member,
                        lambda mc: self._build_direct_member_prompt(group, fu_member, members, mc, fu_merged),
                        fu_merged,
                        run,
                    )
                    if res.get("budget_paused"):
                        self._pause_mission_for_budget(
                            group, run,
                            str(res.get("pause_kind") or "paused_budget"),
                            str(res.get("error") or "任务预算已耗尽"),
                            checkpoint=fu_cp,
                        )
                        return
                    self._record_agent_reply(group_id, run.run_id, fu_member, res)
                    if not res.get("ok"):
                        err_txt = str(res.get("error") or "插话处理失败")
                        sched_w = self._maybe_schedule_quota_wakeup(
                            group, fu_member, err_txt, run,
                            mode=mode, user_text=fu_merged, step_key=f"followup:{fu_member['member_id']}", checkpoint=fu_cp,
                        )
                        if sched_w is None and not run.quota_paused:
                            run.failed = True
                            run.failure_reason = err_txt
                        return
                    completed_cleanly = True
                else:
                    completed_cleanly = True
                return

            # Mode A: Direct @member invocation (bypass full lead loop)
            source_msg_id = str((db.get_group_mission(mid) or {}).get("source_message_id") or "") if mid else ""
            if target_member_id:
                target = next((m for m in members if m["member_id"] == target_member_id), None)
                if target:
                    run.set_status("direct_member", [target["display_name"]], 1)
                    direct_cp = {"kind": "direct", "target_member_id": target_member_id}
                    res = self._invoke_member_with_memory(
                        group,
                        target,
                        lambda mc: self._build_direct_member_prompt(
                            group, target, members, mc, user_text, source_message_id=source_msg_id
                        ),
                        user_text,
                        run,
                    )
                    if res.get("budget_paused"):
                        self._pause_mission_for_budget(
                            group,
                            run,
                            str(res.get("pause_kind") or "paused_budget"),
                            str(res.get("error") or "任务预算已耗尽"),
                            checkpoint=direct_cp,
                        )
                        return
                    self._record_agent_reply(group_id, run.run_id, target, res)
                    if not res.get("ok"):
                        err_txt = str(res.get("error") or "调用失败")
                        sched_w = self._maybe_schedule_quota_wakeup(
                            group,
                            target,
                            err_txt,
                            run,
                            mode=mode,
                            user_text=user_text,
                            step_key=f"direct:{target_member_id}",
                            checkpoint=direct_cp,
                        )
                        if sched_w is None and not run.quota_paused:
                            run.failed = True
                            run.failure_reason = err_txt
                        return
                    # Direct call succeeded with final reply -> completed cleanly (even if this final call crossed window budget)!
                    completed_cleanly = True
                return

            # Mode B: Lead Agent planning -> Sub-Agent delegation -> Lead synthesis
            lead = next((m for m in members if m.get("role") == "lead"), members[0])
            workers = [m for m in members if m["member_id"] != lead["member_id"]]
            max_rounds = max(1, min(6, int(group.get("max_rounds") or 3)))

            cp = resume_checkpoint if isinstance(resume_checkpoint, dict) and resume_checkpoint.get("kind") == "dev" else {}
            start_round = max(1, min(max_rounds, int(cp.get("round_index") or 1)))
            resume_stage = str(cp.get("stage") or "lead")
            resume_subtasks = list(cp.get("subtasks") or []) if resume_stage == "workers" else []
            resume_parallel = bool(cp.get("parallel", True))
            completed_subtasks_history: List[Dict[str, Any]] = list(cp.get("completed_subtasks") or [])
            if resume_subtasks:
                for st in resume_subtasks:
                    if st.get("status") == "done":
                        completed_subtasks_history.append(dict(st))

            for round_idx in range(start_round, max_rounds + 1):
                if run.cancel_event.is_set():
                    db.add_group_message(group_id, "system", "系统", "已手动停止本轮群聊协作。", run_id=run.run_id)
                    return

                subtask_records: List[Dict[str, Any]] = []
                created_tasks: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []
                parallel = True

                if round_idx == start_round and resume_stage == "workers" and resume_subtasks:
                    # Resuming interrupted worker stage: preserve all already-completed subtasks!
                    parallel = resume_parallel
                    subtask_records = [dict(st) for st in resume_subtasks]
                    for idx, st in enumerate(subtask_records):
                        if st.get("status") == "done":
                            continue
                        assignee = next((m for m in members if m["member_id"] == st.get("assignee_member_id")), None)
                        if not assignee:
                            st["status"] = "failed"
                            st["error_text"] = "原负责成员已移除或停用"
                            continue
                        existing_tid = str(st.get("task_id") or "")
                        task_row = {
                            "task_id": existing_tid,
                            "title": str(st.get("title") or "子任务"),
                            "instruction": str(st.get("instruction") or ""),
                            "assignee_member_id": assignee["member_id"],
                            "assignee_name": assignee["display_name"],
                        }
                        if not existing_tid:
                            task_row = db.create_group_task(
                                group_id=group_id,
                                run_id=run.run_id,
                                round_index=round_idx,
                                title=task_row["title"],
                                instruction=task_row["instruction"],
                                assignee_member_id=assignee["member_id"],
                                assignee_name=assignee["display_name"],
                                created_by_member_id=lead["member_id"],
                            )
                            st["task_id"] = task_row["task_id"]
                        created_tasks.append((idx, assignee, task_row))
                    resume_stage = "lead"
                    resume_subtasks = []
                else:
                    lead_cp = {
                        "kind": "dev",
                        "round_index": round_idx,
                        "stage": "lead",
                        "completed_subtasks": list(completed_subtasks_history[-12:]),
                    }
                    if mid:
                        db.update_group_mission(mid, {"checkpoint": self._attach_unconsumed_followups_to_checkpoint(mid, run, lead_cp)})
                    run.set_status("lead_planning" if round_idx == 1 else "lead_reviewing", [lead["display_name"]], round_idx)
                    orig_lead_sid = str(lead.get("session_id") or "").strip()
                    lead_res = self._invoke_member_with_memory(
                        group,
                        lead,
                        lambda mc, _r=round_idx, _cs=list(completed_subtasks_history): self._build_lead_prompt(
                            group,
                            lead,
                            workers,
                            mc,
                            _r,
                            max_rounds,
                            user_text=user_text,
                            source_message_id=source_msg_id,
                            completed_subtasks=_cs,
                        ),
                        user_text,
                        run,
                    )

                    if run.cancel_event.is_set():
                        db.add_group_message(group_id, "system", "系统", "已手动停止本轮群聊协作。", run_id=run.run_id)
                        return

                    if lead_res.get("budget_paused"):
                        self._pause_mission_for_budget(
                            group,
                            run,
                            str(lead_res.get("pause_kind") or "paused_budget"),
                            str(lead_res.get("error") or "任务预算已耗尽"),
                            checkpoint=lead_cp,
                        )
                        return

                    if not lead_res.get("ok"):
                        err_txt = str(lead_res.get("error") or "主 Agent 调用失败")
                        self._record_agent_reply(group_id, run.run_id, lead, lead_res)
                        sched_w = self._maybe_schedule_quota_wakeup(
                            group,
                            lead,
                            err_txt,
                            run,
                            mode=mode,
                            user_text=user_text,
                            step_key=f"dev:r{round_idx}:lead",
                            checkpoint=lead_cp,
                        )
                        if sched_w is None and not run.quota_paused:
                            run.failed = True
                            run.failure_reason = err_txt
                        return

                    clean_text, dispatched_raw, parallel = parse_lead_dispatch(lead_res.get("text") or "")

                    # Resolve assignees to actual worker members
                    resolved_tasks: List[Tuple[Dict[str, Any], Dict[str, str]]] = []
                    for dt in dispatched_raw:
                        assignee = self._resolve_member(workers, dt["assignee"])
                        if assignee:
                            resolved_tasks.append((assignee, dt))

                    # Record Lead's message (with effort metadata)
                    lead_meta: Dict[str, Any] = {
                        "round_index": round_idx,
                        "session_id": lead_res.get("session_id") or lead.get("session_id") or "",
                        "dispatched_count": len(resolved_tasks),
                        "mission_id": mid,
                    }
                    if lead_res.get("effort_info"):
                        lead_meta["effort"] = lead_res["effort_info"]
                    lead_msg = db.add_group_message(
                        group_id=group_id,
                        sender_type="agent",
                        sender_name=lead["display_name"],
                        content=clean_text,
                        run_id=run.run_id,
                        member_id=lead["member_id"],
                        agent_type=lead["agent_type"],
                        role_badge="主 Agent",
                        meta=lead_meta,
                    )

                    # If no sub-tasks dispatched (or no workers available, or final round), finish early!
                    if not resolved_tasks or round_idx >= max_rounds:
                        if lead_msg.get("message_id"):
                            try:
                                sr = self.save_message_to_memory(
                                    group_id,
                                    lead_msg["message_id"],
                                    is_auto=True,
                                    expected_space_id=str(group.get("space_id") or ""),
                                    bound_real_session_id=orig_lead_sid,
                                )
                                if not sr.get("ok"):
                                    run.add_log(f"主成员结论未自动写入长期记忆（status={sr.get('status')}）")
                            except Exception as exc:
                                run.add_log(f"主成员结论自动写入异常（{type(exc).__name__}）")
                        completed_cleanly = True
                        return

                    # Create task rows in DB and build persistent worker checkpoint
                    for idx, (assignee, dt) in enumerate(resolved_tasks):
                        task_row = db.create_group_task(
                            group_id=group_id,
                            run_id=run.run_id,
                            round_index=round_idx,
                            title=dt["title"],
                            instruction=dt["instruction"],
                            assignee_member_id=assignee["member_id"],
                            assignee_name=assignee["display_name"],
                            created_by_member_id=lead["member_id"],
                        )
                        subtask_records.append({
                            "index": idx,
                            "task_id": task_row["task_id"],
                            "assignee_member_id": assignee["member_id"],
                            "assignee_name": assignee["display_name"],
                            "title": dt["title"],
                            "instruction": dt["instruction"],
                            "status": "pending",
                            "result_text": "",
                            "error_text": "",
                        })
                        created_tasks.append((idx, assignee, task_row))

                    workers_cp = {
                        "kind": "dev",
                        "round_index": round_idx,
                        "stage": "workers",
                        "parallel": parallel,
                        "subtasks": subtask_records,
                    }
                    if mid:
                        db.update_group_mission(mid, {"checkpoint": workers_cp})

                    # If Lead's own call exhausted post-call window budget, pause before dispatching workers!
                    if lead_res.get("post_budget_paused"):
                        self._pause_mission_for_budget(
                            group,
                            run,
                            str(lead_res.get("pause_kind") or "paused_budget"),
                            str(lead_res.get("pause_reason") or "任务预算已耗尽"),
                            checkpoint=workers_cp,
                        )
                        return

                if not created_tasks:
                    continue

                run.set_status(
                    "workers_running",
                    [a["display_name"] for _, a, _ in created_tasks],
                    round_idx,
                )

                worker_lock = threading.Lock()
                worker_outcomes: Dict[str, Any] = {
                    "budget_pause": None,  # (pause_kind, pause_reason)
                    "quota_hit": None,     # (member, err_text)
                }

                def _exec_one_worker(st_idx: int, assignee_item: Dict[str, Any], task_item: Dict[str, Any]) -> None:
                    if run.cancel_event.is_set():
                        db.update_group_task(task_item["task_id"], "cancelled")
                        with worker_lock:
                            subtask_records[st_idx]["status"] = "cancelled"
                        return
                    db.update_group_task(task_item["task_id"], "running")
                    sub_diff = assess_task_difficulty(
                        user_text,
                        subtask_title=str(task_item.get("title") or ""),
                        subtask_instruction=str(task_item.get("instruction") or ""),
                        work_mode="dev",
                        role="worker",
                    )
                    prev_diff = getattr(self._tls, "difficulty_override", None)
                    self._tls.difficulty_override = sub_diff
                    try:
                        w_res = self._invoke_member_with_memory(
                            group,
                            assignee_item,
                            lambda mc, _a=assignee_item, _t=task_item: self._build_worker_prompt(
                                group, lead, _a, _t, mc, parent_user_text=user_text, source_message_id=source_msg_id
                            ),
                            f"{task_item['title']} {task_item['instruction']}",
                            run,
                        )
                    finally:
                        self._tls.difficulty_override = prev_diff

                    if run.cancel_event.is_set():
                        db.update_group_task(task_item["task_id"], "cancelled")
                        with worker_lock:
                            subtask_records[st_idx]["status"] = "cancelled"
                        return

                    if w_res.get("budget_paused"):
                        err_txt = str(w_res.get("error") or "任务预算已耗尽")
                        pk = str(w_res.get("pause_kind") or "paused_budget")
                        db.update_group_task(task_item["task_id"], "pending", error_text=err_txt)
                        with worker_lock:
                            subtask_records[st_idx]["status"] = pk
                            subtask_records[st_idx]["error_text"] = err_txt
                            if worker_outcomes["budget_pause"] is None:
                                worker_outcomes["budget_pause"] = (pk, err_txt)
                        return

                    if w_res.get("ok"):
                        db.update_group_task(task_item["task_id"], "done", result_text=w_res.get("text") or "")
                        with worker_lock:
                            subtask_records[st_idx]["status"] = "done"
                            subtask_records[st_idx]["result_text"] = str(w_res.get("text") or "")[:1200]
                            subtask_records[st_idx]["error_text"] = ""
                            if w_res.get("post_budget_paused") and worker_outcomes["budget_pause"] is None:
                                worker_outcomes["budget_pause"] = (
                                    str(w_res.get("pause_kind") or "paused_budget"),
                                    str(w_res.get("pause_reason") or "任务预算已耗尽"),
                                )
                    else:
                        err_txt = str(w_res.get("error") or "执行失败")
                        is_q = classify_agent_error(err_txt) == "quota_exhausted"
                        db.update_group_task(
                            task_item["task_id"],
                            "pending" if is_q else "failed",
                            error_text=err_txt,
                        )
                        with worker_lock:
                            subtask_records[st_idx]["status"] = "paused_quota" if is_q else "failed"
                            subtask_records[st_idx]["error_text"] = err_txt
                            if is_q and worker_outcomes["quota_hit"] is None:
                                worker_outcomes["quota_hit"] = (assignee_item, err_txt)
                            if w_res.get("post_budget_paused") and worker_outcomes["budget_pause"] is None:
                                worker_outcomes["budget_pause"] = (
                                    str(w_res.get("pause_kind") or "paused_budget"),
                                    str(w_res.get("pause_reason") or "任务预算已耗尽"),
                                )
                    self._record_agent_reply(
                        group_id,
                        run.run_id,
                        assignee_item,
                        w_res,
                        extra_meta={
                            "task_id": task_item["task_id"],
                            "task_title": task_item["title"],
                            "round_index": round_idx,
                            "mission_id": mid,
                        },
                    )

                if parallel and len(created_tasks) > 1:
                    with ThreadPoolExecutor(max_workers=min(4, len(created_tasks))) as pool:
                        futs = [pool.submit(_exec_one_worker, idx, a, t) for idx, a, t in created_tasks]
                        for fut in as_completed(futs):
                            try:
                                fut.result()
                            except Exception:
                                pass
                else:
                    for idx, a, t in created_tasks:
                        _exec_one_worker(idx, a, t)
                        if worker_outcomes["budget_pause"] is not None or worker_outcomes["quota_hit"] is not None:
                            break

                for st in subtask_records:
                    if st.get("status") == "done" and not any(x.get("task_id") == st.get("task_id") for x in completed_subtasks_history):
                        completed_subtasks_history.append({
                            "task_id": st.get("task_id", ""),
                            "title": st.get("title", ""),
                            "assignee_name": st.get("assignee_name", ""),
                            "result_text": str(st.get("result_text") or "")[:600],
                        })

                workers_cp_after = {
                    "kind": "dev",
                    "round_index": round_idx,
                    "stage": "workers",
                    "parallel": parallel,
                    "subtasks": subtask_records,
                    "completed_subtasks": list(completed_subtasks_history[-12:]),
                }
                if worker_outcomes["budget_pause"] is not None:
                    pk, pr = worker_outcomes["budget_pause"]
                    # If all subtasks actually completed and only post-call budget tripped before Lead review,
                    # persist checkpoint at next Lead review so top-up resumes directly at Lead review!
                    all_subs_done = all(st.get("status") == "done" for st in subtask_records)
                    next_cp = (
                        {
                            "kind": "dev",
                            "round_index": round_idx + 1,
                            "stage": "lead",
                            "completed_subtasks": list(completed_subtasks_history[-12:]),
                        }
                        if all_subs_done and round_idx < max_rounds
                        else workers_cp_after
                    )
                    self._pause_mission_for_budget(group, run, pk, pr, checkpoint=next_cp)
                    return

                if worker_outcomes["quota_hit"] is not None:
                    q_member, q_err = worker_outcomes["quota_hit"]
                    self._maybe_schedule_quota_wakeup(
                        group,
                        q_member,
                        q_err,
                        run,
                        mode="dev",
                        user_text=user_text,
                        step_key=f"dev:r{round_idx}:workers",
                        checkpoint=workers_cp_after,
                    )
                    return

                if mid:
                    db.update_group_mission(mid, {
                        "checkpoint": self._attach_unconsumed_followups_to_checkpoint(mid, run, {
                            "kind": "dev",
                            "round_index": round_idx + 1,
                            "stage": "lead",
                            "completed_subtasks": list(completed_subtasks_history[-12:]),
                        }),
                    })
            completed_cleanly = True
        except Exception as exc:
            db.add_group_message(
                group_id,
                "system",
                "系统",
                f"群聊编排遇到异常：{type(exc).__name__}: {exc}",
                run_id=run.run_id,
            )
            if mid:
                try:
                    db.update_group_mission(mid, {"status": "failed", "pause_reason": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass
        finally:
            leftover_followups = run.peek_followups() if not run.cancel_event.is_set() else []
            followup_resume_mid = ""
            with self._lock:
                if self._active_runs.get(group_id) is run:
                    self._active_runs.pop(group_id, None)
                has_queued = bool(self._queued_messages.get(group_id))
            try:
                db.update_group(group_id, {"status": "idle"})
            except Exception:
                pass
            if mid:
                try:
                    m_cur = db.get_group_mission(mid)
                    if run.cancel_event.is_set():
                        if m_cur and m_cur.get("status") not in ("cancelled", "completed"):
                            db.cancel_group_mission(mid, "协作已停止")
                    elif (run.quota_paused or run.budget_paused) and leftover_followups:
                        # Ensure any late interject arriving right before pause is persisted alongside the pause checkpoint!
                        merged_cp = self._attach_unconsumed_followups_to_checkpoint(mid, run, None)
                        db.update_group_mission(mid, {"checkpoint": merged_cp})
                    elif leftover_followups and not run.quota_paused and not run.budget_paused and not run.failed:
                        # Plain interject arrived right before run finished -> MUST inherit THIS mission_id & budget!
                        # NEVER spawn a new unlimited mission!
                        fu_cp = {
                            "kind": "followup",
                            "pending_followups": list(leftover_followups),
                            "target_member_id": target_member_id or "",
                            "mode": mode,
                        }
                        if m_cur:
                            mc = m_cur.get("max_calls")
                            used_c = int(m_cur.get("calls_used") or 0)
                            win_states = list((m_cur.get("budget_state") or {}).get("windows", {}).values())
                            win_exhausted = any(
                                w.get("status") == "exhausted"
                                or (float(w.get("max_pct_points") or 0) > 0 and float(w.get("used_pct_points") or 0) >= float(w.get("max_pct_points") or 0) - 1e-6)
                                for w in win_states
                            )
                            win_untrack = any(w.get("status") == "untrackable" for w in win_states)
                            if (mc is not None and used_c >= int(mc)) or win_exhausted or win_untrack:
                                pk = "paused_untrackable" if (win_untrack and not win_exhausted) else "paused_budget"
                                pr = (
                                    f"任务预算已耗尽（调用 {used_c}/{mc} 次），插话内容已保留，请手动追加预算后继续。"
                                    if (mc is not None and used_c >= int(mc))
                                    else "任务窗口预算已达上限或无法续算，插话内容已保留，请手动追加/确认基线后继续。"
                                )
                                grp_live = db.get_group(group_id) or {"group_id": group_id}
                                self._pause_mission_for_budget(grp_live, run, pk, pr, checkpoint=fu_cp)
                            else:
                                db.update_group_mission(mid, {
                                    "status": "paused_ready",
                                    "checkpoint": fu_cp,
                                    "pause_kind": "",
                                    "pause_reason": "",
                                })
                                followup_resume_mid = mid
                    elif completed_cleanly and not run.quota_paused and not run.budget_paused and not run.failed:
                        if m_cur and m_cur.get("status") not in ("cancelled", "completed"):
                            # Mark completed while PRESERVING actual calls_used & budget_state (no replay on top-up!)
                            db.update_group_mission(mid, {
                                "status": "completed",
                                "pause_kind": "",
                                "pause_reason": "",
                                "calls_reserved": 0,
                            })
                            db.invalidate_quota_wakeups(group_id=group_id, mission_id=mid, reason="mission_completed")
                    elif not run.quota_paused and not run.budget_paused:
                        # Non-quota, non-budget terminal failure (e.g., auth_error / probe_error / transient error)
                        if m_cur and m_cur.get("status") not in ("cancelled", "completed", "paused_budget", "paused_untrackable", "paused_quota", "paused_blocked"):
                            err_msg = run.failure_reason or "协作执行失败"
                            db.update_group_mission(mid, {
                                "status": "failed",
                                "pause_kind": classify_agent_error(err_msg),
                                "pause_reason": err_msg[:300],
                                "calls_reserved": 0,
                            })
                            db.invalidate_quota_wakeups(group_id=group_id, mission_id=mid, reason="mission_failed")
                except Exception:
                    pass
            if not run.cancel_event.is_set():
                try:
                    grp = db.get_group(group_id) or {}
                    gname = str(grp.get("name") or "群聊协作")
                    elapsed = max(1, int(time.time() - run.started_at))
                    dur = f"{elapsed // 60}分{elapsed % 60}秒" if elapsed >= 60 else f"{elapsed}秒"
                    mode_lbl = {"council": "参谋讨论", "goal": "持久推进"}.get(mode, "任务协作")
                    if run.budget_paused:
                        _notify_windows_toast(
                            f"EDCA · {gname} 任务预算已暂停（{dur}）",
                            (run.pause_reason or "已达到用户设定的任务预算上限")[:140],
                        )
                    elif run.quota_paused or followup_resume_mid:
                        pass
                    elif run.failed or not completed_cleanly:
                        _notify_windows_toast(
                            f"EDCA · {gname} {mode_lbl}失败（{dur}）",
                            (run.failure_reason or "任务执行失败，请查看详情。")[:140],
                        )
                    elif not has_queued:
                        msgs = db.list_group_messages(group_id, limit=12)
                        latest = next(
                            (m for m in reversed(msgs) if m.get("run_id") == run.run_id and m.get("sender_type") != "user"),
                            None,
                        )
                        snippet = str((latest or {}).get("content") or "任务已结束，请打开 EDCA 查看详细报告。").strip()
                        snippet = re.sub(r"\s+", " ", snippet)[:140]
                        _notify_windows_toast(f"EDCA · {gname} {mode_lbl}完成（{dur}）", snippet)
                except Exception:
                    pass
                if followup_resume_mid:
                    threading.Thread(
                        target=lambda: self.resume_mission(group_id, followup_resume_mid, trigger="followup"),
                        daemon=True,
                    ).start()
                elif has_queued and not run.quota_paused and not run.budget_paused:
                    threading.Thread(target=self._dispatch_next_queued_if_any, args=(group_id,), daemon=True).start()

    def _resolve_member(self, members: List[Dict[str, Any]], token: str) -> Optional[Dict[str, Any]]:
        t = (token or "").strip().lower()
        if not t:
            return None
        for m in members:
            if m["member_id"].lower() == t or m["display_name"].lower() == t:
                return m
        for m in members:
            if t in m["display_name"].lower() or m["agent_type"].lower() == t:
                return m
        return None

    def _fetch_memory_bundle(
        self,
        space_or_group: Any,
        query: str,
        member: Optional[Dict[str, Any]] = None,
        run: Optional[Any] = None,
        *,
        record_delivery: bool = False,
    ) -> Dict[str, Any]:
        """Fetch sanitized, boundary-wrapped memory text plus exact provenance for pre-send verification."""
        empty_bundle: Dict[str, Any] = {
            "text": "",
            "retrieved": False,
            "status": "empty",
            "connection_id": "",
            "agent_type": "",
            "group_id": "",
            "space_id": "",
            "member_id": str((member or {}).get("member_id") or ""),
            "session_id": "",
            "real_session_id": str((member or {}).get("session_id") or "").strip(),
            "query": (query or "")[:300],
            "memory_items": [],
            "expected_sigs": {},
            "delivery_recorded": False,
        }
        db = self.app.active_db
        try:
            st = db.get_settings()
            if st.get("private_mode"):
                if run is not None and hasattr(run, "add_log"):
                    run.add_log("私密模式已开启，已跳过向成员注入长期记忆")
                empty_bundle["status"] = "blocked_private_mode"
                return empty_bundle
            if isinstance(space_or_group, dict):
                group_id = str(space_or_group.get("group_id") or "")
                live_group = db.get_group(group_id) if group_id else space_or_group
                if not live_group:
                    empty_bundle["status"] = "group_not_found"
                    return empty_bundle
                space_id = str(live_group.get("space_id") or "").strip()
            else:
                group_id = ""
                space_id = str(space_or_group or "").strip()

            conn, reason = _resolve_member_connection(
                db, member, space_id, need_read=True, need_auto_inject=True
            )
            if conn is None:
                if run is not None and hasattr(run, "add_log"):
                    run.add_log(f"未注入长期记忆（status={reason}）")
                empty_bundle["status"] = reason
                return empty_bundle

            member_id = str((member or {}).get("member_id") or "")
            internal_sid = f"group_{group_id or 'default'}_{member_id or 'member'}"
            real_sid = str((member or {}).get("session_id") or "").strip()
            # Also capture live member session_id if present
            if member_id:
                live_m = db.get_group_member(member_id)
                if not live_m or (group_id and live_m.get("group_id") != group_id) or not live_m.get("enabled"):
                    empty_bundle["status"] = "member_missing_or_disabled"
                    return empty_bundle
                real_sid = str(live_m.get("session_id") or real_sid).strip()

            res = self.app.service().retrieve_k2_pack(
                query=(query or "")[:300],
                allowed_spaces=[space_id],
                connection_id=conn["connection_id"],
                agent_type=conn["agent_type"],
                session_id=internal_sid,
                max_k=3,
                budget_chars=600,
                record_delivery=record_delivery,
                explicit_search=True,
                auto_inject=True,
                source_channel="group_chat",
                extra_session_ids=(real_sid,) if real_sid else (),
            )
            status = str(res.get("status") or "")
            if status != "ok":
                if run is not None and hasattr(run, "add_log") and status not in ("empty", "skipped_by_trigger"):
                    run.add_log(f"长期记忆检索未返回内容（status={status}）")
                empty_bundle["status"] = status or "empty"
                return empty_bundle
            items = res.get("items") or []
            res_sigs = dict(res.get("memory_sigs") or {})
            if not items and not res.get("public_line"):
                return empty_bundle
            lines: List[str] = []
            captured_items: List[Dict[str, Any]] = []
            captured_sigs: Dict[str, str] = {}
            used_chars = 0
            for c in items[:3]:
                mid = str(c.get("memory_id") or "")
                m_row = db.get_memory(mid) if mid else None
                cs_key = str((m_row or {}).get("curation_status") or "pending_semantic")
                cs_lbl = CURATION_STATUS_LABELS.get(cs_key, cs_key)
                m_status = str(c.get("status") or (m_row or {}).get("status") or "active")
                status_zh = {"active": "有效", "pending_confirm": "待确认", "superseded": "旧版"}.get(m_status, m_status)
                src_agent = _sanitize_memory_inline(str(c.get("source_agent") or "unknown"))[:24]
                rec_at = str(c.get("recorded_at") or "")
                mmdd = rec_at[5:10] if len(rec_at) >= 10 else rec_at[:10]
                short_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(c.get("short_id") or "r"))[:8] or "r"
                raw_excerpt = str(c.get("excerpt") or "")
                safe_body = _sanitize_memory_inline(raw_excerpt)
                if not safe_body:
                    continue
                prefix = f"[{short_id}|来源:{src_agent}|状态:{status_zh}·{cs_lbl}|{mmdd}] "
                rem = _GROUP_MEM_INNER_MAX_CHARS - used_chars - (1 if lines else 0)
                if rem <= len(prefix) + 8:
                    break
                if len(prefix) + len(safe_body) > rem:
                    safe_body = safe_body[: max(8, rem - len(prefix) - 1)] + "…"
                line = prefix + safe_body
                lines.append(line)
                used_chars += len(line) + (1 if len(lines) > 1 else 0)
                sig = str(res_sigs.get(mid) or "")
                if mid:
                    captured_sigs[mid] = sig
                    captured_items.append({
                        "memory_id": mid,
                        "short_id": short_id,
                        "space_id": str(c.get("space_id") or space_id),
                        "status": m_status,
                        "line": line,
                        "match_clues": list(c.get("match_clues") or []),
                        "raw_score": c.get("raw_score"),
                        "version_sig": sig,
                    })
            public_ref = None
            public_line = res.get("public_line") or ""
            if public_line and used_chars+len(public_line)+int(bool(lines))<=_GROUP_MEM_INNER_MAX_CHARS:
                lines.append(public_line)
                public_ref = res.get("public_reference")
            if not lines:
                return empty_bundle
            notice = str(res.get("boundary_notice") or AGENT_DATA_BOUNDARY_NOTICE)
            return {
                "text": f"{notice}\n<edca_memory_candidates>\n" + "\n".join(lines) + "\n</edca_memory_candidates>",
                "retrieved": True,
                "status": "ok",
                "connection_id": str(conn["connection_id"]),
                "agent_type": str(conn["agent_type"]),
                "group_id": group_id,
                "space_id": space_id,
                "member_id": member_id,
                "session_id": internal_sid,
                "real_session_id": real_sid,
                "query": (query or "")[:300],
                "memory_items": captured_items,
                "public_reference": public_ref,
                "expected_sigs": captured_sigs,
                "delivery_recorded": bool(res.get("delivery_recorded")),
            }
        except Exception:
            empty_bundle["status"] = "error"
            return empty_bundle

    def _fetch_memory_context(
        self,
        space_or_group: Any,
        query: str,
        member: Optional[Dict[str, Any]] = None,
        run: Optional[Any] = None,
        *,
        record_delivery: bool = False,
    ) -> str:
        """Fetch sanitized, boundary-wrapped, length-bounded, source/status-labeled EDCA memories.

        Strictly checks private_mode, group space validity/exclusion, member connection authorization,
        allow_read, and auto_inject. Never widens unauthorized or 'all' spaces to 'personal'.
        """
        bundle = self._fetch_memory_bundle(
            space_or_group, query, member=member, run=run, record_delivery=record_delivery
        )
        return str(bundle.get("text") or "")

    @staticmethod
    def _memory_block_for_prompt(memory_context: str) -> str:
        return f"\n{memory_context}\n" if memory_context else ""

    def _prompt_contains_memory_block(self, prompt: str) -> bool:
        return any(m in (prompt or "") for m in _MEMORY_BLOCK_MARKERS)

    def _invoke_member_with_memory(
        self,
        group: Dict[str, Any],
        member: Dict[str, Any],
        prompt_builder: Callable[[str], str],
        memory_query: str,
        run: _ActiveRun,
        timeout_sec: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Build member prompt with fresh per-member authorized memory context right before dispatch.

        Delivery is deferred until final pre-send atomic verification immediately before executor / Popen,
        so cancelled sends never record deliveries or send stale memory blocks.
        """
        atype = str(member.get("agent_type") or "agent")
        member_label = re.sub(r"[\r\n\t]+", " ", str(member.get("display_name") or atype)).strip()[:40] or atype
        mem_t0 = time.monotonic()
        bundle = self._fetch_memory_bundle(group, memory_query, member=member, run=run, record_delivery=False)
        mem_ms = int((time.monotonic() - mem_t0) * 1000)
        prompt_t0 = time.monotonic()
        prompt = prompt_builder(str(bundle.get("text") or ""))
        prompt_ms = int((time.monotonic() - prompt_t0) * 1000)
        if run is not None and hasattr(run, "add_log"):
            run.add_log(f"阶段耗时({member_label}): 取回记忆 {mem_ms}ms / 构建提示 {prompt_ms}ms")
        prev_bundle = getattr(self._tls, "memory_bundle", None)
        prev_dlv = getattr(self._tls, "delivery_already_recorded", False)
        self._tls.memory_bundle = bundle
        self._tls.delivery_already_recorded = False
        try:
            return self._invoke_member(group, member, prompt, run, timeout_sec=timeout_sec)
        finally:
            self._tls.memory_bundle = prev_bundle
            self._tls.delivery_already_recorded = prev_dlv

    def _format_recent_messages(
        self,
        group_id: str,
        limit: int = 18,
        *,
        skip_message_id: str = "",
    ) -> str:
        msgs = self.app.active_db.list_group_messages(group_id, limit=200)[-limit:]
        lines = []
        for m in msgs:
            badge = f"[{m['role_badge']}]" if m.get("role_badge") else ""
            if skip_message_id and m.get("message_id") == skip_message_id:
                lines.append(f"【{m['sender_name']}{badge}】\n（见上方【本任务完整原始需求】）")
                continue
            body = (m.get("content") or "").strip()
            if len(body) > 1200:
                body = body[:1200] + "\n…（已截断）"
            lines.append(f"【{m['sender_name']}{badge}】\n{body}")
        return "\n\n".join(lines)

    def _access_hint(self, group: Dict[str, Any]) -> str:
        if group.get("access_mode") == "read_only":
            return f"当前权限：只读讨论模式（不要修改磁盘文件）。工作目录：{group.get('workspace_dir') or '当前目录'}"
        return f"当前权限：允许读写工作区代码。工作目录：{group.get('workspace_dir') or '当前目录'}（修改代码时请明确说明改动的文件与验证结果）"

    def _build_lead_prompt(
        self,
        group: Dict[str, Any],
        lead: Dict[str, Any],
        workers: List[Dict[str, Any]],
        memory_context: str,
        round_idx: int,
        max_rounds: int,
        *,
        user_text: str = "",
        source_message_id: str = "",
        completed_subtasks: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        history = self._format_recent_messages(group["group_id"], skip_message_id=source_message_id)
        worker_lines = "\n".join(
            f"- member_id=`{w['member_id']}` | 名称={w['display_name']} | 软件={w['agent_type']} | 职责={w.get('specialty') or '通用协作成员'}"
            for w in workers
        ) or "（当前群内暂无其他子 Agent，请直接完成任务并回复用户）"
        mem_block = self._memory_block_for_prompt(memory_context)
        can_dispatch = bool(workers) and round_idx < max_rounds
        dispatch_rule = (
            "如果你需要把工作拆分给子 Agent 执行，请在你的自然语言回复末尾附带一个 ```edca_dispatch``` JSON 代码块（且仅附带一个），格式严格如下：\n"
            "```edca_dispatch\n"
            '{"parallel": true, "tasks": [{"assignee": "子Agent的member_id或名称", "title": "简短任务标题", "instruction": "清晰具体的执行指令与验收标准"}]}\n'
            "```\n"
            "如果所有子任务已经完成、或你自己就能直接答复/收尾，**不要**输出 `edca_dispatch` 代码块，直接向用户给出清晰汇总即可。"
            if can_dispatch
            else "当前为本轮最终汇总阶段，请直接整合结果并向用户清晰交付，不要再派发新子任务。"
        )
        task_block = (
            f"\n【本任务完整原始需求（以本段为准，不要把下方群聊背景中的其他任务当成本次工作指令）】\n{user_text.strip()}\n"
            if (user_text or "").strip()
            else ""
        )
        subtasks_block = ""
        if completed_subtasks:
            sub_lines = [
                f"- [{st.get('assignee_name') or '子Agent'}] {st.get('title') or '子任务'}：{str(st.get('result_text') or '')[:500]}"
                for st in completed_subtasks
            ]
            subtasks_block = "\n【本任务已完成子任务产出（无需重复派发已完成步骤）】\n" + "\n".join(sub_lines) + "\n"
        return (
            f"你正在参加 EDCA 多 Agent 协作群聊「{group['name']}」。\n"
            f"你的身份：**主 Agent（统筹与验收）** | 名称：{lead['display_name']} | 职责：{lead.get('specialty') or '任务拆解、分工协调、代码审查与最终汇总'}\n"
            f"{self._access_hint(group)}\n"
            f"当前协作轮次：第 {round_idx}/{max_rounds} 轮。\n"
            f"\n【群内可用的子 Agent】\n{worker_lines}\n"
            f"{mem_block}"
            f"{task_block}"
            f"{subtasks_block}\n"
            f"【近期群聊背景参考（仅作上下文参考，勿将其他任务消息误认为本任务新指令）】\n{history}\n\n"
            f"【主 Agent 协作要求】\n"
            f"1. 严格围绕上方【本任务完整原始需求】及本任务进展推进，不受群内其他无关对话干扰。\n"
            f"2. 如果需要读写代码，注意避免同时把同一个文件派发给多个子 Agent 并行修改。\n"
            f"3. {dispatch_rule}"
        )

    def _build_worker_prompt(
        self,
        group: Dict[str, Any],
        lead: Dict[str, Any],
        worker: Dict[str, Any],
        task: Dict[str, Any],
        memory_context: str,
        *,
        parent_user_text: str = "",
        source_message_id: str = "",
    ) -> str:
        history = self._format_recent_messages(group["group_id"], limit=10, skip_message_id=source_message_id)
        mem_block = self._memory_block_for_prompt(memory_context)
        att_section = ""
        if parent_user_text and "[本条消息附带本地文件/图片" in parent_user_text:
            att_idx = parent_user_text.index("[本条消息附带本地文件/图片")
            att_section = f"\n【本任务原始附件说明】\n{parent_user_text[att_idx:].strip()}\n"
        return (
            f"你正在参加 EDCA 多 Agent 协作群聊「{group['name']}」。\n"
            f"你的身份：**子 Agent** | 名称：{worker['display_name']} | 职责：{worker.get('specialty') or '专项执行'}\n"
            f"{self._access_hint(group)}\n"
            f"{mem_block}"
            f"{att_section}\n"
            f"【近期群聊背景参考】\n{history}\n\n"
            f"【主 Agent（{lead['display_name']}）派发给你的子任务】\n"
            f"任务标题：{task['title']}\n"
            f"具体指令：\n{task['instruction']}\n\n"
            f"请结合你当前会话上下文完成上述任务，并向群里简洁汇报：做了什么、修改了哪些文件（如有）、验证结果与遗留风险。"
        )

    def _build_direct_member_prompt(
        self,
        group: Dict[str, Any],
        member: Dict[str, Any],
        all_members: List[Dict[str, Any]],
        memory_context: str,
        user_text: str,
        *,
        source_message_id: str = "",
    ) -> str:
        history = self._format_recent_messages(group["group_id"], limit=14, skip_message_id=source_message_id)
        role_label = "主 Agent" if member.get("role") == "lead" else "子 Agent"
        mem_block = self._memory_block_for_prompt(memory_context)
        return (
            f"你正在参加 EDCA 多 Agent 协作群聊「{group['name']}」。\n"
            f"你的身份：{role_label} | 名称：{member['display_name']} | 职责：{member.get('specialty') or '协作成员'}\n"
            f"{self._access_hint(group)}\n"
            f"{mem_block}\n"
            f"【近期群聊背景参考（仅作上下文参考，请聚焦下方本任务完整要求）】\n{history}\n\n"
            f"【本任务完整原始需求】\n用户刚刚在群里直接 @ 了你，请结合你当前会话上下文直接回应：\n{user_text}"
        )

    def _record_agent_reply(
        self,
        group_id: str,
        run_id: str,
        member: Dict[str, Any],
        res: Dict[str, Any],
        extra_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        role_badge = "主 Agent" if member.get("role") == "lead" else "子 Agent"
        content = (res.get("text") or "").strip() if res.get("ok") else f"⚠️ 调用失败：{res.get('error') or '未知错误'}"
        meta: Dict[str, Any] = {
            "ok": bool(res.get("ok")),
            "session_id": res.get("session_id") or member.get("session_id") or "",
            "elapsed_ms": res.get("elapsed_ms", 0),
            **(extra_meta or {}),
        }
        if res.get("effort_info"):
            meta["effort"] = res["effort_info"]
        if res.get("mission_id") and "mission_id" not in meta:
            meta["mission_id"] = res["mission_id"]
        self.app.active_db.add_group_message(
            group_id=group_id,
            sender_type="agent",
            sender_name=member["display_name"],
            content=content,
            run_id=run_id,
            member_id=member["member_id"],
            agent_type=member["agent_type"],
            role_badge=role_badge,
            meta=meta,
        )

    def _verify_memory_before_send(
        self,
        group: Dict[str, Any],
        member: Dict[str, Any],
        prompt: str,
        memory_bundle: Optional[Dict[str, Any]],
        *,
        record_delivery: bool,
    ) -> Dict[str, Any]:
        has_bundle = bool(memory_bundle and memory_bundle.get("retrieved"))
        has_block = self._prompt_contains_memory_block(prompt)
        if not has_bundle and not has_block:
            return {"ok": True, "reason": "ok", "delivery_recorded": False, "memory_retrieved": False}
        db = self.app.active_db
        if has_bundle and memory_bundle is not None:
            if memory_bundle.get("public_reference"):
                from learn.recall import still_current
                if db is not self.app.main_db or not still_current(self.app.learn, memory_bundle["query"], memory_bundle["public_reference"]):
                    return {"ok":False,"reason":"external_reference_changed","delivery_recorded":False}
            ver = db.verify_and_record_group_delivery(
                connection_id=str(memory_bundle.get("connection_id") or ""),
                agent_type=str(memory_bundle.get("agent_type") or ""),
                group_id=str(memory_bundle.get("group_id") or group.get("group_id") or ""),
                space_id=str(memory_bundle.get("space_id") or ""),
                member_id=str(memory_bundle.get("member_id") or member.get("member_id") or ""),
                session_id=str(memory_bundle.get("session_id") or ""),
                real_session_id=str(memory_bundle.get("real_session_id") or ""),
                query=str(memory_bundle.get("query") or ""),
                memory_items=list(memory_bundle.get("memory_items") or []),
                expected_sigs=dict(memory_bundle.get("expected_sigs") or {}),
                record_delivery=record_delivery,
                require_auto_inject=True,
            )
            return {
                **ver,
                "memory_retrieved": True,
            }
        # Fallback guard when caller passed a prompt containing memory markers without a bundle
        st_live = db.get_settings()
        if st_live.get("private_mode"):
            return {"ok": False, "reason": "blocked_private_mode", "delivery_recorded": False, "memory_retrieved": False}
        live_grp = db.get_group(str(group.get("group_id") or "")) if group.get("group_id") else group
        live_space = str((live_grp or {}).get("space_id") or "").strip()
        gid_fb = str(group.get("group_id") or "")
        mid_fb = str(member.get("member_id") or "")
        live_m_fb = db.get_group_member(mid_fb) if mid_fb else None
        if mid_fb and (not live_m_fb or (gid_fb and live_m_fb.get("group_id") != gid_fb) or not live_m_fb.get("enabled")):
            return {"ok": False, "reason": "member_missing_or_disabled", "delivery_recorded": False, "memory_retrieved": False}
        conn_live, c_reason = _resolve_member_connection(
            db, member, live_space, need_read=True, need_auto_inject=True
        )
        if conn_live is None:
            return {"ok": False, "reason": f"memory_auth_{c_reason}", "delivery_recorded": False, "memory_retrieved": False}
        check_sids_fb = [
            s for s in (
                f"group_{gid_fb}_{mid_fb}" if gid_fb and mid_fb else "",
                str(member.get("session_id") or "").strip(),
                str((live_m_fb or {}).get("session_id") or "").strip(),
            )
            if s
        ]
        if check_sids_fb and db.has_excluded_session(
            check_sids_fb,
            space_id=live_space,
            connection_id=conn_live["connection_id"],
            primary_session_ref=f"group_{gid_fb}_{mid_fb}" if gid_fb and mid_fb else None,
        ):
            return {"ok": False, "reason": "session_excluded_or_deleted", "delivery_recorded": False, "memory_retrieved": False}
        return {"ok": True, "reason": "ok", "delivery_recorded": False, "memory_retrieved": False}

    def _resolve_call_effort(
        self,
        member: Dict[str, Any],
        policy: Dict[str, Any],
        mission: Optional[Dict[str, Any]],
        difficulty_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        atype = str(member.get("agent_type") or "").strip().lower()
        model_ov = str(member.get("model_override") or "")
        effort_mode = str((mission or {}).get("effort_mode") or "follow_group")
        manual_effort = str((mission or {}).get("manual_effort") or "")
        difficulty = difficulty_override if isinstance(difficulty_override, dict) else ((mission or {}).get("difficulty") or {})
        _, member_manual = parse_member_model_and_effort(atype, model_ov)
        needs_effort = (
            (effort_mode == "manual" and bool(normalize_effort_value(manual_effort)))
            or effort_mode == "auto"
            or bool(member_manual)
            or bool(policy.get("auto_effort_enabled", False))
        )
        if not needs_effort:
            return resolve_reasoning_effort(
                agent_type=atype,
                member_model_override=model_ov,
                group_policy=policy,
                message_effort_mode=effort_mode,
                message_manual_effort=manual_effort,
                difficulty=difficulty,
                supports_effort=True,
                supported_efforts=None,
            )
        cap = self._get_effort_capability(atype, model_ov)
        return resolve_reasoning_effort(
            agent_type=atype,
            member_model_override=model_ov,
            group_policy=policy,
            message_effort_mode=effort_mode,
            message_manual_effort=manual_effort,
            difficulty=difficulty,
            supports_effort=bool(cap.get("supported")),
            supported_efforts=cap.get("efforts") if cap.get("supported") else [],
            capability_note=str(cap.get("note") or ""),
        )

    def _invoke_member(
        self,
        group: Dict[str, Any],
        member: Dict[str, Any],
        prompt: str,
        run: _ActiveRun,
        timeout_sec: Optional[int] = None,
    ) -> Dict[str, Any]:
        _memory_bundle = getattr(self._tls, "memory_bundle", None)
        _delivery_already_recorded = bool(getattr(self._tls, "delivery_already_recorded", False))
        _difficulty_override = getattr(self._tls, "difficulty_override", None)
        # Consume once so nested/unrelated calls on this thread do not inherit the bundle.
        self._tls.memory_bundle = None
        self._tls.delivery_already_recorded = False
        deadline = time.monotonic() + (timeout_sec if timeout_sec is not None else 60)
        started = time.monotonic()
        for delay in (0, 0.45, 1.35):
            remaining = deadline - time.monotonic()
            if delay:
                if remaining <= delay:
                    break
                run.add_log("Codex 会话仍被占用，等待释放后重试。")
                if run.cancel_event.wait(delay):
                    return {**res, "cancelled": True, "error": "已取消"}
            res = self._invoke_member_once(
                group, member, prompt, run,
                timeout_sec=(max(0.01, deadline-time.monotonic()) if timeout_sec is not None else None),
                memory_bundle=_memory_bundle,
                delivery_already_recorded=_delivery_already_recorded,
                difficulty_override=_difficulty_override,
            )
            if not res.pop("_writer_busy", False):
                break
            _delivery_already_recorded = bool(res.get("delivery_recorded") or _delivery_already_recorded)
        res["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        # Auto-fallback: if Codex rejected 'minimal', retry once with 'low' (after releasing locks & settling first attempt)
        if (
            res.get("_retry_codex_low_effort")
            and not getattr(run, "_retried_low_effort", False)
            and not res.get("budget_paused")
            and not res.get("post_budget_paused")
        ):
            setattr(run, "_retried_low_effort", True)
            base_m, _ = _parse_codex_model_and_effort(str(member.get("model_override") or ""))
            patched_member = {**member, "model_override": f"{base_m}@low" if base_m else "@low"}
            return self._invoke_member_once(
                group,
                patched_member,
                prompt,
                run,
                timeout_sec=timeout_sec,
                memory_bundle=_memory_bundle,
                delivery_already_recorded=bool(res.get("delivery_recorded") or _delivery_already_recorded),
                difficulty_override=_difficulty_override,
                force_effort_override="low",
            )
        res.pop("_retry_codex_low_effort", None)
        return res

    def _invoke_member_once(
        self,
        group: Dict[str, Any],
        member: Dict[str, Any],
        prompt: str,
        run: _ActiveRun,
        *,
        timeout_sec: Optional[int] = None,
        memory_bundle: Optional[Dict[str, Any]] = None,
        delivery_already_recorded: bool = False,
        difficulty_override: Optional[Dict[str, Any]] = None,
        force_effort_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        db = self.app.active_db
        t0 = time.monotonic()
        atype = member["agent_type"]
        sid = (member.get("session_id") or "").strip()
        cwd = str(group.get("workspace_dir") or "").strip() or str(Path(__file__).resolve().parent.parent)
        policy = self.get_group_policy(str(group.get("group_id") or ""))
        if timeout_sec is None:
            timeout_sec = max(1200, min(43200, int(policy.get("agent_timeout_minutes") or 240) * 60))
        watchdog_sec = max(60, min(7200, int(policy.get("watchdog_check_minutes") or 20) * 60))
        mem_retrieved = bool(memory_bundle and memory_bundle.get("retrieved"))

        mid = str(run.mission_id or "").strip()
        mission = db.get_group_mission(mid) if mid else None
        effort_info = self._resolve_call_effort(member, policy, mission, difficulty_override)
        if force_effort_override is not None:
            effort_info = {
                **effort_info,
                "effective_effort": force_effort_override,
                "fallback_applied": True,
                "fallback_reason": "Codex 拒绝 minimal 档位，已自动降级为 low 重试",
            }
        run.current_effort = effort_info

        # Non-destructively peek pending followups; ONLY acknowledge/remove after the call succeeds!
        extra_notes: List[str] = []
        injected_followups = run.peek_followups()
        if injected_followups:
            run.add_log(f"已向「{member['display_name']}」注入 {len(injected_followups)} 条用户追加要求")
            extra_notes.append("[用户在协作过程中追加的新问题/要求，请优先一并回应与落实]\n" + "\n\n".join(injected_followups))
        digest = str((policy.get("member_digests") or {}).get(member.get("member_id") or "") or "").strip()
        if digest and not sid:
            extra_notes.append("[压缩后的历史交接摘要]\n" + digest)
        if policy.get("extra_workspaces"):
            extra_notes.append("[额外已授权工作区目录]\n" + "\n".join(f"- {d}" for d in policy["extra_workspaces"]))
        if policy.get("allow_network"):
            extra_notes.append("[权限说明] 用户已单独授权网络依赖下载。")
        if policy.get("confirm_tool_install"):
            extra_notes.append("[权限说明] 若需安装新的全局开发工具，请先向用户说明并确认。")
        if extra_notes:
            prompt = prompt + "\n\n" + "\n\n".join(extra_notes)

        eff_log_suffix = ""
        if effort_info.get("effective_effort"):
            eff_log_suffix = f"（思考强度：{effort_info['effective_effort']} · {effort_info.get('source')}）"
        elif effort_info.get("fallback_applied") and effort_info.get("fallback_reason"):
            eff_log_suffix = f"（{effort_info['fallback_reason']}）"
        run.add_log(f"调用 {member['display_name']}{eff_log_suffix}")

        def _cancelled_res(reason: str) -> Dict[str, Any]:
            return {
                "ok": False,
                "cancelled": True,
                "error": f"blocked_{reason}" if not reason.startswith("blocked_") else reason,
                "cancel_reason": reason,
                "memory_retrieved": mem_retrieved,
                "memory_cancelled": mem_retrieved,
                "dispatched_to_executor": False,
                "delivery_recorded": False,
                "effort_info": effort_info,
                "mission_id": mid,
                "elapsed_ms": 0,
            }

        # Determine if this call is subject to a window-percentage budget on its pool
        budget_spec = (mission or {}).get("budget_spec") or {}
        applicable_wb = (
            matching_window_budgets_for_call(budget_spec, atype, str(member.get("model_override") or ""))
            if mission and budget_spec.get("enabled")
            else []
        )
        pool_lock: Optional[threading.Lock] = None
        if applicable_wb:
            pool_id = resolve_agent_quota_pool(atype, str(member.get("model_override") or ""))
            pool_lock = self._get_budget_pool_lock(atype, pool_id)
            pool_lock.acquire()

        call_reserved = False
        call_launched = False
        settle_done = False
        post_pause: Optional[Tuple[str, str]] = None
        try:
            if mid and mission is not None:
                # Re-check window budget inside per-pool lock (serializes overlapping deductions!)
                if applicable_wb:
                    live_m = db.get_group_mission(mid) or mission
                    if live_m.get("status") in ("paused_budget", "paused_untrackable"):
                        return {
                            "ok": False,
                            "budget_paused": True,
                            "pause_kind": str(live_m.get("status")),
                            "error": str(live_m.get("pause_reason") or "任务预算已耗尽"),
                            "effort_info": effort_info,
                            "mission_id": mid,
                            "launched": False,
                            "elapsed_ms": 0,
                        }
                    if live_m.get("status") in ("cancelled", "completed"):
                        return _cancelled_res(str(live_m.get("status")))
                    q_pre = self._get_live_quota_for_agent(atype, refresh=True)
                    wb_pre = evaluate_window_budget_with_quota(
                        budget_spec=live_m.get("budget_spec") or budget_spec,
                        budget_state=live_m.get("budget_state") or {},
                        agent_type=atype,
                        model_override=str(member.get("model_override") or ""),
                        quota_info=q_pre,
                        now=self._now(),
                        phase="pre",
                    )
                    db.update_group_mission(mid, {"budget_state": wb_pre["budget_state"]})
                    if not wb_pre["ok"]:
                        pk = str(wb_pre["pause_kind"] or "paused_budget")
                        pr = str(wb_pre["pause_reason"] or "任务预算已耗尽")
                        db.update_group_mission(mid, {
                            "status": pk,
                            "pause_kind": "untrackable_quota" if pk == "paused_untrackable" else "budget_window",
                            "pause_reason": pr,
                        })
                        db.invalidate_quota_wakeups(group_id=str(group.get("group_id") or ""), mission_id=mid, reason=pk)
                        return {
                            "ok": False,
                            "budget_paused": True,
                            "pause_kind": pk,
                            "error": pr,
                            "effort_info": effort_info,
                            "mission_id": mid,
                            "launched": False,
                            "elapsed_ms": 0,
                        }

                # Atomically reserve call slot BEFORE real launch (strictly prevents concurrent hard-cap overspend!)
                rsv = db.reserve_mission_call(mid)
                if not rsv.get("ok"):
                    if rsv.get("reason") == "task_budget_exhausted":
                        return {
                            "ok": False,
                            "budget_paused": True,
                            "pause_kind": "paused_budget",
                            "error": str(rsv.get("message") or "任务调用次数上限已耗尽"),
                            "effort_info": effort_info,
                            "mission_id": mid,
                            "launched": False,
                            "elapsed_ms": 0,
                        }
                    return _cancelled_res(str(rsv.get("reason") or "mission_not_running"))
                call_reserved = True

            # Determine CLI effort override arg (`__default__` suppresses member @effort on fallback)
            if effort_info.get("effective_effort"):
                cli_effort_arg: Optional[str] = str(effort_info["effective_effort"])
            elif effort_info.get("fallback_applied") or effort_info.get("source") == "default":
                cli_effort_arg = "__default__"
            else:
                cli_effort_arg = None

            if self._custom_executor is not None:
                ver = self._verify_memory_before_send(
                    group,
                    member,
                    prompt,
                    memory_bundle,
                    record_delivery=bool(mem_retrieved and not delivery_already_recorded),
                )
                if not ver.get("ok"):
                    return _cancelled_res(str(ver.get("reason") or "memory_recheck_failed"))
                dlv_done = bool(ver.get("delivery_recorded") or delivery_already_recorded)
                call_member = dict(member)
                call_member["_resolved_effort"] = effort_info
                call_member["_cli_effort_arg"] = cli_effort_arg
                res = self._custom_executor(group=group, member=call_member, prompt=prompt, run=run)
                if not isinstance(res, dict):
                    res = {"ok": False, "error": "模拟执行器返回无效结果"}
                if not res.get("pre_launch_failed"):
                    call_launched = True
                new_sid = (res.get("session_id") or "").strip()
                if new_sid and new_sid != sid:
                    db.update_group_member(member["member_id"], {"session_id": new_sid})
                    member["session_id"] = new_sid
                res.setdefault("elapsed_ms", int((time.monotonic() - t0) * 1000))
                res.setdefault("memory_retrieved", mem_retrieved)
                res.setdefault("memory_cancelled", False)
                res.setdefault("dispatched_to_executor", call_launched)
                res.setdefault("delivery_recorded", dlv_done)
                res["effort_info"] = effort_info
                res["mission_id"] = mid
                res["launched"] = call_launched
                if res.get("ok") and injected_followups:
                    run.ack_followups(len(injected_followups))
                    self._ack_mission_pending_followups(mid, injected_followups)
                # Settle inside pool_lock so post-call window budget is accounted atomically
                if call_reserved and not settle_done:
                    settle_done = True
                    post_pause = self._settle_call_with_window_budget(
                        mid, atype, str(member.get("model_override") or ""), applicable_wb, launched=call_launched
                    )
                    if post_pause:
                        res["post_budget_paused"] = True
                        res["pause_kind"] = post_pause[0]
                        res["pause_reason"] = post_pause[1]
                return res

            # Fast non-recording pre-check before building argv / waiting on sess_lock
            pre_ver = self._verify_memory_before_send(group, member, prompt, memory_bundle, record_delivery=False)
            if not pre_ver.get("ok"):
                return _cancelled_res(str(pre_ver.get("reason") or "memory_recheck_failed"))

            if not Path(cwd).is_dir():
                return {"ok": False, "error": f"工作目录不存在：{cwd}", "effort_info": effort_info, "mission_id": mid, "launched": False, "elapsed_ms": 0}

            agent_info = self._resolve_agent_info_fast(atype)
            access_mode = str(group.get("access_mode") or "workspace_write")
            member_label = re.sub(r"[\r\n\t]+", " ", str(member.get("display_name") or atype)).strip()[:40] or atype

            dsh_patch_path: Optional[str] = None
            dsh_extra_env: Optional[Dict[str, str]] = None
            if atype == "dsh":
                _, dsh_extra_env = _resolve_dsh_command(agent_info)
                dsh_patch_path = _create_dsh_headless_patch(str(member.get("model_override") or ""))

            argv, stdin_bytes, err = build_group_agent_argv(
                agent_type=atype,
                agent_info=agent_info,
                prompt=prompt,
                cwd=cwd,
                access_mode=access_mode,
                session_id=sid or None,
                model_override=str(member.get("model_override") or ""),
                dsh_patch_path=dsh_patch_path,
                extra_workspaces=policy.get("extra_workspaces") or [],
                effort_override=cli_effort_arg,
            )
            if err or not argv:
                if dsh_patch_path:
                    try:
                        os.remove(dsh_patch_path)
                    except Exception:
                        pass
                return {"ok": False, "error": err or "无法构建启动命令", "effort_info": effort_info, "mission_id": mid, "launched": False, "elapsed_ms": 0}

            # Serialize calls targeting the same local session_id (and write-mode/same-member ephemeral calls)
            dlv_done = delivery_already_recorded
            sess_lock = self._get_session_lock(
                atype,
                sid,
                member_id=str(member.get("member_id") or ""),
                access_mode=access_mode,
            )
            lock_wait_t0 = time.monotonic()
            prep_ms = int((lock_wait_t0 - t0) * 1000)
            try:
                acquired = self._acquire_session_lock(sess_lock, run)
                lock_wait_ms = int((time.monotonic() - lock_wait_t0) * 1000)
                if not acquired:
                    run.add_log(
                        f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms（已取消）"
                    )
                    return {
                        "ok": False,
                        "cancelled": True,
                        "error": "已取消",
                        "memory_retrieved": mem_retrieved,
                        "memory_cancelled": mem_retrieved,
                        "dispatched_to_executor": False,
                        "delivery_recorded": False,
                        "effort_info": effort_info,
                        "mission_id": mid,
                        "launched": False,
                        "elapsed_ms": 0,
                    }
                try:
                    if run.cancel_event.is_set():
                        run.add_log(
                            f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms（已取消）"
                        )
                        return {"ok": False, "cancelled": True, "error": "已取消", "memory_retrieved": mem_retrieved, "memory_cancelled": mem_retrieved, "dispatched_to_executor": False, "delivery_recorded": False, "effort_info": effort_info, "mission_id": mid, "launched": False, "elapsed_ms": 0}
                    if atype == "codex" and sid:
                        released = self._wait_codex_writer(sid, run, timeout_sec)
                        if run.cancel_event.is_set():
                            return _cancelled_res("cancelled")
                        if not released:
                            return {"ok": False, "launched": False, "error": "上一轮 Codex 仍占用会话，未重复执行，请稍后继续。",
                                    "session_id": sid, "mission_id": mid, "effort_info": effort_info}
                    ver_lock = self._verify_memory_before_send(
                        group,
                        member,
                        prompt,
                        memory_bundle,
                        record_delivery=bool(mem_retrieved and not delivery_already_recorded),
                    )
                    if not ver_lock.get("ok"):
                        run.add_log(
                            f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms（记忆复核已拦截）"
                        )
                        return _cancelled_res(str(ver_lock.get("reason") or "memory_recheck_failed"))
                    dlv_done = bool(ver_lock.get("delivery_recorded") or delivery_already_recorded)
                    spawn_t0 = time.monotonic()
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
                        spawn_ms = int((time.monotonic() - spawn_t0) * 1000)
                        run.add_log(
                            f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms / 进程启动 {spawn_ms}ms（启动失败）"
                        )
                        return {"ok": False, "error": f"启动进程失败：{type(exc).__name__}: {exc}", "effort_info": effort_info, "mission_id": mid, "launched": False, "elapsed_ms": 0}

                    # Process genuinely started -> counts against hard cap even if it later fails/times out!
                    call_launched = True
                    cli_t0 = time.monotonic()
                    spawn_ms = int((cli_t0 - spawn_t0) * 1000)
                    run.register_proc(proc)
                    elapsed_so_far_ms = int((cli_t0 - t0) * 1000)
                    run.add_log(
                        f"阶段进度({member_label}): 等待CLI返回（已耗时 {elapsed_so_far_ms}ms，准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms / 启动 {spawn_ms}ms）"
                    )
                    hb_stop = threading.Event()

                    def _watchdog() -> None:
                        while not hb_stop.wait(timeout=watchdog_sec):
                            if run.cancel_event.is_set() or proc.poll() is not None:
                                return
                            elapsed_min = max(1, int((time.monotonic() - t0) / 60))
                            run.add_log(f"心跳巡检：{member['display_name']} 仍在正常工作中（已运行 {elapsed_min} 分钟）")

                    hb_thread = threading.Thread(target=_watchdog, daemon=True)
                    hb_thread.start()
                    try:
                        if atype == "codex":
                            stdout_b, stderr_b, rc = _codex_turn(proc, stdin_bytes or b"", timeout_sec)
                            self._remember_codex_writer(proc, sid, stdout_b)
                            if self._writer_rejected(sid, rc, stdout_b, stderr_b):
                                # No turn started. Release the reservation before re-checking
                                # authorization, cancellation and the hard budget on retry.
                                call_launched = False
                                return {"ok": False, "launched": False, "_writer_busy": True,
                                        "error": "Codex 会话被其他进程占用，本次未执行。请等待原会话空闲后继续。",
                                        "session_id": sid, "effort_info": effort_info,
                                        "delivery_recorded": dlv_done, "mission_id": mid}

                        else:
                            stdout_b, stderr_b = proc.communicate(input=stdin_bytes or b"", timeout=timeout_sec)
                            rc = proc.returncode or 0
                    except subprocess.TimeoutExpired:
                        cli_ms = int((time.monotonic() - cli_t0) * 1000)
                        kill_process_tree(proc.pid)
                        run.add_log(
                            f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms / 进程启动 {spawn_ms}ms / CLI返回 {cli_ms}ms（超时）"
                        )
                        return {"ok": False, "error": f"任务已长时间无响应（已超过 {timeout_sec // 60} 分钟），已中断等待。", "timed_out": True, "effort_info": effort_info, "mission_id": mid, "launched": True, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                    except Exception as exc:
                        cli_ms = int((time.monotonic() - cli_t0) * 1000)
                        kill_process_tree(proc.pid)
                        run.add_log(
                            f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms / 进程启动 {spawn_ms}ms / CLI返回 {cli_ms}ms（中断）"
                        )
                        return {"ok": False, "error": f"执行中断：{type(exc).__name__}: {exc}", "effort_info": effort_info, "mission_id": mid, "launched": True, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                    finally:
                        hb_stop.set()
                        run.unregister_proc(proc)
                    cli_ms = int((time.monotonic() - cli_t0) * 1000)
                    status_suffix = "（已取消）" if run.cancel_event.is_set() else ""
                    run.add_log(
                        f"阶段耗时({member_label}): 准备 {prep_ms}ms / 等锁 {lock_wait_ms}ms / 进程启动 {spawn_ms}ms / CLI返回 {cli_ms}ms{status_suffix}"
                    )
                finally:
                    sess_lock.release()
            finally:
                if dsh_patch_path:
                    try:
                        os.remove(dsh_patch_path)
                    except Exception:
                        pass

            if run.cancel_event.is_set():
                return {"ok": False, "error": "已手动停止", "effort_info": effort_info, "mission_id": mid, "launched": True, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

            out_text = (stdout_b or b"").decode("utf-8", errors="ignore")
            err_text = (stderr_b or b"").decode("utf-8", errors="ignore").strip()
            parsed_sid, final_text = extract_session_and_text_from_jsonl(atype, out_text)
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            json_err = self._extract_json_error(out_text, final_text)
            if json_err:
                out_res: Dict[str, Any] = {
                    "ok": False,
                    "error": json_err,
                    "session_id": sid,
                    "elapsed_ms": elapsed_ms,
                    "delivery_recorded": dlv_done,
                    "effort_info": effort_info,
                    "mission_id": mid,
                    "launched": True,
                }
                if atype == "codex" and "'minimal' is not supported" in json_err:
                    out_res["_retry_codex_low_effort"] = True
                if call_reserved and not settle_done:
                    settle_done = True
                    post_pause = self._settle_call_with_window_budget(
                        mid, atype, str(member.get("model_override") or ""), applicable_wb, launched=True
                    )
                    if post_pause:
                        out_res["post_budget_paused"] = True
                        out_res["pause_kind"] = post_pause[0]
                        out_res["pause_reason"] = post_pause[1]
                return out_res
            if rc != 0 and not final_text:
                return {"ok": False, "error": err_text[:500] or f"退出码 {rc}", "session_id": sid, "effort_info": effort_info, "mission_id": mid, "launched": True, "elapsed_ms": elapsed_ms}
            if not final_text:
                return {"ok": False, "error": err_text[:500] or "Agent 未返回有效回复。", "session_id": sid, "effort_info": effort_info, "mission_id": mid, "launched": True, "elapsed_ms": elapsed_ms}

            if parsed_sid and parsed_sid != sid:
                db.update_group_member(member["member_id"], {"session_id": parsed_sid})
                member["session_id"] = parsed_sid
            if injected_followups:
                run.ack_followups(len(injected_followups))
                self._ack_mission_pending_followups(mid, injected_followups)
            ok_res: Dict[str, Any] = {
                "ok": True,
                "text": final_text,
                "session_id": parsed_sid or sid,
                "elapsed_ms": elapsed_ms,
                "memory_retrieved": mem_retrieved,
                "memory_cancelled": False,
                "dispatched_to_executor": True,
                "delivery_recorded": dlv_done,
                "effort_info": effort_info,
                "mission_id": mid,
                "launched": True,
            }
            if call_reserved and not settle_done:
                settle_done = True
                post_pause = self._settle_call_with_window_budget(
                    mid, atype, str(member.get("model_override") or ""), applicable_wb, launched=True
                )
                if post_pause:
                    ok_res["post_budget_paused"] = True
                    ok_res["pause_kind"] = post_pause[0]
                    ok_res["pause_reason"] = post_pause[1]
            return ok_res
        finally:
            if call_reserved and not settle_done and mid:
                try:
                    self._settle_call_with_window_budget(
                        mid, atype, str(member.get("model_override") or ""), applicable_wb, launched=call_launched
                    )
                except Exception:
                    pass
            if pool_lock is not None:
                try:
                    pool_lock.release()
                except Exception:
                    pass

    def _settle_call_with_window_budget(
        self,
        mission_id: str,
        agent_type: str,
        model_override: str,
        applicable_wb: List[Dict[str, Any]],
        *,
        launched: bool,
    ) -> Optional[Tuple[str, str]]:
        db = self.app.active_db
        if not mission_id:
            return None
        if launched and applicable_wb:
            live_m = db.get_group_mission(mission_id)
            if live_m:
                q_post = self._get_live_quota_for_agent(agent_type, refresh=True)
                wb_post = evaluate_window_budget_with_quota(
                    budget_spec=live_m.get("budget_spec") or {},
                    budget_state=live_m.get("budget_state") or {},
                    agent_type=agent_type,
                    model_override=model_override,
                    quota_info=q_post,
                    now=self._now(),
                    phase="post",
                )
                db.settle_mission_call(
                    mission_id,
                    launched=True,
                    budget_state=wb_post["budget_state"],
                    pause_kind=wb_post["pause_kind"],
                    pause_reason=wb_post["pause_reason"],
                    apply_pause=False,
                )
                if not wb_post["ok"]:
                    return (str(wb_post["pause_kind"]), str(wb_post["pause_reason"]))
                return None
        db.settle_mission_call(mission_id, launched=launched)
        return None

    @staticmethod
    def _extract_json_error(raw_stdout: str, final_text: str) -> str:
        for candidate in (final_text, *(raw_stdout or "").splitlines()):
            s = (candidate or "").strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            otype = str(obj.get("type") or "").lower()
            if otype in ("error", "turn.failed") or (isinstance(obj.get("error"), dict) and obj.get("error").get("message")):
                err_obj = obj.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    return str(err_obj["message"])[:500]
                if isinstance(obj.get("message"), str) and obj["message"].strip():
                    return obj["message"].strip()[:500]
            # Antigravity stream-json wraps error status inside {"event": "result", "result": {...}}
            res_obj = obj.get("result")
            if isinstance(res_obj, dict):
                status = str(res_obj.get("status") or "").strip().lower()
                if status and status not in ("success", "ok", "completed"):
                    r_err = res_obj.get("error") or res_obj.get("message") or res_obj.get("response")
                    if isinstance(r_err, dict) and r_err.get("message"):
                        return str(r_err["message"])[:500]
                    if isinstance(r_err, str) and r_err.strip():
                        return r_err.strip()[:500]
                    return f"Agent 返回失败状态：{res_obj.get('status')}"
        return ""

    # ------------------------------------------------------------------
    # Mode C: Multi-Model Advisory Council (Blind -> Cross-Critique -> Verdict)
    # ------------------------------------------------------------------

    def _run_council_discussion(
        self,
        group: Dict[str, Any],
        members: List[Dict[str, Any]],
        run: _ActiveRun,
        user_text: str,
        memory_context: str,
        council_rounds: int = 2,
        resume_checkpoint: Optional[Dict[str, Any]] = None,
    ) -> bool:
        db = self.app.active_db
        gid = group["group_id"]
        mid = str(run.mission_id or "").strip()
        lead = next((m for m in members if m.get("role") == "lead"), members[0])
        rounds = 2 if (int(council_rounds or 2) >= 2 and len(members) >= 2) else 1

        cp = resume_checkpoint if isinstance(resume_checkpoint, dict) and resume_checkpoint.get("kind") == "council" else {}
        blind_map: Dict[str, str] = dict(cp.get("blind_outputs") or {})
        critique_map: Dict[str, str] = dict(cp.get("critique_outputs") or {})
        m_by_id = {m["member_id"]: m for m in members}

        def _save_cp(stage: str) -> Dict[str, Any]:
            c = {
                "kind": "council",
                "council_rounds": rounds,
                "stage": stage,
                "blind_outputs": dict(blind_map),
                "critique_outputs": dict(critique_map),
            }
            if mid:
                db.update_group_mission(mid, {"checkpoint": c})
            return c

        # Stage 1: Independent blind opinions in parallel (skip members already completed in checkpoint!)
        pending_blind = [m for m in members if m["member_id"] not in blind_map]
        if pending_blind:
            run.set_status("council_blind", [m["display_name"] for m in pending_blind], 1)
            run.add_log(f"参谋讨论第 1 阶段：{len(pending_blind)} 位模型独立盲评中")
            blind_lock = threading.Lock()
            blind_budget: Optional[Tuple[str, str]] = None
            blind_quota: Optional[Tuple[Dict[str, Any], str]] = None

            def _ask_blind(m: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
                def _build_blind_prompt(mc: str) -> str:
                    mb = self._memory_block_for_prompt(mc)
                    return (
                        f"你正在参加 EDCA 群聊「{group['name']}」的【多模型参谋讨论 · 第1阶段独立盲评】。\n"
                        f"你的身份：{m['display_name']}（专长：{m.get('specialty') or '综合分析'}）。\n"
                        "重要约束：本模式为只读参谋讨论，禁止修改任何代码或文件，只输出分析与建议。\n"
                        "你当前看不到其他模型的观点，请独立思考并清晰给出：\n"
                        "1. 核心立场与推荐方案\n"
                        "2. 关键风险、盲区或反例\n"
                        "3. 可落地的下一步建议\n"
                        f"{mb}\n\n【讨论议题】\n{user_text}"
                    )
                return m, self._invoke_member_with_memory(group, m, _build_blind_prompt, user_text, run)

            with ThreadPoolExecutor(max_workers=min(4, len(pending_blind))) as pool:
                futs = [pool.submit(_ask_blind, m) for m in pending_blind]
                for fut in as_completed(futs):
                    if run.cancel_event.is_set():
                        return False
                    m, res = fut.result()
                    if res.get("budget_paused"):
                        with blind_lock:
                            if blind_budget is None:
                                blind_budget = (str(res.get("pause_kind") or "paused_budget"), str(res.get("error") or "任务预算已耗尽"))
                        continue
                    if res.get("ok") and res.get("text"):
                        txt = str(res["text"]).strip()
                        with blind_lock:
                            blind_map[m["member_id"]] = txt
                            if res.get("post_budget_paused") and blind_budget is None:
                                blind_budget = (str(res.get("pause_kind") or "paused_budget"), str(res.get("pause_reason") or "任务预算已耗尽"))
                        meta_b: Dict[str, Any] = {"mode": "council", "council_stage": "blind", "council_round": 1, "mission_id": mid}
                        if res.get("effort_info"):
                            meta_b["effort"] = res["effort_info"]
                        db.add_group_message(
                            group_id=gid,
                            sender_type="agent",
                            sender_name=m["display_name"],
                            content=txt,
                            run_id=run.run_id,
                            member_id=m["member_id"],
                            agent_type=m["agent_type"],
                            role_badge="独立盲评",
                            meta=meta_b,
                        )
                    else:
                        err = str(res.get("error") or "无回复")
                        run.add_log(f"盲评阶段 {m['display_name']} 失败：{err}")
                        with blind_lock:
                            if classify_agent_error(err) == "quota_exhausted" and blind_quota is None:
                                blind_quota = (m, err)
                            if res.get("post_budget_paused") and blind_budget is None:
                                blind_budget = (str(res.get("pause_kind") or "paused_budget"), str(res.get("pause_reason") or "任务预算已耗尽"))

            cp_blind = _save_cp("blind")
            if blind_budget is not None:
                self._pause_mission_for_budget(group, run, blind_budget[0], blind_budget[1], checkpoint=cp_blind)
                return False
            if blind_quota is not None:
                self._maybe_schedule_quota_wakeup(
                    group, blind_quota[0], blind_quota[1], run,
                    mode="council", user_text=user_text, step_key="council:blind", checkpoint=cp_blind,
                )
                return False

        blind_results = [(m_by_id[k], v) for k, v in blind_map.items() if k in m_by_id]
        if run.cancel_event.is_set() or not blind_results:
            return False

        # Stage 2: Cross-critique in parallel (skip members already completed in checkpoint!)
        if rounds >= 2 and len(blind_results) >= 2:
            pending_crit = [m for m, _ in blind_results if m["member_id"] not in critique_map]
            if pending_crit:
                run.set_status("council_critique", [m["display_name"] for m in pending_crit], 2)
                run.add_log("参谋讨论第 2 阶段：各模型交叉挑刺与立场修正")
                dossier = "\n\n".join(
                    f"=== {m['display_name']} 的独立观点 ===\n{txt[:1800]}"
                    for m, txt in blind_results
                )
                crit_lock = threading.Lock()
                crit_budget: Optional[Tuple[str, str]] = None
                crit_quota: Optional[Tuple[Dict[str, Any], str]] = None

                def _ask_critique(m: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
                    prompt = (
                        f"你正在参加 EDCA 群聊「{group['name']}」的【多模型参谋讨论 · 第2阶段交叉挑刺】。\n"
                        f"你的身份：{m['display_name']}。保持只读讨论，禁止修改文件。\n"
                        "请阅读所有成员的独立观点，不要客套附和，重点输出：\n"
                        "1. 指出其他方案中你认为最危险的漏洞或遗漏\n"
                        "2. 结合他人观点后，你是否修正自己的建议及理由\n\n"
                        f"【原议题】\n{user_text}\n\n{dossier}"
                    )
                    return m, self._invoke_member(group, m, prompt, run)

                with ThreadPoolExecutor(max_workers=min(4, len(pending_crit))) as pool:
                    futs = [pool.submit(_ask_critique, m) for m in pending_crit]
                    for fut in as_completed(futs):
                        if run.cancel_event.is_set():
                            return False
                        m, res = fut.result()
                        if res.get("budget_paused"):
                            with crit_lock:
                                if crit_budget is None:
                                    crit_budget = (str(res.get("pause_kind") or "paused_budget"), str(res.get("error") or "任务预算已耗尽"))
                            continue
                        if res.get("ok") and res.get("text"):
                            txt = str(res["text"]).strip()
                            with crit_lock:
                                critique_map[m["member_id"]] = txt
                                if res.get("post_budget_paused") and crit_budget is None:
                                    crit_budget = (str(res.get("pause_kind") or "paused_budget"), str(res.get("pause_reason") or "任务预算已耗尽"))
                            meta_c: Dict[str, Any] = {"mode": "council", "council_stage": "critique", "council_round": 2, "mission_id": mid}
                            if res.get("effort_info"):
                                meta_c["effort"] = res["effort_info"]
                            db.add_group_message(
                                group_id=gid,
                                sender_type="agent",
                                sender_name=m["display_name"],
                                content=txt,
                                run_id=run.run_id,
                                member_id=m["member_id"],
                                agent_type=m["agent_type"],
                                role_badge="交叉挑刺",
                                meta=meta_c,
                            )
                        else:
                            err = str(res.get("error") or "无回复")
                            with crit_lock:
                                if classify_agent_error(err) == "quota_exhausted" and crit_quota is None:
                                    crit_quota = (m, err)
                                if res.get("post_budget_paused") and crit_budget is None:
                                    crit_budget = (str(res.get("pause_kind") or "paused_budget"), str(res.get("pause_reason") or "任务预算已耗尽"))

                cp_crit = _save_cp("critique")
                if crit_budget is not None:
                    self._pause_mission_for_budget(group, run, crit_budget[0], crit_budget[1], checkpoint=cp_crit)
                    return False
                if crit_quota is not None:
                    self._maybe_schedule_quota_wakeup(
                        group, crit_quota[0], crit_quota[1], run,
                        mode="council", user_text=user_text, step_key="council:critique", checkpoint=cp_crit,
                    )
                    return False

        critique_results = [(m_by_id[k], v) for k, v in critique_map.items() if k in m_by_id]
        if run.cancel_event.is_set():
            return False

        # Stage 3: Lead synthesis / Verdict card
        cp_verdict = _save_cp("verdict")
        run.set_status("lead_synthesizing", [lead["display_name"]], rounds + 1)
        run.add_log(f"主参谋 {lead['display_name']} 正在综合各方观点生成裁决书")
        all_blind = "\n\n".join(f"【独立盲评 · {m['display_name']}】\n{txt[:1800]}" for m, txt in blind_results)
        all_crit = "\n\n".join(f"【交叉挑刺 · {m['display_name']}】\n{txt[:1400]}" for m, txt in critique_results)
        verdict_prompt = (
            f"你是 EDCA 群聊「{group['name']}」的主参谋裁判（{lead['display_name']}）。\n"
            "请综合本次多模型盲评与交叉挑刺，输出一份清晰、客观、可执行的【主参谋裁决书】（只读总结，不改文件），严格包含以下四节：\n"
            "### 一、一致共识\n"
            "### 二、核心分歧与权衡\n"
            "### 三、最终推荐方案\n"
            "### 四、可执行行动清单\n"
            "（行动清单请用 `- [ ] 具体行动项` 列表写出 3~6 条，方便用户一键转为长期目标清单）\n\n"
            f"【原议题】\n{user_text}\n\n{all_blind}"
            + (f"\n\n{all_crit}" if all_crit else "")
        )
        verdict_res = self._invoke_member(group, lead, verdict_prompt, run)
        if verdict_res.get("budget_paused"):
            self._pause_mission_for_budget(
                group, run,
                str(verdict_res.get("pause_kind") or "paused_budget"),
                str(verdict_res.get("error") or "任务预算已耗尽"),
                checkpoint=cp_verdict,
            )
            return False
        if verdict_res.get("ok") and verdict_res.get("text"):
            vtxt = str(verdict_res["text"]).strip()
            meta_v: Dict[str, Any] = {
                "mode": "council",
                "council_stage": "verdict",
                "is_verdict": True,
                "participants": [m["display_name"] for m, _ in blind_results],
                "mission_id": mid,
            }
            if verdict_res.get("effort_info"):
                meta_v["effort"] = verdict_res["effort_info"]
            db.add_group_message(
                group_id=gid,
                sender_type="agent",
                sender_name=lead["display_name"],
                content=vtxt,
                run_id=run.run_id,
                member_id=lead["member_id"],
                agent_type=lead["agent_type"],
                role_badge="主参谋裁决书",
                meta=meta_v,
            )
            return True
        verdict_err = str(verdict_res.get("error") or "主参谋生成裁决书失败")
        sched_v = self._maybe_schedule_quota_wakeup(
            group, lead, verdict_err, run,
            mode="council", user_text=user_text, step_key="council:verdict", checkpoint=cp_verdict,
        )
        if sched_v is None and not run.quota_paused:
            run.failed = True
            run.failure_reason = verdict_err
        return False

    # ------------------------------------------------------------------
    # Mode B: Long-Running Goal Advancement Loop (auto-compact >= 60%)
    # ------------------------------------------------------------------

    def _run_goal_loop(
        self,
        group: Dict[str, Any],
        members: List[Dict[str, Any]],
        run: _ActiveRun,
        user_text: str,
        memory_context: str,
        max_steps: int = 5,
        budget_minutes: int = 40,
        resume_checkpoint: Optional[Dict[str, Any]] = None,
    ) -> bool:
        db = self.app.active_db
        gid = group["group_id"]
        mid = str(run.mission_id or "").strip()
        lead = next((m for m in members if m.get("role") == "lead"), members[0])
        deadline = time.monotonic() + budget_minutes * 60

        # If group has no goals yet and user sent an instruction, create an initial goal automatically.
        goals = db.list_group_goals(gid)
        if not goals and user_text.strip():
            created = db.create_group_goal(gid, user_text.strip()[:80], acceptance=user_text.strip())
            goals = [created] if created else []

        cp = resume_checkpoint if isinstance(resume_checkpoint, dict) and resume_checkpoint.get("kind") == "goal" else {}
        start_step = max(1, int(cp.get("steps_completed") or 0) + 1)
        if start_step > max_steps:
            start_step = 1
        completed_in_run = 0
        for step in range(start_step, max_steps + 1):
            if run.cancel_event.is_set():
                return False
            if time.monotonic() >= deadline:
                db.add_group_message(
                    group_id=gid,
                    sender_type="system",
                    sender_name="系统",
                    run_id=run.run_id,
                    content=f"持久推进已达到本次时长预算（{budget_minutes} 分钟），已安全暂停并保留进度。",
                )
                return True

            # Auto-compact any member >= 60% context before each step
            self._maybe_auto_compact_members(gid, members, run, threshold_pct=self.AUTO_COMPACT_THRESHOLD_PCT)

            goals = db.list_group_goals(gid)
            current = next((g for g in goals if g.get("status") == "in_progress"), None)
            if current is None:
                current = next((g for g in goals if g.get("status") == "todo"), None)
            if current is None:
                db.add_group_message(
                    group_id=gid,
                    sender_type="system",
                    sender_name="系统",
                    run_id=run.run_id,
                    content=f"🎉 当前长期目标清单已全部推进完成（本轮完成 {completed_in_run} 项）。",
                )
                return True

            db.update_group_goal(current["goal_id"], {"status": "in_progress"})
            goal_cp = {
                "kind": "goal",
                "steps_completed": step - 1,
                "max_steps": max_steps,
                "current_goal_id": current["goal_id"],
            }
            if mid:
                db.update_group_mission(mid, {"checkpoint": goal_cp})
            assignee = next(
                (m for m in members if m["member_id"] == current.get("assignee_member_id")),
                lead,
            )
            run.set_status("workers_running", [assignee["display_name"]], step)
            run.add_log(f"持久推进第 {step}/{max_steps} 步：推进目标「{current['title']}」")

            # Pending followups are injected & acknowledged on success inside _invoke_member_once
            fu_block = ""
            checklist_lines = "\n".join(
                f"- [{g['status']}] {g['title']}" + (f"（验收：{g['acceptance']}）" if g.get("acceptance") else "")
                for g in goals
            )
            def _build_step_prompt(mc: str) -> str:
                mb = self._memory_block_for_prompt(mc)
                return (
                    f"你正在 EDCA 群聊「{group['name']}」的【长时间持久推进模式】中执行第 {step}/{max_steps} 步。\n"
                    f"当前负责成员：{assignee['display_name']} | 工作区：{group.get('workspace_dir') or '默认'} | 权限：{group.get('access_mode')}\n"
                    f"【全部长期目标清单】\n{checklist_lines}\n\n"
                    f"【本步聚焦目标】\n标题：{current['title']}\n"
                    + (f"验收标准：{current['acceptance']}\n" if current.get("acceptance") else "")
                    + (f"已有进度笔记：{current['progress_note']}\n" if current.get("progress_note") else "")
                    + (f"\n【用户本轮补充说明】\n{user_text}\n" if user_text else "")
                    + fu_block
                    + mb
                    + "\n\n请切实推进当前目标并汇报本步产出与验证结果。回复末尾必须单独一行输出以下三种状态标记之一：\n"
                    "- 如果本目标已完全达到验收标准：[GOAL_STATUS: DONE]\n"
                    "- 如果已取得进展但还需下一步继续：[GOAL_STATUS: CONTINUE]\n"
                    "- 如果遇到需要用户拍板/凭据/高危确认的阻塞：[GOAL_STATUS: BLOCKED: 简短阻塞原因]\n"
                )
            orig_assignee_sid = str(assignee.get("session_id") or "").strip()
            goal_diff = assess_task_difficulty(
                user_text,
                subtask_title=str(current.get("title") or ""),
                subtask_instruction=str(current.get("acceptance") or ""),
                work_mode="goal",
                role="worker",
            )
            prev_diff = getattr(self._tls, "difficulty_override", None)
            self._tls.difficulty_override = goal_diff
            try:
                res = self._invoke_member_with_memory(group, assignee, _build_step_prompt, f"{current['title']} {user_text}", run)
            finally:
                self._tls.difficulty_override = prev_diff

            if res.get("budget_paused"):
                self._pause_mission_for_budget(
                    group, run,
                    str(res.get("pause_kind") or "paused_budget"),
                    str(res.get("error") or "任务预算已耗尽"),
                    checkpoint=goal_cp,
                )
                return False

            if not res.get("ok") or not res.get("text"):
                err = str(res.get("error") or "执行失败")
                quota_hit = classify_agent_error(err) == "quota_exhausted"
                db.update_group_goal(
                    current["goal_id"],
                    {"status": "in_progress" if quota_hit else "blocked", "progress_note": f"{'额度不足等待唤醒' if quota_hit else '执行失败'}：{err}"},
                )
                db.add_group_message(
                    group_id=gid,
                    sender_type="system",
                    sender_name="系统",
                    run_id=run.run_id,
                    content=f"目标「{current['title']}」{'因个人订阅额度耗尽暂缓' if quota_hit else '执行遇到异常已暂停'}：{err}",
                    meta={"mode": "goal", "goal_id": current["goal_id"], "goal_blocked": not quota_hit, "block_reason": err, "mission_id": mid},
                )
                if quota_hit:
                    self._maybe_schedule_quota_wakeup(
                        group, assignee, err, run,
                        mode="goal", user_text=user_text, goal_title=str(current.get("title") or ""),
                        step_key=f"goal:{current['goal_id']}", checkpoint=goal_cp,
                    )
                else:
                    run.failed = True
                    run.failure_reason = err
                return False

            reply_text = str(res["text"]).strip()
            m_blocked = re.search(r"\[GOAL_STATUS:\s*BLOCKED(?::\s*([^\]]+))?\]", reply_text, re.IGNORECASE)
            m_done = re.search(r"\[GOAL_STATUS:\s*DONE\]", reply_text, re.IGNORECASE)
            clean_note = re.sub(r"\[GOAL_STATUS:[^\]]+\]", "", reply_text).strip()[-400:]

            if m_blocked:
                reason = (m_blocked.group(1) or "需要人工确认后继续").strip()
                db.update_group_goal(current["goal_id"], {"status": "blocked", "progress_note": f"阻塞：{reason}\n{clean_note}"[:500]})
                meta_bl: Dict[str, Any] = {"mode": "goal", "goal_id": current["goal_id"], "goal_blocked": True, "block_reason": reason, "mission_id": mid}
                if res.get("effort_info"):
                    meta_bl["effort"] = res["effort_info"]
                db.add_group_message(
                    group_id=gid,
                    sender_type="agent",
                    sender_name=assignee["display_name"],
                    content=reply_text,
                    run_id=run.run_id,
                    member_id=assignee["member_id"],
                    agent_type=assignee["agent_type"],
                    role_badge="待你拍板",
                    meta=meta_bl,
                )
                # Never auto-confirm blocked / dangerous actions; invalidate any stale wakeups for this mission
                if mid:
                    db.update_group_mission(mid, {
                        "status": "paused_blocked",
                        "pause_kind": "goal_blocked",
                        "pause_reason": f"目标「{current['title']}」需要人工确认：{reason}",
                    })
                    db.invalidate_quota_wakeups(group_id=gid, mission_id=mid, reason="goal_blocked_manual_required")
                return False

            if m_done:
                completed_in_run += 1
                db.update_group_goal(current["goal_id"], {"status": "done", "progress_note": clean_note})
                meta_dn: Dict[str, Any] = {"mode": "goal", "goal_id": current["goal_id"], "goal_done": True, "mission_id": mid}
                if res.get("effort_info"):
                    meta_dn["effort"] = res["effort_info"]
                db.add_group_message(
                    group_id=gid,
                    sender_type="agent",
                    sender_name=assignee["display_name"],
                    content=reply_text,
                    run_id=run.run_id,
                    member_id=assignee["member_id"],
                    agent_type=assignee["agent_type"],
                    role_badge="目标已完成",
                    meta=meta_dn,
                )
                allowed_g_types = _GROUP_AGENT_CONN_TYPES.get(str(assignee.get("agent_type") or "").strip().lower(), ())
                try:
                    out_g = db.commit_group_memory_if_authorized(
                        group_id=gid,
                        expected_space_id=str(group.get("space_id") or ""),
                        member_id=str(assignee["member_id"]),
                        allowed_agent_types=allowed_g_types,
                        bound_real_session_id=orig_assignee_sid,
                        source_goal_id=str(current["goal_id"]),
                        msg_sender_type="agent",
                        is_auto=True,
                        require_group_auto_save_flag=False,
                        summary="",
                        summary_template=f"[长期目标完成 · {{group_name}}] {current['title']}",
                        verbatim_quote=clean_note or reply_text[:500],
                        source_agent="group_chat",
                        speaker=assignee["display_name"],
                        kind="decision",
                        keywords=["长期目标完成"],
                        keyword_include_group_name=True,
                        category="项目进展",
                        curation_status="local_auto",
                    )
                    if not out_g.get("committed"):
                        run.add_log(f"目标完成记录未自动写入长期记忆（status={out_g.get('reason')}）")
                except Exception as exc:
                    run.add_log(f"目标完成记录写入异常（{type(exc).__name__}）")
            else:
                db.update_group_goal(current["goal_id"], {"status": "in_progress", "progress_note": clean_note})
                meta_st: Dict[str, Any] = {"mode": "goal", "goal_id": current["goal_id"], "mission_id": mid}
                if res.get("effort_info"):
                    meta_st["effort"] = res["effort_info"]
                db.add_group_message(
                    group_id=gid,
                    sender_type="agent",
                    sender_name=assignee["display_name"],
                    content=reply_text,
                    run_id=run.run_id,
                    member_id=assignee["member_id"],
                    agent_type=assignee["agent_type"],
                    role_badge=f"持久推进 {step}/{max_steps}",
                    meta=meta_st,
                )

            next_goal_cp = {"kind": "goal", "steps_completed": step, "max_steps": max_steps, "current_goal_id": current["goal_id"]}
            if mid:
                db.update_group_mission(mid, {"checkpoint": next_goal_cp})
            if res.get("post_budget_paused"):
                # Check if all goals are actually done OR this was the final step (no remaining steps -> completed!)
                rem_goals = [g for g in db.list_group_goals(gid) if g.get("status") in ("todo", "in_progress")]
                if not rem_goals or step >= max_steps:
                    return True
                self._pause_mission_for_budget(
                    group, run,
                    str(res.get("pause_kind") or "paused_budget"),
                    str(res.get("pause_reason") or "任务预算已耗尽"),
                    checkpoint=next_goal_cp,
                )
                return False

        db.add_group_message(
            group_id=gid,
            sender_type="system",
            sender_name="系统",
            run_id=run.run_id,
            content=f"本次持久推进已达到步数上限（{max_steps} 步，完成 {completed_in_run} 项目标），进度已保存。可随时点击继续推进或交给定时任务接力。",
        )
        return True
