import socket
import tempfile
import unittest
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.device_link import DeviceLink, HELPER, trusted_login
from core.tsnet_bridge import TsnetHelperClient


class TestController(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = EDCACoreApp.__new__(EDCACoreApp)
        self.link = self.app.device_link = DeviceLink(tmp.name)
        self.addCleanup(self.link.close)

    def api(self, action, body=None, method="POST"):
        return self.app.handle_request(method, "/api/device-link/" + action, {}, body or {})

    def test_preferences(self):
        self.assertFalse(self.api("status", method="GET")[1]["auto_start"])
        self.assertEqual(self.api("config", {"auto_start": "false"})[0], 400)
        self.assertTrue(self.api("config", {"auto_start": True})[1]["auto_start"])
        self.assertFalse(self.api("config", {"auto_start": False})[1]["auto_start"])
        self.assertIsNone(self.link.client)
        self.assertEqual(self.api("start", method="GET")[0], 404)

    def test_login(self):
        url = "https://login.tailscale.com/a/example"
        self.assertTrue(trusted_login(url))
        self.assertFalse(trusted_login("https://login.tailscale.com.example.org/a/x"))
        self.assertNotIn("auth_url", self.link._status({"auth_url": url}))
        self.assertEqual(self.api("login", {"auth_url": url})[0], 409)

    @unittest.skipUnless(HELPER.is_file(), "requires helper")
    def test_lifecycle(self):
        def offline(cfg):
            cfg.mock_mode = True
            with socket.socket() as a, socket.socket() as b:
                for sock in (a, b):
                    sock.bind(("127.0.0.1", 0))
                cfg.ipc_port, cfg.proto_port = a.getsockname()[1], b.getsockname()[1]
            return TsnetHelperClient(cfg)

        with patch("core.device_link.TsnetHelperClient", offline):
            for _ in range(2):
                code, st = self.api("start")
                self.assertEqual(code, 200, st)
                self.assertEqual(st["state"], "running")
                self.assertTrue(st["peers"])
                self.assertFalse(st["business_connected"])
                proc = self.link.client
                self.assertEqual(self.api("stop")[1]["state"], "stopped")
                self.assertFalse(proc.is_running())
