from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from core.tsnet_bridge import TsnetHelperClient, TsnetHelperConfig


class _FakeIPCHandler(BaseHTTPRequestHandler):
    expected_token: str = ""
    last_requests: list[tuple[str, str, dict]] = []

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_token(self) -> bool:
        got = self.headers.get("X-EDCA-Tsnet-Token", "")
        if got != self.expected_token:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_token():
            return
        self.last_requests.append(("GET", self.path, {}))
        if self.path == "/v1/status":
            self._send(200, {"state": "stopped", "mode": "mock"})
            return
        if self.path == "/v1/peers":
            self._send(200, {"ok": True, "peers": [{"id": "p1", "online": True}]})
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_token():
            return
        body = self._read_json()
        self.last_requests.append(("POST", self.path, body))
        if self.path == "/v1/start":
            self._send(200, {"state": "running", "mode": "mock"})
            return
        if self.path == "/v1/stop":
            self._send(200, {"state": "stopped", "mode": "mock"})
            return
        if self.path == "/v1/ping-peer":
            target = body.get("target_url", "")
            if ":47821/" in target:
                self._send(403, {"ok": False, "error": "forbidden: port 47821"})
                return
            self._send(200, {"ok": True, "target_url": target, "simulated": True})
            return
        if self.path == "/v1/shutdown":
            self._send(200, {"ok": True, "shutting_down": True})
            return
        self._send(404, {"ok": False, "error": "not found"})


class TestTsnetHelperClient(unittest.TestCase):
    def setUp(self) -> None:
        _FakeIPCHandler.expected_token = "test-secret-token"
        _FakeIPCHandler.last_requests = []
        self.server = HTTPServer(("127.0.0.1", 0), _FakeIPCHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.tmp = TemporaryDirectory()
        self.client = TsnetHelperClient(
            TsnetHelperConfig(
                binary_path=Path(self.tmp.name) / "edca-tsnet.exe",
                state_dir=Path(self.tmp.name) / "state",
                ipc_port=self.port,
                ipc_token="test-secret-token",
                mock_mode=True,
            )
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_base_url_is_loopback(self) -> None:
        self.assertEqual(self.client.base_url, f"http://127.0.0.1:{self.port}")

    def test_ipc_endpoints_match_protocol(self) -> None:
        self.assertEqual(self.client.status()["state"], "stopped")
        self.assertEqual(self.client.start_engine()["state"], "running")
        self.assertEqual(self.client.peers()["peers"][0]["id"], "p1")
        ping = self.client.ping_peer("http://127.0.0.1:47841/edca-proto/echo", "hi")
        self.assertTrue(ping["ok"])
        self.assertEqual(self.client.stop_engine()["state"], "stopped")

        seen = [(m, p) for m, p, _ in _FakeIPCHandler.last_requests]
        self.assertEqual(
            seen,
            [
                ("GET", "/v1/status"),
                ("POST", "/v1/start"),
                ("GET", "/v1/peers"),
                ("POST", "/v1/ping-peer"),
                ("POST", "/v1/stop"),
            ],
        )

    def test_rejects_wrong_token(self) -> None:
        bad = TsnetHelperClient(
            TsnetHelperConfig(
                binary_path=Path(self.tmp.name) / "edca-tsnet.exe",
                state_dir=Path(self.tmp.name) / "state",
                ipc_port=self.port,
                ipc_token="wrong-token",
            )
        )
        with self.assertRaises(RuntimeError) as ctx:
            bad.status()
        self.assertIn("401", str(ctx.exception))

    def test_surfaces_forbidden_47821(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self.client.ping_peer("http://127.0.0.1:47821/edca-proto/echo", "nope")
        self.assertIn("403", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
