"""Isolated Streamable HTTP Remote MCP Server + OAuth 2.1 (PKCE + DCR) for ChatGPT & Remote Clients.

Security architecture:
- Runs on a dedicated loopback port (default 127.0.0.1:47822), OFF by default.
- NEVER exposes local desktop management APIs (/api/*), UI, or SQLite DB.
- Exposes ONLY Streamable HTTP /mcp, OAuth 2.1 discovery/consent/token endpoints, and minimal /health.
- All tool calls route through the local EDCA daemon using a dedicated connection_id (conn_chatgpt_web),
  strictly enforcing space authorization, private mode, redaction, and instant token revocation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

from .mcp_server import LocalDaemonClient, handle_jsonrpc_message

_TRYCF_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    if not code_verifier or not code_challenge:
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return hmac.compare_digest(_b64url(digest), code_challenge)


def _derive_origin(headers: Any, configured_public_url: str, fallback_port: int) -> str:
    if configured_public_url and configured_public_url.strip():
        u = configured_public_url.strip().rstrip("/")
        if u.endswith("/mcp"):
            u = u[:-4].rstrip("/")
        return u
    xf_proto = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
    xf_host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip()
    if xf_host:
        proto = xf_proto or ("https" if not xf_host.startswith("127.0.0.1") and not xf_host.startswith("localhost") else "http")
        return f"{proto}://{xf_host}"
    return f"http://127.0.0.1:{fallback_port}"


class RemoteMCPManager:
    """Lifecycle & revocable OAuth 2.1 / Bearer auth manager for EDCA Remote Streamable HTTP MCP."""

    def __init__(
        self,
        data_dir: str,
        get_settings: Callable[[], Dict[str, Any]],
        update_settings: Callable[[Dict[str, Any]], Dict[str, Any]],
        get_connection: Callable[[str], Optional[Dict[str, Any]]],
    ) -> None:
        self.data_dir = data_dir
        self._get_settings = get_settings
        self._update_settings = update_settings
        self._get_connection = get_connection
        self._lock = threading.RLock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._actual_port: int = 47822
        self._running: bool = False
        self._started_at: Optional[str] = None
        self._last_error: Optional[str] = None

        # Ephemeral OAuth 2.1 state (codes, registered DCR clients, active MCP sessions)
        self._dcr_clients: Dict[str, Dict[str, Any]] = {}
        self._auth_codes: Dict[str, Dict[str, Any]] = {}
        self._sessions: Dict[str, float] = {}

        # Optional managed cloudflared quick-tunnel subprocess
        self._tunnel_proc: Optional[subprocess.Popen[str]] = None
        self._tunnel_url: str = ""
        self._tunnel_error: Optional[str] = None

        self._ensure_credentials()

    def _ensure_credentials(self) -> Dict[str, Any]:
        st = self._get_settings()
        patch: Dict[str, Any] = {}
        if not st.get("remote_mcp_connection_id"):
            patch["remote_mcp_connection_id"] = "conn_chatgpt_web"
        if not st.get("remote_mcp_port"):
            patch["remote_mcp_port"] = 47822
        if not st.get("remote_mcp_passcode"):
            patch["remote_mcp_passcode"] = f"EDCA-{secrets.token_hex(3).upper()}"
        if not st.get("remote_mcp_bearer_token"):
            patch["remote_mcp_bearer_token"] = "edca_rm_" + secrets.token_urlsafe(32)
        if not st.get("remote_mcp_oauth_client_id"):
            patch["remote_mcp_oauth_client_id"] = "edca_chatgpt_" + secrets.token_hex(6)
        if not st.get("remote_mcp_oauth_client_secret"):
            patch["remote_mcp_oauth_client_secret"] = "edca_sec_" + secrets.token_urlsafe(24)
        if "remote_mcp_tokens" not in st or not isinstance(st.get("remote_mcp_tokens"), list):
            patch["remote_mcp_tokens"] = []
        if "remote_mcp_enabled" not in st:
            patch["remote_mcp_enabled"] = False
        if patch:
            st = self._update_settings(patch)
        return st

    def _active_public_base(self) -> str:
        st = self._get_settings()
        pub = str(st.get("remote_mcp_public_url") or "").strip().rstrip("/")
        if pub.endswith("/mcp"):
            pub = pub[:-4].rstrip("/")
        if pub:
            return pub
        if self._tunnel_url:
            return self._tunnel_url.rstrip("/")
        return ""

    def validate_bearer(self, auth_header: Optional[str]) -> bool:
        if not auth_header or not auth_header.startswith("Bearer "):
            return False
        token = auth_header[7:].strip()
        if not token:
            return False
        with self._lock:
            st = self._get_settings()
            if not self._running:
                return False
            # Check static revocable bearer token
            static_tok = str(st.get("remote_mcp_bearer_token") or "")
            if static_tok and hmac.compare_digest(token, static_tok):
                return True
            # Check OAuth-issued tokens
            now = time.time()
            for entry in st.get("remote_mcp_tokens", []):
                if not isinstance(entry, dict):
                    continue
                if entry.get("expires_at", 0) > now and hmac.compare_digest(token, str(entry.get("token", ""))):
                    return True
        return False

    def issue_oauth_token(self, client_id: str, scope: str = "edca:memory") -> Dict[str, Any]:
        with self._lock:
            tok = "edca_oa_" + secrets.token_urlsafe(32)
            expires_in = 86400 * 30  # 30 days (revocable anytime from desktop UI)
            now = time.time()
            st = self._get_settings()
            tokens = [t for t in st.get("remote_mcp_tokens", []) if isinstance(t, dict) and t.get("expires_at", 0) > now]
            tokens.append({"token": tok, "client_id": client_id, "scope": scope, "issued_at": now, "expires_at": now + expires_in})
            self._update_settings({"remote_mcp_tokens": tokens[-20:]})
            return {"access_token": tok, "token_type": "Bearer", "expires_in": expires_in, "scope": scope}

    def revoke_all_credentials(self) -> Dict[str, Any]:
        with self._lock:
            self._auth_codes.clear()
            self._sessions.clear()
            self._update_settings({
                "remote_mcp_tokens": [],
                "remote_mcp_passcode": f"EDCA-{secrets.token_hex(3).upper()}",
                "remote_mcp_bearer_token": "edca_rm_" + secrets.token_urlsafe(32),
                "remote_mcp_oauth_client_secret": "edca_sec_" + secrets.token_urlsafe(24),
            })
            return self.status()

    def set_public_url(self, public_url: str) -> Dict[str, Any]:
        clean = public_url.strip().rstrip("/")
        if clean.endswith("/mcp"):
            clean = clean[:-4].rstrip("/")
        self._update_settings({"remote_mcp_public_url": clean})
        return self.status()

    def start(self, port: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            st = self._ensure_credentials()
            if self._running and self._server is not None:
                return self.status()
            target_port = int(port if port is not None else st.get("remote_mcp_port", 47822))
            manager = self

            class RemoteHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _cors_headers(self) -> None:
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version")
                    self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, WWW-Authenticate")

                def _send_bytes(self, code: int, body: bytes, ctype: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
                    self.send_response(code)
                    self._cors_headers()
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    if extra_headers:
                        for k, v in extra_headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    if body:
                        self.wfile.write(body)

                def _send_json(self, code: int, obj: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None) -> None:
                    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    self._send_bytes(code, raw, "application/json; charset=utf-8", extra_headers)

                def _origin(self) -> str:
                    return _derive_origin(self.headers, manager._active_public_base(), manager._actual_port)

                def do_OPTIONS(self) -> None:
                    self._send_bytes(204, b"", "text/plain")

                def do_GET(self) -> None:
                    parsed = urlparse(self.path)
                    path = parsed.path.rstrip("/") or "/"
                    origin = self._origin()

                    if path == "/health":
                        self._send_json(200, {"ok": True, "service": "edca-remote-mcp", "transport": "streamable-http"})
                        return

                    if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                        self._send_json(200, {
                            "resource": f"{origin}/mcp",
                            "authorization_servers": [origin],
                            "bearer_methods_supported": ["header"],
                            "scopes_supported": ["edca:memory"],
                        })
                        return

                    if path == "/.well-known/oauth-authorization-server":
                        self._send_json(200, {
                            "issuer": origin,
                            "authorization_endpoint": f"{origin}/oauth/authorize",
                            "token_endpoint": f"{origin}/oauth/token",
                            "registration_endpoint": f"{origin}/oauth/register",
                            "response_types_supported": ["code"],
                            "grant_types_supported": ["authorization_code"],
                            "code_challenge_methods_supported": ["S256"],
                            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
                            "scopes_supported": ["edca:memory"],
                        })
                        return

                    if path == "/oauth/authorize":
                        qs = parse_qs(parsed.query)
                        client_id = qs.get("client_id", [""])[0]
                        redirect_uri = qs.get("redirect_uri", [""])[0]
                        state = qs.get("state", [""])[0]
                        code_challenge = qs.get("code_challenge", [""])[0]
                        code_challenge_method = qs.get("code_challenge_method", ["S256"])[0]
                        scope = qs.get("scope", ["edca:memory"])[0]
                        if not client_id or not redirect_uri:
                            self._send_json(400, {"error": "invalid_request", "error_description": "Missing client_id or redirect_uri"})
                            return
                        page = (
                            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
                            "<title>EDCA Desktop 远程接入授权</title>"
                            "<style>body{font-family:system-ui,sans-serif;background:#f7f7fa;color:#202333;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}"
                            ".card{background:#fff;border:1px solid #d3d5e2;border-radius:14px;max-width:440px;width:100%;padding:24px;box-shadow:0 16px 40px rgba(15,23,42,.12)}"
                            "h2{margin:0 0 8px;font-size:18px}p{font-size:13px;color:#565b72;line-height:1.6}"
                            "input[type=text]{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d3d5e2;border-radius:8px;font-size:15px;margin:10px 0 14px}"
                            "button{width:100%;background:#6951c7;color:#fff;border:none;border-radius:8px;padding:11px;font-size:14px;font-weight:600;cursor:pointer}"
                            "</style></head><body><div class='card'>"
                            "<h2>授权 ChatGPT 访问本机 EDCA 记忆</h2>"
                            "<p>仅允许调用 4 个受控 MCP 工具（检索 / 读原文 / 保存 / 自检），不暴露本地管理后台与数据库。你可以随时在 EDCA 桌面端撤销授权。</p>"
                            "<form method='POST' action='/oauth/authorize'>"
                            f"<input type='hidden' name='client_id' value='{html.escape(client_id)}'/>"
                            f"<input type='hidden' name='redirect_uri' value='{html.escape(redirect_uri)}'/>"
                            f"<input type='hidden' name='state' value='{html.escape(state)}'/>"
                            f"<input type='hidden' name='code_challenge' value='{html.escape(code_challenge)}'/>"
                            f"<input type='hidden' name='code_challenge_method' value='{html.escape(code_challenge_method)}'/>"
                            f"<input type='hidden' name='scope' value='{html.escape(scope)}'/>"
                            "<label style='font-size:13px;font-weight:600'>请输入 EDCA 桌面端显示的远程授权口令（Passcode）：</label>"
                            "<input type='text' name='passcode' placeholder='例如 EDCA-A1B2C3' required autofocus/>"
                            "<button type='submit'>批准连接并跳回 ChatGPT</button>"
                            "</form></div></body></html>"
                        )
                        self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
                        return

                    if path == "/mcp":
                        if not manager.validate_bearer(self.headers.get("Authorization")):
                            self._send_json(
                                401,
                                {"error": "unauthorized", "message": "Valid Bearer token or OAuth 2.1 authorization required"},
                                {"WWW-Authenticate": f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'},
                            )
                            return
                        # Streamable HTTP: server does not push unsolicited SSE streams on GET
                        self._send_json(405, {"error": "method_not_allowed", "message": "Use POST /mcp for JSON-RPC requests."})
                        return

                    self._send_json(404, {"error": "not_found"})

                def do_DELETE(self) -> None:
                    parsed = urlparse(self.path)
                    path = parsed.path.rstrip("/") or "/"
                    if path == "/mcp":
                        if not manager.validate_bearer(self.headers.get("Authorization")):
                            self._send_json(401, {"error": "unauthorized"})
                            return
                        sid = self.headers.get("Mcp-Session-Id")
                        if sid:
                            with manager._lock:
                                manager._sessions.pop(sid, None)
                        self._send_json(200, {"closed": True})
                        return
                    self._send_json(404, {"error": "not_found"})

                def do_POST(self) -> None:
                    parsed = urlparse(self.path)
                    path = parsed.path.rstrip("/") or "/"
                    origin = self._origin()
                    clen = int(self.headers.get("Content-Length", "0") or "0")
                    if clen > 2 * 1024 * 1024:
                        self._send_json(413, {"error": "payload_too_large"})
                        return
                    raw_body = self.rfile.read(clen) if clen > 0 else b""

                    if path == "/oauth/register":
                        try:
                            req = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                        except Exception:
                            self._send_json(400, {"error": "invalid_client_metadata"})
                            return
                        cid = "edca_dcr_" + secrets.token_hex(8)
                        rec = {
                            "client_id": cid,
                            "client_name": req.get("client_name", "ChatGPT"),
                            "redirect_uris": req.get("redirect_uris", []),
                            "grant_types": req.get("grant_types", ["authorization_code"]),
                            "response_types": req.get("response_types", ["code"]),
                            "token_endpoint_auth_method": req.get("token_endpoint_auth_method", "none"),
                            "client_id_issued_at": int(time.time()),
                        }
                        with manager._lock:
                            manager._dcr_clients[cid] = rec
                        self._send_json(201, rec)
                        return

                    if path == "/oauth/authorize":
                        form = parse_qs(raw_body.decode("utf-8", errors="ignore"))
                        passcode = (form.get("passcode", [""])[0]).strip()
                        client_id = (form.get("client_id", [""])[0]).strip()
                        redirect_uri = (form.get("redirect_uri", [""])[0]).strip()
                        state = (form.get("state", [""])[0]).strip()
                        code_challenge = (form.get("code_challenge", [""])[0]).strip()
                        scope = (form.get("scope", ["edca:memory"])[0]).strip() or "edca:memory"
                        expected = str(manager._get_settings().get("remote_mcp_passcode") or "")
                        if not expected or not hmac.compare_digest(passcode.upper(), expected.upper()):
                            self._send_bytes(
                                403,
                                "<html><meta charset='utf-8'/><body><h3>授权口令错误</h3><p>请核对 EDCA 桌面端「ChatGPT 远程接入」中显示的口令后返回重试。</p></body></html>".encode("utf-8"),
                                "text/html; charset=utf-8",
                            )
                            return
                        code = "edca_code_" + secrets.token_urlsafe(24)
                        with manager._lock:
                            manager._auth_codes[code] = {
                                "client_id": client_id,
                                "redirect_uri": redirect_uri,
                                "code_challenge": code_challenge,
                                "scope": scope,
                                "expires_at": time.time() + 300,
                            }
                        q = {"code": code}
                        if state:
                            q["state"] = state
                        sep = "&" if "?" in redirect_uri else "?"
                        self._send_bytes(302, b"", "text/plain", {"Location": f"{redirect_uri}{sep}{urlencode(q)}"})
                        return

                    if path == "/oauth/token":
                        ctype = (self.headers.get("Content-Type") or "").lower()
                        if "application/json" in ctype:
                            try:
                                params = json.loads(raw_body.decode("utf-8"))
                            except Exception:
                                self._send_json(400, {"error": "invalid_request"})
                                return
                        else:
                            qs = parse_qs(raw_body.decode("utf-8", errors="ignore"))
                            params = {k: v[0] for k, v in qs.items() if v}

                        if params.get("grant_type") != "authorization_code":
                            self._send_json(400, {"error": "unsupported_grant_type"})
                            return
                        code = str(params.get("code") or "")
                        with manager._lock:
                            entry = manager._auth_codes.pop(code, None)
                        if not entry or time.time() > entry["expires_at"]:
                            self._send_json(400, {"error": "invalid_grant", "error_description": "Code expired or invalid"})
                            return
                        if entry.get("code_challenge"):
                            verifier = str(params.get("code_verifier") or "")
                            if not _verify_pkce_s256(verifier, entry["code_challenge"]):
                                self._send_json(400, {"error": "invalid_grant", "error_description": "PKCE verification failed"})
                                return
                        tok_resp = manager.issue_oauth_token(entry["client_id"], entry.get("scope", "edca:memory"))
                        self._send_json(200, tok_resp)
                        return

                    if path == "/mcp":
                        if not manager.validate_bearer(self.headers.get("Authorization")):
                            self._send_json(
                                401,
                                {"error": "unauthorized", "message": "Valid Bearer token or OAuth 2.1 authorization required"},
                                {"WWW-Authenticate": f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'},
                            )
                            return
                        try:
                            msg = json.loads(raw_body.decode("utf-8-sig"))
                        except Exception:
                            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error. Expected UTF-8 JSON."}})
                            return

                        st = manager._get_settings()
                        cid = str(st.get("remote_mcp_connection_id") or "conn_chatgpt_web")
                        conn = manager._get_connection(cid)
                        if conn is None or not conn.get("authorized") or conn.get("status") != "connected":
                            self._send_json(403, {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None, "error": {"code": -32001, "message": "ChatGPT remote connection is not authorized or is disconnected in EDCA Desktop."}})
                            return

                        local_client = LocalDaemonClient(data_dir=manager.data_dir, timeout_sec=15.0)
                        remote_da_enabled = bool(st.get("desktop_assistant_enabled") and st.get("desktop_assistant_remote_enabled"))
                        remote_da_propose = bool(remote_da_enabled and st.get("desktop_assistant_remote_propose_enabled"))
                        resp = None
                        if isinstance(msg, dict) and remote_da_enabled:
                            method_name = msg.get("method")
                            params_obj = msg.get("params") or {}
                            if method_name == "tools/call" and isinstance(params_obj, dict):
                                req_tool = str(params_obj.get("name") or "")
                                if req_tool in ("desktop_status", "overlay_message", "desktop_stop", "desktop_propose", "desktop_observe", "desktop_point", "desktop_result"):
                                    da_res = local_client.call(
                                        "POST",
                                        "/api/desktop-assistant/remote-tool",
                                        {"name": req_tool, "arguments": params_obj.get("arguments") or {}},
                                    )
                                    is_err = bool(da_res.get("error") or da_res.get("ok") is False)
                                    resp = {
                                        "jsonrpc": "2.0",
                                        "id": msg.get("id"),
                                        "result": {
                                            "content": [{"type": "text", "text": json.dumps(da_res, ensure_ascii=False)}],
                                            "isError": is_err,
                                        },
                                    }
                        if resp is None:
                            resp = handle_jsonrpc_message(msg, cid, "chatgpt_web", local_client)
                        if resp is not None and remote_da_enabled and isinstance(msg, dict) and msg.get("method") == "tools/list":
                            from .desktop_assistant.tools import get_remote_desktop_tools_schema
                            extra_tools = get_remote_desktop_tools_schema(allow_propose=remote_da_propose)
                            tools_list = resp.get("result", {}).get("tools")
                            if isinstance(tools_list, list):
                                existing_names = {t.get("name") for t in tools_list if isinstance(t, dict)}
                                for et in extra_tools:
                                    if et.get("name") not in existing_names:
                                        tools_list.append(et)
                        if resp is None:
                            # JSON-RPC notification (e.g., notifications/initialized)
                            self._send_bytes(202, b"", "application/json")
                            return

                        extra: Dict[str, str] = {}
                        if isinstance(msg, dict) and msg.get("method") == "initialize":
                            sid = "edca_sess_" + secrets.token_hex(12)
                            with manager._lock:
                                manager._sessions[sid] = time.time()
                            extra["Mcp-Session-Id"] = sid
                        elif self.headers.get("Mcp-Session-Id"):
                            extra["Mcp-Session-Id"] = self.headers["Mcp-Session-Id"]

                        accept = (self.headers.get("Accept") or "").lower()
                        if "text/event-stream" in accept and "application/json" not in accept:
                            payload = f"event: message\ndata: {json.dumps(resp, ensure_ascii=False)}\n\n".encode("utf-8")
                            self._send_bytes(200, payload, "text/event-stream; charset=utf-8", extra)
                        else:
                            self._send_json(200, resp, extra)
                        return

                    self._send_json(404, {"error": "not_found"})

            try:
                srv = ThreadingHTTPServer(("127.0.0.1", target_port), RemoteHandler)
                self._server = srv
                self._actual_port = int(srv.server_address[1])
                self._running = True
                self._started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._last_error = None
                self._thread = threading.Thread(target=srv.serve_forever, daemon=True, name="edca-remote-mcp")
                self._thread.start()
                self._update_settings({"remote_mcp_enabled": True, "remote_mcp_port": self._actual_port})
            except Exception as exc:
                self._running = False
                self._last_error = f"{type(exc).__name__}: {exc}"
            return self.status()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self.stop_cloudflared_tunnel()
            if self._server is not None:
                try:
                    self._server.shutdown()
                    self._server.server_close()
                except Exception:
                    pass
                self._server = None
            self._running = False
            self._sessions.clear()
            self._update_settings({"remote_mcp_enabled": False})
            return self.status()

    def start_cloudflared_tunnel(self) -> Dict[str, Any]:
        with self._lock:
            if not self._running:
                self.start()
            exe = shutil.which("cloudflared") or shutil.which("cloudflared.exe")
            if not exe:
                self._tunnel_error = "未在本机 PATH 检测到 cloudflared。请先安装 Cloudflare Tunnel（winget install Cloudflare.cloudflared）后重试，或使用任意 HTTPS 隧道转发至本机端口。"
                return self.status()
            if self._tunnel_proc and self._tunnel_proc.poll() is None and self._tunnel_url:
                return self.status()
            self.stop_cloudflared_tunnel()
            self._tunnel_error = None
            self._tunnel_url = ""
            win_kwargs: Dict[str, Any] = {}
            if os.name == "nt":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
                win_kwargs = {
                    "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    "startupinfo": si,
                }
            try:
                proc = subprocess.Popen(
                    [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self._actual_port}"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    **win_kwargs,
                )
                self._tunnel_proc = proc

                def _reader() -> None:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        m = _TRYCF_RE.search(line)
                        if m:
                            with self._lock:
                                self._tunnel_url = m.group(0)
                                self._tunnel_error = None
                            break

                threading.Thread(target=_reader, daemon=True, name="edca-cloudflared-watch").start()
                deadline = time.time() + 12.0
                while time.time() < deadline:
                    if self._tunnel_url or proc.poll() is not None:
                        break
                    time.sleep(0.25)
                if not self._tunnel_url:
                    self._tunnel_error = "cloudflared 已启动但 12 秒内未获取到 trycloudflare.com 域名，请检查网络连接或手动运行命令查看输出。"
            except Exception as exc:
                self._tunnel_error = f"{type(exc).__name__}: {exc}"
            return self.status()

    def stop_cloudflared_tunnel(self) -> None:
        if self._tunnel_proc is not None:
            try:
                self._tunnel_proc.terminate()
                self._tunnel_proc.wait(timeout=3)
            except Exception:
                try:
                    self._tunnel_proc.kill()
                except Exception:
                    pass
            self._tunnel_proc = None
        self._tunnel_url = ""

    def status(self) -> Dict[str, Any]:
        with self._lock:
            st = self._ensure_credentials()
            cid = str(st.get("remote_mcp_connection_id") or "conn_chatgpt_web")
            conn = self._get_connection(cid)
            now = time.time()
            active_tokens = [t for t in st.get("remote_mcp_tokens", []) if isinstance(t, dict) and t.get("expires_at", 0) > now]
            pub_base = self._active_public_base()
            local_url = f"http://127.0.0.1:{self._actual_port}/mcp"
            mcp_url = f"{pub_base}/mcp" if pub_base else ""
            tunnel_alive = bool(self._tunnel_proc and self._tunnel_proc.poll() is None)
            cf_bin = shutil.which("cloudflared") or shutil.which("cloudflared.exe")
            return {
                "enabled": bool(st.get("remote_mcp_enabled", False)),
                "running": self._running,
                "port": self._actual_port,
                "local_url": local_url,
                "public_base_url": pub_base,
                "mcp_endpoint_url": mcp_url,
                "connection_id": cid,
                "connection_authorized": bool(conn and conn.get("authorized") and conn.get("status") == "connected"),
                "allowed_spaces": conn.get("allowed_spaces", []) if conn else [],
                "passcode": st.get("remote_mcp_passcode", ""),
                "bearer_token": st.get("remote_mcp_bearer_token", ""),
                "oauth_client_id": st.get("remote_mcp_oauth_client_id", ""),
                "oauth_client_secret": st.get("remote_mcp_oauth_client_secret", ""),
                "active_oauth_tokens": len(active_tokens),
                "started_at": self._started_at,
                "last_error": self._last_error,
                "cloudflared_available": bool(cf_bin),
                "tunnel_running": tunnel_alive,
                "tunnel_url": self._tunnel_url,
                "tunnel_error": self._tunnel_error,
                "tunnel_command": f"cloudflared tunnel --url http://127.0.0.1:{self._actual_port}",
            }
