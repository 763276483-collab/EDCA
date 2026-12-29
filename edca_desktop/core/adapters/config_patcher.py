"""Safe, Idempotent, Rollback-Capable Host Config Patcher (Section 3)."""

from __future__ import annotations

import copy
import difflib
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

EDCA_SERVER_KEY = "edca-memory"
EDCA_HOOK_MARKER = "--connection-id"


def write_utf8_lf(path: Path, text: str) -> None:
    """Keep LF endings on Windows, including Python 3.9."""
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


def _load_json_safe(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    return json.loads(raw) if raw else {}


def _merge_edca_snippet(existing: Dict[str, Any], snippet: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(existing)
    if "mcpServers" in snippet:
        merged.setdefault("mcpServers", {})[EDCA_SERVER_KEY] = copy.deepcopy(snippet["mcpServers"][EDCA_SERVER_KEY])
    if "plugins" in snippet:
        merged.setdefault("plugins", {})[EDCA_SERVER_KEY] = copy.deepcopy(snippet["plugins"][EDCA_SERVER_KEY])
    if "hooks" in snippet:
        hooks = merged.setdefault("hooks", {})
        for ev_name, entries in snippet["hooks"].items():
            cur_list = hooks.setdefault(ev_name, [])
            cleaned = [it for it in cur_list if not (isinstance(it, dict) and EDCA_HOOK_MARKER in str(it.get("command", "")) and "edca" in str(it.get("command", "")).lower())]
            cleaned.extend(copy.deepcopy(entries))
            hooks[ev_name] = cleaned
    return merged


def _strip_edca_entries(existing: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = copy.deepcopy(existing)
    if isinstance(cleaned.get("mcpServers"), dict):
        cleaned["mcpServers"].pop(EDCA_SERVER_KEY, None)
    if isinstance(cleaned.get("plugins"), dict):
        cleaned["plugins"].pop(EDCA_SERVER_KEY, None)
    if isinstance(cleaned.get("hooks"), dict):
        for ev_name in list(cleaned["hooks"].keys()):
            val = cleaned["hooks"][ev_name]
            if isinstance(val, list):
                kept = [it for it in val if not (isinstance(it, dict) and EDCA_HOOK_MARKER in str(it.get("command", "")) and "edca" in str(it.get("command", "")).lower())]
                if kept:
                    cleaned["hooks"][ev_name] = kept
                else:
                    del cleaned["hooks"][ev_name]
    return cleaned


def preview_config_patch(target_path: Path, snippet: Dict[str, Any]) -> Dict[str, Any]:
    before_obj = _load_json_safe(target_path)
    after_obj = _merge_edca_snippet(before_obj, snippet)
    before_txt = json.dumps(before_obj, ensure_ascii=False, indent=2) + "\n"
    after_txt = json.dumps(after_obj, ensure_ascii=False, indent=2) + "\n"
    diff = "".join(difflib.unified_diff(before_txt.splitlines(keepends=True), after_txt.splitlines(keepends=True), fromfile=f"{target_path.name} (修改前)", tofile=f"{target_path.name} (修改后)"))
    return {"target_path": str(target_path), "file_exists": target_path.exists(), "changed": before_txt != after_txt, "diff": diff, "after_preview": after_txt}


def apply_config_patch(target_path: Path, snippet: Dict[str, Any], backup_dir: Path) -> Dict[str, Any]:
    before_obj = _load_json_safe(target_path)
    after_obj = _merge_edca_snippet(before_obj, snippet)
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path: Optional[Path] = None
    if target_path.exists():
        backup_path = backup_dir / f"{target_path.stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.bak.json"
        shutil.copy2(target_path, backup_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    write_utf8_lf(target_path, json.dumps(after_obj, ensure_ascii=False, indent=2) + "\n")
    return {"applied": True, "target_path": str(target_path), "backup_path": str(backup_path) if backup_path else None}


def rollback_config_patch(target_path: Path) -> Dict[str, Any]:
    if not target_path.exists():
        return {"rolled_back": False, "reason": "file_not_found"}
    stripped = _strip_edca_entries(_load_json_safe(target_path))
    write_utf8_lf(target_path, json.dumps(stripped, ensure_ascii=False, indent=2) + "\n")
    return {"rolled_back": True, "target_path": str(target_path)}
