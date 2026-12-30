"""Local MCP keep-alive regression tests. No live daemon or data directory."""

import http.client
import json
import unittest
from unittest.mock import Mock, patch

from core.ipc_client import LocalDaemonClient
from core.mcp_server import handle_jsonrpc_message


def response(**body):
    resp = Mock(status=200, version=11)
    resp.getheader.return_value = None
    resp.read.return_value = json.dumps(body).encode()
    return resp


class TestIPCReconnect(unittest.TestCase):
    def setUp(self):
        with patch("core.ipc_client.resolve_paths"):
            self.client = LocalDaemonClient(timeout_sec=15)
        self.addCleanup(self.client.close)
        self.ep = {"host": "127.0.0.1", "port": 47821, "pid": 1, "started_at": "t1"}
        self.client._endpoint = Mock(return_value=self.ep)
        self.client._secret = Mock(return_value="mock")
        self.old, self.new = Mock(), Mock()
        for conn in (self.old, self.new):
            conn.getresponse.return_value = response(ok=True, status="empty")
        factory = patch("core.ipc_client.http.client.HTTPConnection", side_effect=[self.old, self.new])
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def warm(self):
        self.assertTrue(self.client.call("GET", "/api/health")["ok"])

    def search(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "edca_search_memory", "arguments": {"query": "test"}}}
        result = handle_jsonrpc_message(msg, "test", "codex_desktop", self.client)["result"]
        return json.loads(result["content"][0]["text"])

    def test_short_idle_reuses_socket_long_idle_replaces_before_first_send(self):
        with patch("core.ipc_client.time.monotonic", return_value=0.0) as clock:
            self.warm()
            clock.return_value = 10.0
            self.warm()
            self.assertEqual(self.factory.call_count, 1)
            clock.return_value = 43.0
            self.assertTrue(self.client.call("POST", "/api/agent/ingest", {})["ok"])
        self.old.close.assert_called_once()
        self.assertEqual(self.old.request.call_count, 2)
        self.new.request.assert_called_once()

    def test_same_port_daemon_restart_replaces_socket(self):
        self.warm()
        self.ep["started_at"] = "t2"
        self.warm()
        self.old.close.assert_called_once()
        self.new.request.assert_called_once()

    def test_disappeared_endpoint_discards_old_socket(self):
        self.warm()
        self.client._endpoint.return_value = None
        self.assertEqual(self.client.call("GET", "/api/health")["error"], "edca_core_not_running")
        self.old.close.assert_called_once()
        self.old.request.assert_called_once()

    def test_windows_abort_reconnects_and_refreshes_endpoint(self):
        self.warm()
        self.client._endpoint.side_effect = [self.ep, dict(self.ep, port=47822, pid=2)]
        self.old.getresponse.side_effect = ConnectionAbortedError()
        meta = self.search()["meta"]
        self.assertEqual((meta["status"], meta["attempts"], meta["retried"]), ("empty", 2, True))
        self.old.close.assert_called_once()
        self.factory.assert_called_with("127.0.0.1", 47822, timeout=15)
        self.new.request.assert_called_once()

    def test_fragment_retry_on_disconnect_while_sending(self):
        self.warm()
        self.old.request.side_effect = BrokenPipeError()
        result = self.client.call("POST", "/api/agent/fragment", {"memory_id": "demo"})
        self.assertTrue(result["ok"])
        self.new.request.assert_called_once()

    def test_two_disconnects_report_retryable_without_looping(self):
        self.warm()
        self.old.getresponse.side_effect = http.client.RemoteDisconnected()
        self.new.getresponse.side_effect = ConnectionAbortedError()
        result = self.search()
        self.assertEqual(result["error"], "edca_ipc_unreachable")
        self.assertEqual(result["type"], "ConnectionAbortedError")
        self.assertTrue(result["retryable"])
        self.assertEqual(result["attempts"], 2)
        self.new.close.assert_called_once()

    def test_first_connect_failure_does_not_replay(self):
        self.old.request.side_effect = ConnectionRefusedError()
        result = self.search()
        self.assertEqual(result["attempts"], 1)
        self.assertTrue(result["retryable"])
        self.assertEqual(self.factory.call_count, 1)

    def test_ingest_with_lost_response_is_never_replayed(self):
        self.warm()
        self.old.getresponse.side_effect = ConnectionResetError()
        result = self.client.call("POST", "/api/agent/ingest", {"text": "test"})
        self.assertEqual(result["error"], "edca_ipc_unreachable")
        self.assertFalse(result["retryable"])
        self.assertEqual(self.old.request.call_count, 2)
        self.assertEqual(self.factory.call_count, 1)
        self.new.request.assert_not_called()

    def test_busy_after_reconnect_does_not_trigger_third_request(self):
        self.warm()
        self.old.getresponse.side_effect = ConnectionAbortedError()
        self.new.getresponse.return_value = response(status="timeout_busy", retryable=True)
        result = self.search()
        self.assertEqual((result["status"], result["attempts"]), ("timeout_busy", 2))
        self.new.request.assert_called_once()

    def test_disconnect_after_busy_does_not_trigger_third_request(self):
        self.old.getresponse.side_effect = [response(status="timeout_busy"), ConnectionAbortedError()]
        result = self.search()
        self.assertEqual((result["status"], result["attempts"]), ("edca_ipc_unreachable", 2))
        self.assertEqual(self.factory.call_count, 1)


if __name__ == "__main__":
    unittest.main()
