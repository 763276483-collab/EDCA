"""Loopback callback for the authenticated tsnet listener only."""
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

VALID_SCOPES = ("memory", "chat", "mcp", "control")


def peer_connection_id(peer_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(peer_id or "")).strip("_")
    if not safe:
        safe = "unknown"
    return f"conn_link_{safe[:36]}"


def _sanitize_remote_agent(raw_agent: object) -> str:
    raw = str(raw_agent or "remote_pc").strip()
    safe = re.sub(r"[^A-Za-z0-9_.:-]", "_", raw)[:48].strip("_") or "remote_pc"
    if not safe.startswith("remote:"):
        safe = f"remote:{safe}"
    return safe


class Gateway:
    def __init__(self, directory, dispatch, sync_mcp_peer=None, health_extra=None, mirror_host_id=None):
        self.file = directory / "permissions.json"
        self.dispatch = dispatch
        self.sync_mcp_peer = sync_mcp_peer
        self.health_extra = health_extra
        self.mirror_host_id = mirror_host_id
        self.server = None
        self.recent = {}
        self._grant_lock = threading.RLock()
        self.grants = {}
        if self.file.is_file():
            try:
                saved = json.loads(self.file.read_text("utf8"))
                if isinstance(saved, dict):
                    self.grants = {k: v for k, v in saved.items()
                                   if isinstance(v, list) and all(x in VALID_SCOPES for x in v)}
            except (ValueError, OSError):
                pass

    def grant(self, body, status):
        # Serialize permission file updates. Shallow copies preserve the
        # identity of *other* peers' grants across independent changes.
        with self._grant_lock:
            self._commit_grant(body, status)

    def _commit_grant(self, body, status):
        peer, scopes = body.get("peer_id"), body.get("scopes")
        if not isinstance(peer, str) or not peer or not isinstance(scopes, list) or any(
                s not in VALID_SCOPES for s in scopes):
            raise ValueError("bad grant")
        peer_meta = None
        updated = self.grants.copy()
        if scopes:
            peers = status.get("peers") or []
            peer_meta = next((p for p in peers if p.get("id") == peer), None)
            if status.get("mode") != "tsnet" or peer_meta is None:
                raise ValueError("unknown device")
            updated[peer] = sorted(set(scopes))
        else:
            updated.pop(peer, None)
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(updated), "utf8")
        tmp.replace(self.file)
        self.grants = updated
        if self.sync_mcp_peer is not None:
            self.sync_mcp_peer(peer, "mcp" in updated.get(peer, []), peer_meta)

    def active(self, peer):
        stamp = self.recent.get(peer)
        return stamp is not None and time.monotonic() - stamp < 20

    def route(self, peer, request):
        grant = self.grants.get(peer)
        value = tuple(grant or ())
        result = self._dispatch_peer(peer, request)
        if grant is not self.grants.get(peer) or tuple(grant or ()) != value:
            # Regranting even the same scopes creates a new list. A request
            # that crossed that transition cannot carry data into the new
            # grant. Preserve the explicit, body-free rollback signal.
            if result == (403, {"error": "memory_scope_missing"}):
                return result
            return 403, {"error": "device_not_authorized"}
        return result

    def _dispatch_peer(self, peer, request):
        # The helper supplies the WhoIs identity, never trust a peer ID from JSON.
        if (peer and isinstance(request, dict) and request.get("method") == "GET"
                and request.get("path") == "/api/health"):
            self.recent[peer] = time.monotonic()
        scopes = self.grants.get(peer)
        if not scopes:
            return 403, {"error": "device_not_authorized"}
        method, raw = request["method"], request["path"]
        body = request.get("body", {})
        if not isinstance(body, dict) or not raw.startswith("/api/"):
            return 400, {"error": "bad_request"}
        url = urlsplit(raw)
        path = url.path
        # The opaque installation label is an extra consistency check, never
        # a substitute for WhoIs, grants or the per-operation allowlist.
        try:
            requested = parse_qs(url.query, keep_blank_values=True, max_num_fields=16).get("_mirror_host_id", [])
        except ValueError:
            return 400, {"error": "bad_request"}
        if "_mirror_host_id" in body:
            body = dict(body)
            requested.append(body.pop("_mirror_host_id"))
        if requested:
            if "memory" not in scopes:
                return 403, {"error": "memory_scope_missing"}
            try:
                expected = self.mirror_host_id
                if expected is None:
                    expected = (self.health_extra() or {}).get("mirror_host_id")
            except Exception:
                expected = None
            if (not expected or len(requested) != 1 or not isinstance(requested[0], str)
                    or requested[0] != expected):
                return 409, {"error": "mirror_host_changed"}
        if "_mirror_peer_id" in body:
            # A queue can outlive this PC's network identity. A retry after
            # an account change must not acquire a second receipt.
            if not peer or "memory" not in scopes:
                return 403, {"error": "memory_scope_missing"}
            from .memory_lineage import digest
            if not requested or body.get("_mirror_peer_id") != digest(["mirror-peer-v1", requested[0], peer])[:32]:
                return 409, {"error": "mirror_peer_changed"}
            body = dict(body)
            body.pop("_mirror_peer_id")
        if method == "GET" and path == "/api/health":
            payload = {"ok": True, "scopes": scopes, "mcp_ready": "mcp" in scopes}
            if self.health_extra is not None:
                try:
                    extra = self.health_extra()
                    if isinstance(extra, dict):
                        payload.update(extra)
                except Exception:
                    pass
            payload.pop("mirror_peer_id", None)
            if "memory" not in scopes:
                payload.pop("mirror_host_id", None)
                payload.pop("mirror_manual_replay", None)
            elif peer and payload.get("mirror_host_id") and payload.get("device_role", "host") == "host":
                from .memory_lineage import digest
                payload["mirror_peer_id"] = digest(["mirror-peer-v1", payload["mirror_host_id"], peer])[:32]
            return 200, payload
        if "_mirror_operation" in body or "_mirror_cancel" in body:
            # These are receipt operations on this installation only. No
            # peer, scope or host label supplied by the JSON is an identity.
            if not peer or "memory" not in scopes:
                return 403, {"error": "memory_scope_missing"}
            if method != "POST" or path != "/api/memories":
                return 400, {"error": "invalid_mirror_operation"}
            if not requested:
                return 409, {"error": "mirror_host_changed"}
            return self.dispatch(method, path, {"_linked_memory": ["1"]},
                                 {**body, "_mirror_host_id": requested[0]}, mobile_peer=peer)
        # Extended desktop operations require a separate, explicit grant on THIS PC.
        if peer and "control" in scopes:
            if path in ("/api/settings", "/api/pause"):
                allowed = {"is_paused", "private_mode", "paused_until", "theme", "close_to_tray",
                           "experimental_k3_enabled", "auto_connect_enabled", "autostart_enabled"}
                if path == "/api/settings" and method == "PATCH":
                    toggles = {"close_to_tray", "experimental_k3_enabled", "auto_connect_enabled", "autostart_enabled"}
                    if not body or any((k not in toggles or type(v) is not bool) and
                                       not (k == "theme" and v in ("light","dark","system")) for k, v in body.items()):
                        return 400, {"error": "不支持此电脑设置"}
                elif path == "/api/pause" and method == "POST":
                    if set(body) != {"mode"} or body["mode"] not in ("15m", "manual", "private", "resume"):
                        return 400, {"error": "暂停参数无效"}
                elif not (method == "GET" and path == "/api/settings"):
                    return 403, {"error": "operation_not_allowed"}
                code, result = self.dispatch(method, path, {}, body)
                if code != 200:
                    return code, {"error": "电脑设置操作失败"}
                return 200, {"settings": {k: v for k, v in result["settings"].items() if k in allowed},
                             "bge": {"ready": (result.get("bge") or {}).get("status")=="ready"},
                             "uie": {"ready": (result.get("uie") or {}).get("status")=="ready"},
                             "autostart": {"ok": (result.get("autostart") or {}).get("ok", True)}}
            if method == "GET" and path == "/api/connections/catalog":
                code, result = self.dispatch(method, path, {}, {})
                fields = ("display_name", "agent_type", "status", "authorized", "last_handshake_at")
                return code, {"connections": [{k: row.get(k) for k in fields} for row in result.get("connections", [])]}
            if "memory" in scopes:
                memory_tools = {
                    "GET": r"/api/(?:sessions(?:/[^/]+/messages)?|recuration/jobs)",
                    "POST": r"/api/(?:spaces|sessions/[^/]+/exclude|curation/(?:prepare|prompt|models|run|review|save|discard)|recuration/jobs(?:/[\w-]+/(?:pause|resume|next-batch|preview|apply|rollback))?)",
                    "DELETE": r"/api/sessions/[^/]+",
                }
                if method in memory_tools and re.fullmatch(memory_tools[method], path):
                    return self.dispatch(method, path, parse_qs(url.query, max_num_fields=12), body, url_encoded=True)
                if "chat" in scopes:
                    experience = {
                        "GET": r"(?:overview|sources|memories)", "PATCH": "config",
                        "POST": r"(?:run|cancel|runs/[\w-]+/(?:apply|discard))", "DELETE": r"runs/[\w-]+",
                    }
                    if method in experience and re.fullmatch("/api/experience/" + experience[method], path):
                        return self.dispatch(method, path, parse_qs(url.query, max_num_fields=12), body)
            if "chat" in scopes and method == "PATCH" and re.fullmatch(r"/api/groups/grp_[\w-]+/policy", path):
                if set(body) - {"allow_network", "confirm_tool_install", "extra_workspaces"}:
                    return 400, {"error": "不支持此权限设置"}
                dirs = body.get("extra_workspaces", [])
                if (not isinstance(dirs, list) or len(dirs) > 16 or
                        any(not isinstance(s, str) or not s.strip() or len(s)>512 for s in dirs) or
                        any(type(v) is not bool for k,v in body.items() if k != "extra_workspaces")):
                    return 400, {"error": "群权限设置无效"}
                return self.dispatch(method, path, {}, body)
        if "mcp" in scopes:
            if method == "GET" and path == "/api/spaces":
                return self.dispatch("GET", "/api/spaces", {"_linked_memory": ["1"]}, {})
            if method == "POST" and path in (
                "/api/agent/handshake",
                "/api/agent/retrieve",
                "/api/agent/fragment",
                "/api/agent/ingest",
            ):
                cid = peer_connection_id(peer)
                if self.sync_mcp_peer is not None:
                    self.sync_mcp_peer(peer, True, None)
                safe_agent = _sanitize_remote_agent(body.get("agent_type"))
                if path == "/api/agent/handshake":
                    return self.dispatch("POST", path, {}, {"connection_id": cid})
                if path == "/api/agent/retrieve":
                    allowed_keys = ("query", "spaces", "recent_history", "session_id", "explicit_search", "query_time", "as_of", "focus_tags")
                    clean = {k: body[k] for k in allowed_keys if k in body}
                    clean["connection_id"] = cid
                    clean["agent_type"] = safe_agent
                    return self.dispatch("POST", path, {}, clean)
                if path == "/api/agent/fragment":
                    return self.dispatch("POST", path, {}, {
                        "connection_id": cid,
                        "agent_type": safe_agent,
                        "memory_id": str(body.get("memory_id") or ""),
                    })
                if path == "/api/agent/ingest":
                    allowed_keys = (
                        "session_id", "space_id", "turn_key", "turn_key_source",
                        "event_key", "event_key_source", "operation_id", "weak_identity",
                        "role", "text", "msg_version",
                        "keywords", "category", "importance", "confidence", "entities", "curation_status",
                    )
                    clean = {k: body[k] for k in allowed_keys if k in body}
                    clean["connection_id"] = cid
                    clean["agent_type"] = safe_agent
                    ch = str(body.get("source_channel") or "mcp").strip()
                    clean["source_channel"] = ch if ch in ("mcp", "hook") else "mcp"
                    return self.dispatch("POST", path, {}, clean)
        if "memory" in scopes and (
            (method == "GET" and (
                path in ("/api/spaces", "/api/memories", "/api/memories/manifest", "/api/memories/graph") or
                re.fullmatch(r"/api/memories/[\w-]+", path)
            )) or
            (method == "POST" and (
                path in ("/api/memories", "/api/memories/batch", "/api/memories/fuse", "/api/memories/fuse/preview") or
                re.fullmatch(r"/api/memories/[\w-]+/pin", path)
            )) or
            (method == "PATCH" and re.fullmatch(r"/api/memories/[\w-]+/metadata", path)) or
            (method == "DELETE" and re.fullmatch(r"/api/memories/[\w-]+", path))
        ):
            if method == "PATCH" and "pinned" in body:
                if set(body) != {"pinned"} or type(body["pinned"]) is not bool:
                    return 400, {"error": "invalid_pin"}
                return self.dispatch("POST", path[:-len("metadata")] + "pin", {"_linked_memory": ["1"]}, body)
            if method == "DELETE":
                return self.dispatch(method, path, {"_linked_memory": ["1"]}, {"mode": "memory_only"})
            params = parse_qs(url.query, max_num_fields=16)
            params.pop("_mirror_host_id", None)
            params["_linked_memory"] = ["1"]
            return self.dispatch(method, path, params, body)
        if "chat" in scopes:
            if peer and method in ("GET", "POST", "DELETE") and re.fullmatch(
                    r"/api/study/turns/[a-f0-9-]{36}", path):
                return self.dispatch(method, path, {}, body, mobile_peer=peer)
            if ("memory" in scopes and method == "POST" and
                    re.fullmatch(r"/api/groups/grp_[\w-]+/summarize-handoff", path)):
                return self.dispatch(method, path, {}, {k: v for k,v in body.items() if k in ("member_id","new_lead_member_id")})
            if peer and re.fullmatch(r"/api/mobile/v1/groups/grp_[\w-]+/(?:capabilities|policy|messages|uploads(?:/[a-f0-9]{32}/(?:chunk|finish|cancel))?|missions/gmis_[\w-]+/(?:topup|resume|cancel))", path):
                return self.dispatch(method, path, {}, body, mobile_peer=peer)
            if method == "GET" and (
                path == "/api/spaces"
                or path == "/api/groups"
                or path == "/api/groups/agents"
                or path == "/api/groups/models"
                or path == "/api/groups/sessions"
                or path == "/api/groups/quotas"
                or path == "/api/usage/report"
                or re.fullmatch(r"/api/groups/grp_[\w-]+", path)
                or re.fullmatch(r"/api/groups/grp_[\w-]+/(schedules|goals)", path)
            ):
                params = parse_qs(url.query, max_num_fields=12)
                if path == "/api/spaces":
                    params["_linked_memory"] = ["1"]
                return self.dispatch(method, path, params, {})
            if method == "POST" and path == "/api/groups":
                allowed_create_keys = (
                    "name",
                    "description",
                    "workspace_dir",
                    "space_id",
                    "access_mode",
                    "max_rounds",
                    "auto_save_memory",
                    "members",
                )
                clean_g = {k: body[k] for k in allowed_create_keys if k in body}
                return self.dispatch(method, path, {}, clean_g)
            if method == "PATCH" and re.fullmatch(r"/api/groups/grp_[\w-]+", path):
                allowed_group_patch_keys = (
                    "name",
                    "description",
                    "workspace_dir",
                    "space_id",
                    "access_mode",
                    "max_rounds",
                    "auto_save_memory",
                )
                clean_gp = {k: body[k] for k in allowed_group_patch_keys if k in body}
                if not clean_gp:
                    return 400, {"error": "invalid_group_patch"}
                return self.dispatch(method, path, {}, clean_gp)
            if method == "DELETE" and re.fullmatch(r"/api/groups/grp_[\w-]+", path):
                return self.dispatch(method, path, {}, {})
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/members", path):
                allowed_member_keys = (
                    "agent_type",
                    "display_name",
                    "role",
                    "specialty",
                    "session_id",
                    "session_title",
                    "model_override",
                    "enabled",
                )
                clean_m = {k: body[k] for k in allowed_member_keys if k in body}
                return self.dispatch(method, path, {}, clean_m)
            if method == "PATCH" and re.fullmatch(r"/api/groups/grp_[\w-]+/members/[\w-]+", path):
                allowed_member_patch_keys = (
                    "display_name",
                    "role",
                    "specialty",
                    "session_id",
                    "session_title",
                    "model_override",
                    "enabled",
                )
                clean_mp = {k: body[k] for k in allowed_member_patch_keys if k in body}
                if not clean_mp:
                    return 400, {"error": "invalid_member_patch"}
                return self.dispatch(method, path, {}, clean_mp)
            if method == "DELETE" and re.fullmatch(r"/api/groups/grp_[\w-]+/members/[\w-]+", path):
                return self.dispatch(method, path, {}, {})
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/members/[\w-]+/(compact|reset-session)", path):
                return self.dispatch(method, path, {}, {})
            if method == "POST" and path == "/api/usage/refresh":
                clean_u = {k: body[k] for k in ("year", "source", "rebuild") if k in body}
                return self.dispatch(method, path, {}, clean_u)
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/(messages|cancel)", path):
                allowed_msg_keys = (
                    "content",
                    "target_member_id",
                    "mode",
                    "council_rounds",
                    "max_steps",
                    "budget_minutes",
                    "delivery_mode",
                )
                return self.dispatch(method, path, {}, {k: body[k] for k in allowed_msg_keys if k in body})
            if method == "PATCH" and re.fullmatch(r"/api/groups/grp_[\w-]+/wakeup-policy", path):
                allowed_policy_keys = (
                    "quota_auto_wakeup",
                    "quota_wakeup_buffer_minutes",
                    "quota_fallback_wait_minutes",
                )
                clean_p = {k: body[k] for k in allowed_policy_keys if k in body}
                if not clean_p:
                    return 400, {"error": "invalid_wakeup_policy"}
                return self.dispatch(method, path, {}, clean_p)
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/queue/clear", path):
                return self.dispatch(method, path, {}, {})
            if method == "DELETE" and re.fullmatch(r"/api/groups/grp_[\w-]+/queue/gq_[\w-]+", path):
                return self.dispatch(method, path, {}, {})
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/queue/gq_[\w-]+/promote", path):
                return self.dispatch(method, path, {}, {})
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/(schedules|goals)", path):
                return self.dispatch(method, path, {}, body)
            if method in ("PATCH", "DELETE") and re.fullmatch(r"/api/groups/grp_[\w-]+/(schedules/gsched_[\w-]+|goals/ggoal_[\w-]+)", path):
                return self.dispatch(method, path, {}, body)
            if method == "POST" and re.fullmatch(r"/api/groups/grp_[\w-]+/schedules/gsched_[\w-]+/run", path):
                return self.dispatch(method, path, {}, {})
            if "memory" in scopes and method == "POST" and re.fullmatch(
                    r"/api/groups/grp_[\w-]+/messages/[\w-]+/save-memory", path):
                return self.dispatch(method, path, {}, body)
        return 403, {"error": "operation_not_allowed"}

    def start(self):
        self.stop()
        key = secrets.token_urlsafe(32)
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.connection.settimeout(10)
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if (self.path != "/request" or gateway.server is not self.server or
                            not secrets.compare_digest(self.headers.get("X-Link-Key", ""), key)):
                        # Drain only a bounded loopback request. Closing a TCP socket with
                        # unread data can reset it on Windows before the 403 arrives.
                        if 0 < size <= 131072:
                            self.rfile.read(size)
                        code, data = 403, {"error": "forbidden"}
                    elif not 0 < size <= 131072:
                        code, data = 413, {"error": "invalid_request_size"}
                    else:
                        code, data = gateway.route(self.headers.get("X-Link-Peer"), json.loads(self.rfile.read(size)))
                    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
                    if len(raw) > 8 << 20:
                        code, raw = 413, b'{"error":"response_too_large"}'
                except (KeyError, TypeError, ValueError, AttributeError):
                    code, raw = 400, b'{"error":"invalid_request"}'
                except Exception:
                    code, raw = 500, b'{"error":"request_failed"}'
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        return self.server.server_port, key

    def stop(self):
        server, self.server = self.server, None
        self.recent.clear()
        if server:
            server.shutdown()
            server.server_close()
