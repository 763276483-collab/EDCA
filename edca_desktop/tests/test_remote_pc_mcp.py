"""Tests for Cross-PC Remote MCP over Tailscale Device Link (Host Gateway + Go edca-link.exe + Python RemoteLinkClient)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import unittest
import zipfile
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from core.daemon import EDCACoreApp
from core.device_link import HELPER
from core.link_gateway import peer_connection_id
from core.mcp_server import RemoteLinkClient, handle_jsonrpc_message

_NEW_HELPER = HELPER.with_name("edca-link.new.exe")
_TEST_BINARY = _NEW_HELPER if _NEW_HELPER.is_file() else HELPER


class _SimulatedHostLinkServer:
    """Simulates edca-link.exe's /edca-link/request listener forwarding to Python Gateway with WhoIs peer ID."""

    def __init__(self, gw_port: int, gw_key: str, peer_id: str) -> None:
        self.gw_port = gw_port
        self.gw_key = gw_key
        self.peer_id = peer_id
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != "/edca-link/request":
                    self.send_response(404)
                    self.end_headers()
                    return
                size = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(size)
                conn = HTTPConnection("127.0.0.1", outer.gw_port, timeout=10)
                try:
                    conn.request(
                        "POST",
                        "/request",
                        raw,
                        {
                            "Content-Type": "application/json",
                            "X-Link-Key": outer.gw_key,
                            "X-Link-Peer": outer.peer_id,
                        },
                    )
                    resp = conn.getresponse()
                    out = resp.read()
                    self.send_response(resp.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                finally:
                    conn.close()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self._thread = threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class TestRemotePCMcp(unittest.TestCase):
    def test_mcp_scope_isolation_spoofing_and_revocation(self):
        with tempfile.TemporaryDirectory() as root:
            app = EDCACoreApp(root, auto_load_models=False)
            try:
                gw = app.device_link.gateway
                port, key = gw.start()

                def call(path, method="GET", body=None, peer="pc2_node"):
                    c = HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        c.request(
                            "POST",
                            "/request",
                            json.dumps({"method": method, "path": path, "body": body or {}}),
                            {"X-Link-Key": key, "X-Link-Peer": peer},
                        )
                        r = c.getresponse()
                        return r.status, json.loads(r.read())
                    finally:
                        c.close()

                def grant(*scopes):
                    gw.grant(
                        {"peer_id": "pc2_node", "scopes": list(scopes)},
                        {"mode": "tsnet", "peers": [{"id": "pc2_node", "hostname": "office-pc"}]},
                    )

                # Unauthorized -> 403
                self.assertEqual(call("/api/agent/handshake", "POST")[0], 403)

                # Only "memory" scope must NOT grant /api/agent/*
                grant("memory")
                code, health = call("/api/health", "GET")
                self.assertEqual(code, 200)
                self.assertFalse(health["mcp_ready"])
                self.assertEqual(call("/api/agent/handshake", "POST")[0], 403)

                # Grant "mcp" scope ONLY
                grant("mcp")
                code, health = call("/api/health", "GET")
                self.assertEqual(code, 200)
                self.assertTrue(health["mcp_ready"])
                # Must NOT allow destructive /api/memories or /api/groups or /api/settings
                self.assertEqual(call("/api/memories", "GET")[0], 403)
                self.assertEqual(call("/api/groups", "GET")[0], 403)
                self.assertEqual(call("/api/settings", "GET")[0], 403)

                # Handshake must use derived peer connection ID (ignore spoofed connection_id)
                code, hs = call("/api/agent/handshake", "POST", {"connection_id": "conn_antigravity"})
                self.assertEqual(code, 200, hs)
                expected_cid = peer_connection_id("pc2_node")
                self.assertEqual(hs["connection_id"], expected_cid)
                self.assertIn("personal", hs["allowed_spaces"])

                # Ingest memory with structured tags & spoofed connection_id / source_file_path
                code, ing = call(
                    "/api/agent/ingest",
                    "POST",
                    {
                        "connection_id": "conn_spoofed",
                        "agent_type": "antigravity",
                        "space_id": "personal",
                        "turn_key": "tk_remote_01",
                        "role": "user",
                        "text": "我在副机电脑上决定把项目接口协议统一为 JSON-RPC 2.0。",
                        "source_channel": "mcp",
                        "source_file_path": "C:\\secret\\local.jsonl",
                        "keywords": ["JSON-RPC", "副机电脑", "接口协议"],
                        "category": "项目决策",
                        "importance": 0.9,
                        "confidence": 0.95,
                        "entities": ["EDCA"],
                    },
                )
                self.assertEqual(code, 200, ing)
                self.assertTrue(ing.get("accepted"))
                mid = ing.get("memory_created")
                self.assertTrue(mid)

                # Retrieve memory
                code, ret = call(
                    "/api/agent/retrieve",
                    "POST",
                    {
                        "agent_type": "antigravity",
                        "query": "接口协议 JSON-RPC",
                        "spaces": ["personal"],
                        "explicit_search": True,
                    },
                )
                self.assertEqual(code, 200, ret)
                self.assertEqual(ret["status"], "ok")
                self.assertIn("JSON-RPC", ret["records_text"])

                # Read fragment must hide source_file_path for remote peer
                code, frag = call("/api/agent/fragment", "POST", {"memory_id": mid})
                self.assertEqual(code, 200, frag)
                self.assertTrue(frag.get("ok"))
                self.assertEqual(frag["memory"]["memory_id"], mid)
                self.assertIsNone(frag["memory"]["source_file_path"])
                self.assertEqual(frag["memory"]["source_agent"], "remote:antigravity")

                # Revoke -> immediately blocked & connection marked disconnected
                grant()
                self.assertEqual(call("/api/agent/handshake", "POST")[0], 403)
                conn = app.active_db.get_connection(expected_cid)
                self.assertIsNotNone(conn)
                self.assertFalse(conn["authorized"])
                self.assertEqual(conn["status"], "disconnected")
            finally:
                app.close()

    @unittest.skipUnless(_TEST_BINARY.is_file(), "requires built edca-link binary")
    def test_go_mcp_binary_end_to_end_against_real_edca_app(self):
        with tempfile.TemporaryDirectory() as root:
            app = EDCACoreApp(root, auto_load_models=False)
            try:
                gw = app.device_link.gateway
                gw_port, gw_key = gw.start()
                gw.grant(
                    {"peer_id": "pc2_e2e", "scopes": ["mcp"]},
                    {"mode": "tsnet", "peers": [{"id": "pc2_e2e", "hostname": "laptop-b"}]},
                )
                sim = _SimulatedHostLinkServer(gw_port, gw_key, "pc2_e2e")
                try:
                    # 1. Test real Go `edca-link mcp --direct-host` subprocess
                    requests = "\n".join(
                        [
                            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "edca_connection_self_test", "arguments": {}}}),
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": 3,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "edca_save_memory",
                                        "arguments": {
                                            "text": "副机实测：我们约定每周五下午四点同步一次 EDCA 进度。",
                                            "keywords": ["EDCA进度", "周五同步"],
                                            "category": "项目约定",
                                            "importance": 0.85,
                                        },
                                    },
                                },
                                ensure_ascii=False,
                            ),
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": 4,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "edca_search_memory",
                                        "arguments": {"query": "每周五同步进度"},
                                    },
                                },
                                ensure_ascii=False,
                            ),
                        ]
                    ) + "\n"

                    proc = subprocess.run(
                        [
                            str(_TEST_BINARY),
                            "mcp",
                            "--agent-type",
                            "codex_cli",
                            "--direct-host",
                            "127.0.0.1",
                            "--target-port",
                            str(sim.port),
                        ],
                        input=requests.encode("utf-8"),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=15,
                        check=True,
                    )
                    lines = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
                    self.assertEqual(len(lines), 4, lines)
                    # Self-test ok
                    st_payload = json.loads(lines[1]["result"]["content"][0]["text"])
                    self.assertTrue(st_payload["ok"], st_payload)
                    self.assertFalse(lines[1]["result"]["isError"])
                    # Save ok
                    save_payload = json.loads(lines[2]["result"]["content"][0]["text"])
                    self.assertTrue(save_payload.get("memory_created"), save_payload)
                    self.assertFalse(lines[2]["result"]["isError"])
                    # Search returns the saved memory
                    search_payload = json.loads(lines[3]["result"]["content"][0]["text"])
                    self.assertIn("周五", search_payload["text"])
                    self.assertEqual(search_payload["meta"]["references"][0]["memory_id"], save_payload["memory_created"])

                    # 2. Also verify Python RemoteLinkClient works identically
                    py_client = RemoteLinkClient(f"http://127.0.0.1:{sim.port}", timeout_sec=5.0)
                    py_resp = handle_jsonrpc_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 9,
                            "method": "tools/call",
                            "params": {"name": "edca_read_fragment", "arguments": {"memory_id": save_payload["memory_created"]}},
                        },
                        "ignored",
                        "antigravity",
                        py_client,
                    )
                    frag_payload = json.loads(py_resp["result"]["content"][0]["text"])
                    self.assertTrue(frag_payload["ok"])
                    self.assertIn("周五", frag_payload["memory"]["verbatim_quote"])
                finally:
                    sim.close()
            finally:
                app.close()

    @unittest.skipUnless(HELPER.is_file(), "requires helper binary")
    def test_export_client_kit(self):
        with tempfile.TemporaryDirectory() as root:
            app = EDCACoreApp(root, auto_load_models=False)
            try:
                code, res = app.device_link.handle("POST", "export-client-kit", {})
                self.assertEqual(code, 200, res)
                self.assertTrue(res["ok"])
                zpath = Path(res["zip_path"])
                self.assertTrue(zpath.is_file())
                with zipfile.ZipFile(zpath, "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("EDCA-Remote-Client/edca-link.exe", names)
                    self.assertIn("EDCA-Remote-Client/remote_preset.json", names)
                    self.assertIn("EDCA-Remote-Client/启动EDCA远程接入.bat", names)
                    self.assertIn("EDCA-Remote-Client/后台静默启动.vbs", names)
                    self.assertIn("EDCA-Remote-Client/使用说明.txt", names)
            finally:
                app.close()

    def test_dual_desktop_host_and_client_role_switch_roundtrip(self):
        """Two full EDCA Desktop instances: Host PC + Client PC switching roles dynamically."""
        with tempfile.TemporaryDirectory() as host_dir, tempfile.TemporaryDirectory() as client_dir:
            host_app = EDCACoreApp(host_dir, auto_load_models=False)
            client_app = EDCACoreApp(client_dir, auto_load_models=False)
            try:
                gw_port, gw_key = host_app.device_link.gateway.start()
                sim = _SimulatedHostLinkServer(gw_port, gw_key, "pc_b_node")
                try:
                    # 1. Switch PC B into client (副电脑) mode targeting PC A
                    code, st = client_app.handle_request(
                        "POST",
                        "/api/device-link/role",
                        {},
                        {
                            "role": "client",
                            "client_transport": "direct",
                            "target_host": "127.0.0.1",
                            "target_hostname": "edca-desktop",
                            "target_port": sim.port,
                        },
                    )
                    self.assertEqual(code, 200, st)
                    self.assertEqual(st["role"], "client")
                    self.assertEqual(st["client_transport"], "direct")

                    # Health reflects client role
                    h_code, health = client_app.handle_request("GET", "/api/health", {}, {})
                    self.assertEqual(h_code, 200)
                    self.assertEqual(health["device_role"], "client")
                    self.assertEqual(health["remote_target_host"], "127.0.0.1")

                    # 2. Client probes Host before authorization -> 403 & Host sees recent_request
                    p_code, p_st = client_app.handle_request("POST", "/api/device-link/probe-host", {}, {})
                    self.assertEqual(p_code, 200, p_st)
                    self.assertFalse(p_st["last_probe"]["mcp_ready"])
                    self.assertTrue(p_st["last_probe"]["connected_needs_mcp"])
                    self.assertTrue(host_app.device_link.gateway.active("pc_b_node"))

                    # 3. Host grants mcp + memory to PC B
                    host_app.device_link.gateway.grant(
                        {"peer_id": "pc_b_node", "scopes": ["mcp", "memory"]},
                        {"mode": "tsnet", "peers": [{"id": "pc_b_node", "hostname": "edca-pc-b"}]},
                    )

                    # 4. Client re-probes -> mcp_ready + memory_ready
                    p_code, p_st = client_app.handle_request("POST", "/api/device-link/probe-host", {}, {})
                    self.assertEqual(p_code, 200, p_st)
                    self.assertTrue(p_st["last_probe"]["mcp_ready"])
                    self.assertTrue(p_st["last_probe"]["memory_ready"])

                    # 5. Local AI agent on PC B calls PC B's /api/agent/ingest -> lands in Host PC's DB!
                    c_code, ing = client_app.handle_request(
                        "POST",
                        "/api/agent/ingest",
                        {},
                        {
                            "connection_id": "conn_antigravity",
                            "agent_type": "antigravity",
                            "space_id": "personal",
                            "turn_key": "tk_dual_pc_01",
                            "role": "user",
                            "text": "双电脑模式测试：副电脑写给本地 EDCA 的记忆自动落到主电脑主库。",
                            "source_channel": "mcp",
                            "keywords": ["双电脑模式", "主副切换"],
                            "category": "项目进展",
                        },
                    )
                    self.assertEqual(c_code, 200, ing)
                    mid = ing.get("memory_created")
                    self.assertTrue(mid)
                    # Verify it exists in Host DB and NOT in Client local DB
                    self.assertIsNotNone(host_app.active_db.get_memory(mid))
                    self.assertIsNone(client_app.active_db.get_memory(mid))

                    # 6. PC B's local /api/agent/retrieve and /api/memories/graph return Host PC's memory
                    r_code, ret = client_app.handle_request(
                        "POST",
                        "/api/agent/retrieve",
                        {},
                        {"connection_id": "conn_antigravity", "agent_type": "antigravity", "query": "主副切换", "explicit_search": True},
                    )
                    self.assertEqual(r_code, 200, ret)
                    self.assertIn("主电脑主库", ret["records_text"])

                    g_code, graph = client_app.handle_request("GET", "/api/memories/graph", {"space": ["all"]}, {})
                    self.assertEqual(g_code, 200, graph)
                    self.assertTrue(any(n["memory_id"] == mid for n in graph["nodes"]))

                    # 7. Switch PC B back to host (主电脑) mode -> uses its own empty local DB again
                    s_code, s_st = client_app.handle_request("POST", "/api/device-link/role", {}, {"role": "host"})
                    self.assertEqual(s_code, 200, s_st)
                    self.assertEqual(s_st["role"], "host")
                    g2_code, graph2 = client_app.handle_request("GET", "/api/memories/graph", {"space": ["all"]}, {})
                    self.assertEqual(g2_code, 200)
                    self.assertEqual(len(graph2["nodes"]), 0)
                finally:
                    sim.close()
            finally:
                client_app.close()
                host_app.close()

    def test_host_mode_triggers_model_autoload_from_unloaded_state(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as root:
            with patch("core.daemon.SharedBGEHolder.load_async") as mock_bge, \
                 patch("core.daemon.SharedUIEHolder.load_async") as mock_uie, \
                 patch("core.daemon._discover_bundled_model", side_effect=lambda name, _: f"/fake/{name}"):
                app = EDCACoreApp(root, auto_load_models=True)
                try:
                    mock_bge.assert_called_once_with("/fake/bge-small-zh-v1.5")
                    mock_uie.assert_called_once_with("/fake/uie-nano")
                finally:
                    app.close()


if __name__ == "__main__":
    unittest.main()
