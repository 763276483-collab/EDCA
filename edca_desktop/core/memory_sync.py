"""Active-Standby Memory Mirror & Failover Sync for Secondary PC (client mode).

When a PC runs in secondary ('client') mode:
1. Periodically pulls incremental spaces + memories from the Primary Host PC into
   this PC's local SQLite main_db so the secondary PC keeps a full hot-standby mirror.
2. When the Primary Host PC is offline/unreachable, automatically switches into
   failover mode (failover_active=True) so local AI agents (MCP) and Mobile clients
   can seamlessly read & write memories against this PC's local mirror.
3. Records any offline mutations (create / patch / delete) in mirror_sync.json and
   pushes them back to the Primary Host PC automatically once the host comes back online.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import now_iso


class MemoryMirrorSync:
    def __init__(self, app: Any, state_file: Path, interval_sec: float = 45.0) -> None:
        self.app = app
        self.state_file = Path(state_file)
        self.interval_sec = max(10.0, float(interval_sec))
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False
        self._debounce_timer: Optional[threading.Timer] = None
        self._last_host_failure_mono: float = 0.0

        self._state: Dict[str, Any] = {
            "enabled": True,
            "host_online": None,
            "failover_active": False,
            "last_sync_at": "",
            "last_host_seen_at": "",
            "synced_count": 0,
            "last_error": "",
            "pending_ops": [],
        }
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            saved = json.loads(self.state_file.read_text("utf-8"))
            if isinstance(saved, dict):
                if isinstance(saved.get("enabled"), bool):
                    self._state["enabled"] = saved["enabled"]
                if isinstance(saved.get("last_sync_at"), str):
                    self._state["last_sync_at"] = saved["last_sync_at"]
                if isinstance(saved.get("last_host_seen_at"), str):
                    self._state["last_host_seen_at"] = saved["last_host_seen_at"]
                if isinstance(saved.get("synced_count"), int):
                    self._state["synced_count"] = max(0, saved["synced_count"])
                if isinstance(saved.get("pending_ops"), list):
                    self._state["pending_ops"] = [
                        op for op in saved["pending_ops"]
                        if isinstance(op, dict) and op.get("op") in ("create", "patch", "delete") and op.get("memory_id")
                    ]
        except (OSError, ValueError):
            pass

    def _save_state_locked(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            payload = {
                "enabled": bool(self._state.get("enabled", True)),
                "last_sync_at": self._state.get("last_sync_at", ""),
                "last_host_seen_at": self._state.get("last_host_seen_at", ""),
                "synced_count": int(self._state.get("synced_count") or 0),
                "pending_ops": list(self._state.get("pending_ops") or []),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.state_file)
        except OSError:
            pass

    def status(self) -> Dict[str, Any]:
        with self._lock:
            local_count = 0
            try:
                local_count = self.app.main_db.count_active_memories()
            except Exception:
                local_count = int(self._state.get("synced_count") or 0)
            return {
                "enabled": bool(self._state.get("enabled", True)),
                "host_online": self._state.get("host_online"),
                "failover_active": bool(self._state.get("failover_active", False)),
                "last_sync_at": self._state.get("last_sync_at", ""),
                "last_host_seen_at": self._state.get("last_host_seen_at", ""),
                "synced_count": max(local_count, int(self._state.get("synced_count") or 0)),
                "local_count": local_count,
                "pending_push_count": len(self._state.get("pending_ops") or []),
                "last_error": self._state.get("last_error", ""),
            }

    def is_failover_active(self) -> bool:
        with self._lock:
            return bool(self._state.get("failover_active", False))

    def recently_failed_host(self, cooldown_sec: float = 8.0) -> bool:
        with self._lock:
            if not self._state.get("failover_active"):
                return False
            return (time.monotonic() - self._last_host_failure_mono) < cooldown_sec

    def mark_host_reachable(self, online: bool, error: str = "") -> None:
        with self._lock:
            prev_online = self._state.get("host_online")
            self._state["host_online"] = bool(online)
            self._state["failover_active"] = not bool(online)
            if online:
                self._state["last_host_seen_at"] = now_iso()
                self._state["last_error"] = ""
                if prev_online is False and self._state.get("pending_ops"):
                    self.trigger_soon(1.0)
            else:
                self._last_host_failure_mono = time.monotonic()
                if error:
                    self._state["last_error"] = error

    def record_offline_op(self, op: str, memory_id: str, patch: Optional[Dict[str, Any]] = None) -> None:
        mid = str(memory_id or "").strip()
        if not mid or op not in ("create", "patch", "delete"):
            return
        with self._lock:
            ops: List[Dict[str, Any]] = list(self._state.get("pending_ops") or [])
            if op == "create":
                if not any(x.get("op") == "create" and x.get("memory_id") == mid for x in ops):
                    ops.append({"op": "create", "memory_id": mid, "queued_at": now_iso()})
            elif op == "patch":
                # If memory is pending create, latest local row will be pushed on create anyway.
                if not any(x.get("op") == "create" and x.get("memory_id") == mid for x in ops):
                    merged = False
                    for x in ops:
                        if x.get("op") == "patch" and x.get("memory_id") == mid:
                            prev_p = dict(x.get("patch") or {})
                            prev_p.update(patch or {})
                            x["patch"] = prev_p
                            x["queued_at"] = now_iso()
                            merged = True
                            break
                    if not merged:
                        ops.append({"op": "patch", "memory_id": mid, "patch": dict(patch or {}), "queued_at": now_iso()})
            elif op == "delete":
                had_create = any(x.get("op") == "create" and x.get("memory_id") == mid for x in ops)
                ops = [x for x in ops if x.get("memory_id") != mid]
                if not had_create:
                    ops.append({"op": "delete", "memory_id": mid, "queued_at": now_iso()})
            self._state["pending_ops"] = ops
            self._save_state_locked()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="edca-memory-mirror-sync")
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._started = False
            self._stop.set()
            self._wake.set()
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
                self._debounce_timer = None
            th = self._thread
            self._thread = None
        if th is not None and th.is_alive():
            th.join(timeout=2.0)

    def trigger_soon(self, delay_sec: float = 2.0) -> None:
        with self._lock:
            if not self._started or self._stop.is_set():
                return
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
            t = threading.Timer(max(0.1, delay_sec), self._wake.set)
            t.daemon = True
            self._debounce_timer = t
            t.start()

    def _loop(self) -> None:
        # Brief initial delay so tsnet helper finishes booting before first sync
        if self._wake.wait(timeout=3.5):
            self._wake.clear()
        while not self._stop.is_set():
            try:
                if self.app.device_link.is_client_mode() and self.app.device_link.role_config.get("target_host"):
                    self.sync_once()
            except Exception:
                pass
            if self._wake.wait(timeout=self.interval_sec):
                self._wake.clear()

    def sync_once(self) -> Dict[str, Any]:
        """Run one Push (offline changes) + Pull (host mirror) cycle synchronously."""
        if not self.app.device_link.is_client_mode():
            return {"ok": False, "skipped": True, "reason": "not_in_client_mode", **self.status()}
        if not self.app.device_link.role_config.get("target_host"):
            return {"ok": False, "skipped": True, "reason": "target_host_not_configured", **self.status()}

        if not self._sync_lock.acquire(blocking=False):
            return {"ok": True, "busy": True, **self.status()}

        try:
            # 1. Probe Host health & scopes
            code, health = self.app.device_link.call_host("GET", "/api/health", {}, timeout=8.0)
            if code in (0, 502, 503, 504):
                err = str((health or {}).get("error") or (health or {}).get("hint") or f"HTTP {code}")
                self.mark_host_reachable(False, error=err)
                return {"ok": False, "failover_active": True, "error": err, **self.status()}
            if code == 403:
                self.mark_host_reachable(True)
                with self._lock:
                    self._state["last_error"] = "主电脑尚未授权本机访问记忆库，请在主电脑「设备互联」勾选「允许访问记忆库」。"
                return {"ok": False, "error": "not_authorized", **self.status()}
            if code != 200 or not isinstance(health, dict) or not health.get("ok"):
                err = str((health or {}).get("error") or f"HTTP {code}")
                self.mark_host_reachable(False, error=err)
                return {"ok": False, "error": err, **self.status()}

            self.mark_host_reachable(True)
            scopes = health.get("scopes") if isinstance(health.get("scopes"), list) else []
            can_memory = "memory" in scopes
            can_mcp = "mcp" in scopes

            pushed = 0
            pulled = 0
            deleted_mirrored = 0

            # 2. Push any offline mutations accumulated while Host PC was offline
            if can_memory or can_mcp:
                with self._lock:
                    pending = list(self._state.get("pending_ops") or [])
                remaining: List[Dict[str, Any]] = []
                for idx, entry in enumerate(pending):
                    op = entry.get("op")
                    mid = str(entry.get("memory_id") or "")
                    ok_push = False
                    if op == "create":
                        local_m = self.app.main_db.get_memory(mid)
                        if local_m is None:
                            ok_push = True  # Already deleted locally
                        elif can_memory:
                            c_code, c_res = self.app.device_link.call_host(
                                "POST",
                                "/api/memories",
                                {
                                    "space_id": local_m.get("space_id") or "personal",
                                    "summary": local_m.get("summary") or "",
                                    "text": local_m.get("verbatim_quote") or local_m.get("summary") or "",
                                    "kind": local_m.get("kind") or "fact",
                                    "category": local_m.get("category") or "",
                                    "keywords": local_m.get("keywords") or [],
                                    "entities": local_m.get("entities") or [],
                                    "pinned": bool(local_m.get("pinned", False)),
                                    "source_agent": local_m.get("source_agent") or "secondary_failover",
                                },
                                timeout=20.0,
                            )
                            if c_code in (200, 201) and isinstance(c_res, dict):
                                ok_push = True
                                remote_mid = str((c_res.get("memory") or {}).get("memory_id") or "")
                                if remote_mid and remote_mid != mid:
                                    # Replace local temp ID with host's authoritative record cleanly on pull
                                    self.app.main_db.soft_delete_synced_memory(mid)
                        elif can_mcp:
                            c_code, c_res = self.app.device_link.call_host(
                                "POST",
                                "/api/agent/ingest",
                                {
                                    "agent_type": local_m.get("source_agent") or "secondary_failover",
                                    "space_id": local_m.get("space_id") or "personal",
                                    "role": local_m.get("speaker") or "user",
                                    "text": local_m.get("verbatim_quote") or local_m.get("summary") or "",
                                    "keywords": local_m.get("keywords") or [],
                                    "category": local_m.get("category") or "",
                                    "importance": local_m.get("importance"),
                                    "confidence": local_m.get("confidence"),
                                    "entities": local_m.get("entities") or [],
                                    "source_channel": "mcp",
                                },
                                timeout=20.0,
                            )
                            if c_code in (200, 201) and isinstance(c_res, dict) and c_res.get("accepted"):
                                ok_push = True
                                remote_mid = str(c_res.get("memory_created") or "")
                                if remote_mid and remote_mid != mid:
                                    self.app.main_db.soft_delete_synced_memory(mid)
                    elif op == "patch" and can_memory:
                        patch_body = dict(entry.get("patch") or {})
                        if set(patch_body.keys()) == {"pinned"}:
                            p_code, _ = self.app.device_link.call_host(
                                "POST", f"/api/memories/{mid}/pin", {"pinned": bool(patch_body["pinned"])}, timeout=12.0
                            )
                        else:
                            p_code, _ = self.app.device_link.call_host(
                                "PATCH", f"/api/memories/{mid}/metadata", patch_body, timeout=12.0
                            )
                        ok_push = p_code in (200, 201, 404)
                    elif op == "delete" and can_memory:
                        d_code, _ = self.app.device_link.call_host(
                            "DELETE", f"/api/memories/{mid}", {}, timeout=12.0
                        )
                        ok_push = d_code in (200, 204, 404)

                    if ok_push:
                        pushed += 1
                    else:
                        remaining.append(entry)
                        # If host suddenly went down mid-push, keep remaining ops intact
                        if op == "create":
                            remaining.extend(pending[idx + 1 :])
                            break
                with self._lock:
                    self._state["pending_ops"] = remaining
                    self._save_state_locked()

            # 3. Pull spaces + incremental memories manifest from Host PC
            if not can_memory:
                with self._lock:
                    self._state["last_error"] = "主电脑未勾选本机的「允许访问记忆库」权限，暂无法镜像同步记忆库。"
                return {"ok": False, "pushed": pushed, "pulled": 0, "error": "memory_scope_missing", **self.status()}

            sp_code, sp_res = self.app.device_link.call_host("GET", "/api/spaces", {}, timeout=12.0)
            if sp_code == 200 and isinstance(sp_res, dict):
                for sp in sp_res.get("spaces") or []:
                    if isinstance(sp, dict):
                        self.app.main_db.upsert_synced_space(sp)

            man_code, man_res = self.app.device_link.call_host("GET", "/api/memories/manifest", {}, timeout=15.0)
            if man_code != 200 or not isinstance(man_res, dict):
                err = str((man_res or {}).get("error") or f"manifest HTTP {man_code}")
                with self._lock:
                    self._state["last_error"] = err
                return {"ok": False, "pushed": pushed, "error": err, **self.status()}

            host_items = [it for it in (man_res.get("items") or []) if isinstance(it, dict) and it.get("memory_id")]
            host_ids = {str(it["memory_id"]) for it in host_items}
            local_manifest = self.app.main_db.list_local_memory_manifest()

            with self._lock:
                protected_ids = {str(x.get("memory_id") or "") for x in (self._state.get("pending_ops") or [])}

            to_fetch: List[str] = []
            for it in host_items:
                mid = str(it["memory_id"])
                if mid in protected_ids:
                    continue
                loc = local_manifest.get(mid)
                if (
                    loc is None
                    or loc.get("updated_at", "") != str(it.get("updated_at") or "")
                    or bool(loc.get("pinned", False)) != bool(it.get("pinned", False))
                ):
                    to_fetch.append(mid)

            for i in range(0, len(to_fetch), 50):
                chunk = to_fetch[i : i + 50]
                b_code, b_res = self.app.device_link.call_host(
                    "POST", "/api/memories/batch", {"ids": chunk}, timeout=25.0
                )
                if b_code == 200 and isinstance(b_res, dict):
                    batch_mems = [
                        mem for mem in (b_res.get("memories") or [])
                        if isinstance(mem, dict) and mem.get("memory_id")
                    ]
                    if batch_mems:
                        pulled += self.app.main_db.upsert_synced_memories_batch(batch_mems)

            # Reconcile deletions made on Host PC
            to_delete_local = [
                local_mid for local_mid in local_manifest.keys()
                if local_mid not in host_ids and local_mid not in protected_ids
            ]
            if to_delete_local:
                deleted_mirrored += self.app.main_db.soft_delete_synced_memories_batch(to_delete_local)

            with self._lock:
                self._state["last_sync_at"] = now_iso()
                self._state["synced_count"] = len(host_ids)
                self._state["last_error"] = ""
                self._save_state_locked()

            return {
                "ok": True,
                "pushed": pushed,
                "pulled": pulled,
                "deleted": deleted_mirrored,
                **self.status(),
            }
        finally:
            self._sync_lock.release()
