"""Local Agent Auto-Scanner & Safe One-Click Connector (backup, idempotent merge, rollback)."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config_patcher import (
    EDCA_SERVER_KEY,
    apply_config_patch,
    rollback_config_patch,
)
from .registry import AGENT_CATALOG, EDCA_AGENT_RULE_SNIPPET, generate_minimal_mcp_snippet, get_agent_spec

RULE_BEGIN = "<!-- >>> EDCA_MEMORY_RULE_BEGIN >>> -->"
RULE_END = "<!-- <<< EDCA_MEMORY_RULE_END <<< -->"
TOML_BEGIN = "# >>> EDCA_MEMORY_BEGIN >>>"
TOML_END = "# <<< EDCA_MEMORY_END <<<"


def _resolve_appdata(appdata_override: Optional[Path] = None) -> Path:
    if appdata_override is not None:
        return appdata_override
    if sys.platform == "win32":
        raw = os.environ.get("APPDATA")
        if raw:
            return Path(raw)
        return Path.home() / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    raw = os.environ.get("XDG_CONFIG_HOME")
    return Path(raw) if raw else Path.home() / ".config"


def _agent_targets(
    agent_type: str,
    home: Path,
    appdata: Path,
) -> Dict[str, Any]:
    """Return resolved config path, rule path, format, and binary candidates for an agent."""
    mapping: Dict[str, Dict[str, Any]] = {
        "antigravity": {
            "config_path": home / ".gemini" / "config" / "mcp_config.json",
            "rule_path": home / ".gemini" / "config" / "rules" / "edca_memory_gate.md",
            "rule_frontmatter": "---\ntrigger: always_on\n---\n\n",
            "detect_dirs": [home / ".gemini" / "config", home / ".gemini" / "antigravity"],
            "bins": ["agy", "antigravity"],
            "format": "json",
            "auto_connect": True,
            "mcp_only": True,
        },
        "gemini_cli": {
            "config_path": home / ".gemini" / "settings.json",
            "rule_path": home / ".gemini" / "GEMINI.md",
            "detect_dirs": [],
            "detect_files": [home / ".gemini" / "settings.json", home / ".gemini" / "GEMINI.md"],
            "bins": ["gemini"],
            "format": "json",
            "auto_connect": True,
        },
        "claude_code": {
            "config_path": home / ".claude" / "settings.json",
            "rule_path": home / ".claude" / "CLAUDE.md",
            "detect_dirs": [home / ".claude"],
            "bins": ["claude"],
            "format": "json",
            "auto_connect": True,
        },
        "claude_desktop": {
            "config_path": appdata / "Claude" / "claude_desktop_config.json",
            "rule_path": None,
            "detect_dirs": [appdata / "Claude"],
            "bins": [],
            "format": "json",
            "auto_connect": True,
            "mcp_only": True,
        },
        "codex_cli": {
            "config_path": home / ".codex" / "config.toml",
            "rule_path": home / ".codex" / "AGENTS.md",
            "detect_dirs": [home / ".codex"],
            "bins": ["codex"],
            "format": "toml",
            "auto_connect": True,
            "mcp_only": True,
        },
        "codex_desktop": {
            "config_path": appdata / "Codex" / "config.json",
            "rule_path": home / ".codex" / "AGENTS.md",
            "detect_dirs": [appdata / "Codex"],
            "bins": [],
            "format": "json",
            "auto_connect": True,
        },
        "cursor": {
            "config_path": home / ".cursor" / "mcp.json",
            "rule_path": home / ".cursor" / "rules" / "edca_memory.mdc",
            "detect_dirs": [home / ".cursor"],
            "bins": ["cursor"],
            "format": "json",
            "auto_connect": True,
            "mcp_only": True,
        },
        "vscode_copilot": {
            "config_path": appdata / "Code" / "User" / "mcp.json",
            "rule_path": None,
            "detect_dirs": [appdata / "Code" / "User"],
            "bins": ["code"],
            "format": "json",
            "auto_connect": True,
            "mcp_only": True,
        },
        "workbuddy": {
            "config_path": home / ".workbuddy" / "mcp.json",
            "rule_path": None,
            "detect_dirs": [home / ".workbuddy"],
            "bins": ["workbuddy"],
            "format": "json",
            "auto_connect": True,
            "mcp_only": True,
        },
        "deepseek_harness": {
            "config_path": home / ".deepseek" / "mcp.json",
            "rule_path": None,
            "detect_dirs": [home / ".deepseek"],
            "bins": ["dsh", "deepseek"],
            "format": "json",
            "auto_connect": True,
            "mcp_only": True,
        },
        "openclaw": {
            "config_path": home / ".openclaw" / "plugins.json",
            "rule_path": None,
            "detect_dirs": [home / ".openclaw"],
            "bins": ["openclaw"],
            "format": "json",
            "auto_connect": True,
        },
        "chatgpt_web": {
            "config_path": None,
            "rule_path": None,
            "detect_dirs": [],
            "bins": [],
            "format": "remote",
            "auto_connect": False,
            "reason_unsupported": "网页端无法通过修改本机文件接入，请使用远程 OAuth 2.1 + HTTPS 隧道向导。",
        },
        "chatgpt_work": {
            "config_path": None,
            "rule_path": None,
            "detect_dirs": [],
            "bins": [],
            "format": "remote",
            "auto_connect": False,
            "reason_unsupported": "云端/企业工作区需按工作区连接器策略配置，不支持本地文件直连。",
        },
    }
    return mapping.get(
        agent_type,
        {
            "config_path": None,
            "rule_path": None,
            "detect_dirs": [],
            "bins": [],
            "format": "unknown",
            "auto_connect": False,
            "reason_unsupported": "暂未配置自动扫描规则。",
        },
    )


def _check_config_has_edca(path: Optional[Path], fmt: str) -> bool:
    if not path or not path.exists():
        return False
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if fmt == "json":
        try:
            obj = json.loads(raw) if raw.strip() else {}
            if not isinstance(obj, dict):
                return False
            if isinstance(obj.get("mcpServers"), dict) and EDCA_SERVER_KEY in obj["mcpServers"]:
                return True
            if isinstance(obj.get("plugins"), dict) and EDCA_SERVER_KEY in obj["plugins"]:
                return True
            if isinstance(obj.get("servers"), dict) and EDCA_SERVER_KEY in obj["servers"]:
                return True
        except Exception:
            return EDCA_SERVER_KEY in raw
    elif fmt == "toml":
        return (
            TOML_BEGIN in raw
            or "[mcp_servers.edca-memory]" in raw
            or '[mcp_servers."edca-memory"]' in raw
        )
    return False


def _check_rule_has_edca(rule_path: Optional[Path]) -> bool:
    if not rule_path or not rule_path.exists():
        return False
    try:
        raw = rule_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return RULE_BEGIN in raw or "edca_search_memory" in raw


def _backup_file(path: Path, backup_dir: Path) -> Optional[str]:
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"{path.stem}_{ts}{path.suffix}.bak"
    shutil.copy2(path, dst)
    return str(dst)


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _apply_codex_toml_patch(
    target_path: Path,
    python_exe: str,
    connection_id: str,
    app_root: Optional[str],
    data_dir: Optional[str],
    backup_dir: Path,
) -> Dict[str, Any]:
    existing = target_path.read_text(encoding="utf-8") if target_path.exists() else ""
    if (
        (
            "[mcp_servers.edca-memory]" in existing
            or '[mcp_servers."edca-memory"]' in existing
        )
        and TOML_BEGIN not in existing
    ):
        return {
            "applied": True,
            "skipped_existing_manual": True,
            "target_path": str(target_path),
            "backup_path": None,
            "note": "检测到 config.toml 已有手写的 edca-memory 配置，已保留未覆盖。",
        }

    if app_root:
        bridge_script = str((Path(app_root) / "core" / "bridge_cli.py").resolve())
        args = ["-X", "utf8", bridge_script, "mcp", "--connection-id", connection_id, "--agent-type", "codex_cli"]
    else:
        args = ["-X", "utf8", "-m", "core.mcp_server", "--connection-id", connection_id, "--agent-type", "codex_cli"]
    if data_dir:
        args.extend(["--data-dir", data_dir])

    args_toml = ", ".join(_toml_str(a) for a in args)
    env_pairs = [
        f"PYTHONUTF8 = {_toml_str('1')}",
        f"PYTHONIOENCODING = {_toml_str('utf-8')}",
        f"EDCA_AGENT_TYPE = {_toml_str('codex_cli')}",
    ]
    if data_dir:
        env_pairs.append(f"EDCA_DATA_DIR = {_toml_str(data_dir)}")

    block_lines = [
        TOML_BEGIN,
        f"[mcp_servers.{EDCA_SERVER_KEY}]",
        f"command = {_toml_str(python_exe)}",
        f"args = [{args_toml}]",
        f"env = {{ {', '.join(env_pairs)} }}",
    ]
    if app_root:
        block_lines.append(f"cwd = {_toml_str(app_root)}")
    block_lines.append(TOML_END)
    block = "\n".join(block_lines) + "\n"

    backup_path = _backup_file(target_path, backup_dir)
    if TOML_BEGIN in existing and TOML_END in existing:
        pattern = re.compile(re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\r?\n?", re.DOTALL)
        updated = pattern.sub(block, existing)
    else:
        sep = "\n\n" if existing.strip() else ""
        updated = existing.rstrip() + sep + block

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(updated, encoding="utf-8", newline="\n")
    return {"applied": True, "target_path": str(target_path), "backup_path": backup_path}


def _rollback_codex_toml_patch(target_path: Path) -> Dict[str, Any]:
    if not target_path.exists():
        return {"rolled_back": False, "reason": "file_not_found"}
    existing = target_path.read_text(encoding="utf-8")
    if TOML_BEGIN not in existing or TOML_END not in existing:
        return {"rolled_back": False, "reason": "no_managed_block"}
    pattern = re.compile(r"\r?\n?" + re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\r?\n?", re.DOTALL)
    updated = pattern.sub("\n", existing).strip() + "\n"
    target_path.write_text(updated, encoding="utf-8", newline="\n")
    return {"rolled_back": True, "target_path": str(target_path)}


def _apply_rule_file(
    rule_path: Path,
    backup_dir: Path,
    frontmatter: str = "",
) -> Dict[str, Any]:
    existing = rule_path.read_text(encoding="utf-8") if rule_path.exists() else ""
    if "edca_search_memory" in existing and RULE_BEGIN not in existing:
        return {"written": False, "skipped": True, "rule_path": str(rule_path), "reason": "already_has_rule"}

    managed = f"{RULE_BEGIN}\n{EDCA_AGENT_RULE_SNIPPET}\n{RULE_END}\n"
    backup_path = _backup_file(rule_path, backup_dir)
    if RULE_BEGIN in existing and RULE_END in existing:
        pattern = re.compile(re.escape(RULE_BEGIN) + r".*?" + re.escape(RULE_END) + r"\r?\n?", re.DOTALL)
        updated = pattern.sub(managed, existing)
    elif existing.strip():
        updated = existing.rstrip() + "\n\n" + managed
    else:
        updated = (frontmatter or "") + managed

    rule_path.parent.mkdir(parents=True, exist_ok=True)
    rule_path.write_text(updated, encoding="utf-8", newline="\n")
    return {"written": True, "rule_path": str(rule_path), "backup_path": backup_path}


def _apply_vscode_mcp_patch(
    target_path: Path,
    mcp_entry: Dict[str, Any],
    backup_dir: Path,
) -> Dict[str, Any]:
    """VS Code mcp.json uses top-level `servers` instead of `mcpServers`."""
    before_obj: Dict[str, Any] = {}
    if target_path.exists():
        raw = target_path.read_text(encoding="utf-8").strip()
        before_obj = json.loads(raw) if raw else {}
    backup_path = _backup_file(target_path, backup_dir)
    after_obj = dict(before_obj)
    servers = dict(after_obj.get("servers") or {})
    servers[EDCA_SERVER_KEY] = {"type": "stdio", **mcp_entry}
    after_obj["servers"] = servers
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(json.dumps(after_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {"applied": True, "target_path": str(target_path), "backup_path": backup_path}


def _rollback_vscode_mcp_patch(target_path: Path) -> Dict[str, Any]:
    if not target_path.exists():
        return {"rolled_back": False, "reason": "file_not_found"}
    raw = target_path.read_text(encoding="utf-8").strip()
    obj = json.loads(raw) if raw else {}
    if isinstance(obj.get("servers"), dict):
        obj["servers"].pop(EDCA_SERVER_KEY, None)
    target_path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {"rolled_back": True, "target_path": str(target_path)}


def scan_local_agents(
    active_db: Any,
    home_override: Optional[Path] = None,
    appdata_override: Optional[Path] = None,
) -> Dict[str, Any]:
    home = (home_override or Path.home()).resolve()
    appdata = _resolve_appdata(appdata_override)
    existing_conns = {c["agent_type"]: c for c in active_db.list_connections()}

    results: List[Dict[str, Any]] = []
    for spec in AGENT_CATALOG:
        at = spec["agent_type"]
        target = _agent_targets(at, home, appdata)
        cfg_path: Optional[Path] = target.get("config_path")
        rule_path: Optional[Path] = target.get("rule_path")
        fmt = target.get("format", "unknown")

        reasons: List[str] = []
        if cfg_path and cfg_path.exists():
            reasons.append(f"已发现配置 {cfg_path.name}")
        for f in target.get("detect_files", []):
            if Path(f).exists() and f"已发现配置 {Path(f).name}" not in reasons:
                reasons.append(f"已发现文件 {Path(f).name}")
        for d in target.get("detect_dirs", []):
            if Path(d).exists():
                reasons.append(f"已发现目录 {Path(d).name}")
                break
        if home_override is None:
            for b in target.get("bins", []):
                found = shutil.which(b)
                if found:
                    reasons.append(f"已检测到命令 {b}")
                    break

        detected = len(reasons) > 0
        config_has_edca = _check_config_has_edca(cfg_path, fmt)
        rule_has_edca = _check_rule_has_edca(rule_path)
        conn = existing_conns.get(at)
        is_connected = bool(conn and conn.get("authorized") and conn.get("status") == "connected")

        if not target.get("auto_connect", False):
            detect_reason = target.get("reason_unsupported", "需手动配置")
        elif reasons:
            detect_reason = " · ".join(reasons)
        else:
            detect_reason = "本机未检测到安装痕迹或配置文件"

        results.append(
            {
                "agent_type": at,
                "display_name": spec["display_name"],
                "category": spec["category"],
                "detected": detected,
                "detect_reason": detect_reason,
                "auto_connect_supported": bool(target.get("auto_connect", False)),
                "config_path": str(cfg_path) if cfg_path else None,
                "config_format": fmt,
                "config_has_edca": config_has_edca,
                "rule_path": str(rule_path) if rule_path else None,
                "rule_has_edca": rule_has_edca,
                "is_connected": is_connected,
                "connection_id": conn["connection_id"] if conn else f"conn_{at}",
            }
        )

    detected_count = sum(1 for r in results if r["detected"])
    auto_ready_count = sum(1 for r in results if r["detected"] and r["auto_connect_supported"] and not r["is_connected"])
    connected_count = sum(1 for r in results if r["is_connected"])
    return {
        "ok": True,
        "agents": results,
        "detected_count": detected_count,
        "auto_ready_count": auto_ready_count,
        "connected_count": connected_count,
        "scanned_at": datetime.now().isoformat(timespec="seconds"),
    }


def one_click_connect_agent(
    agent_type: str,
    active_db: Any,
    backups_dir: Path,
    allowed_spaces: Optional[List[str]] = None,
    app_root: Optional[str] = None,
    data_dir: Optional[str] = None,
    python_exe: Optional[str] = None,
    write_rules: bool = True,
    home_override: Optional[Path] = None,
    appdata_override: Optional[Path] = None,
) -> Tuple[int, Dict[str, Any]]:
    spec = get_agent_spec(agent_type)
    if not spec:
        return (404, {"ok": False, "error": f"未知的客户端类型: {agent_type}"})

    home = (home_override or Path.home()).resolve()
    appdata = _resolve_appdata(appdata_override)
    target = _agent_targets(agent_type, home, appdata)
    if not target.get("auto_connect", False):
        return (
            400,
            {
                "ok": False,
                "error": target.get("reason_unsupported", "该客户端暂不支持一键本地接入"),
                "requires_manual_wizard": True,
            },
        )

    cfg_path: Path = target["config_path"]
    fmt = target["format"]
    spaces = allowed_spaces if allowed_spaces else ["personal"]
    existing_conn = active_db.get_connection(f"conn_{agent_type}")
    connection_id = existing_conn["connection_id"] if existing_conn else f"conn_{agent_type}"
    exe = python_exe or sys.executable

    try:
        if fmt == "toml":
            patch_res = _apply_codex_toml_patch(
                cfg_path,
                python_exe=exe,
                connection_id=connection_id,
                app_root=app_root,
                data_dir=data_dir,
                backup_dir=backups_dir,
            )
        elif agent_type == "vscode_copilot":
            snippet = generate_minimal_mcp_snippet(
                agent_type, exe, connection_id, app_root=app_root, data_dir=data_dir
            )
            patch_res = _apply_vscode_mcp_patch(
                cfg_path,
                snippet["mcpServers"][EDCA_SERVER_KEY],
                backup_dir=backups_dir,
            )
        else:
            snippet = generate_minimal_mcp_snippet(
                agent_type, exe, connection_id, app_root=app_root, data_dir=data_dir
            )
            if target.get("mcp_only"):
                snippet = {k: v for k, v in snippet.items() if k in ("mcpServers", "plugins")}
            patch_res = apply_config_patch(cfg_path, snippet, backups_dir)
    except json.JSONDecodeError as exc:
        return (
            400,
            {
                "ok": False,
                "error": f"目标配置文件 {cfg_path} 不是标准 JSON，为保护原有配置已中止自动写入（{exc}）。请使用「高级 / 提示词」方式手动接入。",
            },
        )
    except Exception as exc:
        return (500, {"ok": False, "error": f"写入配置失败: {type(exc).__name__}: {exc}"})

    rule_res: Optional[Dict[str, Any]] = None
    rule_path: Optional[Path] = target.get("rule_path")
    if write_rules and rule_path is not None:
        try:
            rule_res = _apply_rule_file(
                rule_path,
                backups_dir,
                frontmatter=str(target.get("rule_frontmatter", "")),
            )
        except Exception as exc:
            rule_res = {"written": False, "error": f"{type(exc).__name__}: {exc}", "rule_path": str(rule_path)}

    caps = dict(existing_conn.get("capabilities") or {}) if existing_conn else dict(spec.get("default_capabilities") or {})
    caps["search_memory"] = "已授权" if caps.get("search_memory") in (None, "待测试", "需授权") else caps["search_memory"]
    caps["explicit_save"] = "已授权" if caps.get("explicit_save") in (None, "待测试", "需授权") else caps["explicit_save"]

    conn = active_db.upsert_connection(
        connection_id=connection_id,
        agent_type=agent_type,
        display_name=spec["display_name"],
        client_version=(existing_conn or {}).get("client_version", "auto_detected"),
        status="connected",
        authorized=True,
        allowed_spaces=spaces,
        perms=(existing_conn or {}).get("perms"),
        capabilities=caps,
        config_backup_path=patch_res.get("backup_path") or (existing_conn or {}).get("config_backup_path"),
    )

    return (
        200,
        {
            "ok": True,
            "agent_type": agent_type,
            "display_name": spec["display_name"],
            "connection": conn,
            "config_patch": patch_res,
            "rule_patch": rule_res,
            "restart_required": spec.get("restart_required", "重启对应客户端即可生效"),
        },
    )


def one_click_disconnect_agent(
    agent_type: str,
    connection_id: str,
    active_db: Any,
    remove_config: bool = True,
    home_override: Optional[Path] = None,
    appdata_override: Optional[Path] = None,
) -> Dict[str, Any]:
    home = (home_override or Path.home()).resolve()
    appdata = _resolve_appdata(appdata_override)
    target = _agent_targets(agent_type, home, appdata)
    rollback_res: Optional[Dict[str, Any]] = None
    cfg_path: Optional[Path] = target.get("config_path")
    if remove_config and cfg_path and cfg_path.exists():
        try:
            if target.get("format") == "toml":
                rollback_res = _rollback_codex_toml_patch(cfg_path)
            elif agent_type == "vscode_copilot":
                rollback_res = _rollback_vscode_mcp_patch(cfg_path)
            else:
                rollback_res = rollback_config_patch(cfg_path)
        except Exception as exc:
            rollback_res = {"rolled_back": False, "error": f"{type(exc).__name__}: {exc}"}

    active_db.set_connection_status(connection_id, "disconnected", authorized=False)
    return {"ok": True, "disconnected": connection_id, "config_rollback": rollback_res}
