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
from typing import Any, Dict, Optional

from . import mirror_ownership as ownership
from . import mirror_replay
from .db import now_iso
from .mirror_consistency import MirrorError, checked_batch, checked_manifest, checked_spaces, current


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
        self._queue_revision = 0
        self._prepared_for = object()
        self._active_target = None
        self._active_origin = ""
        self._active_peer = ""
        self._observed_peer = ""
        self._observed_origin = ""
        self._observed_target = None

        self._state: Dict[str, Any] = {
            "enabled": True,
            "host_online": None,
            "failover_active": False,
            "failover_blocked": False,
            "last_sync_at": "",
            "last_host_seen_at": "",
            "synced_count": 0,
            "last_error": "",
            "last_error_code": "",
            "pending_ops": [],
        }
        self._load_state()
        if not self._observed_origin:
            self._observed_origin, self._observed_target = self._active_origin, self._active_target
            self._observed_peer = self._active_peer
        # Retrieval checks this while serving time-bounded reads. Keep it
        # independent of both the sync lock and SQLite lock.
        self._blocked = threading.Event()
        if self._state["failover_blocked"]:
            self._blocked.set()
        # The production app first constructs DeviceLink with this synchronizer
        # and calls on_role_changed before restoring the listener.
        if hasattr(self.app, "device_link"):
            self.on_role_changed()

    def _load_state(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            saved = json.loads(self.state_file.read_text("utf-8"))
            if isinstance(saved, dict):
                self._state["failover_blocked"] = saved.get("failover_blocked") is True
                target = saved.get("target_endpoint")
                origin = saved.get("active_origin")
                if isinstance(target, list) and len(target) == 3 and isinstance(origin, str) and origin:
                    self._active_target = tuple(target)
                    self._active_origin = origin
                    self._active_peer = saved.get("active_peer") or ""
                observed = saved.get("observed_target")
                key = saved.get("observed_origin")
                if isinstance(observed, list) and len(observed) == 3 and isinstance(key, str) and key:
                    self._observed_target, self._observed_origin = tuple(observed), key
                    self._observed_peer = saved.get("observed_peer") or ""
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

    def _save_state_locked(self) -> bool:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            payload = {
                "enabled": bool(self._state.get("enabled", True)),
                "failover_blocked": bool(self._state["failover_blocked"]),
                "last_sync_at": self._state.get("last_sync_at", ""),
                "last_host_seen_at": self._state.get("last_host_seen_at", ""),
                "synced_count": int(self._state.get("synced_count") or 0),
                "pending_ops": list(self._state.get("pending_ops") or []),
                "active_origin": self._active_origin,
                "active_peer": self._active_peer,
                "observed_peer": self._observed_peer,
                "target_endpoint": self._active_target,
                "observed_origin": self._observed_origin,
                "observed_target": self._observed_target,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.state_file)
            return True
        except OSError:
            self._state["last_error_code"] = "state_write_failed"
            self._state["last_error"] = "镜像进度暂时无法保存，待回传内容仍保留在本机。"
            return False

    def status(self) -> Dict[str, Any]:
        with self._lock:
            local_count = quarantined = 0
            try:
                quarantined = ownership.count(self.app.main_db)
                local_count = max(0, self.app.main_db.count_active_memories() - quarantined)
            except Exception:
                local_count = int(self._state.get("synced_count") or 0)
            return {
                "enabled": bool(self._state.get("enabled", True)),
                "host_online": self._state.get("host_online"),
                "failover_active": self.is_failover_active(),
                "failover_blocked": self.failover_blocked(),
                "last_sync_at": self._state.get("last_sync_at", ""),
                "last_host_seen_at": self._state.get("last_host_seen_at", ""),
                "synced_count": int(self._state.get("synced_count") or 0),
                "local_count": local_count,
                "quarantine_count": quarantined,
                "pending_push_count": len(self._state.get("pending_ops") or []),
                "last_error": self._state.get("last_error", ""),
                "last_error_code": self._state.get("last_error_code", ""),
            }

    def failover_blocked(self) -> bool:
        """A known revocation survives restarts. No network, DB or disk reads."""
        target = self._target()
        bound = self._active_target or self._observed_target
        return target is not None and (self._blocked.is_set() or (bound is not None and bound != target))

    def on_role_changed(self) -> None:
        """Apply the persisted role before any listener exposes this library."""
        with self._lock:
            target = self._target()
            self._queue_revision += 1
            bound = self._active_target or self._observed_target
            changed = bound is not None and bound != target
            if changed:
                self._blocked.set()
                self._state["failover_blocked"] = True
                self._state["host_online"] = None
                self._state["failover_active"] = False
                self._state["last_error_code"] = "target_changed"
                self._state["last_error"] = "主电脑或角色已切换，请连接目标主电脑重新核对镜像。"
            keep = self._active_origin if target and not self._blocked.is_set() else ""
            # On a first launch as a client, even older files without a sync
            # JSON may already contain a mirror. A role switch from an existing
            # local-only installation has a bootstrap marker instead.
            legacy = bool(target or self._state["last_sync_at"] or self._state["synced_count"])
            pending = {op["memory_id"] for op in self._state["pending_ops"] if op["op"] == "create"}
            ownership.prepare(self.app.main_db, keep, legacy, pending)
            self._prepared_for = target
            if changed:
                self._save_state_locked()

    def _block_locked(self):
        if not self._state["failover_blocked"] and self.app.device_link.is_client_mode():
            self._blocked.set()
            self._state["failover_blocked"] = True
            self._save_state_locked()

    def block_failover(self) -> None:
        """Record a host denial observed through sync or the request proxy."""
        with self._lock:
            if self.app.device_link.is_client_mode():
                # A simultaneous older snapshot may no longer clear this denial.
                self._queue_revision += 1
                self._block_locked()
                self._state["last_error_code"] = "not_authorized"
                self._state["last_error"] = "主电脑未授权本次操作，请检查设备权限或隐私模式。"
                ownership.isolate(self.app.main_db)

    def is_failover_active(self) -> bool:
        with self._lock:
            return bool(self._state["failover_active"] and not self.failover_blocked())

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
                if self._state["last_error_code"] == "host_unavailable":
                    self._state["last_error_code"] = self._state["last_error"] = ""
                if prev_online is False and self._state.get("pending_ops"):
                    self.trigger_soon(1.0)
            else:
                self._last_host_failure_mono = time.monotonic()
                if error:
                    self._state["last_error_code"] = "host_unavailable"
                    self._state["last_error"] = error

    @staticmethod
    def _merge_patch(ops, mid, patch, scope):
        # Replace, never mutate, the entry a sync thread may be sending.
        for i, item in enumerate(ops):
            if item["memory_id"] == mid and item["op"] in ("create", "patch"):
                ops[i] = {**item, "patch": {**item.get("patch", {}), **patch}, "queued_at": now_iso()}
                return
        ops.append({"op": "patch", "memory_id": mid, "patch": dict(patch), "queued_at": now_iso(), **scope})

    def record_offline_op(self, op: str, memory_id: str, patch: Optional[Dict[str, Any]] = None) -> None:
        mid = str(memory_id or "").strip()
        if not mid or op not in ("create", "patch", "delete"):
            return
        with self._lock:
            ops = list(self._state["pending_ops"])
            target = self._target()
            scope = {"target_endpoint": list(target or ())}
            if self._active_origin and target == self._active_target:
                scope.update(origin=self._active_origin, peer_id=self._active_peer)
            elif self._observed_origin and target == self._observed_target:
                scope.update(origin=self._observed_origin, peer_id=self._observed_peer)
            creator = next((x for x in ops if x["op"] == "create" and x["memory_id"] == mid), None)
            # After an acknowledged create, further edits target its host ID.
            host_id = creator.get("host_id") if creator else None
            if op == "create":
                if not creator:
                    ops.append({"op": "create", "memory_id": mid, "queued_at": now_iso(),
                                "manual_operation": mirror_replay.new_key(), **scope})
            elif op == "patch":
                self._merge_patch(ops, host_id or mid, patch or {}, scope)
            elif op == "delete":
                cancel = next((x for x in ops if x["memory_id"] == mid and x.get("cancel_create")), None)
                if cancel:
                    return
                ops = [x for x in ops if x["memory_id"] not in (mid, host_id)]
                attempt = creator.get("manual_attempt") if creator else None
                if attempt and (not host_id or attempt.get("protected")):
                    # An uncertain create may already exist on the host. Never
                    # replay deleted text or drop the deletion intent. Use
                    # only the authenticated receipt to cancel at the source.
                    marker = {k: creator.get(k) for k in
                              ("origin", "peer_id", "target_endpoint", "manual_operation", "manual_attempt")}
                    ops.append({"op": "delete", "memory_id": mid, "cancel_create": True,
                                "queued_at": now_iso(), **marker})
                elif not creator or host_id:
                    ops.append({"op": "delete", "memory_id": host_id or mid, "queued_at": now_iso(),
                                "created_remote": bool(host_id), **scope})
            self._queue_revision += 1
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


    def _target(self):
        link = self.app.device_link
        cfg = link.role_config
        return (cfg.get("target_host"), cfg.get("target_port"), cfg.get("client_transport")) if link.is_client_mode() else None

    def _check(self, target, generation):
        if self._target() != target:
            raise MirrorError("target_changed", "主电脑或角色发生变更，本轮同步已暂停。")
        if generation != self._queue_revision:
            raise MirrorError("local_changed", "本机有新编辑，下轮将重新核对镜像。")

    def _save_progress(self):
        if not self._save_state_locked():
            raise MirrorError("state_write_failed", self._state["last_error"])

    def _acknowledge(self, item, remote_id, origin):
        """Persist a successful create *before* pulling. Its local copy survives
        timeouts and restarts until the host replacement has been verified.
        """
        with self._lock:
            ops = self._state["pending_ops"]
            mid = item["memory_id"]
            if remote_id:
                scope = {"origin": origin, "peer_id": item.get("peer_id"),
                         "target_endpoint": item.get("target_endpoint")}
                # Another local edit may have replaced the in-flight entry.
                for i, op in enumerate(ops):
                    if op["op"] == "create" and op["memory_id"] == mid:
                        ops[i] = {**op, "host_id": remote_id, **scope}
                        if op is not item and op.get("patch"):
                            self._merge_patch(ops, remote_id, op["patch"], scope)
                        break
                else:
                    # The user deleted the temporary item in flight. With a
                    # receipt the host can reject a cancellation after edits.
                    cancel = next((x for x in ops if x["memory_id"] == mid and x.get("cancel_create")), None)
                    if not cancel or not cancel["manual_attempt"].get("protected"):
                        if cancel:
                            ops.remove(cancel)
                        ops.append({"op": "delete", "memory_id": remote_id,
                                    "queued_at": now_iso(), "created_remote": True, **scope})
            else:
                self._state["pending_ops"] = [op for op in ops if op is not item]
            self._save_progress()

    def _ingest_origin(self, record):
        """Read only the local provenance of the message, never its context."""
        source_id = record.get("source_message_id")
        db = self.app.main_db
        if source_id and hasattr(db, "conn"):
            with db._lock:
                row = db.conn.execute(
                    "SELECT session_id,turn_key,source_channel FROM messages "
                    "WHERE message_id=? AND space_id=? AND deleted_at IS NULL",
                    (source_id, record["space_id"])).fetchone()
            if row:
                return dict(row)
        return record

    def _manual_request(self, item, body, replay):
        with self._lock:
            if not any(op is item for op in self._state["pending_ops"]):
                raise MirrorError("local_changed", "本机记忆已更新，稍后重新核对。")
            before = item.copy()
            request = mirror_replay.prepare(item, body, replay)
            if item != before:
                try:
                    self._save_progress()
                except MirrorError:
                    item.clear()
                    item.update(before)
                    raise
            return request

    def _push_one(self, item, call, scopes, manifest, spaces, replay):
        mid, op = item["memory_id"], item["op"]
        if op == "delete" and item.get("cancel_create"):
            request = mirror_replay.cancel_request(item, replay)
            reply = call("POST", "/api/memories", request, 20)
            mirror_replay.check_receipt(request, reply)
            return None
        if op != "create":
            if manifest is None:
                raise MirrorError("memory_scope_missing", "主电脑未授权镜像，离线编辑仍待回传。")
            path = f"/api/memories/{mid}"
            unconfirmed = MirrorError("edit_not_confirmed", "主电脑未确认此项编辑，已保留待回传内容。")
            if op == "delete":
                if mid in manifest.versions:
                    response = call("DELETE", path, {}, 12, (200, 204))
                    if response.get("deleted") is not True or response.get("memory_id", mid) != mid:
                        raise unconfirmed
            else:
                if mid not in manifest.versions:
                    raise MirrorError("patch_unavailable", "主电脑暂不可见这条记忆，已保留离线编辑。")
                patch = dict(item["patch"])
                if "pinned" in patch:
                    pin = bool(patch.pop("pinned"))
                    res = call("POST", path + "/pin", {"pinned": pin}, 12, (200, 201))
                    applied = res.get("memory") or {}
                    if applied.get("memory_id") != mid or applied.get("pinned") != pin:
                        raise unconfirmed
                if patch:
                    res = call("PATCH", path + "/metadata", patch, 12, (200, 201))
                    if (res.get("memory") or {}).get("memory_id") != mid:
                        raise unconfirmed
            return None

        record = self.app.main_db.get_memory(mid)
        if (not record or record.get("kind") == "fused" or record.get("space_id") not in spaces
                or spaces[record["space_id"]].get("excluded")):
            raise MirrorError("source_unavailable", "本机记录或空间暂不可用，已保留待回传内容。")
        role = record.get("speaker", "user")
        body = {k: record[k] for k in ("space_id", "keywords", "entities", "category", "importance",
                                       "confidence", "curation_status") if record.get(k) is not None}
        body["text"] = record.get("verbatim_quote") or record["summary"]
        # The manual endpoint always assigns speaker=user. Never use it for
        # assistant outputs or silently re-label them when using old hosts.
        if role != "user" and (role != "assistant" or "mcp" not in scopes or not manifest or not manifest.full):
            raise MirrorError("origin_unavailable", "需要新版主电脑及 MCP 授权，已保留带有助手署名的离线内容。")
        if ("mcp" in scopes and not item.get("manual_attempt")
                and (role != "user" or record.get("source_message_id") or manifest is None)):
            origin = self._ingest_origin(record)
            body.update(agent_type=record.get("source_agent") or "secondary_failover",
                        source_channel=origin.get("source_channel") or "mcp", role=role,
                        session_id=origin.get("session_id") or "mirror-" + mid,
                        turn_key=origin.get("turn_key") or "mirror-" + mid, operation_id="mirror-" + mid)
            res = call("POST", "/api/agent/ingest", body, 20, (200, 201))
            remote = (res.get("memory_created") or res.get("memory_updated")
                      or res.get("existing_memory_id")) if res.get("accepted") is True else None
        else:
            body.update(summary=record["summary"], kind=record.get("kind") or "fact",
                        pinned=bool(record.get("pinned")))
            first_send = "manual_attempt" not in item
            request = self._manual_request(item, body, replay)
            try:
                res = call("POST", "/api/memories", request, 20, (200, 201))
            except MirrorError as error:
                if first_send and error.code in ("invalid_host", "invalid_peer", "sync_paused", "local_changed"):
                    # A gateway ID mismatch or a local precondition
                    # failure proves this first attempt never reached storage.
                    # A later rejection cannot clear an earlier lost reply.
                    with self._lock:
                        if any(op is item for op in self._state["pending_ops"]):
                            previous = item.pop("manual_attempt")
                            if not self._save_state_locked():
                                item["manual_attempt"] = previous
                raise
            mirror_replay.check_receipt(request, res)
            remote = (res.get("memory") or {}).get("memory_id")
        if not isinstance(remote, str) or not remote.strip() or remote != remote.strip():
            raise MirrorError("create_not_confirmed", "主电脑尚未确认保存，待回传内容仍保留在本机。")
        return remote

    @staticmethod
    def _retired_ids(local, manifest, replacements, scope):
        to_delete = []
        for mid, row in local.items():
            if mid in manifest.versions:
                continue
            # Old manifests contain active memories only. Their omission of a
            # historical version is not evidence that the host deleted it.
            if mid in replacements or (mid in scope.owned
                                       and (manifest.full or row.get("status") != "superseded")):
                to_delete.append(mid)
        return to_delete

    def _verify_replacements(self, replacements, local):
        db = self.app.main_db
        for mid, remote in replacements.items():
            if mid == remote or mid not in local:
                continue
            original, copy = db.get_memory(mid), db.get_memory(remote)
            if (not original or not copy or original["space_id"] != copy["space_id"]
                    or original.get("speaker", "user") != copy.get("speaker", "user")
                    or (original.get("source_agent") == "manual" and original["summary"] != copy["summary"])
                    or (original.get("verbatim_quote") or original["summary"]) != copy.get("verbatim_quote")):
                raise MirrorError("replacement_changed", "主电脑返回的副本有差异，已保留本机原记录。")

    def sync_once(self) -> Dict[str, Any]:
        """A sync succeeds only after validating the complete requested set."""
        target = self._target()
        if self._prepared_for != target:
            self.on_role_changed()
        if not target or not target[0]:
            reason = "not_in_client_mode" if not target else "target_host_not_configured"
            return {"ok": False, "skipped": True, "reason": reason, **self.status()}
        if not self._sync_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, **self.status()}
        with self._lock:
            generation = self._queue_revision
            pending = list(self._state["pending_ops"])
        db = self.app.main_db
        pushed = pulled = deleted = 0
        origin = peer = ""

        def check():
            self._check(target, generation)
            if hasattr(db, "get_settings"):
                settings = db.get_settings()
                if settings.get("private_mode") or settings.get("active_db_mode") == "demo":
                    raise MirrorError("sync_paused", "隐私或演示模式下不执行镜像同步。")

        def call(method, path, body=None, timeout=15, accepted=(200,)):
            check()
            if origin and not origin.startswith("legacy:"):
                if method == "GET":
                    path += ("&" if "?" in path else "?") + "_mirror_host_id=" + origin
                else:
                    body = {**(body or {}), "_mirror_host_id": origin}
                    if peer:
                        body["_mirror_peer_id"] = peer
            try:
                code, res = self.app.device_link.call_host(method, path, body or {}, timeout=timeout)
            except OSError:
                code, res = 0, {}
            if self._target() != target:
                raise MirrorError("target_changed", "主电脑或角色发生变更，本轮同步已暂停。")
            if code in (0, 502, 503, 504):
                self.mark_host_reachable(False, "暂时无法连接主电脑。")
                raise MirrorError("host_unavailable", "暂时无法连接主电脑，本轮同步未完成。")
            if code == 409 and isinstance(res, dict):
                if res.get("error") == "mirror_host_changed":
                    raise MirrorError("invalid_host", "主电脑身份已变化，已暂停本轮同步。")
                if res.get("error") == "mirror_operation_conflict":
                    raise mirror_replay.conflict()
                if res.get("error") == "mirror_peer_changed":
                    raise mirror_replay.peer_changed()
            if code in (401, 403):
                self.mark_host_reachable(True)
                self.block_failover()
                raise MirrorError("not_authorized", "主电脑未授权本次操作，请检查设备权限或隐私模式。")
            if code not in accepted or not isinstance(res, dict) or res.get("ok") is False or res.get("error"):
                raise MirrorError("host_request_failed", "主电脑未完成请求，已保留未确认的本机记录。")
            return res

        def read_manifest():
            data = call("GET", "/api/memories/manifest?mirror=1")
            if ownership.identity(data, target) != origin:
                raise MirrorError("invalid_host", "主电脑身份已变化，已暂停本轮同步。")
            snapshot = checked_manifest(data, spaces)
            with self._lock:
                check()
                # Uncertain historical copies are withdrawn, never destroyed.
                missing = {mid for mid, rev in scope.shared.items() if mid not in snapshot.versions
                           or (snapshot.versions[mid].revision and snapshot.versions[mid].revision != rev)}
                if missing - scope.hidden:
                    ownership.isolate(db, missing)
                    scope.hidden.update(missing)
                # A later batch or recheck may fail. Keep the offline gate
                # closed from the moment a revocation is known.
                if self._retired_ids(local, snapshot, (), scope):
                    self._block_locked()
            return snapshot

        try:
            health = call("GET", "/api/health", timeout=8)
            if health.get("ok") is not True:
                raise MirrorError("invalid_health", "主电脑尚未就绪，请稍后再试。")
            self.mark_host_reachable(True)
            scopes = health["scopes"] if isinstance(health.get("scopes"), list) else []
            if "memory" not in scopes:
                if isinstance(health.get("scopes"), list):
                    self.block_failover()
                raise MirrorError("memory_scope_missing", "请在主电脑为本机启用记忆库访问权限。")
            origin = ownership.identity(health, target)
            replay = mirror_replay.supported(health, origin)
            peer = mirror_replay.peer_identity(health, origin, replay)
            with self._lock:
                check()
                if self._observed_origin and (origin != self._observed_origin
                                             or (self._observed_peer and self._observed_peer != peer)):
                    # Includes a first, partially committed pull followed by
                    # another installation at the same network address.
                    self._block_locked()
                    ownership.isolate(db)
                if (target == self._active_target and origin.startswith("legacy:")
                        and self._active_origin and not self._active_origin.startswith("legacy:")):
                    raise MirrorError("invalid_host", "主电脑未再提供已登记的身份，已暂停镜像回传。")
                if self._observed_origin == origin and self._observed_peer and not peer:
                    raise mirror_replay.peer_changed()
                for op in pending:
                    # Missing old queue provenance cannot be filled in by a
                    # subsequent edit or by entering a new hostname.
                    intended = (op.get("origin") == origin if op.get("origin") else
                                op.get("target_endpoint") == list(target) and not op.get("host_id")
                                and op["op"] == "create" and not self._active_origin
                                and "manual_attempt" not in op and ownership.identified(op.get("manual_operation"))
                                and self._observed_origin in ("", origin))
                    if not intended:
                        raise MirrorError("target_changed", "待回传记录属于其他主电脑或来源待核对，请先核对设备。")
                    if (op.get("origin") and (op.get("peer_id") or "") != peer) or (
                            not op.get("origin") and self._observed_peer and self._observed_peer != peer):
                        raise mirror_replay.peer_changed()
                if (self._observed_origin, self._observed_target, self._observed_peer) != (origin, target, peer):
                    # A partial first pull is already tied to this installation.
                    # Remember it before transferring data, without treating
                    # the handshake as a successfully completed snapshot.
                    previous = self._observed_origin, self._observed_target, self._observed_peer
                    self._observed_origin, self._observed_target, self._observed_peer = origin, target, peer
                    try:
                        self._save_progress()
                    except MirrorError:
                        self._observed_origin, self._observed_target, self._observed_peer = previous
                        raise

            spaces = checked_spaces(call("GET", "/api/spaces", timeout=12))
            with self._lock:
                check()
                ownership.spaces(db, spaces, True, origin, now_iso())
            local = db.list_local_memory_manifest()
            scope = ownership.inventory(db, origin)
            if scope.foreign - scope.hidden:
                with self._lock:
                    check()
                    ownership.isolate(db, scope.foreign)
            manifest = read_manifest()
            if scope.foreign.intersection(manifest.versions):
                raise ownership.conflict()
            if any(not item.get("origin") for item in pending):
                # Bind before the first POST, even when its reply gets lost.
                # Retrying against a replacement installation would disclose
                # the user's local edit and could create an unrelated copy.
                with self._lock:
                    check()
                    pending = [{**item, "origin": origin, "peer_id": peer} for item in pending]
                    previous = self._state["pending_ops"]
                    self._state["pending_ops"] = list(pending)
                    try:
                        self._save_progress()
                    except MirrorError:
                        self._state["pending_ops"] = previous
                        raise
            aliases = {op["host_id"] for op in pending if op.get("host_id")}
            for item in pending:
                check()
                if item.get("host_id"):
                    continue
                mid = item["memory_id"]
                if item["op"] != "create" and mid not in scope.owned and mid not in aliases and not (
                        item["op"] == "delete" and item.get("origin") == origin
                        and (item.get("created_remote") or item.get("cancel_create"))):
                    raise ownership.conflict()
                remote = self._push_one(item, call, scopes, manifest, spaces, replay)
                self._acknowledge(item, remote, origin)
                pushed += 1
            if pushed:
                manifest = read_manifest()

            with self._lock:
                check()
                replacements = {op["memory_id"]: op["host_id"] for op in self._state["pending_ops"]}
            versions = manifest.versions
            if any(host not in versions or (mid != host and mid in versions)
                   for mid, host in replacements.items()):
                raise MirrorError("missing_replacement", "主电脑尚未提供完整副本，待回传的原记录已保留。")

            release = scope.hidden.intersection(versions)
            refresh = scope.stale.intersection(scope.owned, versions) if manifest.full else set()
            skipped = 0
            equivalent = {}

            def matches(mid, row, version):
                if not row:
                    return False
                equal = ((version.revision or equivalent.get(mid)) == row.get("revision")
                         and bool(row.get("revision")))
                return current(row, version, equivalent=equal)

            fetch = []
            for mid, version in versions.items():
                row = local.get(mid)
                bound = scope.owned.get(mid) or scope.shared.get(mid)
                if (mid in refresh or not matches(mid, row, version)
                        or (bound and row["revision"] != bound)
                        or (not bound and (mid in release or row["mirrored"]))
                        or (not version.revision and (mid in release or mid in scope.shared))):
                    fetch.append(mid)
            victims = self._retired_ids(local, manifest, replacements, scope)
            for start in range(0, len(fetch), 50):
                ids = fetch[start:start + 50]
                result = call("POST", "/api/memories/batch", {"ids": ids}, 25)
                rows = checked_batch(result, ids, manifest, spaces)
                skipped += len(ids) - len(rows)
                if not rows:
                    continue
                with self._lock:
                    check()
                    count = db.upsert_synced_memories_batch(rows, origin=origin)
                    for row in rows:
                        mid = row["memory_id"]
                        prior = local.get(mid)
                        if prior and not prior["mirrored"]:
                            # authorize_pull compares exact content before
                            # accepting a pre-existing independently owned row.
                            equivalent[mid] = prior["revision"]
                if count != len(rows):
                    raise MirrorError("incomplete_write", "镜像批次未完整保存，本轮不清理本机副本。")
                pulled += count

            if skipped:
                if not victims:
                    with self._lock:
                        check()
                        ownership.spaces(db, spaces, False, origin, now_iso())
                raise MirrorError("legacy_fusion", "旧版摘要无法核对来源，已跳过并保留本机副本，请升级主电脑。")

            # Never use a point-in-time omission for destructive cleanup after
            # the host, local queue or requested record set has changed.
            if (victims or release or refresh) and read_manifest() != manifest:
                raise MirrorError("manifest_changed", "主电脑记忆正在更新，下轮将重新核对镜像。")
            # Let the WAL reader validate the potentially large local snapshot
            # outside the write lock. Reject any subsequent local or external
            # write before reauthorizing or retiring a copy.
            saved = token = None
            if victims or fetch or release:
                token = ownership.snapshot_token(db)
                saved = db.list_local_memory_manifest()
                if (any(saved.get(mid) != local[mid] for mid in victims)
                        or any(not matches(mid, saved.get(mid), v) for mid, v in versions.items())):
                    raise MirrorError("local_changed", "本机镜像仍有差异，下轮将重新核对。")
            with self._lock, db._lock:
                check()
                if token is not None:
                    ownership.require_unchanged(db, token)
                ownership.finish(db, origin, versions, release, refresh, saved, token)
                self._verify_replacements(replacements, local)
                if victims:
                    deleted = db.soft_delete_synced_memories_batch(
                        victims, origin=origin, expected=local, replacements=replacements)
                    if deleted != len(victims):
                        raise MirrorError("cleanup_incomplete", "本机仍有待处理的镜像副本。")
                ownership.spaces(db, spaces, False, origin, now_iso())
                before = self._state.copy()
                previous = self._active_origin, self._active_target, self._active_peer
                self._active_origin, self._active_target, self._active_peer = origin, target, peer
                self._state.update(last_sync_at=now_iso(), synced_count=len(versions),
                                   failover_blocked=False, last_error="", last_error_code="", pending_ops=[])
                if not self._save_state_locked():
                    error = self._state["last_error"]
                    self._state = before
                    self._active_origin, self._active_target, self._active_peer = previous
                    raise MirrorError("state_write_failed", error)
                self._blocked.clear()
            return {"ok": True, "pushed": pushed, "pulled": pulled, "deleted": deleted, **self.status()}
        except Exception as exc:
            # Never leak remote payloads or exception text through mirror status.
            error = exc if isinstance(exc, MirrorError) else MirrorError(
                "sync_failed", "本轮同步未完成，请检查主电脑连接与本机存储空间。")
            if error.code in ("invalid_host", "invalid_peer"):
                self.block_failover()
            with self._lock:
                self._state["last_error"] = error.hint
                self._state["last_error_code"] = error.code
            return {"ok": False, "error": error.code, "pushed": pushed, "pulled": pulled,
                    "deleted": deleted, **self.status()}
        finally:
            self._sync_lock.release()
