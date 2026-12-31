"""Single-Instance Per-User EDCA Local Core Daemon (Loopback 127.0.0.1 HTTP+JSON IPC)."""

from __future__ import annotations

import argparse
import gzip
import json
import mimetypes
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
from .memory_lineage import shareable, mirror_revision
from .memory_claims import view_exclusions
from .memory_clock import safe_parse_dt
from .memory_sync import MemoryMirrorSync
from .retrieval_service import AsyncEnrichmentWorker, RetrievalAndMemoryService, RetrievalTelemetry, SharedBGEHolder, SharedUIEHolder, seed_isolated_demo_db, _env_flag_enabled
from .semantic import sanitize_semantic_tags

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


def _manual_vector(app, text):
    """Keep the input, model identity and embedding from one local adapter."""
    from .memory_index import normalize_query
    from .privacy import redact_sensitive_text
    holder = getattr(app, "bge_holder", None)
    adapter = holder.adapter if holder and holder.status == "ready" else None
    if adapter is not None and isinstance(text, str) and text.strip():
        try:
            redacted, _ = redact_sensitive_text(text)
            vectors, _ = adapter.encode_memories([redacted])
            if normalize_query(vectors) is not None:
                return list(map(float, vectors[0])), adapter.model_path
        except Exception:
            # Manual correction must also work while a model is unavailable.
            pass
    return None, None


