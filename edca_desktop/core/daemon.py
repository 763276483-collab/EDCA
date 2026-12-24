"""Single-Instance Per-User EDCA Local Core Daemon (Loopback 127.0.0.1 HTTP+JSON IPC)."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from .adapters.auto_connect import one_click_connect_agent, one_click_disconnect_agent, scan_local_agents
from .adapters.config_patcher import apply_config_patch, preview_config_patch, rollback_config_patch
from .adapters.registry import AGENT_CATALOG, generate_copy_prompt_for_agent, generate_minimal_mcp_snippet, get_agent_spec
from .auth import PairingManager, load_or_create_ipc_secret, verify_token
from .curation import AmbiguousSessionError, Curator, InvalidDraft
from .db import DesktopDB, LockBudgetExceeded, _acquire_lock_budget, now_iso
from .experience_service import ExperienceService
from .group_chat import GroupChatService
from .history_importer import import_agent_history, scan_agent_history
from .paths import EDCAPaths, resolve_paths
from .recuration import HistoricalReCurator
from .usage_ledger import UsageLedgerService
from .remote_mcp_server import RemoteMCPManager
from .device_link import DeviceLink
from .memory_index import MemoryIndexManager
from .retrieval_service import RetrievalAndMemoryService, RetrievalTelemetry, SharedBGEHolder, SharedUIEHolder, seed_isolated_demo_db
from .semantic import sanitize_semantic_tags
from .voice import VoiceAssistantService

_APP_ROOT = Path(__file__).resolve().parent.parent
_DIST_DIR = _APP_ROOT / "dist"


def _discover_bundled_model(sub_name: str, data_models_dir: Path) -> str:
    for candidate in (_APP_ROOT / "models" / sub_name, data_models_dir / sub_name):
        if candidate.exists() and candidate.is_dir():
            return str(candidate.resolve())
    return ""


def _sync_windows_autostart(enabled: bool, data_dir: Path) -> Dict[str, Any]:
    """Register or remove HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\EDCADesktop."""
    if os.name != "nt":
        return {"supported": False, "enabled": enabled}
    try:
        import winreg  # type: ignore
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        vbs_path = (_APP_ROOT / "scripts" / "launch_edca_silent.vbs").resolve()
        cmd = f'wscript.exe "{vbs_path}" -DataDir "{data_dir.resolve()}" -NoBrowser'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, "EDCADesktop", 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, "EDCADesktop")
                except FileNotFoundError:
                    pass
        return {"supported": True, "enabled": enabled, "command": cmd if enabled else None}
    except Exception as exc:
        return {"supported": True, "enabled": False, "error": f"{type(exc).__name__}: {exc}"}


class EDCACoreApp:
    def __init__(self, data_dir: Optional[str | Path] = None, auto_load_models: bool = True) -> None:
        self.paths: EDCAPaths = resolve_paths(data_dir)
        self.master_secret: str = load_or_create_ipc_secret(self.paths.secret_file)
        self.main_db = DesktopDB(self.paths.main_db_path)
        self.demo_db = DesktopDB(self.paths.demo_db_path)
        self.bge_holder = SharedBGEHolder()
        self.uie_holder = SharedUIEHolder()
        self.memory_index = MemoryIndexManager()
        self.retrieval_telemetry = RetrievalTelemetry()
        self.pairing = PairingManager(ttl_seconds=600)
        self.remote_mcp = RemoteMCPManager(
            str(self.paths.root_data_dir),
            self.main_db.get_settings,
            self.main_db.update_settings,
            lambda cid: self.active_db.get_connection(cid),
        )
        self.started_at = now_iso()
        self.shutdown_event = threading.Event()
        self.curator = Curator(self)
        self.recurator = HistoricalReCurator(self)
        self.group_chat = GroupChatService(self)
        self.experience = ExperienceService(self)
        self.usage_ledger = UsageLedgerService(self.paths.db_dir)
        # Voice assistant disabled by default (user requested removal 2026-12-19);
        # set EDCA_ENABLE_VOICE=1 only if explicitly re-enabling the archived module.
        self.voice = VoiceAssistantService(self) if os.environ.get("EDCA_ENABLE_VOICE") == "1" else None
        st = self.main_db.get_settings()
        # Ensure defaults for auto_connect_enabled and close_to_tray
        init_patch: Dict[str, Any] = {}
        if "auto_connect_enabled" not in st:
            init_patch["auto_connect_enabled"] = True
        if "close_to_tray" not in st:
            init_patch["close_to_tray"] = True
        if init_patch:
            st = self.main_db.update_settings(init_patch)
        # Auto-reconnect all previously authorized connections on startup when enabled,
        # and normalize legacy '需授权' capabilities on already-authorized connections to '已授权'.
        for c in self.main_db.list_connections():
            if c.get("authorized"):
                caps = dict(c.get("capabilities") or {})
                changed = False
                for k, v in list(caps.items()):
                    if v == "需授权":
                        caps[k] = "已授权"
                        changed = True
                if changed:
                    self.main_db.upsert_connection(
                        c["connection_id"], c["agent_type"], c["display_name"],
                        c.get("client_version", "unknown"), c.get("status", "connected"),
                        True, c.get("allowed_spaces", ["personal"]), c.get("perms"), caps, c.get("config_backup_path"),
                    )
                if st.get("auto_connect_enabled", True) and c.get("status") != "paused":
                    self.main_db.set_connection_status(c["connection_id"], "connected", authorized=True)
        self._auto_load_models = bool(auto_load_models)
        self.device_link = DeviceLink(
            self.paths.root_data_dir,
            self.handle_request,
            sync_mcp_peer=self._sync_device_link_mcp_peer,
        )
        self.device_link.restore()
        self._recovery_stop = threading.Event()
        self._recovery_wake = threading.Event()
        self._recovery_thread: Optional[threading.Thread] = None
        if not self.device_link.is_client_mode():
            try:
                self.service(db_override=self.main_db).recover_pending_extraction_tasks(limit=32, max_batches=20)
            except Exception:
                pass
            self._start_recovery_scheduler()
            self._ensure_local_models_loaded()

    def _start_recovery_scheduler(self) -> None:
        if self._recovery_thread is not None and self._recovery_thread.is_alive():
            return
        self._recovery_stop.clear()
        self._recovery_wake.clear()

        def _loop() -> None:
            while not self._recovery_stop.is_set():
                try:
                    wait_sec = self.main_db.next_extraction_wake_seconds(default_idle=1.0, max_sleep=5.0)
                except Exception:
                    wait_sec = 1.0
                woken = self._recovery_wake.wait(timeout=wait_sec)
                self._recovery_wake.clear()
                if self._recovery_stop.is_set():
                    break
                if woken or wait_sec <= 0.1 or self._recovery_thread is not None:
                    try:
                        self.service(db_override=self.main_db).recover_pending_extraction_tasks(limit=32, max_batches=10)
                    except Exception:
                        pass

        self._recovery_thread = threading.Thread(target=_loop, name="edca-extraction-recovery", daemon=True)
        self._recovery_thread.start()

    def _stop_recovery_scheduler(self) -> None:
        self._recovery_stop.set()
        self._recovery_wake.set()
        th = self._recovery_thread
        if th is not None and th.is_alive():
            th.join(timeout=2.0)
        self._recovery_thread = None

    def _ensure_local_models_loaded(self) -> None:
        if not self._auto_load_models or os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD") == "1":
            return
        st = self.main_db.get_settings()
        if self.bge_holder.status not in ("ready", "loading"):
            bge_dir = st.get("bge_model_dir") or _discover_bundled_model("bge-small-zh-v1.5", self.paths.models_dir)
            if bge_dir:
                if not st.get("bge_model_dir"):
                    self.main_db.update_settings({"bge_model_dir": bge_dir})
                self.bge_holder.load_async(bge_dir)
        if self.uie_holder.status not in ("ready", "loading"):
            uie_dir = st.get("uie_model_dir") or _discover_bundled_model("uie-nano", self.paths.models_dir)
            if uie_dir:
                if not st.get("uie_model_dir"):
                    self.main_db.update_settings({"uie_model_dir": uie_dir})
                self.uie_holder.load_async(uie_dir)

    def _proxy_client_mode_request(self, method: str, path: str, query: Dict[str, Any], body: Dict[str, Any]) -> Any:
        """When this PC is in secondary-PC ('client') mode, forward Agent MCP & memory requests to Host PC."""
        is_agent_route = method == "POST" and path in (
            "/api/agent/handshake",
            "/api/agent/retrieve",
            "/api/agent/verify-injection",
            "/api/agent/fragment",
            "/api/agent/ingest",
        )
        is_spaces_route = method == "GET" and path == "/api/spaces"
        is_memory_route = (
            path == "/api/memories"
            or path.startswith("/api/memories/")
        )
        if not (is_agent_route or is_spaces_route or is_memory_route):
            return None

        qs = urlencode(query, doseq=True) if query else ""
        full_path = f"{path}?{qs}" if qs else path

        if is_agent_route:
            code, resp = self.device_link.call_host(method, full_path, body, timeout=35.0)
            if code == 403 and isinstance(resp, dict) and resp.get("error") in ("device_not_authorized", "operation_not_allowed"):
                return (403, {
                    "ok": False,
                    "error": "remote_mcp_not_authorized",
                    "reason": "主电脑尚未授权本机的远程 MCP 权限：请到主电脑 EDCA「设备互联」页勾选本机的「允许远程电脑 AI 接入（MCP 读写记忆库）」。",
                })
            return (code, resp)

        # Spaces & Memory UI routes in client mode
        if not self.device_link.role_config.get("target_host"):
            if is_spaces_route:
                return (200, {"spaces": [{"space_id": "personal", "name": "个人（待连接主电脑）", "kind": "personal", "excluded": 0}], "remote_pending": True})
            if path == "/api/memories/graph":
                return (200, {"nodes": [], "edges": [], "suggestions": [], "spaces": [], "stats": {"memory_count": 0, "fused_count": 0, "edge_count": 0, "fusion_edge_count": 0, "suggestion_count": 0}, "remote_pending": True})
            if path == "/api/memories":
                return (200, {"memories": [], "remote_pending": True})
            return (503, {"ok": False, "error": "remote_host_not_configured", "hint": "请先在「设备互联」副电脑模式中设置目标主电脑。"})

        code, resp = self.device_link.call_host(method, full_path, body, timeout=25.0)
        if code == 403 and isinstance(resp, dict) and resp.get("error") in ("device_not_authorized", "operation_not_allowed"):
            return (403, {
                **resp,
                "remote_client_mode": True,
                "hint": "当前为副电脑模式，主电脑尚未勾选本机的「允许访问记忆库」权限；若仅需 AI 读写，勾选「允许远程电脑 AI 接入（MCP）」即可，如需在本机界面浏览主电脑星海图谱请同时勾选「允许访问记忆库」。",
            })
        return (code, resp)

    def _sync_device_link_mcp_peer(
        self, peer_id: str, enabled: bool, peer_meta: Optional[Dict[str, Any]] = None
    ) -> None:
        from .link_gateway import peer_connection_id

        cid = peer_connection_id(peer_id)
        existing = self.active_db.get_connection(cid)
        if not enabled:
            if existing is not None:
                self.active_db.set_connection_status(cid, "disconnected", authorized=False)
            return
        active_spaces = [
            s["space_id"] for s in self.active_db.list_spaces() if not s.get("excluded")
        ] or ["personal"]
        hostname = ""
        if isinstance(peer_meta, dict):
            hostname = str(peer_meta.get("hostname") or peer_meta.get("dns_name") or "").strip()
        display_name = (
            (existing.get("display_name") if existing else None)
            or (f"远程电脑 ({hostname})" if hostname else f"远程电脑 ({peer_id[:12]})")
        )
        if existing is not None and existing.get("authorized") and existing.get("status") == "connected":
            if set(existing.get("allowed_spaces") or []) != set(active_spaces):
                self.active_db.upsert_connection(
                    cid, "remote_pc", display_name,
                    "device-link-tsnet", "connected", True, active_spaces,
                    existing.get("perms"), existing.get("capabilities"), existing.get("config_backup_path"),
                )
            return
        self.active_db.upsert_connection(
            connection_id=cid,
            agent_type="remote_pc",
            display_name=display_name,
            client_version="device-link-tsnet",
            status="connected",
            authorized=True,
            allowed_spaces=active_spaces,
            perms={"allow_read": True, "save_user": True, "save_assistant": True, "auto_extract": True},
            capabilities={"search_memory": "已授权", "explicit_save": "已授权", "remote_tailscale": "已授权"},
        )

    def _resolve_active_db_with_deadline(self, deadline: float) -> DesktopDB:
        return self.demo_db if self.main_db.get_settings(deadline=deadline).get("active_db_mode", "main") == "demo" else self.main_db

    @property
    def active_db(self) -> DesktopDB:
        return self.demo_db if self.main_db.get_settings().get("active_db_mode", "main") == "demo" else self.main_db

    def service(self, db_override: Optional[DesktopDB] = None) -> RetrievalAndMemoryService:
        return RetrievalAndMemoryService(
            db_override if db_override is not None else self.active_db,
            self.bge_holder,
            self.uie_holder,
            memory_index=getattr(self, "memory_index", None),
            telemetry=getattr(self, "retrieval_telemetry", None),
        )

    def close(self) -> None:
        self._stop_recovery_scheduler()
        self.device_link.close()
        self.curator.clear()
        try:
            self.group_chat.shutdown()
        except Exception:
            pass
        try:
            self.experience.shutdown()
        except Exception:
            pass
        self.shutdown_event.set()
        if self.voice is not None:
            try:
                self.voice.stop()
            except Exception:
                pass
        try:
            self.remote_mcp.stop()
        except Exception:
            pass
        if self.paths.runtime_port_file.exists():
            try:
                self.paths.runtime_port_file.unlink()
            except Exception:
                pass
        if hasattr(self, "memory_index"):
            self.memory_index.invalidate_db(self.main_db)
            self.memory_index.invalidate_db(self.demo_db)
        self.main_db.close()
        self.demo_db.close()

    def _build_memory_graph(self, space_filter: str, q_str: str) -> Dict[str, Any]:
        from .semantic import is_noise_tag
        visible = self.active_db.list_memories(space_id=space_filter or "all", include_superseded=False)
        q_clean = (q_str or "").strip().lower()
        nodes = []
        tag_sets: Dict[str, set] = {}
        for m in visible:
            m.pop("_vector", None)
            fus = m.get("fusion") or {}
            cur = m.get("curation") or {}
            clean_tags = {
                str(t).strip() for t in [*(m.get("keywords") or []), *(m.get("entities") or [])]
                if isinstance(t, str) and t.strip() and not is_noise_tag(t)
            }
            tag_sets[m["memory_id"]] = clean_tags
            hay = f"{m['summary']} {m['verbatim_quote']} {' '.join(clean_tags)} {m.get('category', '')} {fus.get('topic', '')} {cur.get('topic', '')}".lower()
            match_score = 0.0
            match_clues: List[str] = []
            if q_clean:
                if q_clean in hay:
                    match_score = 0.92
                    match_clues = [q_str.strip()]
                else:
                    hits = [t for t in clean_tags if q_clean in t.lower() or t.lower() in q_clean]
                    if hits:
                        match_score = min(0.85, 0.4 + 0.2 * len(hits))
                        match_clues = hits[:6]
            nodes.append({
                **m,
                "is_fused": bool(m.get("is_fused") or (isinstance(fus, dict) and fus.get("source_ids")) or m.get("kind") == "fused"),
                "match_score": round(match_score, 4),
                "match_clues": match_clues[:8],
            })

        node_ids = {n["memory_id"] for n in nodes}
        edges = []
        edge_keys = set()
        for n in nodes:
            fus = n.get("fusion")
            if isinstance(fus, dict) and fus.get("source_ids"):
                for src_id in fus["source_ids"]:
                    if src_id in node_ids:
                        key = f"fusion:{src_id}->{n['memory_id']}"
                        edge_keys.add(key)
                        edges.append({"id": key, "source": src_id, "target": n["memory_id"], "kind": "fusion", "weight": 1.0, "shared_terms": list(fus.get("shared_clues") or [])})

        sem_candidates = []
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                a, b = nodes[i], nodes[j]
                aid, bid = a["memory_id"], b["memory_id"]
                if f"fusion:{aid}->{bid}" in edge_keys or f"fusion:{bid}->{aid}" in edge_keys:
                    continue
                shared = sorted(tag_sets[aid] & tag_sets[bid])
                if shared:
                    is_cross = a.get("source_agent") != b.get("source_agent")
                    w = min(0.95, 0.36 + len(shared) * 0.22)
                    sem_candidates.append({
                        "id": f"sem:{aid}-{bid}",
                        "source": aid,
                        "target": bid,
                        "kind": "cross_agent" if (is_cross and len(shared) >= 2) else "semantic",
                        "weight": round(w, 3),
                        "shared_terms": shared[:5],
                    })

        # Keep the strongest semantic connections per node so the starfield stays crisp and smooth.
        sem_candidates.sort(key=lambda e: (e["weight"], len(e["shared_terms"])), reverse=True)
        max_degree = 3
        max_sem_edges = min(360, max(120, len(nodes) * 2))
        deg: Dict[str, int] = {}
        added_sem = 0
        for edge in sem_candidates:
            if added_sem >= max_sem_edges:
                break
            s_id, t_id = edge["source"], edge["target"]
            if deg.get(s_id, 0) >= max_degree or deg.get(t_id, 0) >= max_degree:
                continue
            edges.append(edge)
            deg[s_id] = deg.get(s_id, 0) + 1
            deg[t_id] = deg.get(t_id, 0) + 1
            added_sem += 1

        suggestions = []
        non_fused = [n for n in nodes if not n["is_fused"]]
        visited = set()
        for i, seed in enumerate(non_fused):
            if seed["memory_id"] in visited:
                continue
            group = [seed]
            shared_pool: set = set()
            for j in range(i + 1, len(non_fused)):
                cand = non_fused[j]
                if cand["memory_id"] in visited or cand["space_id"] != seed["space_id"]:
                    continue
                skw = tag_sets[seed["memory_id"]] & tag_sets[cand["memory_id"]]
                if len(skw) >= 2:
                    group.append(cand)
                    shared_pool.update(skw)
                if len(group) >= 4:
                    break
            if len(group) >= 2:
                for g in group:
                    visited.add(g["memory_id"])
                terms = sorted(shared_pool)[:5]
                topic = terms[0] if terms else "主题记忆融合"
                suggestions.append({
                    "id": f"sug_{i}_{len(group)}",
                    "topic": topic,
                    "space_id": seed["space_id"],
                    "reason": f"检测到 {len(group)} 条同空间记忆共享语义标签（{'、'.join(terms[:3])}），建议融合为一条精简记忆。",
                    "shared_terms": terms,
                    "memory_ids": [g["memory_id"] for g in group],
                    "proposed_summary": f"【融合】{topic}：" + "；".join(g["summary"].rstrip("。！!") for g in group) + "。",
                })
                if len(suggestions) >= 6:
                    break

        return {
            "nodes": nodes,
            "edges": edges,
            "suggestions": suggestions,
            "spaces": self.active_db.list_spaces(),
            "stats": {
                "memory_count": len(nodes),
                "fused_count": sum(1 for n in nodes if n["is_fused"]),
                "edge_count": len(edges),
                "fusion_edge_count": sum(1 for e in edges if e["kind"] == "fusion"),
                "suggestion_count": len(suggestions),
            },
        }

    def _fuse_memories(self, body: Dict[str, Any]) -> Any:
        raw_ids = body.get("source_ids") or []
        source_ids = list(dict.fromkeys(str(x) for x in raw_ids if x))
        if len(source_ids) < 2:
            return (400, {"error": "至少需要选择 2 条记忆才能执行融合。"})
        sources = [m for sid in source_ids if (m := self.active_db.get_memory(sid)) is not None and m.get("status") != "deleted"]
        if len(sources) < 2:
            return (404, {"error": "所选源记忆不足 2 条或已被删除。"})
        all_kws = sanitize_semantic_tags([k for s in sources for k in (s.get("keywords") or [])], max_count=7)
        all_ents = sanitize_semantic_tags([e for s in sources for e in (s.get("entities") or [])], max_count=12)
        topic = str(body.get("topic") or (all_kws[0] if all_kws else "多源记忆融合")).strip()
        strategy = "supersede_sources" if body.get("strategy") == "supersede_sources" else "merge_keep_sources"
        target_space = str(body.get("space_id") or sources[0]["space_id"] or "personal")
        default_summary = f"【融合】{topic}：" + "；".join(s["summary"].replace("【融合】", "").rstrip("。！!") for s in sources) + "。"
        summary = str(body.get("summary") or default_summary).strip()
        ts = now_iso()
        combined_quote = " / ".join(f"({idx + 1}) [{s['source_agent']}] {s['verbatim_quote']}" for idx, s in enumerate(sources))
        if strategy == "supersede_sources":
            with self.active_db._lock:
                for s in sources:
                    self.active_db.conn.execute("UPDATE memories SET status = 'superseded', valid_to = ? WHERE memory_id = ? AND deleted_at IS NULL", (ts, s["memory_id"]))
                self.active_db.conn.commit()
                self.active_db.mark_memories_dirty()
        vec, v_model = None, None
        if self.bge_holder.status == "ready" and self.bge_holder.adapter is not None:
            try:
                vecs, _ = self.bge_holder.adapter.encode_memories([summary])
                vec, v_model = vecs[0], self.bge_holder.adapter.model_path
            except Exception:
                pass
        fused = self.active_db.create_memory(
            space_id=target_space, summary=summary, verbatim_quote=combined_quote,
            source_agent="edca_fusion", speaker="user", kind="fused", modality="actual",
            source_message_id=sources[0].get("source_message_id"),
            keywords=list(dict.fromkeys([*all_kws, "融合记忆"]))[:8],
            entities=all_ents, category=sources[0].get("category") or "项目决策",
            curation_status="user_confirmed", recorded_at=ts, effective_at=ts,
            status="active", pinned=bool(body.get("pinned", True)), vector=vec, vector_model=v_model,
        )
        if fused:
            fused.pop("_vector", None)
        return (201, {"memory": fused})

    def handle_request(
        self,
        method: str,
        path: str,
        query: Dict[str, Any],
        body: Dict[str, Any],
        *,
        url_encoded: bool = False,
    ) -> Any:
        if path.startswith("/api/device-link/"):
            action = path[len("/api/device-link/"):]
            code, resp = self.device_link.handle(method, action, body)
            if action == "role" and code == 200 and not self.device_link.is_client_mode() and hasattr(self, "_auto_load_models"):
                self._ensure_local_models_loaded()
            return (code, resp)
        if hasattr(self, "device_link") and self.device_link.is_client_mode():
            proxied = self._proxy_client_mode_request(method, path, query, body)
            if proxied is not None:
                return proxied
        if method == "POST" and path.startswith("/api/curation/"):
            try:
                return 200, self.curator.handle(path[len("/api/curation/"):], body)
            except AmbiguousSessionError as exc:
                return 409, {"error": str(exc), "code": "session_ambiguous", "candidates": exc.candidates}
            except InvalidDraft as exc:
                return 400, {"error": str(exc)}
            except Exception:
                return 500, {"error": "整理服务暂时不可用，请检查本机数据库和模型状态。"}

        if ((method == "POST" and path in ("/api/demo/clear", "/api/demo/enter", "/api/pause"))
                or (method == "PATCH" and path == "/api/settings" and
                    any(k in body for k in ("private_mode", "active_db_mode", "paused_manual", "paused_until")))):
            self.curator.clear()

        if method == "GET" and path == "/api/health":
            st = self.main_db.get_settings()
            is_client = hasattr(self, "device_link") and self.device_link.is_client_mode()
            idx_stats = self.memory_index.stats() if hasattr(self, "memory_index") else None
            ret_stats = self.retrieval_telemetry.snapshot() if hasattr(self, "retrieval_telemetry") else None
            return (200, {"ok": True, "version": "0.9.1", "started_at": self.started_at, "device_role": "client" if is_client else "host", "remote_target_host": self.device_link.role_config.get("target_host", "") if hasattr(self, "device_link") else "", "active_db_mode": st.get("active_db_mode", "main"), "is_paused": st.get("is_paused", False), "private_mode": st.get("private_mode", False), "paused_until": st.get("paused_until"), "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "memory_index": idx_stats, "retrieval_stats": ret_stats, "migration_backup_path": self.main_db.last_migration_backup_path, "paths": {"data_dir": str(self.paths.root_data_dir), "main_db": str(self.paths.main_db_path), "models_dir": str(self.paths.models_dir)}})

        if method == "POST" and path == "/api/demo/enter":
            if len(self.demo_db.list_memories()) == 0:
                seed_isolated_demo_db(self.demo_db)
            self.main_db.update_settings({"active_db_mode": "demo", "onboarding_completed": True})
            return (200, {"mode": "demo", "memories": len(self.demo_db.list_memories())})

        if method == "POST" and path == "/api/demo/clear":
            if hasattr(self, "memory_index"):
                self.memory_index.invalidate_db(self.demo_db)
            self.demo_db.close()
            if self.paths.demo_db_path.exists():
                self.paths.demo_db_path.unlink()
            self.demo_db = DesktopDB(self.paths.demo_db_path)
            self.main_db.update_settings({"active_db_mode": "main"})
            return (200, {"cleared": True, "mode": "main"})

        if method == "GET" and path == "/api/spaces":
            return (200, {"spaces": self.active_db.list_spaces()})
        if method == "POST" and path == "/api/spaces":
            return (201, {"space": self.active_db.create_space(body.get("name", "未命名项目"), body.get("kind", "project"), body.get("description", ""), body.get("space_id"))})

        if method == "GET" and path == "/api/memories/graph":
            return (200, self._build_memory_graph(query.get("space", ["all"])[0], query.get("q", [""])[0].strip()))

        if method == "POST" and path == "/api/memories/fuse":
            return self._fuse_memories(body)

        if method == "GET" and path == "/api/memories/manifest":
            space = query.get("space", ["all"])[0]
            tab = query.get("tab", ["all"])[0]
            agent = query.get("agent", ["all"])[0]
            mems = self.active_db.list_memories(space_id=space, tab=tab, source_agent=agent)
            manifest = [
                {
                    "memory_id": m["memory_id"],
                    "updated_at": m.get("updated_at") or m.get("created_at") or "",
                    "pinned": bool(m.get("pinned", False)),
                }
                for m in mems
            ]
            return (200, {"items": manifest, "total": len(manifest)})

        if method == "POST" and path == "/api/memories/batch":
            raw_ids = body.get("ids") if isinstance(body, dict) else None
            if not isinstance(raw_ids, list):
                return (400, {"error": "ids must be a list"})
            ids = [str(x).strip() for x in raw_ids if isinstance(x, str) and x.strip()][:100]
            found = []
            for mid in ids:
                m = self.active_db.get_memory(mid)
                if m is not None:
                    m.pop("_vector", None)
                    found.append(m)
            return (200, {"memories": found})

        if method == "GET" and path == "/api/memories":
            space, tab, agent, q_str = query.get("space", ["all"])[0], query.get("tab", ["all"])[0], query.get("agent", ["all"])[0], query.get("q", [""])[0].strip()
            if q_str:
                t_q0 = time.perf_counter()
                q_dl = t_q0 + 0.8
                try:
                    t_db = self._resolve_active_db_with_deadline(q_dl)
                    st_q = t_db.get_settings(deadline=q_dl)
                    q_timeout_ms = float(st_q.get("hot_retrieval_timeout_ms", 800))
                    q_dl = t_q0 + max(0.0, q_timeout_ms / 1000.0)
                    spaces_list = [s["space_id"] for s in t_db.list_spaces(deadline=q_dl)] if space == "all" else [space]
                except LockBudgetExceeded:
                    to_res = RetrievalAndMemoryService(self.main_db, self.bge_holder, self.uie_holder, memory_index=getattr(self, "memory_index", None), telemetry=getattr(self, "retrieval_telemetry", None))._timeout_busy_response(
                        t_q0, "not_executed", reason="active_db_lock_budget_exceeded"
                    )
                    if hasattr(self, "retrieval_telemetry"):
                        self.retrieval_telemetry.record(to_res, caller_source="ui_search")
                    return (503, {"memories": [], "error": "timeout_busy", **to_res})
                res = self.service(db_override=t_db).retrieve_k2_pack(q_str, spaces_list, max_k=20, budget_chars=4000, record_delivery=False, t0=t_q0, deadline=q_dl)
                status = str(res.get("status") or "unknown")
                meta_out = {
                    "status": status,
                    "retryable": bool(res.get("retryable", status in ("timeout_busy", "busy_transaction"))),
                    "timed_out": bool(res.get("timed_out", status == "timeout_busy")),
                    "close_reason": res.get("close_reason"),
                    "retrieval_mode": res.get("retrieval_mode"),
                    "semantic_executed": bool(res.get("semantic_executed", False)),
                    "degraded": bool(res.get("degraded", False)),
                    "degrade_reason": res.get("degrade_reason"),
                    "bge_encoded": bool(res.get("bge_encoded", False)),
                    "valid_vectors_scored": int(res.get("valid_vectors_scored", 0)),
                    "all_hits_count": int(res.get("all_hits_count", 0)),
                    "elapsed_ms": res.get("elapsed_ms"),
                    "stage_timings_ms": res.get("stage_timings_ms"),
                }
                if status in ("timeout_busy", "busy_transaction"):
                    return (503, {"memories": [], "error": status, **meta_out})
                if status in ("blocked_private_mode", "unauthorized_or_paused", "auto_inject_disabled"):
                    return (403, {"memories": [], "error": status, **meta_out})
                mems = [m for it in res["items"] if (m := t_db.get_memory(it["memory_id"])) is not None]
                for m, it in zip(mems, res["items"]):
                    m.pop("_vector", None)
                    m["search_clues"], m["raw_score"] = it["match_clues"], it["raw_score"]
                return (200, {"memories": mems, **meta_out})
            mems = self.active_db.list_memories(space_id=space, tab=tab, source_agent=agent)
            for m in mems:
                m.pop("_vector", None)
            return (200, {"memories": mems, "retrieval_mode": self.bge_holder.info()["retrieval_mode"]})

        if method == "POST" and path == "/api/memories":
            raw_kw = body.get("keywords")
            clean_kw = sanitize_semantic_tags(raw_kw, max_count=8, drop_noise=False) if isinstance(raw_kw, list) else []
            raw_ent = body.get("entities")
            clean_ent = sanitize_semantic_tags(raw_ent, max_count=16, drop_noise=False) if isinstance(raw_ent, list) else []
            m = self.active_db.create_memory(
                body.get("space_id", "personal"),
                body.get("summary") or body.get("text", "")[:120],
                body.get("text") or body.get("verbatim_quote", ""),
                "manual", "user", body.get("kind", "fact"),
                keywords=clean_kw,
                pinned=bool(body.get("pinned", False)),
                category=str(body.get("category") or ""),
                importance=float(body["importance"]) if body.get("importance") is not None else None,
                confidence=float(body["confidence"]) if body.get("confidence") is not None else None,
                entities=clean_ent,
                curation_status=str(body.get("curation_status") or "user_confirmed"),
            )
            if m:
                m.pop("_vector", None)
            return (201, {"memory": m})

        if method == "PATCH" and path.startswith("/api/memories/") and path.endswith("/metadata"):
            mid = path.split("/")[3]
            old = self.active_db.get_memory(mid)
            if not old:
                return (404, {"error": "memory_not_found"})
            new_sum = body.get("summary")
            new_vec, new_vmodel = None, None
            if isinstance(new_sum, str) and new_sum.strip() and new_sum.strip() != old["summary"]:
                if self.bge_holder.status == "ready" and self.bge_holder.adapter is not None:
                    vecs, _ = self.bge_holder.adapter.encode_memories([new_sum.strip()])
                    new_vec, new_vmodel = vecs[0], self.bge_holder.adapter.model_path
            else:
                new_sum = None
            m = self.active_db.update_memory_metadata(
                mid,
                summary=new_sum,
                keywords=body.get("keywords") if isinstance(body.get("keywords"), list) else None,
                category=body.get("category") if isinstance(body.get("category"), str) else None,
                importance=float(body["importance"]) if body.get("importance") is not None else None,
                confidence=float(body["confidence"]) if body.get("confidence") is not None else None,
                entities=body.get("entities") if isinstance(body.get("entities"), list) else None,
                curation_status=str(body.get("curation_status") or "user_confirmed"),
                vector=new_vec,
                vector_model=new_vmodel,
            )
            if m:
                m.pop("_vector", None)
            return (200 if m else 404, {"memory": m})

        if method == "GET" and path == "/api/memories/conflicts":
            sp = query.get("space", [None])[0]
            st_filter = query.get("status", ["unresolved"])[0]
            return (200, {"conflicts": self.active_db.list_conflicts(space_id=sp, status=st_filter)})

        if method == "POST" and path.startswith("/api/memories/conflicts/") and path.endswith("/resolve"):
            parts = path.strip("/").split("/")
            if len(parts) == 5:
                cid = parts[3]
                if "expected_version" not in body:
                    return (400, {"ok": False, "error": "expected_version_required"})
                try:
                    exp_v = int(body["expected_version"])
                except (TypeError, ValueError):
                    return (400, {"ok": False, "error": "invalid_expected_version"})
                return self.active_db.resolve_conflict(
                    cid,
                    str(body.get("action") or ""),
                    expected_version=exp_v,
                    winner_memory_id=body.get("winner_memory_id"),
                    new_summary=body.get("summary") or body.get("new_summary"),
                    new_quote=body.get("verbatim_quote") or body.get("new_quote"),
                    source_message_id=body.get("source_message_id"),
                    note=str(body.get("note") or ""),
                    resolved_by="local_ui",
                )

        if method == "GET" and path.startswith("/api/memories/") and path.endswith("/history"):
            mid = path.split("/")[3]
            return (200, {"history": self.active_db.get_memory_history(mid)})

        if method == "GET" and path == "/api/extraction-tasks":
            limit_val = 50
            try:
                limit_val = max(1, min(200, int(query.get("limit", ["50"])[0])))
            except Exception:
                pass
            st_filter = query.get("status", [None])[0]
            with self.active_db._lock:
                if st_filter:
                    rows = self.active_db.conn.execute(
                        "SELECT message_id, space_id, session_id, source_channel, role, status, "
                        "extract_required, attempt_count, max_attempts, next_retry_at, "
                        "result_memory_id, result_action, last_error_code, created_at, updated_at "
                        "FROM extraction_tasks WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                        (st_filter, limit_val),
                    ).fetchall()
                else:
                    rows = self.active_db.conn.execute(
                        "SELECT message_id, space_id, session_id, source_channel, role, status, "
                        "extract_required, attempt_count, max_attempts, next_retry_at, "
                        "result_memory_id, result_action, last_error_code, created_at, updated_at "
                        "FROM extraction_tasks ORDER BY updated_at DESC LIMIT ?",
                        (limit_val,),
                    ).fetchall()
            return (200, {"tasks": [dict(r) for r in rows]})

        if method == "POST" and path.startswith("/api/memories/") and path.endswith("/revise"):
            m = self.active_db.revise_memory(
                path.split("/")[3],
                body.get("summary", ""),
                body.get("verbatim_quote"),
                body.get("effective_at"),
                source_message_id=body.get("source_message_id"),
            )
            if m:
                m.pop("_vector", None)
            return (200 if m else 404, {"memory": m})

        if method == "POST" and path.startswith("/api/memories/") and path.endswith("/pin"):
            m = self.active_db.confirm_or_pin_memory(path.split("/")[3], pinned=body.get("pinned"), confirm=bool(body.get("confirm", False)))
            if m:
                m.pop("_vector", None)
            return (200 if m else 404, {"memory": m})

        if method == "DELETE" and path.startswith("/api/memories/"):
            return (200, self.active_db.delete_memory(path.split("/")[3], mode=body.get("mode") or query.get("mode", ["memory_and_source"])[0]))

        # Historical Memory Batch Re-Curation API
        if method == "GET" and path == "/api/recuration/jobs":
            return (200, {"jobs": self.recurator.list_jobs()})
        if method == "POST" and path == "/api/recuration/jobs":
            try:
                job = self.recurator.create_job(
                    space_id=str(body.get("space_id") or "all"),
                    filter_status=str(body.get("filter_status") or "all"),
                    batch_size=int(body.get("batch_size") or 20),
                    authorized_external=bool(body.get("authorized_external", False)),
                )
                return (201, {"job": job})
            except ValueError as exc:
                return (400, {"error": str(exc)})
        if method == "POST" and path.startswith("/api/recuration/jobs/"):
            parts = path.strip("/").split("/")
            if len(parts) == 5:
                jid, action = parts[3], parts[4]
                try:
                    if action == "pause":
                        return (200, {"job": self.recurator.set_job_state(jid, "paused")})
                    if action == "resume":
                        return (200, {"job": self.recurator.set_job_state(jid, "running")})
                    if action == "next-batch":
                        auth_ext = body.get("authorized_external") if "authorized_external" in body else None
                        return (200, self.recurator.next_batch(jid, authorize_external=bool(auth_ext) if auth_ext is not None else None))
                    if action == "preview":
                        return (200, self.recurator.preview_batch(jid, body.get("proposals", [])))
                    if action == "apply":
                        return (200, self.recurator.apply_batch(
                            jid,
                            body.get("proposals", []),
                            confirmed=bool(body.get("confirmed", False)),
                            advance_cursor=bool(body.get("advance_cursor", True)),
                        ))
                    if action == "rollback":
                        bi = body.get("batch_index")
                        return (200, self.recurator.rollback_batch(jid, int(bi) if bi is not None else None))
                except KeyError:
                    return (404, {"error": "recuration_job_not_found"})
                except ValueError as exc:
                    return (400, {"error": str(exc)})

        if method == "GET" and path == "/api/sessions":
            return (200, {"sessions": self.active_db.list_sessions(query.get("space", [None])[0] or query.get("space_id", [None])[0], query.get("agent", [None])[0], query.get("q", [""])[0])})
        if path.startswith("/api/sessions/"):
            # One path segment identifies one session. Reject extra segments
            # instead of shortening a host reference containing a slash.
            parts = path[len("/api/sessions/"):].split("/")
            valid_route = (
                (method == "DELETE" and len(parts) == 1)
                or (method == "GET" and parts[1:] == ["messages"])
                or (method == "POST" and parts[1:] == ["exclude"])
            )
            if not valid_route or not parts[0]:
                return (400, {"ok": False, "error": "invalid_session_route", "messages": []})
            if url_encoded:
                try:
                    ref = unquote(parts[0], errors="strict")
                except UnicodeDecodeError:
                    return (400, {"ok": False, "error": "invalid_session_route", "messages": []})
            else:
                ref = parts[0]
            if not ref.strip() or ref != ref.strip() or "\x00" in ref:
                return (400, {"ok": False, "error": "invalid_session_route", "messages": []})

            def _scope_value(*keys: str) -> Tuple[Optional[str], bool]:
                values = []
                for key in keys:
                    values.extend(query.get(key, []))
                    if key in body and body[key] is not None:
                        values.append(body[key])
                if any(not isinstance(v, str) or not v.strip() for v in values):
                    return (None, False)
                distinct = {v.strip() for v in values}
                return (next(iter(distinct), None), len(distinct) <= 1)

            def _live_choices(rows):
                return [
                    {k: c[k] for k in ("internal_session_id", "space_id", "connection_id")}
                    for c in rows
                    if c.get("deleted_at") is None
                ]

            sp_val, sp_ok = _scope_value("space", "space_id")
            cid_val, cid_ok = _scope_value("connection_id")
            if not sp_ok or not cid_ok:
                reason = "space_scope_mismatch" if not sp_ok else "connection_scope_mismatch"
                return (400, {"ok": False, "error": reason, "messages": []})
            db = self.active_db
            if method == "GET":
                row, r_err, cands = db.resolve_session_scope(
                    ref, space_id=sp_val, connection_id=cid_val, include_deleted=True
                )
                if r_err == "session_ambiguous":
                    return (409, {"ok": False, "error": r_err, "candidates": _live_choices(cands), "messages": []})
                if r_err == "session_scope_mismatch":
                    return (400, {"ok": False, "error": r_err, "messages": []})
                if r_err or row is None or row["deleted_at"] is not None:
                    # Preserve the legacy empty result without a broad messages query.
                    return (200, {"messages": []})
                messages = db.get_session_messages(
                    row["internal_session_id"], space_id=row["space_id"], connection_id=row["connection_id"]
                )
                if any(
                    m["owner_id"] != row["owner_id"]
                    or m["session_id"] != row["session_id"]
                    or m["space_id"] != row["space_id"]
                    or m["connection_id"] != row["connection_id"]
                    for m in messages
                ):
                    return (409, {"ok": False, "error": "session_scope_mismatch", "messages": []})
                return (200, {"messages": messages})
            if method == "POST":
                excl_res = db.set_session_excluded(
                    ref, bool(body.get("excluded", True)), space_id=sp_val, connection_id=cid_val
                )
                if excl_res.get("error") == "session_ambiguous":
                    return (409, {**excl_res, "candidates": _live_choices(excl_res.get("candidates", []))})
                if excl_res.get("error") == "session_scope_mismatch":
                    return (400, excl_res)
                if excl_res.get("error") == "session_not_found":
                    return (404, excl_res)
                return (200, excl_res)
            if method == "DELETE":
                del_res = db.delete_session_cascade(ref, space_id=sp_val, connection_id=cid_val)
                if del_res.get("error") == "session_ambiguous":
                    return (409, del_res)
                if del_res.get("error") == "session_scope_mismatch":
                    return (400, del_res)
                if del_res.get("error") == "session_not_found":
                    return (404, del_res)
                if del_res.get("error"):
                    return (409, del_res)
                return (200, del_res)

        if method == "GET" and path == "/api/connections/catalog":
            return (200, {"catalog": AGENT_CATALOG, "connections": self.active_db.list_connections()})
        if method == "POST" and path == "/api/connections":
            spec = get_agent_spec(body["agent_type"]) or {}
            conn = self.active_db.upsert_connection(body.get("connection_id") or f"conn_{body['agent_type']}", body["agent_type"], body.get("display_name") or spec.get("display_name", body["agent_type"]), body.get("client_version", "unknown"), body.get("status", "connected"), bool(body.get("authorized", True)), body.get("allowed_spaces", ["personal"]), body.get("perms"), body.get("capabilities") or spec.get("default_capabilities"), body.get("config_backup_path"))
            return (201, {"connection": conn})
        if method == "POST" and path == "/api/connections/pairing-prompt":
            import sys as _sys
            at, cid, sps = body["agent_type"], body.get("connection_id") or f"conn_{body['agent_type']}", list(body.get("allowed_spaces", ["personal"]))
            pr = self.pairing.issue(at, tuple(sps))
            default_bridge = body.get("bridge_path") or _sys.executable
            guide_path = str((_APP_ROOT / "docs" / "AGENT_CONNECT_GUIDE.md").resolve())
            return (200, {
                "pairing_code": pr.code,
                "expires_in_sec": 600,
                "copy_prompt": generate_copy_prompt_for_agent(
                    at, default_bridge, pr.code, cid, sps,
                    app_root=str(_APP_ROOT.resolve()),
                    data_dir=str(self.paths.root_data_dir.resolve()),
                    guide_path=guide_path,
                    remote_status=self.remote_mcp.status() if at == "chatgpt_web" else None,
                ),
            })
        if method == "POST" and path == "/api/connections/config-preview":
            return (200, preview_config_patch(Path(body["target_path"]).expanduser(), generate_minimal_mcp_snippet(body["agent_type"], body.get("bridge_path", "edca-bridge.exe"), body["connection_id"])))
        if method == "POST" and path == "/api/connections/config-apply":
            return (200, apply_config_patch(Path(body["target_path"]).expanduser(), generate_minimal_mcp_snippet(body["agent_type"], body.get("bridge_path", "edca-bridge.exe"), body["connection_id"]), self.paths.backups_dir))
        if method in ("GET", "POST") and path == "/api/connections/scan-local":
            return (200, scan_local_agents(self.active_db))
        if method == "POST" and path == "/api/connections/one-click-connect":
            import sys as _sys
            at = str(body.get("agent_type") or "")
            if not at:
                return (400, {"ok": False, "error": "missing agent_type"})
            spaces = list(body.get("allowed_spaces") or ["personal"])
            write_rules = bool(body.get("write_rules", True))
            return one_click_connect_agent(
                agent_type=at,
                active_db=self.active_db,
                backups_dir=self.paths.backups_dir,
                allowed_spaces=spaces,
                app_root=str(_APP_ROOT.resolve()),
                data_dir=str(self.paths.root_data_dir.resolve()),
                python_exe=_sys.executable,
                write_rules=write_rules,
            )
        if method == "POST" and path == "/api/connections/connect-all-detected":
            import sys as _sys
            scan = scan_local_agents(self.active_db)
            spaces = list(body.get("allowed_spaces") or ["personal"])
            write_rules = bool(body.get("write_rules", True))
            targets = [a for a in scan["agents"] if a["detected"] and a["auto_connect_supported"] and not a["is_connected"]]
            results = []
            ok_count = 0
            for item in targets:
                code, res = one_click_connect_agent(
                    agent_type=item["agent_type"],
                    active_db=self.active_db,
                    backups_dir=self.paths.backups_dir,
                    allowed_spaces=spaces,
                    app_root=str(_APP_ROOT.resolve()),
                    data_dir=str(self.paths.root_data_dir.resolve()),
                    python_exe=_sys.executable,
                    write_rules=write_rules,
                )
                results.append({"agent_type": item["agent_type"], "display_name": item["display_name"], "status_code": code, **res})
                if code == 200 and res.get("ok"):
                    ok_count += 1
            return (200, {"ok": True, "attempted": len(targets), "connected": ok_count, "results": results})
        if method == "POST" and path == "/api/connections/one-click-disconnect":
            cid = str(body.get("connection_id") or "")
            at = str(body.get("agent_type") or "")
            if cid == self.remote_mcp.status().get("connection_id"):
                self.remote_mcp.revoke_all_credentials()
            return (200, one_click_disconnect_agent(at, cid, self.active_db, remove_config=bool(body.get("remove_config", True))))
        if method == "POST" and path == "/api/connections/disconnect":
            if body.get("connection_id") == self.remote_mcp.status().get("connection_id"):
                self.remote_mcp.revoke_all_credentials()
            self.active_db.set_connection_status(body["connection_id"], "disconnected", authorized=False)
            return (200, {"disconnected": True, "rollback": rollback_config_patch(Path(body["target_path"]).expanduser()) if body.get("target_path") else {"rolled_back": False}})

        if method == "GET" and path == "/api/remote-mcp/status":
            return (200, self.remote_mcp.status())
        if method == "POST" and path == "/api/remote-mcp/start":
            if body.get("public_url"):
                self.remote_mcp.set_public_url(str(body["public_url"]))
            return (200, self.remote_mcp.start(port=body.get("port")))
        if method == "POST" and path == "/api/remote-mcp/stop":
            return (200, self.remote_mcp.stop())
        if method == "POST" and path == "/api/remote-mcp/config":
            return (200, self.remote_mcp.set_public_url(str(body.get("public_url", ""))))
        if method == "POST" and path == "/api/remote-mcp/revoke":
            return (200, self.remote_mcp.revoke_all_credentials())
        if method == "POST" and path == "/api/remote-mcp/tunnel/start":
            return (200, self.remote_mcp.start_cloudflared_tunnel())
        if method == "POST" and path == "/api/remote-mcp/tunnel/stop":
            self.remote_mcp.stop_cloudflared_tunnel()
            return (200, self.remote_mcp.status())

        if method == "POST" and path == "/api/connections/history/scan":
            at = body.get("agent_type", "")
            if not at:
                return (400, {"error": "missing agent_type"})
            res = scan_agent_history(
                at,
                custom_path=body.get("custom_path"),
                max_files=int(body.get("max_files", 25)),
                max_turns=int(body.get("max_turns", 200)),
                exclude_roots=(_APP_ROOT, self.paths.root_data_dir),
            )
            res.pop("_records", None)
            return (200, res)

        if method == "POST" and path == "/api/connections/history/import":
            at = body.get("agent_type", "")
            if not at:
                return (400, {"error": "missing agent_type"})
            cid = body.get("connection_id") or f"conn_{at}"
            sp = body.get("space_id") or "personal"
            if body.get("archive_only") is True:
                cfg = self.main_db.get_settings()
                conn = self.active_db.get_connection(cid)
                if cfg.get("is_paused") or cfg.get("private_mode"):
                    return 403, {"error": "私密模式或暂停记录期间不能归档。"}
                if (not conn or not conn["authorized"] or conn["agent_type"] != at or
                        conn["status"] != "connected" or sp not in conn["allowed_spaces"]):
                    return 403, {"error": "请先在连接向导中授权该客户端访问所选空间。"}
            res = import_agent_history(
                self.service(),
                connection_id=cid,
                agent_type=at,
                space_id=sp,
                custom_path=body.get("custom_path"),
                max_files=int(body.get("max_files", 25)),
                max_turns=int(body.get("max_turns", 200)),
                only_extractable=bool(body.get("only_extractable", True)),
                archive_only=body.get("archive_only") is True,
                exclude_roots=(_APP_ROOT, self.paths.root_data_dir),
            )
            return (200, res)

        if method == "POST" and path == "/api/connections/history/import-all":
            conns = [c for c in self.active_db.list_connections() if c.get("authorized") and c.get("status") == "connected"]
            results = []
            tot_files = tot_imported = tot_mems = tot_skipped = 0
            for c in conns:
                sp = body.get("space_id") or (c["allowed_spaces"][0] if c.get("allowed_spaces") else "personal")
                r = import_agent_history(
                    self.service(),
                    connection_id=c["connection_id"],
                    agent_type=c["agent_type"],
                    space_id=sp,
                    max_files=int(body.get("max_files", 20)),
                    max_turns=int(body.get("max_turns", 150)),
                    only_extractable=bool(body.get("only_extractable", True)),
                    exclude_roots=(_APP_ROOT, self.paths.root_data_dir),
                )
                results.append(r)
                tot_files += r["file_count"]
                tot_imported += r["imported_turns"]
                tot_mems += r["created_memories"]
                tot_skipped += r["skipped_existing"]
            return (200, {
                "ok": True,
                "connected_agents": len(conns),
                "total_files": tot_files,
                "total_imported_turns": tot_imported,
                "total_created_memories": tot_mems,
                "total_skipped_existing": tot_skipped,
                "results": results,
            })

        if method == "POST" and path == "/api/agent/handshake":
            t_h0 = time.perf_counter()
            rem_ms = body.get("remaining_budget_ms")
            rem_f = float(rem_ms) if isinstance(rem_ms, (int, float)) and not isinstance(rem_ms, bool) else None
            boot_s = min(0.8, max(0.0, rem_f / 1000.0)) if rem_f is not None else 0.8
            hs_dl = t_h0 + boot_s
            cid = str(body.get("connection_id") or "")

            def _hs_timeout() -> Tuple[int, Dict[str, Any]]:
                return (200, {
                    "ok": False,
                    "status": "timeout_busy",
                    "reason": "timeout_busy",
                    "timed_out": True,
                    "retryable": True,
                    "elapsed_ms": round((time.perf_counter() - t_h0) * 1000.0, 3),
                })

            try:
                use_demo = False
                hs_res: Optional[Dict[str, Any]] = None
                with _acquire_lock_budget(self.main_db._lock, hs_dl):
                    st_hs = self.main_db.get_settings(deadline=hs_dl)
                    cfg_ms = float(st_hs.get("hot_retrieval_timeout_ms", 800))
                    eff_ms = min(cfg_ms, max(0.0, rem_f)) if rem_f is not None else cfg_ms
                    hs_dl = min(hs_dl, t_h0 + max(0.0, eff_ms / 1000.0))
                    use_demo = (st_hs.get("active_db_mode", "main") == "demo")
                    if not use_demo:
                        outcome, payload = self.main_db._handshake_connection_once_locked(cid, hs_dl)
                        if outcome == "done":
                            hs_res = payload
                        elif outcome == "timeout":
                            return _hs_timeout()
                if hs_res is None:
                    target_db = self.demo_db if use_demo else self.main_db
                    hs_res = target_db.handshake_connection(cid, deadline=hs_dl)
            except LockBudgetExceeded:
                return _hs_timeout()

            if not hs_res.get("ok"):
                http_code = int(hs_res.get("http_status", 403))
                err_body = {k: v for k, v in hs_res.items() if k != "http_status"}
                return (http_code, err_body)
            return (200, {
                "ok": True,
                "connection_id": cid,
                "allowed_spaces": hs_res["allowed_spaces"],
                "perms": hs_res["perms"],
                "retrieval_mode": self.bge_holder.info()["retrieval_mode"],
            })
        if method == "POST" and path == "/api/agent/retrieve":
            t_r0 = time.perf_counter()
            rem_ms = body.get("remaining_budget_ms")
            rem_f = float(rem_ms) if isinstance(rem_ms, (int, float)) and not isinstance(rem_ms, bool) else None
            r_dl = t_r0 + (min(0.8, max(0.0, rem_f / 1000.0)) if rem_f is not None else 0.8)
            try:
                t_db = self._resolve_active_db_with_deadline(r_dl)
            except LockBudgetExceeded:
                to_res = RetrievalAndMemoryService(self.main_db, self.bge_holder, self.uie_holder, memory_index=getattr(self, "memory_index", None), telemetry=getattr(self, "retrieval_telemetry", None))._timeout_busy_response(
                    t_r0, "not_executed", reason="active_db_lock_budget_exceeded"
                )
                src_ch = body.get("source_channel")
                caller_s = src_ch if src_ch in ("mcp", "hook", "group_chat") else ("mcp" if str(body.get("session_id", "")).startswith("mcp_") else "other")
                to_res["caller_source"] = caller_s
                if hasattr(self, "retrieval_telemetry"):
                    self.retrieval_telemetry.record(to_res, caller_source=caller_s)
                return (200, to_res)
            raw_extra_sids = body.get("extra_session_ids")
            extra_sids = [str(s) for s in raw_extra_sids if isinstance(s, str)] if isinstance(raw_extra_sids, list) else []
            return (200, self.service(db_override=t_db).retrieve_k2_pack(
                body.get("query", ""),
                body.get("spaces", []),
                body.get("connection_id"),
                body.get("agent_type", "unknown"),
                body.get("session_id", "default"),
                body.get("recent_history", []),
                body.get("query_time"),
                body.get("as_of"),
                record_delivery=bool(body.get("record_delivery", True)),
                explicit_search=bool(body.get("explicit_search", False)),
                auto_inject=body.get("auto_inject") if "auto_inject" in body else None,
                source_channel=body.get("source_channel"),
                t0=t_r0,
                remaining_budget_ms=rem_f,
                extra_session_ids=extra_sids,
            ))
        if method == "POST" and path == "/api/agent/verify-injection":
            t_v0 = time.perf_counter()
            rem_ms = body.get("remaining_budget_ms")
            rem_f = float(rem_ms) if isinstance(rem_ms, (int, float)) and not isinstance(rem_ms, bool) else None
            v_dl = t_v0 + (min(0.8, max(0.0, rem_f / 1000.0)) if rem_f is not None else 0.5)
            try:
                v_db = self._resolve_active_db_with_deadline(v_dl)
            except LockBudgetExceeded:
                return (200, {"ok": False, "status": "timeout_busy", "delivery_recorded": False})
            raw_extra = body.get("extra_session_ids")
            extra_sids = [str(s) for s in raw_extra if isinstance(s, str)] if isinstance(raw_extra, list) else []
            raw_sigs = body.get("memory_sigs")
            mem_sigs = {str(k): str(v) for k, v in raw_sigs.items()} if isinstance(raw_sigs, dict) else {}
            raw_items = body.get("delivered_items")
            dlv_items = [x for x in raw_items if isinstance(x, dict)] if isinstance(raw_items, list) else []
            return (200, v_db.verify_injection_before_return(
                connection_id=str(body.get("connection_id") or ""),
                agent_type=str(body.get("agent_type") or "unknown"),
                space_id=str(body.get("space_id") or ""),
                session_id=str(body.get("session_id") or "default"),
                memory_sigs=mem_sigs,
                delivered_items=dlv_items,
                query=str(body.get("query") or ""),
                extra_session_ids=extra_sids,
                record_delivery=bool(body.get("record_delivery", False)),
                require_auto_inject=bool(body.get("require_auto_inject", True)),
                deadline=v_dl,
            ))
        if method == "POST" and path == "/api/agent/fragment":
            return self.service().read_authorized_fragment(body.get("connection_id", ""), body.get("memory_id", ""))
        if method == "POST" and path == "/api/agent/ingest":
            raw_tk = body.get("turn_key")
            if isinstance(raw_tk, bool) or raw_tk is None:
                tk_val = ""
            elif isinstance(raw_tk, int):
                tk_val = str(raw_tk)
            else:
                tk_val = str(raw_tk).strip()
            raw_tk_src = body.get("turn_key_source")
            tk_source = (
                str(raw_tk_src).strip()
                if isinstance(raw_tk_src, str) and raw_tk_src.strip()
                else ("explicit" if tk_val else "context_chain")
            )
            raw_ek = body.get("event_key")
            ek_val = None if (isinstance(raw_ek, bool) or raw_ek is None) else (str(raw_ek).strip() or None)
            raw_ek_src = body.get("event_key_source")
            ek_src = str(raw_ek_src).strip() if isinstance(raw_ek_src, str) and raw_ek_src.strip() else None
            raw_op = body.get("operation_id")
            op_val = None if (isinstance(raw_op, bool) or raw_op is None) else (str(raw_op).strip() or None)
            res_ing = self.service().ingest_turn_event(
                body["connection_id"], body.get("agent_type", "unknown"), body.get("session_id", "default"),
                body.get("space_id", "personal"), tk_val,
                body.get("role", "user"), body.get("text", ""), int(body.get("msg_version", 1)),
                body.get("source_channel", "hook"), body.get("recorded_at"),
                source_file_path=body.get("source_file_path"),
                source_line_no=body.get("source_line_no"),
                keywords=body.get("keywords"),
                category=body.get("category"),
                importance=body.get("importance"),
                confidence=body.get("confidence"),
                entities=body.get("entities"),
                curation_status=body.get("curation_status"),
                turn_key_source=tk_source,
                event_key=ek_val,
                event_key_source=ek_src,
                operation_id=op_val,
                weak_identity=bool(body.get("weak_identity", False)),
            )
            if res_ing.get("retryable"):
                self._recovery_wake.set()
            return (200, res_ing)

        if method == "GET" and path == "/api/settings":
            return (200, {"settings": self.main_db.get_settings(), "bge": self.bge_holder.info(), "uie": self.uie_holder.info()})
        if method == "PATCH" and path == "/api/settings":
            st = self.main_db.update_settings(body)
            autostart_res = None
            if "autostart_enabled" in body:
                autostart_res = _sync_windows_autostart(bool(body["autostart_enabled"]), self.paths.root_data_dir)
            if body.get("auto_connect_enabled"):
                for c in self.active_db.list_connections():
                    if c.get("authorized") and c.get("status") != "paused":
                        self.active_db.set_connection_status(c["connection_id"], "connected", authorized=True)
            if body.get("bge_model_dir"):
                self.bge_holder.load_async(body["bge_model_dir"])
            if body.get("uie_model_dir"):
                self.uie_holder.load_async(body["uie_model_dir"])
            return (200, {"settings": st, "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "autostart": autostart_res})
        if method == "POST" and path == "/api/pause":
            return (200, {"settings": self.main_db.set_pause(body.get("mode", "resume"))})
        if method == "GET" and path == "/api/export":
            return (200, self.active_db.export_snapshot(include_messages=True))
        if method == "POST" and path == "/api/system/shutdown":
            self.shutdown_event.set()
            return (200, {"shutting_down": True})

        # Voice Assistant API (disabled by default; set EDCA_ENABLE_VOICE=1 to re-enable)
        if path.startswith("/api/voice/"):
            if os.environ.get("EDCA_ENABLE_VOICE") != "1":
                return (404, {"error": "voice_assistant_disabled"})
            if self.voice is None:
                self.voice = VoiceAssistantService(self)
            if method == "GET" and path == "/api/voice/status":
                inc_pcfg = query.get("powercfg", ["0"])[0] in ("1", "true", "yes")
                return (200, self.voice.get_status(include_powercfg=inc_pcfg))
            if method == "PATCH" and path == "/api/voice/settings":
                return self.voice.update_settings(body)
            if method == "POST" and path == "/api/voice/wake/validate":
                return (200, self.voice.validate_wake_word(str(body.get("wake_word") or "")))
            if method == "POST" and path == "/api/voice/wake/test-start":
                res = self.voice.start_test_wake(str(body.get("wake_word") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/voice/wake/test-stop":
                return (200, self.voice.stop_test_wake())
            if method == "POST" and path == "/api/voice/listen/start":
                res = self.voice.start_listening()
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/voice/listen/stop":
                return (200, self.voice.stop_listening())
            if method == "POST" and path == "/api/voice/trigger":
                res = self.voice.trigger_manual_command()
                return (200 if res.get("ok") else 409, res)
            if method == "POST" and path == "/api/voice/command":
                res = self.voice.submit_command(
                    str(body.get("text") or ""),
                    source=str(body.get("source") or "text"),
                    speak_result=bool(body.get("speak_result", True)),
                )
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/voice/confirm":
                res = self.voice.confirm_pending(str(body.get("task_id") or ""), bool(body.get("approve", False)))
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/voice/task/cancel":
                return (200, self.voice.cancel_active_task())
            if method == "GET" and path == "/api/voice/agents":
                return (200, self.voice.probe_all_agents())
            if method == "POST" and path == "/api/voice/agents/probe":
                return (200, self.voice.probe_all_agents())
            if method == "GET" and path == "/api/voice/tts/voices":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                return (200, self.voice.list_tts_voices(refresh=refresh))
            if method == "POST" and path == "/api/voice/tts/test":
                res = self.voice.test_tts(str(body.get("text") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/voice/tts/stop":
                return (200, self.voice.stop_tts())
            if path == "/api/voice/chat/secret" and method in ("POST", "DELETE"):
                result = self.voice.chat_key(body.get("api_key") or "" if method == "POST" else None)
                return (200 if result.get("ok") else 400, result)
            if method == "POST" and path == "/api/voice/tts/secret":
                res = self.voice.set_minimax_secret(str(body.get("api_key") or ""), str(body.get("group_id") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "DELETE" and path == "/api/voice/tts/secret":
                return (200, self.voice.clear_minimax_secret())

        # Local file open / reveal in Explorer (for clickable Agent file links)
        if method == "POST" and path == "/api/fs/open":
            raw_path = str(body.get("path") or "").strip().strip('"\'`')
            reveal = bool(body.get("reveal", False))
            if raw_path.lower().startswith("file:///"):
                raw_path = unquote(raw_path[8:]).replace("/", "\\")
            if not raw_path:
                return (400, {"ok": False, "error": "路径为空"})
            p = Path(raw_path)
            if not p.exists():
                return (404, {"ok": False, "error": f"文件不存在：{raw_path}"})
            try:
                if os.name == "nt":
                    if reveal:
                        subprocess.Popen(["explorer.exe", f"/select,{str(p)}"])
                    else:
                        os.startfile(str(p))
                return (200, {"ok": True, "path": str(p), "reveal": reveal})
            except Exception as exc:
                return (500, {"ok": False, "error": f"无法打开：{exc}"})

        # Multi-Agent Group Chat & Lead/Sub-Agent Collaboration API
        if path.startswith("/api/groups"):
            if method == "GET" and path == "/api/groups/agents":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                return (200, self.group_chat.probe_agents(refresh=refresh))
            if method == "GET" and path == "/api/groups/quotas":
                return (200, self.group_chat.get_account_quotas())
            if method == "GET" and path == "/api/groups/models":
                atype = query.get("agent_type", [""])[0]
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                return (200, self.group_chat.list_agent_models(atype, refresh=refresh))
            if method == "GET" and path == "/api/groups/sessions":
                atype = query.get("agent_type", [""])[0]
                limit = int(query.get("limit", ["40"])[0] or 40)
                return (200, self.group_chat.list_local_sessions(atype, limit=limit))
            if method == "GET" and path == "/api/groups":
                return (200, self.group_chat.list_groups())
            if method == "POST" and path == "/api/groups":
                res = self.group_chat.create_group(body)
                return (200 if res.get("ok") else 400, res)
            parts = [p for p in path.split("/") if p]
            # /api/groups/<group_id>...
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "groups":
                gid = parts[2]
                if method == "GET":
                    detail = self.group_chat.get_group_detail(gid)
                    if not detail:
                        return (404, {"error": "group_not_found"})
                    after_mid = (query.get("after_message_id", [""])[0] or "").strip()
                    if after_mid and isinstance(detail.get("messages"), list):
                        msgs = detail["messages"]
                        idx = next((i for i, msg in enumerate(msgs) if msg.get("message_id") == after_mid), -1)
                        if idx >= 0:
                            detail = {**detail, "messages": msgs[idx + 1:], "incremental": True}
                        else:
                            detail = {**detail, "incremental": False}
                    return (200, detail)
                if method == "PATCH":
                    res = self.group_chat.update_group(gid, body)
                    return (200 if res.get("ok") else 404, res)
                if method == "DELETE":
                    return (200, self.group_chat.delete_group(gid))
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "groups":
                gid, sub = parts[2], parts[3]
                if method == "POST" and sub == "members":
                    res = self.group_chat.add_member(gid, body)
                    return (200 if res.get("ok") else 400, res)
                if method == "POST" and sub == "attachments":
                    res = self.group_chat.save_attachment(
                        gid,
                        str(body.get("filename") or "file"),
                        str(body.get("data_base64") or ""),
                        mime_type=str(body.get("mime_type") or ""),
                    )
                    return (200 if res.get("ok") else 400, res)
                if method == "POST" and sub == "messages":
                    extra_msg_kwargs: Dict[str, Any] = {}
                    if "mode" in body:
                        extra_msg_kwargs["mode"] = str(body.get("mode") or "dev")
                    if "council_rounds" in body:
                        extra_msg_kwargs["council_rounds"] = int(body.get("council_rounds") or 2)
                    if "max_steps" in body:
                        extra_msg_kwargs["max_steps"] = int(body.get("max_steps") or 5)
                    if "budget_minutes" in body:
                        extra_msg_kwargs["budget_minutes"] = int(body.get("budget_minutes") or 40)
                    if "delivery_mode" in body:
                        extra_msg_kwargs["delivery_mode"] = str(body.get("delivery_mode") or "queue")
                    res = self.group_chat.send_user_message(
                        gid,
                        str(body.get("content") or ""),
                        target_member_id=body.get("target_member_id"),
                        attachments=body.get("attachments") if isinstance(body.get("attachments"), list) else None,
                        **extra_msg_kwargs,
                    )
                    return (200 if res.get("ok") else 400, res)
                if method == "POST" and sub == "cancel":
                    return (200, self.group_chat.cancel_run(gid))
                if method == "PATCH" and sub == "policy":
                    return (200, self.group_chat.update_group_policy(gid, body))
                if method == "PATCH" and sub == "wakeup-policy":
                    allowed_wp = (
                        "quota_auto_wakeup",
                        "quota_wakeup_buffer_minutes",
                        "quota_fallback_wait_minutes",
                    )
                    clean_wp = {k: body[k] for k in allowed_wp if k in body}
                    if not clean_wp:
                        return (400, {"ok": False, "error": "invalid_wakeup_policy"})
                    return (200, self.group_chat.update_group_policy(gid, clean_wp))
                if method == "POST" and sub == "summarize-handoff":
                    res = self.group_chat.summarize_group_handoff(
                        gid,
                        str(body.get("member_id") or ""),
                        new_lead_member_id=body.get("new_lead_member_id"),
                    )
                    return (200 if res.get("ok") else 400, res)
                if method == "GET" and sub == "schedules":
                    res = self.group_chat.list_group_schedules(gid)
                    return (200 if res.get("ok") else 404, res)
                if method == "POST" and sub == "schedules":
                    res = self.group_chat.create_group_schedule(gid, body)
                    return (200 if res.get("ok") else 400, res)
                if method == "GET" and sub == "goals":
                    res = self.group_chat.list_group_goals(gid)
                    return (200 if res.get("ok") else 404, res)
                if method == "POST" and sub == "goals":
                    res = self.group_chat.create_group_goal(gid, body)
                    return (200 if res.get("ok") else 400, res)
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "queue":
                gid, q_or_action = parts[2], parts[4]
                if method == "POST" and q_or_action == "clear":
                    return (200, self.group_chat.clear_queued_messages(gid))
                if method == "DELETE":
                    res = self.group_chat.delete_queued_message(gid, q_or_action)
                    return (200 if res.get("ok") else 404, res)
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "queue" and parts[5] == "promote":
                gid, qid = parts[2], parts[4]
                if method == "POST":
                    res = self.group_chat.promote_queued_message(gid, qid)
                    return (200 if res.get("ok") else 404, res)
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "attachments":
                gid, att_id = parts[2], parts[4]
                if method == "GET":
                    res = self.group_chat.get_attachment(gid, att_id)
                    return (200 if res.get("ok") else 404, res)
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "goals":
                gid, goal_id = parts[2], parts[4]
                if method == "PATCH":
                    res = self.group_chat.update_group_goal(gid, goal_id, body)
                    return (200 if res.get("ok") else 400, res)
                if method == "DELETE":
                    res = self.group_chat.delete_group_goal(gid, goal_id)
                    return (200 if res.get("ok") else 404, res)
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "schedules":
                gid, sid = parts[2], parts[4]
                if method == "PATCH":
                    res = self.group_chat.update_group_schedule(gid, sid, body)
                    return (200 if res.get("ok") else 400, res)
                if method == "DELETE":
                    res = self.group_chat.delete_group_schedule(gid, sid)
                    return (200 if res.get("ok") else 404, res)
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "schedules" and parts[5] == "run":
                gid, sid = parts[2], parts[4]
                if method == "POST":
                    res = self.group_chat.run_group_schedule_now(gid, sid)
                    return (200 if res.get("ok") else 400, res)
            if len(parts) == 5 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "members":
                gid, mid = parts[2], parts[4]
                if method == "PATCH":
                    res = self.group_chat.update_member(gid, mid, body)
                    return (200 if res.get("ok") else 404, res)
                if method == "DELETE":
                    res = self.group_chat.remove_member(gid, mid)
                    return (200 if res.get("ok") else 404, res)
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "members" and parts[5] == "compact":
                gid, mid = parts[2], parts[4]
                if method == "POST":
                    res = self.group_chat.compact_member_context(gid, mid)
                    return (200 if res.get("ok") else 400, res)
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "members" and parts[5] == "reset-session":
                gid, mid = parts[2], parts[4]
                if method == "POST":
                    res = self.group_chat.replace_member_session(gid, mid)
                    return (200 if res.get("ok") else 400, res)
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "messages" and parts[5] == "save-memory":
                gid, msg_id = parts[2], parts[4]
                if method == "POST":
                    res = self.group_chat.save_message_to_memory(gid, msg_id)
                    return (200 if res.get("ok") else 404, res)

        # ---- Standalone Cross-Project Experience Distillation API ----
        if path == "/api/experience/overview" and method == "GET":
            return (200, self.experience.get_overview())
        if path == "/api/experience/config" and method == "PATCH":
            return (200, {"ok": True, "config": self.experience.update_config(body)})
        if path == "/api/experience/sources" and method == "GET":
            lookback = int(query.get("lookback_hours", ["168"])[0] or "168")
            limit = int(query.get("limit", ["60"])[0] or "60")
            raw_src = query.get("sources", [""])[0]
            src_list = [s.strip() for s in raw_src.split(",") if s.strip()] if raw_src else None
            return (200, {"ok": True, "items": self.experience.discover_recent_sources(sources=src_list, lookback_hours=lookback, limit=limit)})
        if path == "/api/experience/memories" and method == "GET":
            sp = query.get("space", ["all"])[0]
            q = query.get("q", [""])[0]
            limit = int(query.get("limit", ["120"])[0] or "120")
            return (200, {"ok": True, "items": self.experience.list_experience_memories(space_id=sp, query=q, limit=limit)})
        if path == "/api/experience/run" and method == "POST":
            res = self.experience.start_run(
                trigger_type="manual",
                agent_type=body.get("agent_type"),
                model_override=body.get("model_override"),
                space_id=body.get("space_id"),
                sources=body.get("sources"),
                lookback_hours=body.get("lookback_hours"),
                incremental_only=body.get("incremental_only"),
                save_mode=body.get("save_mode"),
                selected_item_ids=body.get("selected_item_ids"),
                custom_focus=body.get("custom_focus"),
            )
            return (200 if res.get("ok") else 400, res)
        if path == "/api/experience/cancel" and method == "POST":
            return (200, self.experience.cancel_active_run())
        if path.startswith("/api/experience/runs/"):
            eparts = [unquote(p) for p in path.strip("/").split("/")]
            if len(eparts) == 4 and method == "DELETE":
                rid = eparts[3]
                return (200, {"ok": self.active_db.delete_experience_run(rid), "run_id": rid})
            if len(eparts) == 5 and method == "POST":
                rid, action = eparts[3], eparts[4]
                if action == "apply":
                    res = self.experience.apply_run_drafts(rid, items=body.get("items"))
                    return (200 if res.get("ok") else 400, res)
                if action == "discard":
                    res = self.experience.discard_run_drafts(rid)
                    return (200 if res.get("ok") else 400, res)

        # ---- Unified Local Token & Cost Usage Ledger API ----
        if path == "/api/usage/report" and method == "GET":
            yr_raw = (query.get("year", [""])[0] or "").strip()
            yr = int(yr_raw) if yr_raw.isdigit() else None
            src = (query.get("source", ["all"])[0] or "all").strip()
            refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
            return (200, self.usage_ledger.get_report(year=yr, source=src, force_refresh=refresh))
        if path == "/api/usage/refresh" and method == "POST":
            yr_raw = str(body.get("year") or "").strip()
            yr = int(yr_raw) if yr_raw.isdigit() else None
            src = str(body.get("source") or "all").strip()
            rebuild = bool(body.get("rebuild"))
            return (200, self.usage_ledger.get_report(year=yr, source=src, force_refresh=True, rebuild=rebuild))

        return (404, {"error": f"Unknown route {method} {path}"})


def run_daemon_server(host: str = "127.0.0.1", port: int = 0, data_dir: Optional[str] = None) -> Any:
    if host != "127.0.0.1":
        raise ValueError("Security policy: EDCA daemon MUST bind strictly to 127.0.0.1!")
    app = EDCACoreApp(data_dir=data_dir)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _serve_ui_static(self, req_path: str) -> bool:
            if not _DIST_DIR.exists():
                return False
            rel = req_path.lstrip("/") or "index.html"
            target = (_DIST_DIR / rel).resolve()
            if not str(target).startswith(str(_DIST_DIR.resolve())) or not target.exists() or target.is_dir():
                target = (_DIST_DIR / "index.html").resolve()
                if not target.exists():
                    return False
            if target.name == "index.html":
                html = target.read_text(encoding="utf-8")
                inject = f'<script>window.__EDCA_TOKEN__={json.dumps(app.master_secret)};</script>'
                html = html.replace("</head>", f"{inject}</head>", 1) if "</head>" in html else inject + html
                raw = html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            else:
                raw = target.read_bytes()
                ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return True

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            if method == "GET" and not parsed.path.startswith("/api/"):
                if self._serve_ui_static(parsed.path):
                    return
            if not verify_token(self.headers.get("X-EDCA-Token"), app.master_secret):
                self._send_json(401, {"error": "unauthorized_local_ipc"})
                return
            try:
                clen = int(self.headers.get("Content-Length", "0"))
                if parsed.path.startswith("/api/curation/") and clen > 3000000:
                    self._send_json(413, {"error": "本次请求过大，请缩小整理范围。"})
                    return
                body = json.loads(self.rfile.read(clen).decode("utf-8")) if clen > 0 else {}
            except (ValueError, RecursionError):
                self._send_json(400, {"error": "请求格式错误。"})
                return
            code, resp = app.handle_request(
                method,
                parsed.path,
                parse_qs(parsed.query, keep_blank_values=True),
                body,
                url_encoded=True,
            )
            self._send_json(code, resp)
            if app.shutdown_event.is_set():
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def do_GET(self) -> None: self._dispatch("GET")
        def do_POST(self) -> None: self._dispatch("POST")
        def do_PATCH(self) -> None: self._dispatch("PATCH")
        def do_DELETE(self) -> None: self._dispatch("DELETE")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    actual_port = srv.server_address[1]
    app.paths.runtime_port_file.write_text(json.dumps({"host": "127.0.0.1", "port": actual_port, "pid": os.getpid(), "started_at": app.started_at}, indent=2) + "\n", encoding="utf-8")
    return (srv, app, actual_port)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47821)
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args()
    srv, app, _ = run_daemon_server("127.0.0.1", args.port, args.data_dir)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        app.close()


if __name__ == "__main__":
    main()
