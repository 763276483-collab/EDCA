import json
import tempfile
import unittest
from unittest.mock import patch
from http.client import HTTPConnection
from core.daemon import EDCACoreApp
from core.link_gateway import Gateway


class BusinessTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as root:
            app = EDCACoreApp(root, auto_load_models=False)
            try:
                gw = app.device_link.gateway
                port, key = gw.start()

                def call(path, method="GET", body=None, token=key):
                    c = HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        c.request("POST", "/request", json.dumps(dict(method=method, path=path, body=body or {})),
                                  {"X-Link-Key": token, "X-Link-Peer": "phone"})
                        r = c.getresponse()
                        return r.status, json.loads(r.read())
                    finally:
                        c.close()

                def grant(*scopes):
                    gw.grant(dict(peer_id="phone", scopes=list(scopes)),
                             dict(mode="tsnet", peers=[dict(id="phone")]))

                self.assertEqual(call("/api/health", token="bad")[0], 403)
                self.assertFalse(gw.active("phone"))
                self.assertEqual(call("/api/health")[0], 403)
                self.assertTrue(gw.active("phone"))
                self.assertFalse(gw.active("other"))
                with patch("core.link_gateway.time.monotonic", return_value=gw.recent["phone"]+21):
                    self.assertFalse(gw.active("phone"))
                self.assertFalse(gw.grants)
                grant("memory")
                self.assertEqual(call("/api/health", token="wrong")[0], 403)
                self.assertEqual(call("/api/groups")[0], 403)
                self.assertEqual(call("/api/groups", "POST", {"name": "blocked"})[0], 403)
                self.assertEqual(call("/api/memories", "POST", {"text": "mobile sample"})[0], 201)
                self.assertTrue(call("/api/memories?space=personal")[1]["memories"])
                mid = call("/api/memories")[1]["memories"][0]["memory_id"]
                man_code, man = call("/api/memories/manifest")
                self.assertEqual(man_code, 200)
                self.assertEqual([it["memory_id"] for it in man["items"]], [mid])
                batch_code, batch = call("/api/memories/batch", "POST", {"ids": [mid]})
                self.assertEqual(batch_code, 200)
                self.assertEqual(len(batch["memories"]), 1)
                self.assertEqual(batch["memories"][0]["memory_id"], mid)
                path = "/api/memories/" + mid
                self.assertTrue(call(path+"/metadata", "PATCH", {"pinned": True})[1]["memory"]["pinned"])
                deletion = call(path+"?mode=memory_and_source", "DELETE", {"mode":"memory_and_source"})
                self.assertEqual(deletion[1]["mode"], "memory_only")
                self.assertTrue(deletion[1]["deleted"])
                grant("chat")
                self.assertEqual(call("/api/memories")[0], 403)
                self.assertEqual(call("/api/spaces")[0], 200)
                with patch.object(app.group_chat, "probe_agents", return_value={"agents": []}) as probe:
                    self.assertEqual(call("/api/groups/agents")[0], 200)
                    probe.assert_called_once()
                with patch.object(app.group_chat, "list_agent_models", return_value={"agent_type": "codex", "models": []}) as models:
                    self.assertEqual(call("/api/groups/models?agent_type=codex")[0], 200)
                    models.assert_called_once_with("codex", refresh=False)
                with patch.object(app.group_chat, "list_local_sessions", return_value={"agent_type": "codex", "sessions": []}) as sessions:
                    self.assertEqual(call("/api/groups/sessions?agent_type=codex&limit=10")[0], 200)
                    sessions.assert_called_once_with("codex", limit=10)
                created_code, created = call("/api/groups", "POST", {
                    "name": "mobile created",
                    "workspace_dir": root,
                    "access_mode": "read_only",
                    "max_rounds": 2,
                })
                self.assertEqual(created_code, 200)
                group = created["group"]["group_id"]
                self.assertEqual(call("/api/groups")[0], 200)
                self.assertEqual(call("/api/groups/"+group)[0], 200, group)
                patch_code, patched = call("/api/groups/"+group, "PATCH", {"access_mode": "workspace_write"})
                self.assertEqual(patch_code, 200)
                self.assertEqual(patched["group"]["access_mode"], "workspace_write")
                add_code, added = call("/api/groups/"+group+"/members", "POST", {
                    "agent_type": "codex",
                    "display_name": "Codex Lead",
                    "role": "lead",
                })
                self.assertEqual(add_code, 200)
                member_id = added["member"]["member_id"]
                upd_code, updated_m = call("/api/groups/"+group+"/members/"+member_id, "PATCH", {
                    "display_name": "Codex Chief",
                    "model_override": "gpt-5",
                })
                self.assertEqual(upd_code, 200)
                self.assertEqual(updated_m["member"]["display_name"], "Codex Chief")
                with patch.object(app.group_chat, "send_user_message", return_value={"ok":True}) as send:
                    self.assertEqual(call("/api/groups/"+group+"/messages", "POST",
                                          {"content":"test", "attachments":[{"path":"ignored"}]})[0], 200)
                    send.assert_called_once_with(group, "test", target_member_id=None, attachments=None)
                with patch.object(app.group_chat, "cancel_run", return_value={"ok": True}) as cancel:
                    self.assertEqual(call("/api/groups/"+group+"/cancel", "POST")[0], 200)
                    cancel.assert_called_once_with(group)
                self.assertEqual(call("/api/groups/"+group+"/members/"+member_id, "DELETE")[0], 200)
                self.assertEqual(call("/api/groups/"+group, "DELETE")[0], 200)
                group2 = app.group_chat.create_group({"name": "local test"})["group"]["group_id"]
                grant("memory", "chat")
                self.assertEqual(Gateway(app.device_link.directory, None).grants, gw.grants)
                for path in ("/api/settings", "/api/device-link/grant", "/api/groups/"+group2+"/policy",
                             "/api/groups/../settings"):
                    for method in ("GET", "POST", "PATCH"):
                        self.assertEqual(call(path, method)[0], 403)
                for method in ("POST", "PATCH", "DELETE"):
                    self.assertEqual(call("/api/groups/agents", method)[0], 403)
                grant()
                self.assertEqual(call("/api/health")[0], 403)
            finally:
                app.close()