class EDCACoreApp:
    def __init__(self, data_dir: Optional[str | Path] = None, auto_load_models: bool = True) -> None:
        setup_started = time.perf_counter()
        self.paths: EDCAPaths = resolve_paths(data_dir)
        self.master_secret: str = load_or_create_ipc_secret(self.paths.secret_file)
        from .mirror_identity import installation_id
        self.mirror_host_id = installation_id(self.paths.root_data_dir)
        self._role_lock = threading.Lock()
        self._role_writes = 0
        self._role_changing = False
        self._role_ready = False
        self._role_epoch = object()
        self.main_db = DesktopDB(self.paths.main_db_path)
        self._demo_db: Optional[DesktopDB] = None
        self._demo_db_lock = threading.Lock()
        self.bge_holder = SharedBGEHolder()
        self.uie_holder = SharedUIEHolder()
        self.enrichment_worker = AsyncEnrichmentWorker(self.bge_holder, self.uie_holder)
        self.memory_index = MemoryIndexManager()
        self.retrieval_telemetry = RetrievalTelemetry()
        self._graph_cache_lock = threading.Lock()
        self._graph_cache: Dict[Tuple[str, str], Tuple[tuple, Dict[str, Any]]] = {}
        self.pairing = PairingManager(ttl_seconds=600)
        self.remote_mcp = RemoteMCPManager(
            str(self.paths.root_data_dir),
            self.main_db.get_settings,
            self.main_db.update_settings,
            lambda cid: self.active_db.get_connection(cid),
        )
        self.started_at = now_iso()
        self.shutdown_event = threading.Event()
        self._prime_lock = threading.Lock()
        self._prime_thread: Optional[threading.Thread] = None
        self.curator = Curator(self)
        self.recurator = HistoricalReCurator(self)
        self.group_chat = GroupChatService(self)
        from .study_chat import StudyChat
        self.study_chat = StudyChat(self.group_chat)
        self.workflows = None
        from .mobile_chat import MobileChat
        self.mobile_chat = MobileChat(self)
        self.experience = ExperienceService(self)
        from learn.service import ExperienceLearningService
        self.learn = ExperienceLearningService(self.paths.root_data_dir, bge_holder=self.bge_holder)
        self.usage_ledger = UsageLedgerService(self.paths.db_dir)
        # Voice assistant disabled by default (user requested removal 2026-12-19);
        # set EDCA_ENABLE_VOICE=1 only if explicitly re-enabling the archived module.
        if os.environ.get("EDCA_ENABLE_VOICE") == "1":
            from .voice import VoiceAssistantService
            self.voice = VoiceAssistantService(self)
        else:
            self.voice = None
        # Desktop Longlong (桌面龙龙) — lazy, strictly OFF by default unless enabled.
        self._desktop_assistant: Any = None
        self._desktop_assistant_lock = threading.Lock()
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
                if st.get("auto_connect_enabled", True) and c.get("status") not in ("paused", "connected"):
                    self.main_db.set_connection_status(c["connection_id"], "connected", authorized=True)
        self._auto_load_models = bool(auto_load_models)
        self._defer_models = os.environ.get("EDCA_MODEL_MODE") == "on_demand"
        self._model_start_lock = threading.Lock()
        self.memory_sync = MemoryMirrorSync(
            self,
            self.paths.root_data_dir / "device-link" / "mirror_sync.json",
        )
        self.device_link = DeviceLink(
            self.paths.root_data_dir,
            self.handle_request,
            sync_mcp_peer=self._sync_device_link_mcp_peer,
            health_extra=self._gateway_health_extra,
            mirror_sync=self.memory_sync,
            mirror_host_id=self.mirror_host_id,
        )
        # The role has been loaded, but no inbound gateway may serve old
        # mirror rows before the migration/ownership check is complete.
        self.main_db.failover_blocked = self._failover_blocked
        self.memory_sync.on_role_changed()
        self._role_ready = True
        self.device_link.restore()
        self._recovery_stop = threading.Event()
        self._recovery_wake = threading.Event()
        self._recovery_thread: Optional[threading.Thread] = None
        self.bge_holder.add_ready_listener(self._recovery_wake.set)
        self.uie_holder.add_ready_listener(self._recovery_wake.set)
        if not self.device_link.is_client_mode():
            # Existing recovery work needs the models even with on-demand startup.
            if self._defer_models and not st.get("preload_local_models"):
                with self.main_db._lock:
                    pending = any(self.main_db.conn.execute(
                        "SELECT 1 FROM " + table +
                        " WHERE status IN ('pending','retry_wait','leased') LIMIT 1"
                    ).fetchone() for table in ("extraction_tasks", "enrichment_tasks"))
                if pending:
                    self._ensure_local_models_loaded()
            try:
                svc0 = self.service(db_override=self.main_db)
                svc0.recover_pending_extraction_tasks(limit=32, max_batches=20)
                svc0.recover_pending_enrichment_tasks(limit=16, max_batches=10, prune_terminal=True)
            except Exception:
                pass
            self._start_recovery_scheduler()
            if not self._defer_models or st.get("preload_local_models"):
                self._ensure_local_models_loaded()
            self._start_index_prime()
        elif self._auto_load_models and os.environ.get("EDCA_DISABLE_MIRROR_SYNC") != "1":
            self.memory_sync.start()
        self.setup_ms = round((time.perf_counter() - setup_started) * 1000, 2)

    def _start_recovery_scheduler(self) -> None:
        if self._recovery_thread is not None and self._recovery_thread.is_alive():
            return
        self._recovery_stop.clear()
        self.main_db.set_recovery_wake(self._recovery_wake)

        def _loop() -> None:
            # Recheck external writers and service mobile cleanup at least every minute.
            # In-process queue changes and model readiness wake us without polling.
            delay = 0.0
            next_cleanup = 0.0
            while not self._recovery_stop.is_set():
                woken = self._recovery_wake.wait(timeout=delay)
                if self._recovery_stop.is_set():
                    break
                # Coalesce adjacent insert/claim/commit notifications. The foreground
                # writer or enrichment worker should get first chance to claim a job.
                if woken and self._recovery_stop.wait(0.05):
                    break
                # Clear BEFORE snapshotting. A change during the scan/recovery stays
                # signalled for the next pass, even if it arrives just before wait().
                self._recovery_wake.clear()
                if self._recovery_stop.is_set():
                    break
                if time.monotonic() >= next_cleanup:
                    try:
                        self.mobile_chat.cleanup()
                    except Exception:
                        pass
                    next_cleanup = time.monotonic() + 60.0
                try:
                    ext, enr = self.main_db.next_recovery_delays(
                        bge_ready=self.bge_holder.status == "ready" and self.bge_holder.adapter is not None,
                        uie_ready=self.uie_holder.status == "ready",
                    )
                    if ext != 0.0 and enr != 0.0:
                        until_cleanup = max(0.0, next_cleanup - time.monotonic())
                        delay = min([until_cleanup] + [d for d in (ext, enr) if d is not None])
                        continue
                    svc = self.service(db_override=self.main_db)
                    if ext == 0.0 and not self._recovery_stop.is_set():
                        svc.recover_pending_extraction_tasks(limit=32, max_batches=10)
                    if enr == 0.0 and not self._recovery_stop.is_set():
                        svc.recover_pending_enrichment_tasks(limit=16, max_batches=10, prune_terminal=True)
                    delay = 0.05
                except Exception:
                    delay = 1.0

        self._recovery_thread = threading.Thread(target=_loop, name="edca-extraction-recovery", daemon=True)
        self._recovery_thread.start()

    def _stop_recovery_scheduler(self) -> None:
        self._recovery_stop.set()
        self._recovery_wake.set()
        self.main_db.set_recovery_wake(None)
        th = self._recovery_thread
        if th is not None and th.is_alive():
            th.join(timeout=2.0)
        self._recovery_thread = None

    def _ensure_local_models_loaded(self, *, write: bool = True) -> None:
        if not self._auto_load_models or os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD") == "1":
            return
        with self._model_start_lock:
            self._load_requested_models(write)

    def _can_prime_personal(self) -> bool:
        # The host has a local, user-facing read view even before an agent connects.
        # Never open a demo/mirror, start a model, or deliver a memory from here.
        if (self.shutdown_event.is_set() or self.device_link.is_client_mode()
                or not self._auto_load_models or os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD") == "1"
                or not _env_flag_enabled("EDCA_ENABLE_MEMORY_INDEX")
                or not _env_flag_enabled("EDCA_PREWARM_PERSONAL_INDEX")):
            return False
        st = self.main_db.get_settings()
        return (st.get("active_db_mode", "main") == "main"
                and not st.get("private_mode") and not st.get("is_paused")
                and any(s["space_id"] == "personal" and not s.get("excluded")
                        for s in self.main_db.list_spaces()))

    def _start_index_prime(self) -> None:
        if not self._can_prime_personal():
            return

        def prime() -> None:
            try:
                db = self.main_db
                with db._lock:
                    if db.conn.in_transaction or not db.conn.execute(
                        "SELECT 1 FROM memories WHERE space_id='personal' AND deleted_at IS NULL "
                        "AND status<>'deleted' LIMIT 1 OFFSET 127"
                    ).fetchone():
                        return
                for _ in range(2):  # A recovery write during the cold build can invalidate it.
                    if not self._can_prime_personal():
                        return
                    snap = self.memory_index.get_snapshot(db, "personal", deadline=time.perf_counter()+5, prewarm=True)
                    if not self._can_prime_personal():
                        self.memory_index.invalidate_space(db, "personal")
                        return
                    if snap is not None:
                        return
            except Exception:
                # The regular request path remains responsible for recovery. Never log row data.
                self.memory_index.invalidate_space(self.main_db, "personal")

        with self._prime_lock:
            if self.shutdown_event.is_set() or (self._prime_thread is not None and self._prime_thread.is_alive()):
                return
            self._prime_thread = threading.Thread(target=prime, name="edca-personal-index", daemon=True)
            try:
                self._prime_thread.start()
            except RuntimeError:
                self._prime_thread = None

    def _warm_search_model(self) -> None:
        # A cold search must still honour the retrieval deadline even when a writer
        # holds SQLite. Only this background thread may wait on model/DB locks.
        if (not getattr(self, "_defer_models", False) or self.bge_holder.status != "unloaded"
                or not self._auto_load_models or os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD") == "1"):
            return
        if self._model_start_lock.acquire(blocking=False):
            def start() -> None:
                try:
                    if not self.shutdown_event.is_set():
                        self._load_requested_models(False)
                finally:
                    self._model_start_lock.release()
            try:
                threading.Thread(target=start, name="edca-search-preload", daemon=True).start()
            except RuntimeError:
                self._model_start_lock.release()

    def _load_requested_models(self, write: bool) -> None:
        st = self.main_db.get_settings()
        if self.bge_holder.status not in ("ready", "loading"):
            bge_dir = st.get("bge_model_dir")
            if not bge_dir or not Path(bge_dir).is_dir():
                bge_dir = _discover_bundled_model("bge-small-zh-v1.5", self.paths.models_dir)
            if bge_dir:
                if st.get("bge_model_dir") != bge_dir:
                    self.main_db.update_settings({"bge_model_dir": bge_dir})
                self.bge_holder.load_async(bge_dir)
        if write and self.uie_holder.status not in ("ready", "loading"):
            uie_dir = st.get("uie_model_dir")
            if not uie_dir or not Path(uie_dir).is_dir():
                uie_dir = _discover_bundled_model("uie-nano", self.paths.models_dir)
            if uie_dir:
                if st.get("uie_model_dir") != uie_dir:
                    self.main_db.update_settings({"uie_model_dir": uie_dir})
                self.uie_holder.load_async(uie_dir)

    def _gateway_health_extra(self) -> Dict[str, Any]:
        is_client = hasattr(self, "device_link") and self.device_link.is_client_mode()
        sync_st = self.memory_sync.status() if hasattr(self, "memory_sync") else {}
        return {
            "mobile_control_version": 2,
            **({"mirror_host_id": self.mirror_host_id} if hasattr(self, "mirror_host_id") else {}),
            **({"mirror_manual_replay": 1} if not is_client and getattr(self, "mirror_host_id", "") else {}),
            "device_role": "client" if is_client else "host",
            "failover_active": bool(is_client and sync_st.get("failover_active")),
            "host_online": sync_st.get("host_online") if is_client else True,
            "mirror_count": int(sync_st.get("local_count") or sync_st.get("synced_count") or 0),
            "last_sync_at": str(sync_st.get("last_sync_at") or ""),
        }

    def _proxy_client_mode_request(self, method: str, path: str, query: Dict[str, Any], body: Dict[str, Any]) -> Any:
        """When this PC is in secondary-PC ('client') mode:
        - Forward Agent MCP & memory requests to Primary Host PC when online.
        - Automatically fail over to this PC's local mirrored memory DB whenever Host PC is offline/unreachable.
        - Group chat (/api/groups*) is NEVER proxied so each PC runs its own local workspaces & Agents.
        """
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

        target_host = str(self.device_link.role_config.get("target_host") or "").strip()
        if not target_host:
            # No primary host configured yet -> serve local DB seamlessly if local memories exist
            if hasattr(self, "memory_sync"):
                self.memory_sync.mark_host_reachable(False, error="尚未配置目标主电脑")
            return None

        # Fast path during active failover cooldown: serve local mirror immediately without hanging every call
        if hasattr(self, "memory_sync") and self.memory_sync.recently_failed_host(cooldown_sec=8.0):
            return None

        qs = urlencode(query, doseq=True) if query else ""
        full_path = f"{path}?{qs}" if qs else path
        timeout = 18.0 if is_agent_route else 8.0

        code, resp = self.device_link.call_host(method, full_path, body, timeout=timeout)

        # Network unreachable / timeout -> AUTOMATIC FAILOVER to local mirrored memory DB!
        if code in (0, 502, 503, 504):
            err_msg = str((resp or {}).get("error") or (resp or {}).get("hint") or f"HTTP {code}")
            if hasattr(self, "memory_sync"):
                self.memory_sync.mark_host_reachable(False, error=err_msg)
            if hasattr(self, "_auto_load_models"):
                self._ensure_local_models_loaded()
            return None

        if hasattr(self, "memory_sync"):
            self.memory_sync.mark_host_reachable(True)
            reason = (resp.get("error") or resp.get("status")) if isinstance(resp, dict) else ""
            if (reason in ("device_not_authorized", "blocked_private_mode", "demo_isolated")
                    or (is_memory_route and code in (401, 403) and reason != "space_excluded")):
                self.memory_sync.block_failover()

        if is_agent_route:
            if code == 403 and isinstance(resp, dict) and resp.get("error") in ("device_not_authorized", "operation_not_allowed"):
                return (403, {
                    "ok": False,
                    "error": "remote_mcp_not_authorized",
                    "reason": "主电脑尚未授权本机的远程 MCP 权限：请到主电脑 EDCA「设备互联」页勾选本机的「允许远程电脑 AI 接入（MCP 读写记忆库）」。",
                })
            if code in (200, 201) and path == "/api/agent/ingest" and hasattr(self, "memory_sync"):
                self.memory_sync.trigger_soon(2.0)
            return (code, resp)

        if code == 403 and isinstance(resp, dict) and resp.get("error") in ("device_not_authorized", "operation_not_allowed"):
            return (403, {
                **resp,
                "remote_client_mode": True,
                "hint": "当前为副电脑模式，主电脑尚未勾选本机的「允许访问记忆库」权限；若仅需 AI 读写，勾选「允许远程电脑 AI 接入（MCP）」即可，如需在本机浏览星海图谱及开启离线记忆镜像请同时勾选「允许访问记忆库」。",
            })
        if code in (200, 201) and method in ("POST", "PATCH", "DELETE") and path != "/api/memories/batch":
            if hasattr(self, "memory_sync"):
                self.memory_sync.trigger_soon(2.0)
        return (code, resp)

    def _record_client_failover_mutation(
        self, method: str, path: str, body: Dict[str, Any], result: Any
    ) -> None:
        """Record local memory writes made on secondary PC while host is offline for later pushback."""
        if not isinstance(result, tuple) or len(result) < 2:
            return
        code, resp = result[0], result[1]
        if code not in (200, 201) or not isinstance(resp, dict):
            return
        if method == "POST" and path == "/api/memories":
            mid = str((resp.get("memory") or {}).get("memory_id") or "")
            if mid:
                self.memory_sync.record_offline_op("create", mid)
        elif method == "POST" and path == "/api/agent/ingest":
            mid = str(resp.get("memory_created") or "")
            if mid:
                self.memory_sync.record_offline_op("create", mid)
        elif method == "POST" and path.endswith("/save-memory") and path.startswith("/api/groups/"):
            mid = str((resp.get("memory") or {}).get("memory_id") or "")
            if mid:
                self.memory_sync.record_offline_op("create", mid)
                self.memory_sync.trigger_soon(1.0)
        elif method == "POST" and path.startswith("/api/memories/") and path.endswith("/pin"):
            parts = path.split("/")
            if len(parts) == 5 and parts[3]:
                self.memory_sync.record_offline_op("patch", parts[3], {"pinned": bool(body.get("pinned"))})
        elif method == "PATCH" and path.startswith("/api/memories/") and path.endswith("/metadata"):
            parts = path.split("/")
            if len(parts) == 5 and parts[3]:
                self.memory_sync.record_offline_op("patch", parts[3], dict(body or {}))
        elif method == "DELETE" and path.startswith("/api/memories/"):
            parts = path.split("/")
            if len(parts) == 4 and parts[3]:
                self.memory_sync.record_offline_op("delete", parts[3])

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

    @property
    def demo_db(self) -> DesktopDB:
        if self._demo_db is None:
            with self._demo_db_lock:
                if self._demo_db is None:
                    self._demo_db = DesktopDB(self.paths.demo_db_path)
        return self._demo_db

    @demo_db.setter
    def demo_db(self, val: Optional[DesktopDB]) -> None:
        with self._demo_db_lock:
            self._demo_db = val

    def _resolve_active_db_with_deadline(self, deadline: float) -> DesktopDB:
        return self.demo_db if self.main_db.get_settings(deadline=deadline).get("active_db_mode", "main") == "demo" else self.main_db

    @property
    def active_db(self) -> DesktopDB:
        return self.demo_db if self.main_db.get_settings().get("active_db_mode", "main") == "demo" else self.main_db

    def _ensure_desktop_assistant(self) -> Any:
        with self._desktop_assistant_lock:
            if self._desktop_assistant is not None:
                return self._desktop_assistant
            from .desktop_assistant import DesktopAssistantService

            def _retrieve_space_memory(q: str, space_id: str) -> str:
                try:
                    st = self.main_db.get_settings()
                    if st.get("private_mode") or st.get("is_paused"):
                        return ""
                    db = self.active_db
                    if not any(row["space_id"] == space_id and not row.get("excluded")
                               for row in db.list_spaces()):
                        return ""
                    service = self.service()
                    if service.db is not db:
                        return ""
                    r = service.retrieve_k2_pack(
                        query=q, allowed_spaces=[space_id], max_k=2, budget_chars=256,
                        session_id=f"da_{space_id}", explicit_search=True, record_delivery=False,
                        source_channel="local_assistant",
                    )
                    if (r.get("status") == "ok" and r.get("records_text")
                            and not r.get("has_unresolved_conflict")):
                        live = self.main_db.get_settings()
                        if (not live.get("private_mode") and not live.get("is_paused")
                                and self.active_db is db and any(row["space_id"] == space_id
                                    and not row.get("excluded") for row in db.list_spaces())):
                            return str(r["records_text"])[:256]
                except Exception:
                    return ""
                return ""

            self._desktop_assistant = DesktopAssistantService(
                data_dir=self.paths.root_data_dir,
                get_settings=self.main_db.get_settings,
                update_settings=self.main_db.update_settings,
                retrieve_memory=_retrieve_space_memory,
                shared_voice_service=getattr(self, "voice", None),
                model_catalog_provider=getattr(self, "group_chat", None),
            )
            return self._desktop_assistant

    def service(self, db_override: Optional[DesktopDB] = None) -> RetrievalAndMemoryService:
        if db_override is None:
            # Includes group chat and the desktop assistant. The recovery loop
            # passes an explicit DB, so it does not preheat an idle installation.
            self._warm_search_model()
        target = db_override if db_override is not None else self.active_db
        return RetrievalAndMemoryService(
            target,
            self.bge_holder,
            self.uie_holder,
            public_learning=getattr(self,"learn",None) if target is self.main_db else None,
            memory_index=getattr(self, "memory_index", None),
            telemetry=getattr(self, "retrieval_telemetry", None),
            enrichment_worker=getattr(self, "enrichment_worker", None),
        )

    def close(self) -> None:
        if getattr(self, "workflows", None) is not None:
            self.workflows.shutdown()
        self._stop_recovery_scheduler()
        if hasattr(self, "enrichment_worker"):
            self.enrichment_worker.stop(timeout=1.0)
        if hasattr(self, "memory_sync"):
            self.memory_sync.stop()
        self.device_link.close()
        self.mobile_chat.cleanup(closing=True)
        self.study_chat.shutdown()
        self.curator.clear()
        try:
            self.group_chat.shutdown()
        except Exception:
            pass
        try:
            self.experience.shutdown()
        except Exception:
            pass
        try:
            if hasattr(self, "learn") and self.learn is not None:
                self.learn.close()
        except Exception:
            pass
        self.shutdown_event.set()
        with self._prime_lock:
            if self._prime_thread is not None:
                self._prime_thread.join(timeout=2.0)
        if self.voice is not None:
            try:
                self.voice.stop()
            except Exception:
                pass
        if getattr(self, "_desktop_assistant", None) is not None:
            try:
                self._desktop_assistant.close()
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
            if self._demo_db is not None:
                self.memory_index.invalidate_db(self._demo_db)
        with self._model_start_lock:
            self.main_db.close()
        if self._demo_db is not None:
            self._demo_db.close()

    def _build_memory_graph(self, space_filter: str, q_str: str, *, known: str = "", linked: bool = False,
                            light: bool = False, db=None) -> Dict[str, Any]:
        from functools import lru_cache
        from .semantic import is_noise_tag
        from .memory_fusion_math import suggest_fusions

        db = self.active_db if db is None else db
        sp_key = space_filter or "all"
        q_clean = (q_str or "").strip().lower()

        # Generation-keyed cache for base graph (nodes, inverted-index edges, fusion suggestions).
        state_tok = db.index_state_token(sp_key if sp_key != "all" else "personal")
        cache_sig: Optional[tuple] = None
        if light:
            stamp = db.graph_state()
            if not stamp[-1] and stamp[-3] is None:
                cache_sig = stamp
        elif not state_tok["in_transaction"] and not state_tok["total_changes_mismatch"]:
            # Read all four counters from the same lock-protected DB snapshot.
            # total_changes covers every space, including raw updates and delivery changes.
            cache_sig = (state_tok["db_generation"], state_tok["space_generation"],
                         state_tok["data_version"], state_tok["total_changes"])

        if cache_sig is not None:
            # A scheduled replacement may take effect without a SQLite write.
            cache_sig = (*cache_sig, view_exclusions(db, sp_key))
        cache_key = (state_tok["db_instance_id"] + (":linked" if linked else "") + (":stars" if light else ""), sp_key)
        base_graph: Optional[Dict[str, Any]] = None
        if cache_sig is not None:
            with self._graph_cache_lock:
                hit = self._graph_cache.get(cache_key)
                if hit is not None and hit[0] == cache_sig:
                    base_graph = hit[1]
                    # Refresh recency without rescanning other spaces.
                    self._graph_cache[cache_key] = self._graph_cache.pop(cache_key)
                elif hit is not None:
                    self._graph_cache.pop(cache_key)

        if base_graph is None:
            # list_memories returns fresh row dictionaries. Enrich them in place
            # instead of keeping a second full array of copied dictionaries.
            spaces = db.list_spaces()
            if linked:
                spaces = [s for s in spaces if not s.get("excluded")]
            available = {s["space_id"] for s in spaces if not s.get("excluded")}
            fetch_options = {"include_deliveries": False} if linked or light else {}
            base_nodes = [m for m in db.list_memories(space_id=sp_key, include_superseded=False,
                                                       include_vectors=False, **fetch_options)
                          if m["space_id"] in available and (not linked or shareable(m))]
            tag_sets: List[set] = []
            hays: List[str] = []
            for m in base_nodes:
                m.pop("_vector", None)
                fus = m.get("fusion") or {}
                cur = m.get("curation") if isinstance(m.get("curation"), dict) else {}
                clean_tags = {
                    str(t).strip() for t in [*(m.get("keywords") or []), *(m.get("entities") or [])]
                    if isinstance(t, str) and t.strip() and not is_noise_tag(t)
                }
                tag_sets.append(clean_tags)
                hays.append(
                    f"{m['summary']} {m['verbatim_quote']} {' '.join(sorted(clean_tags))} {m.get('category', '')} {fus.get('topic', '')} {cur.get('topic', '')}".lower()
                )
                m.update({
                    "is_fused": bool(m.get("is_fused") or (isinstance(fus, dict) and fus.get("source_ids")) or m.get("kind") == "fused"),
                    "match_score": 0.0,
                    "match_clues": [],
                })

            node_spaces = {n["memory_id"]: n["space_id"] for n in base_nodes}
            used_sources = set()
            edges = []
            edge_keys = set()
            for n in base_nodes:
                fus = n.get("fusion")
                if isinstance(fus, dict) and fus.get("source_ids"):
                    for src_id in fus["source_ids"]:
                        used_sources.add(src_id)
                        if node_spaces.get(src_id) == n["space_id"]:
                            key = f"fusion:{src_id}->{n['memory_id']}"
                            edge_keys.add(key)
                            edges.append({"id": key, "source": src_id, "target": n["memory_id"], "kind": "fusion", "weight": 1.0, "shared_terms": list(fus.get("shared_clues") or [])})

            # A frequent tag may occur in every row. Keep one posting per tag
            # occurrence, never a dict/list per possible pair (1.25B at 50k).
            tag_to_idxs: Dict[str, List[int]] = {}
            space_to_idxs: Dict[str, List[int]] = {}
            for idx, tset in enumerate(tag_sets):
                for tag in sorted(tset):
                    tag_to_idxs.setdefault(tag, []).append(idx)
                space_to_idxs.setdefault(base_nodes[idx]["space_id"], []).append(idx)

            # Cache at most ~8 MiB of dense bitmaps during construction. A tag
            # that appears only once never needs a bitmap, even on sparse graphs.
            bitmap_slots = max(1, min(2048, (8 << 20) // (len(base_nodes) // 7 + 64)))

            @lru_cache(maxsize=bitmap_slots)
            def bitmap(key: str, space: bool = False) -> int:
                ids = (space_to_idxs if space else tag_to_idxs)[key]
                buf = bytearray(ids[-1] // 8 + 1)
                for i in ids:
                    buf[i >> 3] |= 1 << (i & 7)
                return int.from_bytes(buf, "little")

            def neighbors(i: int, needed: int, anchor: Optional[str] = None) -> int:
                """Later nodes sharing at least needed tags with i, optionally including anchor."""
                if anchor is not None:
                    needed -= 1
                    if not needed:
                        return bitmap(anchor) & (-1 << (i + 1))
                others = [t for t in tag_sets[i] if t != anchor and tag_to_idxs[t][-1] > i]
                if len(others) < needed:
                    return 0
                later = -1 << (i + 1)
                if anchor is not None:
                    later &= bitmap(anchor)
                # hits[k] tracks nodes matching >= k tags encountered so far.
                # Updating downwards prevents a tag from counting twice.
                hits = [later] + [0] * needed
                for pos, t in enumerate(others, 1):
                    bits = bitmap(t)
                    for k in range(min(needed, pos), 0, -1):
                        hits[k] |= hits[k - 1] & bits
                return hits[needed]

            # Weight and the five-clue tiebreak form exactly five ranks. Stream
            # ranks descending, respecting the original greedy degree and edge
            # limits. Rejected pairs cannot become eligible at a lower rank.
            max_sem_edges = min(360, max(120, len(base_nodes) * 2))
            degrees = bytearray(len(base_nodes))
            selected: set = set()
            saturated = 0
            for rank in range(5, 0, -1):
                if len(selected) >= max_sem_edges:
                    break
                for tag, idxs in tag_to_idxs.items():
                    if len(selected) >= max_sem_edges:
                        break
                    if len(idxs) < 2:
                        continue
                    for ia in idxs:
                        if ia == idxs[-1] or len(selected) >= max_sem_edges:
                            break
                        if degrees[ia] >= 3 or len(tag_sets[ia]) < rank:
                            continue
                        mask = neighbors(ia, rank, tag) & ~saturated
                        if mask and len(space_to_idxs) > 1:
                            mask &= bitmap(base_nodes[ia]["space_id"], True)
                        while mask and degrees[ia] < 3 and len(selected) < max_sem_edges:
                            bit = mask & -mask
                            mask ^= bit
                            ib = bit.bit_length() - 1
                            if (ia, ib) in selected:
                                continue
                            a, b = base_nodes[ia], base_nodes[ib]
                            aid, bid = a["memory_id"], b["memory_id"]
                            if f"fusion:{aid}->{bid}" in edge_keys or f"fusion:{bid}->{aid}" in edge_keys:
                                continue
                            shared = sorted(tag_sets[ia] & tag_sets[ib])
                            cross = a.get("source_agent") != b.get("source_agent")
                            edges.append({
                                "id": f"sem:{aid}-{bid}", "source": aid, "target": bid,
                                "kind": "cross_agent" if cross and len(shared) >= 2 else "semantic",
                                "weight": round(min(0.95, 0.36 + len(shared) * 0.22), 3),
                                "shared_terms": shared[:5],
                            })
                            selected.add((ia, ib))
                            for idx in (ia, ib):
                                degrees[idx] += 1
                                if degrees[idx] == 3:
                                    saturated |= 1 << idx

            # A shared tag is a navigation edge, not evidence of equivalence.
            # A new suggestion cannot attach to an already reviewed summary.
            disputed = set()
            for sid in space_to_idxs:
                disputed.update(db.get_space_unresolved_conflict_map(sid))
            unavailable = used_sources | disputed
            unavailable.update(n["memory_id"] for n in base_nodes if n.get("valid_to"))
            suggestions = suggest_fusions(base_nodes, conflict_ids=unavailable, limit=6, now=now_iso())
            for node in base_nodes:
                if node["memory_id"] in disputed:
                    node["has_unresolved_conflict"] = True
                if light and not node["is_fused"]:
                    # Search and fusion assessment used the complete original
                    # above. Fetch a quote and the latest local audit only for
                    # the open inspector, pinned to the exact committed row.
                    node["revision"] = mirror_revision(node)
                    node["detail_deferred"] = True
                    if node.get("summary"):
                        node["verbatim_quote"] = ""
                    node["previous_version"] = None
                    node.pop("curation", None)
            bitmap.cache_clear()

            base_graph = {
                "nodes": base_nodes,
                "tag_sets": tag_sets,
                "hays": hays,
                "edges": edges,
                "suggestions": suggestions,
                "spaces": spaces,
                "stats": {
                    "memory_count": len(base_nodes),
                    "fused_count": sum(1 for n in base_nodes if n["is_fused"]),
                    "edge_count": len(edges),
                    "fusion_edge_count": sum(1 for e in edges if e["kind"] == "fusion"),
                    "suggestion_count": len(suggestions),
                },
            }
            # A full-library graph plus many filtered copies can otherwise
            # retain the same tens of thousands of large records eight times.
            weight = (len(base_nodes) + sum(map(len, hays)) // 2048 +
                      sum(len(n.get("deliveries") or ()) for n in base_nodes) // 2)
            cache_budget = 60_000
            if cache_sig is not None and weight <= cache_budget:
                # Per-snapshot opaque identity. Never reuse across spaces, DB switches,
                # invalidation, eviction or process restarts, even for identical counts.
                base_graph["stats"]["revision"] = secrets.token_hex(12)
                base_graph["_cache_weight"] = weight
                with self._graph_cache_lock:
                    self._graph_cache.pop(cache_key, None)
                    total = weight + sum(graph["_cache_weight"] for _, graph in self._graph_cache.values())
                    while len(self._graph_cache) >= 8 or total > cache_budget:
                        _, oldest = self._graph_cache.pop(next(iter(self._graph_cache)))
                        total -= oldest["_cache_weight"]
                    self._graph_cache[cache_key] = (cache_sig, base_graph)

        # Older clients always receive the full graph. A known snapshot only needs
        # new search matches; no node copies, reserialization of edges or graph layout.
        compact = bool(known and known == base_graph["stats"].get("revision"))
        if not q_clean:
            if compact:
                return {"revision": known, "matches": []}
            return {
                "nodes": base_graph["nodes"],
                "edges": base_graph["edges"],
                "suggestions": base_graph["suggestions"],
                "spaces": base_graph["spaces"],
                "stats": base_graph["stats"],
            }

        q_stripped = q_str.strip()
        scored_nodes = []
        for n, hay, clean_tags in zip(base_graph["nodes"], base_graph["hays"], base_graph["tag_sets"]):
            match_score = 0.0
            match_clues: List[str] = []
            if q_clean in hay:
                match_score = 0.92
                match_clues = [q_stripped]
            else:
                hits = [t for t in clean_tags if q_clean in t.lower() or t.lower() in q_clean]
                if hits:
                    match_score = min(0.85, 0.4 + 0.2 * len(hits))
                    match_clues = sorted(hits)[:6]
            if compact and not match_score:
                continue
            scored_nodes.append({
                **({"memory_id": n["memory_id"]} if compact else n),
                "match_score": round(match_score, 4),
                "match_clues": match_clues[:8],
            })
        if compact:
            return {"revision": known, "matches": scored_nodes}
        return {
            "nodes": scored_nodes,
            "edges": base_graph["edges"],
            "suggestions": base_graph["suggestions"],
            "spaces": base_graph["spaces"],
            "stats": base_graph["stats"],
        }

    def _fuse_memories(self, body: Dict[str, Any], *, preview=False) -> Any:
        from .fusion_store import fuse
        return fuse(self.active_db, self.bge_holder, body, preview=preview)

    def handle_request(
        self,
        method: str,
        path: str,
        query: Dict[str, Any],
        body: Dict[str, Any],
        *,
        url_encoded: bool = False,
        mobile_peer=None,
    ) -> Any:
        if method == "POST" and path == "/api/device-link/role" and hasattr(self, "_role_lock"):
            with self._role_lock:
                if self._role_writes or self._role_changing:
                    return 409, {"error": "记忆正在保存或设备正在切换，请稍后重试。"}
                self._role_changing = True
                self._role_ready = False
                self._role_epoch = object()
            if hasattr(self, "main_db"):
                with self.main_db._lock:
                    self.main_db._review_undo = None
                    self.main_db._comparison_epoch = getattr(self.main_db, "_comparison_epoch", 0) + 1
            try:
                return self._route_request(method, path, query, body, url_encoded=url_encoded,
                                           mobile_peer=mobile_peer)
            finally:
                with self._role_lock:
                    self._role_changing = False

        guarded = (path in ("/api/spaces", "/api/local/memory-review", "/api/local/conflict-review")
                   or path.startswith(("/api/memories", "/api/agent/")))
        if not guarded or not hasattr(self, "_role_lock"):
            return self._route_request(method, path, query, body, url_encoded=url_encoded, mobile_peer=mobile_peer)
        # Reads already in flight may finish after a peer change. Discard
        # them. Do not allow a host switch to split a write and its journal.
        writing = method != "GET" and path not in ("/api/memories/batch", "/api/memories/fuse/preview",
                    "/api/agent/retrieve", "/api/agent/fragment", "/api/local/memory-review")
        refused = (409, {"error": "设备的记忆范围已变化，请重新加载。", "code": "scope_changed"})
        with self._role_lock:
            if self._role_changing or not self._role_ready:
                return refused
            epoch = self._role_epoch
            if writing:
                self._role_writes += 1
        try:
            # Batch details and linked reads must not cross exclusion,
            # deletion or private-mode changes. Delivery log inserts are
            # harmless. The star map already has its own retryable fence.
            linked_read = (not writing and query.get("_linked_memory") == ["1"]
                           and (path == "/api/spaces" or path.startswith("/api/memories"))
                           and path != "/api/memories/graph")
            db = self.main_db if linked_read else (
                self.active_db if path == "/api/memories/batch" else None)
            token = db.graph_state() if db is not None else None
            if token and token[-1]:
                return refused
            result = self._route_request(method, path, query, body, url_encoded=url_encoded,
                                         mobile_peer=mobile_peer)
            if epoch is not self._role_epoch:
                return refused
            if token and result[0] < 400 and (self.active_db is not db or db.graph_state() != token):
                return refused
            return result
        finally:
            if writing:
                with self._role_lock:
                    self._role_writes -= 1

    def _failover_blocked(self) -> bool:
        return (self._role_changing or not self._role_ready or self.memory_sync.failover_blocked())

    def _route_request(
        self,
        method: str,
        path: str,
        query: Dict[str, Any],
        body: Dict[str, Any],
        *,
        url_encoded: bool = False,
        mobile_peer=None,
    ) -> Any:
        if (method == "POST" and path == "/api/memories"
                and ("_mirror_operation" in body or "_mirror_cancel" in body)):
            if not mobile_peer or query.get("_linked_memory") != ["1"]:
                return 403, {"error": "memory_scope_missing"}
            from .mirror_receipts import apply_manual
            return apply_manual(self, mobile_peer, body)
        if path == "/api/local/conflict-review":
            if method != "POST":
                return 405, {"error": "请求方式不支持。"}
            if (mobile_peer is not None or query or
                    (hasattr(self, "device_link") and self.device_link.is_client_mode())):
                return 403, {"error": "请在主电脑本机核对。"}
            from .memory_conflict_review import handle
            db = self.main_db
            with db._lock:
                if db.get_settings().get("active_db_mode", "main") != "main":
                    return 403, {"error": "请切回主记忆库后核对。"}
                return handle(db, body)
        if path == "/api/local/memory-review":
            # Desktop read-only view. Never proxy a search or publish it to a
            # peer, and never imply the local mirror is live host data.
            if mobile_peer is not None or "_linked_memory" in query:
                return 403, {"error": "请在桌面端本机回看。"}
            if method != "POST":
                return 405, {"error": "请求方式不支持。"}
            from .memory_review import review_memories
            deadline = time.perf_counter() + 4
            try:
                db = self._resolve_active_db_with_deadline(deadline)
                code, result = review_memories(db, getattr(self, "memory_index", None), body)
                if db is not self._resolve_active_db_with_deadline(deadline):
                    return 409, {"error": "记忆库已切换，请刷新后重试。"}
            except LockBudgetExceeded:
                return 503, {"error": "记忆库正忙，请稍后再试。"}
            if code == 200:
                result["local_mirror"] = bool(db is self.main_db and hasattr(self, "device_link")
                                              and self.device_link.is_client_mode())
            return code, result
        if path == "/api/workflows" or path.startswith("/api/workflows/"):
            if mobile_peer is not None or query:
                return 403, {"error": "工作流仅限本机桌面端访问。"}
            if self.workflows is None:
                return 503, {"error": "工作流库暂时不可用，请检查数据目录。"}
            return self.workflows.handle(method, path, body)
        if path.startswith("/api/desktop-assistant/"):
            if mobile_peer is not None:
                return 403, {"error": "仅限桌面端"}
            return self._handle_local_request(method, path, query, body, url_encoded=url_encoded)
        if path.startswith("/api/study/"):
            if mobile_peer is not None and not path.startswith("/api/study/turns/"):
                return 403, {"error": "仅限桌面端"}
            return self.study_chat.handle(method, path, body, query, peer=mobile_peer)
        if path.startswith("/api/mobile/v1/groups/"):
            return self.mobile_chat.handle(method, path, body, mobile_peer)
        if path.startswith("/api/device-link/"):
            action = path[len("/api/device-link/"):]
            if action == "role" and method == "POST" and hasattr(self, "_role_lock"):
                try:
                    code, resp = self.device_link.handle(method, action, body)
                finally:
                    # Outside DeviceLink.lock, even if a restart failed after
                    # the new config was persisted. A failure stays closed.
                    self.memory_sync.on_role_changed()
                    self._role_ready = True
                if code == 200 and isinstance(resp, dict) and "mirror_sync" in resp:
                    resp["mirror_sync"] = self.memory_sync.status()
            else:
                code, resp = self.device_link.handle(method, action, body)
            if action == "role" and code == 200 and hasattr(self, "_auto_load_models"):
                if not self.device_link.is_client_mode():
                    if hasattr(self, "memory_sync"):
                        self.memory_sync.stop()
                    self._ensure_local_models_loaded()
                    self._start_index_prime()
                elif self._auto_load_models and os.environ.get("EDCA_DISABLE_MIRROR_SYNC") != "1":
                    if hasattr(self, "memory_sync"):
                        self.memory_sync.start()
                        self.memory_sync.trigger_soon(1.0)
            return (code, resp)
        is_client = hasattr(self, "device_link") and self.device_link.is_client_mode()
        demo_local = (is_client and (path == "/api/spaces" or path.startswith("/api/memories")
                      or path.startswith("/api/agent/")) and self.main_db.get_settings().get("active_db_mode") == "demo")
        if is_client and not demo_local:
            proxied = self._proxy_client_mode_request(method, path, query, body)
            if proxied is not None:
                return proxied
            if ((path == "/api/spaces" or path.startswith(("/api/memories", "/api/agent/")))
                    and getattr(self.main_db, "failover_blocked", lambda: False)()):
                return 403, {"ok": False, "error": "offline_memory_unavailable",
                             "hint": "主电脑的可见范围已变化，请连接主电脑重新同步。"}
            if method == "POST" and path in ("/api/memories/fuse", "/api/memories/fuse/preview"):
                return 503, {"error": "请连接主电脑核对来源后再融合，原始记忆未改动。",
                             "code": "fusion_requires_host"}
        result = self._handle_local_request(method, path, query, body, url_encoded=url_encoded)
        if is_client and not demo_local and hasattr(self, "memory_sync"):
            self._record_client_failover_mutation(method, path, body, result)
        return result

    def _handle_local_request(
        self,
        method: str,
        path: str,
        query: Dict[str, Any],
        body: Dict[str, Any],
        *,
        url_encoded: bool = False,
    ) -> Any:
        if getattr(self, "_defer_models", False):
            write = method == "POST" and (
                path in ("/api/agent/ingest", "/api/memories", "/api/memories/fuse",
                         "/api/connections/history/import", "/api/connections/history/import-all")
                or path.startswith("/api/memories/") and path.endswith("/revise")
            )
            read = (method == "POST" and path in ("/api/agent/retrieve", "/api/agent/verify-injection",
                    "/api/agent/handshake", "/api/learn/retrieve", "/api/curation/prepare",
                    "/api/curation/save", "/api/recuration/jobs", "/api/experience/run")) or (
                method == "PATCH" and path.startswith("/api/memories/") and path.endswith("/metadata")
                and bool(body.get("summary"))) or (
                method == "GET" and path == "/api/memories" and bool(query.get("q", [""])[0].strip()))
            if write and "unloaded" in (self.bge_holder.status, self.uie_holder.status):
                self._ensure_local_models_loaded()
            elif read:
                self._warm_search_model()
        if method == "POST" and path == "/api/models/warmup":
            self._ensure_local_models_loaded()
            return 200, {"bge": self.bge_holder.info(), "uie": self.uie_holder.info()}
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
            enr_stats = self.enrichment_worker.stats() if hasattr(self, "enrichment_worker") else None
            enr_queue = self.main_db.get_enrichment_task_stats() if hasattr(self.main_db, "get_enrichment_task_stats") else None
            mirror_st = self.memory_sync.status() if hasattr(self, "memory_sync") else None
            return (200, {"ok": True, "version": "0.9.1", "mobile_control_version": 2, "started_at": self.started_at,
                          "setup_ms": getattr(self, "setup_ms", None),
                          "model_mode": "on_demand" if getattr(self, "_defer_models", False) and not st.get("preload_local_models") else "preload",
                          "device_role": "client" if is_client else "host", "remote_target_host": self.device_link.role_config.get("target_host", "") if hasattr(self, "device_link") else "", "mirror_sync": mirror_st, "active_db_mode": st.get("active_db_mode", "main"), "is_paused": st.get("is_paused", False), "private_mode": st.get("private_mode", False), "paused_until": st.get("paused_until"), "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "memory_index": idx_stats, "retrieval_stats": ret_stats, "enrichment_stats": enr_stats, "enrichment_queue": enr_queue, "migration_backup_path": self.main_db.last_migration_backup_path, "paths": {"data_dir": str(self.paths.root_data_dir), "main_db": str(self.paths.main_db_path), "models_dir": str(self.paths.models_dir)}})

        if method == "POST" and path == "/api/demo/enter":
            if len(self.demo_db.list_memories()) == 0:
                seed_isolated_demo_db(self.demo_db)
            self.main_db.update_settings({"active_db_mode": "demo", "onboarding_completed": True})
            return (200, {"mode": "demo", "memories": len(self.demo_db.list_memories())})

        if method == "POST" and path == "/api/demo/clear":
            if self._demo_db is not None:
                if hasattr(self, "memory_index"):
                    self.memory_index.invalidate_db(self._demo_db)
                self._demo_db.close()
                self._demo_db = None
            if self.paths.demo_db_path.exists():
                self.paths.demo_db_path.unlink()
            self.main_db.update_settings({"active_db_mode": "main"})
            return (200, {"cleared": True, "mode": "main"})

        linked = query.get("_linked_memory") == ["1"]
        if linked and (path == "/api/spaces" or path.startswith("/api/memories")):
            cfg = self.main_db.get_settings()
            if cfg.get("private_mode") or cfg.get("active_db_mode") == "demo":
                return 403, {"error": "blocked_private_mode" if cfg.get("private_mode") else "demo_isolated"}
            if method == "POST" and path == "/api/memories":
                if not any(s["space_id"] == body.get("space_id", "personal") and not s.get("excluded")
                           for s in self.main_db.list_spaces()):
                    return 403, {"error": "space_excluded"}
            if path == "/api/memories/conflicts":
                return 403, {"error": "local_review_required"}
            if method in ("POST", "PATCH", "DELETE") and path.startswith("/api/memories/") and (
                    method != "POST" or path.endswith("/pin")):
                db = self.active_db
                candidate = db.get_memory(path.split("/")[3], include_vectors=False)
                if (not candidate or not shareable(candidate) or not any(
                        s["space_id"] == candidate["space_id"] and not s.get("excluded") for s in db.list_spaces())):
                    return 404, {"error": "memory_not_found"}
        if method == "GET" and path == "/api/spaces":
            spaces = self.active_db.list_spaces()
            if linked:
                spaces = [s if not s.get("excluded") else {"space_id": s["space_id"], "excluded": True}
                          for s in spaces]
            return (200, {"spaces": spaces})
        if method == "POST" and path == "/api/spaces":
            return (201, {"space": self.active_db.create_space(body.get("name", "未命名项目"), body.get("kind", "project"), body.get("description", ""), body.get("space_id"))})

        if method == "GET" and path == "/api/memories/graph":
            db = self.active_db
            light = query.get("view") == ["stars"]
            for _ in range(2):
                start = db.graph_state()
                if start[-1]:
                    break
                graph = self._build_memory_graph(query.get("space", ["all"])[0],
                    query.get("q", [""])[0].strip(), known=query.get("known", [""])[0],
                    linked=linked, light=light, db=db)
                if self.active_db is not db:
                    break
                if linked and self.main_db.get_settings().get("private_mode"):
                    return 403, {"error": "blocked_private_mode"}
                end = db.graph_state()
                if start == end:
                    return 200, graph
                if start[-2] != end[-2]:
                    break
            return 409, {"error": "记忆范围已变化，请刷新。", "code": "scope_changed"}

        if method == "POST" and path in ("/api/memories/fuse", "/api/memories/fuse/preview"):
            return self._fuse_memories(body, preview=path.endswith("/preview"))

        if method == "GET" and path == "/api/memories/manifest":
            space = query.get("space", ["all"])[0]
            tab = query.get("tab", ["all"])[0]
            agent = query.get("agent", ["all"])[0]
            mirror = (query.get("mirror") == ["1"] and space == tab == agent == "all")
            try:
                db = self.active_db
                manifest = db.list_memory_manifest_filtered(space_id=space, tab=tab, source_agent=agent,
                                                            include_superseded=mirror)
            except RuntimeError as exc:
                if str(exc) not in ("manifest_uncommitted", "manifest_changed"):
                    raise
                return 409, {"error": "manifest_changed", "retryable": True}
            if self.active_db is not db or (linked and self.main_db.get_settings().get("private_mode")):
                return 403, {"error": "blocked_private_mode"}
            return (200, {"items": manifest, "total": len(manifest), "mirror": mirror,
                          **({"mirror_host_id": self.mirror_host_id} if mirror and hasattr(self, "mirror_host_id") else {})})

        if method == "POST" and path == "/api/memories/batch":
            raw_ids = body.get("ids") if isinstance(body, dict) else None
            if not isinstance(raw_ids, list):
                return (400, {"error": "ids must be a list"})
            ids = [str(x).strip() for x in raw_ids if isinstance(x, str) and x.strip()][:100]
            db = self.active_db
            with db._lock:
                visible = {s["space_id"] for s in db.list_spaces() if not s.get("excluded")}
                mask = view_exclusions(db) if linked else ()
                found = [m for m in db.get_memories_by_ids(ids, include_vectors=False, include_deliveries=not linked)
                         if m["space_id"] in visible and (not linked or
                            (m["memory_id"] not in mask and shareable(m)))]
            for m in found:
                m.pop("_vector", None)
                m["revision"] = mirror_revision(m)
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
                    **({"hint": res["hint"]} if res.get("hint") else {}),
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
                item_by_id = {it["memory_id"]: it for it in res["items"]}
                mems = t_db.get_memories_by_ids([it["memory_id"] for it in res["items"]], include_vectors=False)
                if linked:
                    mems = [m for m in mems if shareable(m)]
                for m in mems:
                    m.pop("_vector", None)
                    if linked:
                        m.pop("deliveries", None)
                    m["revision"] = mirror_revision(m)
                    it = item_by_id.get(m["memory_id"])
                    if it:
                        m["search_clues"], m["raw_score"] = it["match_clues"], it["raw_score"]
                return (200, {"memories": mems, **meta_out})
            db = self.active_db
            with db._lock:
                mems = db.list_memories(space_id=space, tab=tab, source_agent=agent,
                                        include_vectors=False, include_deliveries=not linked)
                if linked:
                    visible = {s["space_id"] for s in db.list_spaces() if not s.get("excluded")}
                    mems = [m for m in mems if m["space_id"] in visible and shareable(m)]
            for m in mems:
                m.pop("_vector", None)
                m["revision"] = mirror_revision(m)
            return (200, {"memories": mems, "retrieval_mode": self.bge_holder.info()["retrieval_mode"]})

        if method == "POST" and path == "/api/memories":
            if body.get("kind") == "fused":
                return 400, {"error": "fusion_preview_required"}
            raw_kw = body.get("keywords")
            clean_kw = sanitize_semantic_tags(raw_kw, max_count=8, drop_noise=False) if isinstance(raw_kw, list) else []
            raw_ent = body.get("entities")
            clean_ent = sanitize_semantic_tags(raw_ent, max_count=16, drop_noise=False) if isinstance(raw_ent, list) else []
            summary = body.get("summary") or body.get("text", "")[:120]
            quote = body.get("text") or body.get("verbatim_quote", "")
            if not isinstance(summary, str) or not summary.strip() or not isinstance(quote, str):
                return 400, {"error": "记忆内容不能为空。"}
            db = self.active_db
            vector, model = _manual_vector(self, quote or summary)
            m = db.create_memory(
                body.get("space_id", "personal"),
                summary, quote,
                "manual", "user", body.get("kind", "fact"),
                vector=vector, vector_model=model,
                keywords=clean_kw,
                pinned=bool(body.get("pinned", False)),
                category=str(body.get("category") or ""),
                importance=float(body["importance"]) if body.get("importance") is not None else None,
                confidence=float(body["confidence"]) if body.get("confidence") is not None else None,
                entities=clean_ent,
                curation_status=str(body.get("curation_status") or "user_confirmed"),
            )
            if not m:
                return 409, {"error": "space_or_source_unavailable"}
            m.pop("_vector", None)
            if linked:
                m.pop("deliveries", None)
            m["revision"] = mirror_revision(m)
            return (201, {"memory": m})

        if method == "PATCH" and path.startswith("/api/memories/") and path.endswith("/metadata"):
            mid = path.split("/")[3]
            old = self.active_db.get_memory(mid)
            if not old:
                return (404, {"error": "memory_not_found"})
            if old.get("kind") == "fused":
                return 409, {"error": "融合摘要需要重新核对来源，请在融合工坊操作。"}
            new_sum = body.get("summary")
            new_vec, new_vmodel = None, None
            if isinstance(new_sum, str) and new_sum.strip() and new_sum.strip() != old["summary"]:
                new_vec, new_vmodel = _manual_vector(self, new_sum.strip())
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
                if linked:
                    m.pop("deliveries", None)
                m["revision"] = mirror_revision(m)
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
            if body.get("effective_at") is not None and safe_parse_dt(body.get("effective_at")) is None:
                return 400, {"error": "生效时间无效，请检查日期、时区和时间。"}
            db = self.active_db
            original = db.get_memory(path.split("/")[3], include_vectors=False)
            if not original:
                return 404, {"error": "memory_not_found"}
            if original.get("kind") == "fused":
                return 409, {"error": "融合摘要需重新核对来源，不能改写为原始记忆。"}
            summary, quote = body.get("summary"), body.get("verbatim_quote")
            if (not isinstance(summary, str) or not summary.strip() or
                    (quote is not None and (not isinstance(quote, str) or not quote.strip()))):
                return 400, {"error": "修正内容不能为空。"}
            revision = mirror_revision(original)
            if body.get("expected_revision", revision) != revision:
                return 409, {"error": "记录已变化，请重新核对后修正。"}
            vector, model = _manual_vector(self, quote or summary)
            m = db.revise_memory(
                path.split("/")[3], summary, quote, body.get("effective_at"),
                source_message_id=body.get("source_message_id"), expected_revision=revision,
                vector=vector, vector_model=model,
            )
            if m is None:
                return 409, {"error": "记录或来源已变化，请重新核对后修正。"}
            if m:
                m.pop("_vector", None)
                if linked:
                    m.pop("deliveries", None)
                m["revision"] = mirror_revision(m)
            return (200 if m else 404, {"memory": m})

        if method == "POST" and path.startswith("/api/memories/") and path.endswith("/pin"):
            confirm, pin = body.get("confirm", False), body.get("pinned")
            if type(confirm) is not bool or (pin is not None and type(pin) is not bool) or (not confirm and pin is None):
                return 400, {"error": "请选择固定或确认内容。"}
            m = self.active_db.confirm_or_pin_memory(
                path.split("/")[3], pinned=pin, confirm=confirm, expected_revision=body.get("expected_revision"))
            if not m and (confirm or "expected_revision" in body):
                return 409, {"error": "记录或关联已变化，请重新核对。"}
            if m:
                m.pop("_vector", None)
                if linked:
                    m.pop("deliveries", None)
                m["revision"] = mirror_revision(m)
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
            from .recall_rules import checked_as_of, checked_focus
            try:
                as_of = checked_as_of(body["as_of"]) if body.get("as_of") is not None else None
                if "focus_tags" in body:
                    if body["focus_tags"] is None:
                        raise ValueError("范围标签不可为空")
                    checked_focus(body["focus_tags"])
            except ValueError as e:
                return 400, {"error": str(e), "status": "invalid_search_scope"}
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
                as_of,
                focus_tags=body.get("focus_tags"),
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
            ref = body.get("public_reference")
            if ref:
                from learn.recall import still_current
                if v_db is not self.main_db or not still_current(self.learn, str(body.get("query") or ""), ref):
                    return (200, {"ok": False, "status": "external_reference_changed"})
            return (200, v_db.verify_injection_before_return(
                verified_public_only=bool(ref and not mem_sigs and not dlv_items),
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
                defer_enrichment=bool(body.get("defer_enrichment", False)),
            )
            if res_ing.get("retryable") or res_ing.get("enrichment_deferred"):
                self._recovery_wake.set()
            return (200, res_ing)

        if method == "GET" and path == "/api/settings":
            return (200, {"settings": self.main_db.get_settings(), "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "setup_ms": self.setup_ms})
        if method == "PATCH" and path == "/api/settings":
            if any(key.startswith("desktop_assistant_") for key in body):
                return 400, {"error": "请通过本机桌面助手设置修改。"}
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
            if body.get("preload_local_models") is True:
                self._ensure_local_models_loaded()
            return (200, {"settings": st, "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "autostart": autostart_res})
        if method == "POST" and path == "/api/pause":
            return (200, {"settings": self.main_db.set_pause(body.get("mode", "resume"))})
        if method == "GET" and path == "/api/export":
            return (200, self.active_db.export_snapshot(include_messages=True))
        if method == "POST" and path == "/api/system/shutdown":
            self.shutdown_event.set()
            return (200, {"shutting_down": True})

        # Desktop Longlong (桌面龙龙) API — strictly gated, OFF by default
        if path.startswith("/api/desktop-assistant/"):
            da = self._ensure_desktop_assistant()
            if method == "GET" and path == "/api/desktop-assistant/status":
                if query.get("view") == ["panel"]:
                    return (200, da.panel_status())
                return (200, da.get_status(remote=False))
            if method == "PATCH" and path == "/api/desktop-assistant/config":
                res = da.update_config(body if isinstance(body, dict) else {})
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/show":
                res = da.show_overlay()
                return (200 if res.get("ok") else 409, res)
            if method == "GET" and path == "/api/desktop-assistant/targets":
                return (200, {"targets": da.list_targets()})
            if method == "GET" and path == "/api/desktop-assistant/snapshot":
                return (200, da.get_local_ui_snapshot())
            if method == "POST" and path == "/api/desktop-assistant/tool":
                tname = str(body.get("name") or "")
                targs = body.get("arguments") or {}
                if not isinstance(targs, dict):
                    return (400, {"ok": False, "error": "invalid_arguments"})
                res = da.call_tool(tname, targs, remote=False)
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/remote-tool":
                tname = str(body.get("name") or "")
                targs = body.get("arguments") or {}
                if not isinstance(targs, dict):
                    return (400, {"ok": False, "error": "invalid_arguments"})
                res = da.call_tool(tname, targs, remote=True)
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/confirm":
                # The native confirmation button is the only authority for keyboard input.
                return (403, {"error": "local_overlay_confirmation_required"})
            if method == "POST" and path == "/api/desktop-assistant/reject":
                res = da.reject_proposal(str(body.get("request_id") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/stop":
                return (200, {"ok": True, **da.stop_session(reason=str(body.get("reason") or "api_stop"))})
            if method == "POST" and path == "/api/desktop-assistant/space":
                return (200, da.switch_space(str(body.get("space_id") or "personal")))
            if method == "POST" and path == "/api/desktop-assistant/chat":
                res = da.send_chat(str(body.get("text") or ""), use_codex=bool(body.get("use_codex", False)))
                return (200 if res.get("ok") else 400, res)
            # Skydive trimmed SayHand Rust voice-control endpoints (localhost only)
            if method == "GET" and path == "/api/desktop-assistant/skydive/status":
                return (200, da.get_skydive_status())
            if method == "GET" and path == "/api/desktop-assistant/skydive/live":
                return (200, da.get_skydive_live())
            if method == "POST" and path == "/api/desktop-assistant/skydive/preview-command":
                res = da.preview_command(body.get("text"))
                return (200 if res["ok"] else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/screen-pause":
                res = da.set_skydive_screen_pause(body.get("paused"), body.get("session_id"))
                return (200 if res.get("ok") else 409, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/quick-start":
                res = da.quick_start_skydive(body.get("mode"), sim_mode=body.get("sim_mode") is True)
                return (200 if res.get("ok") else 409, res)
            if method == "GET" and path == "/api/desktop-assistant/skydive/model":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                return (200, da.get_skydive_model_config(refresh=refresh))
            if method in ("POST", "PATCH") and path == "/api/desktop-assistant/skydive/model":
                res = da.update_skydive_model_config(body if isinstance(body, dict) else {})
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/model/test":
                res = da.test_skydive_model(body if isinstance(body, dict) else None)
                return (200, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/toggle":
                res = da.toggle_skydive(
                    bool(body.get("enabled", True)),
                    sim_mode=bool(body.get("sim_mode", False)),
                    start_mic=bool(body.get("start_mic", True)),
                )
                return (200 if res.get("ok") else 409, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/preview-effect":
                res = da.preview_skydive_typing(str(body.get("text") or ""),
                                                 require_active=body.get("require_active") is True)
                return (200 if res.get("ok") else 409, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/start":
                res = da.start_skydive(
                    sim_mode=bool(body.get("sim_mode", False)),
                    start_mic=bool(body.get("start_mic", True)),
                    continuous_voice=False if body.get("continuous_voice") is False else None,
                    start_paused=body.get("start_paused") is True,
                )
                return (200 if res.get("ok") else 409, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/stop":
                res = da.stop_skydive(
                    reason=str(body.get("reason") or "api_stop"),
                    close_process=bool(body.get("close_process", False)),
                )
                return (200, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/command":
                sky = da._skydive
                if sky is None or not sky.active:
                    return (409, {"ok": False, "error": "skydive_session_not_active"})
                res = sky.execute_voice_command(
                    str(body.get("text") or ""),
                    source=str(body.get("source") or "keyboard"),
                    target_hwnd=int(body.get("target_hwnd") or 0),
                )
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/input-bar":
                res = da.open_skydive_input_bar(
                    visible=bool(body.get("visible", True)),
                    focus=bool(body.get("focus", True)),
                    require_active=body.get("require_active") is True,
                )
                return (200 if res.get("ok") else 409, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/authorize-app":
                res = da.authorize_skydive_app(str(body.get("app_name") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "GET" and path == "/api/desktop-assistant/skydive/capabilities":
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                return (200, da.get_skydive_capabilities(refresh=refresh))
            if method == "POST" and path == "/api/desktop-assistant/skydive/confirm":
                sky = da._skydive
                if sky is None:
                    return (409, {"ok": False, "error": "skydive_session_not_active"})
                res = sky.confirm_local_action(str(body.get("confirm_id") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "POST" and path == "/api/desktop-assistant/skydive/reject":
                sky = da._skydive
                if sky is None:
                    return (409, {"ok": False, "error": "skydive_session_not_active"})
                res = sky.reject_local_action(str(body.get("confirm_id") or ""))
                return (200 if res.get("ok") else 400, res)
            if method == "GET" and path == "/api/desktop-assistant/skydive/metrics":
                st = da.get_skydive_status()
                return (
                    200,
                    {
                        "metrics": st.get("metrics", {}),
                        "safety_counters": st.get("safety_counters", {}),
                        "recent_traces": st.get("recent_traces", []),
                        "last_diagnosis": st.get("last_diagnosis"),
                    },
                )
            return (404, {"error": "desktop_assistant_endpoint_not_found"})

        # Voice Assistant API (disabled by default; set EDCA_ENABLE_VOICE=1 to re-enable)
        if path.startswith("/api/voice/"):
            if os.environ.get("EDCA_ENABLE_VOICE") != "1":
                return (404, {"error": "voice_assistant_disabled"})
            if self.voice is None:
                from .voice import VoiceAssistantService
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
                refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
                return (200, self.group_chat.get_account_quotas(refresh=refresh))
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
                    if "effort_mode" in body:
                        extra_msg_kwargs["effort_mode"] = str(body.get("effort_mode") or "follow_group")
                    if "manual_effort" in body:
                        extra_msg_kwargs["manual_effort"] = str(body.get("manual_effort") or "")
                    if "budget" in body and isinstance(body.get("budget"), dict):
                        extra_msg_kwargs["budget"] = body.get("budget")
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
                        "auto_effort_enabled",
                        "quota_auto_wakeup",
                        "quota_wakeup_buffer_minutes",
                        "quota_fallback_wait_minutes",
                        "quota_max_retries",
                    )
                    clean_wp = {k: body[k] for k in allowed_wp if k in body}
                    if not clean_wp:
                        return (400, {"ok": False, "error": "invalid_wakeup_policy"})
                    return (200, self.group_chat.update_group_policy(gid, clean_wp))
                if method == "GET" and sub == "missions":
                    res = self.group_chat.list_group_missions(gid)
                    return (200 if res.get("ok") else 404, res)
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
            if len(parts) == 6 and parts[0] == "api" and parts[1] == "groups" and parts[3] == "missions":
                gid, mid, m_action = parts[2], parts[4], parts[5]
                if method == "POST" and m_action == "topup":
                    res = self.group_chat.topup_mission_budget(gid, mid, body)
                    return (200 if res.get("ok") else 400, res)
                if method == "POST" and m_action == "resume":
                    res = self.group_chat.resume_mission(gid, mid, trigger="manual")
                    return (200 if res.get("ok") else 400, res)
                if method == "POST" and m_action == "cancel":
                    res = self.group_chat.cancel_mission(gid, mid)
                    return (200 if res.get("ok") else 404, res)

        # ---- Standalone Cross-Project Experience Distillation API ----
        if path == "/api/experience/brief" and method == "GET":
            from .daily_brief import daily_brief
            return (200, daily_brief(self))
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

        # ---- EDCA x Google Research Harness² Experience Learning API ----
        if path == "/api/learn/overview" and method == "GET":
            return (200, self.learn.get_overview())
        if path == "/api/learn/summary-test" and method == "POST":
            from learn.config import LearnConfig
            from learn.reading import summarize
            from learn.summary_agents import explain
            try:
                cfg = LearnConfig.from_dict({k:v for k,v in body.items() if k.startswith("summary_")})
                summarize(cfg, {"README.md":"Cache frequently used records in a local index. Refresh the index after each update."})
                return (200, {"ok": True, "message": "测试通过，模型返回的引文已核对"})
            except Exception as exc:
                return (200, {"ok": False, "message": explain(exc)})
        if path == "/api/learn/config" and method == "PATCH":
            try:
                return (200, {"ok": True, "config": self.learn.update_config(body)})
            except (TypeError,ValueError):
                return (400, {"error": "请检查模型名称、授权和端口设置"})
        if path == "/api/learn/collect" and method == "POST":
            res = self.learn.run_daily_discovery(
                trigger_slot=body.get("trigger_slot"),
                offline_fixture=bool(body.get("offline_fixture", False)),
                resume_from_run_id=body.get("resume_from_run_id"),
            )
            return (200 if res.get("ok") else 400, res)
        if path == "/api/learn/evidence/extract" and method == "POST":
            try:
                res = self.learn.ingest_static_repo_evidence(
                    repo_id=int(body.get("repo_id") or 0),
                    full_name=str(body.get("full_name") or ""),
                    sha=str(body.get("sha") or ""),
                    files=body.get("files") if isinstance(body.get("files"), dict) else {},
                    repo_family=str(body.get("repo_family") or ""),
                    is_fork=bool(body.get("is_fork", False)),
                )
                return (200, res)
            except Exception as exc:
                return (400, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        if path == "/api/learn/trials/run" and method == "POST":
            res = self.learn.run_controlled_trial(
                task_type=str(body.get("task_type") or "rank_snapshots"),
                mode=str(body.get("mode") or "parallel"),
                k=int(body.get("k") or 2),
                seed=int(body.get("seed") or 7),
                job_id=body.get("job_id"),
                evidence_ids=body.get("evidence_ids"),
                context=str(body.get("context") or "缺少昨日快照时标记历史不足，保留负增长与按数字 repo_id 关联"),
                fixture_payload=body.get("fixture_payload") if isinstance(body.get("fixture_payload"), dict) else None,
                lesson_id=body.get("lesson_id"),
            )
            return (200 if res.get("ok") else 400, res)
        if path.startswith("/api/learn/lessons/") and method == "POST":
            lparts = [unquote(p) for p in path.strip("/").split("/")]
            if len(lparts) == 5:
                lid, laction = lparts[3], lparts[4]
                try:
                    if laction == "approve":
                        res = self.learn.approve_lesson(
                            lesson_id=lid,
                            trial_id=str(body.get("trial_id") or ""),
                            job_id=body.get("job_id"),
                        )
                        return (200 if res.get("ok") else 400, res)
                    if laction == "revoke":
                        res = self.learn.revoke_lesson(
                            lesson_id=lid,
                            reason=str(body.get("reason") or "user_revoked"),
                        )
                        return (200, res)
                except Exception as exc:
                    return (400, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        if path == "/api/learn/retrieve" and method == "POST":
            res = self.learn.retrieve_lessons(
                query=str(body.get("query") or ""),
                scope=str(body.get("scope") or "snapshot_growth_ranking"),
                branch=str(body.get("branch") or "production"),
                already_injected_ids=body.get("already_injected_ids"),
            )
            return (200, res)
        if path == "/api/learn/eval/four-arm" and method == "POST":
            seeds = body.get("seeds") if isinstance(body.get("seeds"), list) else [7, 42, 2024]
            n_boot = int(body.get("n_bootstrap") or 5000)
            return (200, self.learn.run_four_arm_eval(seeds=[int(s) for s in seeds], n_bootstrap=n_boot))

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

    static_cache: Dict[str, Tuple[int, bytes, str, bool, Optional[bytes]]] = {}
    static_cache_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.settimeout(30.0)
            except Exception:
                pass

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Dict[str, Any], *, graph: bool = False) -> None:
            accepts_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            cached_graph = None
            raw = None
            # Only reuse bytes of the exact graph already validated for this request.
            # Eviction and write invalidation follow the graph's own lifetime.
            if graph and accepts_gzip and code == 200 and isinstance(obj, dict):
                fields = ("nodes", "edges", "spaces", "suggestions", "stats")
                with app._graph_cache_lock:
                    for _, base in app._graph_cache.values():
                        if all(k in obj and obj[k] is base.get(k) for k in fields) and len(obj) == len(fields):
                            cached_graph = base
                            raw = base.get("_wire_gzip")
                            break
            use_gzip = raw is not None
            if raw is None:
                raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                use_gzip = accepts_gzip and len(raw) >= 2048
                if use_gzip:
                    raw = gzip.compress(raw, compresslevel=4)
                    if cached_graph is not None and len(raw) <= 2 * 1024 * 1024:
                        with app._graph_cache_lock:
                            cached_graph["_wire_gzip"] = raw
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _serve_ui_static(self, req_path: str) -> bool:
            rel = unquote(req_path).lstrip("/") or "index.html"
            if "\\" in rel or ":" in rel or "\0" in rel or ".." in rel.split("/"):
                self._send_json(403, {"error": "invalid_static_path"})
                return True
            target = (static_root / rel).resolve()
            if not target.is_relative_to(static_root):
                self._send_json(403, {"error": "invalid_static_path"})
                return True
            if not target.is_file():
                target = static_root / "index.html"
                if not target.exists():
                    return False
            t_str = str(target)
            try:
                mtime_ns = int(os.stat(t_str).st_mtime_ns)
            except OSError:
                return False
            compressed = None
            if target.name == "index.html":
                html = target.read_text(encoding="utf-8")
                inject = f'<script>window.__EDCA_TOKEN__={json.dumps(app.master_secret)};</script>'
                html = html.replace("</head>", f"{inject}</head>", 1) if "</head>" in html else inject + html
                raw = html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
                immutable = False
            else:
                with static_cache_lock:
                    cached = static_cache.get(t_str)
                if cached is not None and cached[0] == mtime_ns:
                    _, raw, ctype, immutable, compressed = cached
                else:
                    raw = target.read_bytes()
                    ctype = mimetypes.guess_type(t_str)[0] or "application/octet-stream"
                    rel_posix = target.relative_to(static_root).as_posix()
                    immutable = rel_posix.startswith(("assets/", "fonts/"))
                    with static_cache_lock:
                        static_cache[t_str] = (mtime_ns, raw, ctype, immutable, None)
            use_gzip = (
                len(raw) >= 2048
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                and not ctype.startswith(("image/", "font/", "audio/", "video/"))
                and not t_str.endswith((".woff2", ".png", ".jpg", ".jpeg", ".ico"))
            )
            if use_gzip and compressed is None:
                compressed = gzip.compress(raw, compresslevel=4)
                if immutable:
                    with static_cache_lock:
                        static_cache[t_str] = (mtime_ns, raw, ctype, immutable, compressed)
            payload = compressed if use_gzip else raw
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "public, max-age=31536000, immutable" if immutable else "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return True

        def _dispatch(self, method: str) -> None:
            port = self.server.server_port
            if self.headers.get("Host", "").lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.close_connection = True
                self._send_json(403, {"error": "invalid_local_host"})
                return
            parsed = urlparse(self.path)
            lengths = self.headers.get_all("Content-Length") or ["0"]
            if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 12:
                self.close_connection = True
                self._send_json(400, {"error": "invalid_request_size"})
                return
            clen = int(lengths[0])
            limit = 8 * 1024 * 1024
            if parsed.path.startswith("/api/workflows"):
                limit = 524288
            elif method == "POST" and parsed.path == "/api/study/transcribe":
                from .study_dictation import MAX_BODY
                limit = MAX_BODY
            elif parsed.path.startswith(("/api/mobile/", "/api/study/")):
                limit = 131072
            elif parsed.path.startswith("/api/curation/"):
                limit = 3000000
            if clen > limit or (method == "GET" and clen):
                self.close_connection = True
                self._send_json(413, {"error": "invalid_request_size"})
                return
            if method == "GET" and not parsed.path.startswith("/api/"):
                if self._serve_ui_static(parsed.path):
                    return
            if not verify_token(self.headers.get("X-EDCA-Token"), app.master_secret):
                self.close_connection = self.close_connection or bool(clen)
                self._send_json(401, {"error": "unauthorized_local_ipc"})
                # Windows can abort the response when a loopback POST is
                # closed with unread data. Discard a small, framed body only
                # after replying, without parsing or extending the request.
                if 0 < clen <= 131072:
                    until = time.monotonic() + 0.10
                    try:
                        while clen:
                            wait = until - time.monotonic()
                            if wait <= 0:
                                break
                            self.connection.settimeout(wait)
                            part = self.rfile.read1(min(clen, 16384))
                            if not part:
                                break
                            clen -= len(part)
                    except OSError:
                        pass
                return
            # Bridges already running during an upgrade can cache a dead socket
            # forever. Tell those clients to close after each agent response.
            if parsed.path.startswith("/api/agent/") and self.headers.get("X-EDCA-Idle-Aware") != "1":
                self.close_connection = True
            try:
                body = json.loads(self.rfile.read(clen).decode("utf-8")) if clen > 0 else {}
                if not isinstance(body, dict):
                    raise ValueError("object required")
            except (ValueError, RecursionError):
                self._send_json(400, {"error": "请求格式错误。"})
                return
            try:
                code, resp = app.handle_request(
                    method, parsed.path, parse_qs(parsed.query, keep_blank_values=True),
                    body, url_encoded=True,
                )
            except Exception:
                self._send_json(500, {"error": "internal_error", "request_id": os.urandom(8).hex()})
                return
            self._send_json(code, resp, graph=parsed.path == "/api/memories/graph")
            if app.shutdown_event.is_set():
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def do_GET(self) -> None: self._dispatch("GET")
        def do_POST(self) -> None: self._dispatch("POST")
        def do_PATCH(self) -> None: self._dispatch("PATCH")
        def do_DELETE(self) -> None: self._dispatch("DELETE")

    static_root = _DIST_DIR.resolve()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    # Only the daemon that successfully bound the port may recover interrupted runs.
    from .workflows import WorkflowService
    try:
        app.workflows = WorkflowService(app)
    except (OSError, sqlite3.Error):
        print("EDCA: workflow library unavailable", file=sys.stderr)
    srv.daemon_threads = True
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
