"""Isolated E2E Tests for One-Click Authorization & ChatGPT Remote Streamable HTTP MCP + OAuth 2.1."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import run_daemon_server
from core.mcp_server import LocalDaemonClient


def _http_req(port: int, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
    try:
        conn.request(method, path, body, headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


class TestRemoteMCPAndUnifiedAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "remote_test_data"
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=5.0)
        self.client.call("POST", "/api/spaces", {"space_id": "proj_secret", "name": "机密项目"})

    def tearDown(self) -> None:
        os.environ.pop("EDCA_DISABLE_MODEL_AUTOLOAD", None)
        try:
            self.srv.shutdown()
            self.srv.server_close()
            self.app.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_01_one_click_authorization_upgrades_need_auth_capabilities(self) -> None:
        res = self.client.call("POST", "/api/connections", {
            "connection_id": "conn_antigravity",
            "agent_type": "antigravity",
            "allowed_spaces": ["personal"],
            "authorized": True,
            "status": "connected",
        })
        caps = res["connection"]["capabilities"]
        self.assertEqual(caps["auto_inject_context"], "已授权")

    def test_02_chatgpt_remote_mcp_default_off_oauth_pkce_tools_isolation_and_revoke(self) -> None:
        # 1. Default OFF
        st0 = self.client.call("GET", "/api/remote-mcp/status")
        self.assertFalse(st0["running"])
        self.assertFalse(st0["enabled"])

        # 2. Authorize conn_chatgpt_web for personal only & seed secret memory in proj_secret
        self.client.call("POST", "/api/connections", {
            "connection_id": "conn_chatgpt_web",
            "agent_type": "chatgpt_web",
            "allowed_spaces": ["personal"],
            "authorized": True,
            "status": "connected",
        })
        self.client.call("POST", "/api/memories", {"space_id": "proj_secret", "text": "机密代号为极光一号。"})
        secret_mid = self.client.call("GET", "/api/memories?space=proj_secret")["memories"][0]["memory_id"]

        # 3. Start remote MCP on ephemeral port + configure tunnel URL
        st1 = self.client.call("POST", "/api/remote-mcp/start", {"port": 0, "public_url": "https://demo.trycloudflare.com"})
        self.assertTrue(st1["running"])
        rport = st1["port"]
        self.assertNotEqual(rport, self.port)
        self.assertEqual(st1["mcp_endpoint_url"], "https://demo.trycloudflare.com/mcp")

        # Verify pairing prompt for chatgpt_web is remote guide (not invalid local stdio mcpServers)
        pr = self.client.call("POST", "/api/connections/pairing-prompt", {"agent_type": "chatgpt_web", "allowed_spaces": ["personal"]})
        self.assertIn("https://demo.trycloudflare.com/mcp", pr["copy_prompt"])
        self.assertIn("OAuth", pr["copy_prompt"])
        self.assertNotIn('"mcpServers"', pr["copy_prompt"])

        # 4. Local management APIs MUST NOT be exposed on remote port
        for forbidden_path in ("/api/health", "/api/settings", "/api/export", "/api/memories"):
            code, _, _ = _http_req(rport, "GET", forbidden_path)
            self.assertEqual(code, 404, f"{forbidden_path} must not be exposed on remote MCP port")

        # 5. Unauthenticated /mcp returns 401 with WWW-Authenticate resource_metadata
        code, hdrs, _ = _http_req(rport, "POST", "/mcp", b'{"jsonrpc":"2.0","id":1,"method":"initialize"}', {"Content-Type": "application/json"})
        self.assertEqual(code, 401)
        www_auth = next((v for k, v in hdrs.items() if k.lower() == "www-authenticate"), "")
        self.assertIn("oauth-protected-resource", www_auth)

        # 6. OAuth 2.1 Discovery + DCR + Authorize (Passcode) + Token (PKCE S256)
        code, _, raw = _http_req(rport, "GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(code, 200)
        as_meta = json.loads(raw.decode("utf-8"))
        self.assertEqual(as_meta["token_endpoint"], "https://demo.trycloudflare.com/oauth/token")

        code, _, raw = _http_req(rport, "POST", "/oauth/register", json.dumps({"client_name": "ChatGPT", "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"]}).encode("utf-8"), {"Content-Type": "application/json"})
        self.assertEqual(code, 201)
        dcr_cid = json.loads(raw.decode("utf-8"))["client_id"]

        verifier = "test_pkce_verifier_1234567890_abcdefghijklmnopqrstuvwxyz"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

        # Wrong passcode rejected
        bad_form = urlencode({"client_id": dcr_cid, "redirect_uri": "https://chatgpt.com/cb", "state": "s1", "code_challenge": challenge, "passcode": "WRONG"}).encode("utf-8")
        code, _, _ = _http_req(rport, "POST", "/oauth/authorize", bad_form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 403)

        # Correct passcode issues auth code
        ok_form = urlencode({"client_id": dcr_cid, "redirect_uri": "https://chatgpt.com/cb", "state": "s1", "code_challenge": challenge, "passcode": st1["passcode"]}).encode("utf-8")
        code, hdrs, _ = _http_req(rport, "POST", "/oauth/authorize", ok_form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 302)
        loc = next(v for k, v in hdrs.items() if k.lower() == "location")
        auth_code = parse_qs(urlparse(loc).query)["code"][0]

        # Exchange code + PKCE verifier for access token
        tok_form = urlencode({"grant_type": "authorization_code", "code": auth_code, "code_verifier": verifier, "client_id": dcr_cid}).encode("utf-8")
        code, _, raw = _http_req(rport, "POST", "/oauth/token", tok_form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 200)
        access_token = json.loads(raw.decode("utf-8"))["access_token"]
        auth_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {access_token}"}

        # 7. Streamable HTTP: initialize + tools/list + all 4 tools
        code, hdrs, raw = _http_req(rport, "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode("utf-8"), auth_hdrs)
        self.assertEqual(code, 200)
        sess_id = next((v for k, v in hdrs.items() if k.lower() == "mcp-session-id"), "")
        self.assertTrue(sess_id)

        # Save Chinese memory with secret
        code, _, raw = _http_req(rport, "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "edca_save_memory", "arguments": {"text": "我在 ChatGPT 中决定下周三发布星海版，密钥 sk-proj-99887766554433221100zzzz。"}}}).encode("utf-8"), {**auth_hdrs, "Mcp-Session-Id": sess_id})
        self.assertEqual(code, 200)
        save_res = json.loads(json.loads(raw.decode("utf-8"))["result"]["content"][0]["text"])
        mid = save_res["memory_created"]
        self.assertTrue(mid)

        # Search over SSE Accept header
        code, hdrs, raw = _http_req(rport, "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "edca_search_memory", "arguments": {"query": "星海版"}}}).encode("utf-8"), {**auth_hdrs, "Accept": "text/event-stream", "Mcp-Session-Id": sess_id})
        self.assertEqual(code, 200)
        sse_text = raw.decode("utf-8")
        self.assertIn("data: ", sse_text)
        self.assertIn("星海版", sse_text)
        self.assertNotIn("sk-proj-99887766554433221100zzzz", sse_text)

        # Unauthorized space fragment blocked
        code, _, raw = _http_req(rport, "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "edca_read_fragment", "arguments": {"memory_id": secret_mid}}}).encode("utf-8"), auth_hdrs)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["result"]["isError"])

        # Authorized fragment succeeds
        code, _, raw = _http_req(rport, "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "edca_read_fragment", "arguments": {"memory_id": mid}}}).encode("utf-8"), auth_hdrs)
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw.decode("utf-8"))["result"]["isError"])

        # 8. Revoke immediately invalidates access_token
        self.client.call("POST", "/api/remote-mcp/revoke", {})
        code, _, _ = _http_req(rport, "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/list"}).encode("utf-8"), auth_hdrs)
        self.assertEqual(code, 401)

        # 9. Stop remote MCP cleanly
        st_stop = self.client.call("POST", "/api/remote-mcp/stop", {})
        self.assertFalse(st_stop["running"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
