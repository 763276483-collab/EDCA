"""End-to-end tests for Secondary PC local gateway group creation, memory mirror sync, and primary-offline failover."""

from __future__ import annotations

import json
import tempfile
import unittest
from http.client import HTTPConnection

from core.daemon import EDCACoreApp
from tests.test_remote_pc_mcp import _SimulatedHostLinkServer


def _call_gateway(gw_port: int, gw_key: str, peer: str, method: str, path: str, body=None):
    c = HTTPConnection("127.0.0.1", gw_port, timeout=10)
    try:
        c.request(
            "POST",
            "/request",
            json.dumps({"method": method, "path": path, "body": body or {}}, ensure_ascii=False).encode("utf-8"),
            {"X-Link-Key": gw_key, "X-Link-Peer": peer, "Content-Type": "application/json"},
        )
        r = c.getresponse()
        return r.status, json.loads(r.read().decode("utf-8"))
    finally:
        c.close()


class TestSecondaryMirrorAndFailover(unittest.TestCase):
    def test_secondary_group_creation_memory_mirror_failover_and_pushback(self):
        with tempfile.TemporaryDirectory() as host_dir, tempfile.TemporaryDirectory() as sec_dir:
            host_app = EDCACoreApp(host_dir, auto_load_models=False)
            sec_app = EDCACoreApp(sec_dir, auto_load_models=False)
            try:
                # Start Host gateway + simulated tsnet listener
                h_gw_port, h_gw_key = host_app.device_link.gateway.start()
                host_app.device_link.gateway.grant(
                    {"peer_id": "sec_pc", "scopes": ["memory", "mcp"]},
                    {"mode": "tsnet", "peers": [{"id": "sec_pc", "hostname": "edca-pc-laptop"}]},
                )
                host_sim = _SimulatedHostLinkServer(h_gw_port, h_gw_key, "sec_pc")

                # Start Secondary gateway (for Xiaomi 18 Fold phone!)
                s_gw_port, s_gw_key = sec_app.device_link.gateway.start()
                sec_app.device_link.gateway.grant(
                    {"peer_id": "phone_mi18", "scopes": ["memory", "chat"]},
                    {"mode": "tsnet", "peers": [{"id": "phone_mi18", "hostname": "edca-mobile"}]},
                )

                try:
                    # 1. Seed a space + memory on Primary Host PC
                    host_app.main_db.create_space("工作项目", kind="project", space_id="sp_work")
                    c_code, created_mem = host_app.handle_request(
                        "POST",
                        "/api/memories",
                        {},
                        {
                            "space_id": "sp_work",
                            "summary": "主设备原始记忆：周五评审新架构",
                            "text": "主设备原始记忆：周五下午评审 EDCA 双机热备新架构。",
                            "keywords": ["双机热备", "评审"],
                            "category": "项目进展",
                            "pinned": True,
                        },
                    )
                    self.assertEqual(c_code, 201, created_mem)
                    host_mid = created_mem["memory"]["memory_id"]

                    # 2. Switch Secondary PC into 'client' mode targeting Primary Host PC
                    r_code, r_st = sec_app.handle_request(
                        "POST",
                        "/api/device-link/role",
                        {},
                        {
                            "role": "client",
                            "client_transport": "direct",
                            "target_host": "127.0.0.1",
                            "target_hostname": "edca-desktop",
                            "target_port": host_sim.port,
                        },
                    )
                    self.assertEqual(r_code, 200, r_st)
                    self.assertEqual(r_st["role"], "client")

                    # 3. Trigger mirror sync on Secondary PC -> pulls space & memory into local SQLite
                    sy_code, sy_st = sec_app.handle_request("POST", "/api/device-link/sync-now", {}, {})
                    self.assertEqual(sy_code, 200, sy_st)
                    self.assertTrue(sy_st["sync_result"]["ok"], sy_st)
                    self.assertEqual(sy_st["sync_result"]["pulled"], 1)
                    mirrored = sec_app.main_db.get_memory(host_mid)
                    self.assertIsNotNone(mirrored)
                    self.assertIn("双机热备", mirrored["verbatim_quote"])
                    self.assertTrue(mirrored["pinned"])
                    sec_spaces = [s["space_id"] for s in sec_app.main_db.list_spaces()]
                    self.assertIn("sp_work", sec_spaces)

                    # 4. Phone creates a Group Chat directly on Secondary PC while Secondary is in client mode!
                    g_code, g_res = _call_gateway(
                        s_gw_port,
                        s_gw_key,
                        "phone_mi18",
                        "POST",
                        "/api/groups",
                        {
                            "name": "副设备工作群",
                            "workspace_dir": sec_dir,
                            "space_id": "sp_work",
                            "access_mode": "workspace_write",
                            "max_rounds": 3,
                        },
                    )
                    self.assertEqual(g_code, 200, g_res)
                    self.assertTrue(g_res["ok"])
                    sec_gid = g_res["group"]["group_id"]
                    # Group exists ONLY on Secondary PC, NOT on Primary Host PC
                    self.assertEqual(len(sec_app.group_chat.list_groups()["groups"]), 1)
                    self.assertEqual(len(host_app.group_chat.list_groups()["groups"]), 0)

                    # Phone health check against Secondary PC reports device_role="client" & mirror_count>=1
                    h_code, h_res = _call_gateway(s_gw_port, s_gw_key, "phone_mi18", "GET", "/api/health")
                    self.assertEqual(h_code, 200, h_res)
                    self.assertEqual(h_res["device_role"], "client")
                    self.assertFalse(h_res["failover_active"])
                    self.assertGreaterEqual(h_res["mirror_count"], 1)

                    # 5. Primary Host PC goes OFFLINE!
                    host_sim.close()

                    # Phone reads memories from Secondary PC -> automatic failover serves mirrored memory!
                    m_code, m_res = _call_gateway(s_gw_port, s_gw_key, "phone_mi18", "GET", "/api/memories")
                    self.assertEqual(m_code, 200, m_res)
                    self.assertTrue(any(m["memory_id"] == host_mid for m in m_res["memories"]), m_res)

                    # Secondary PC health now reports failover_active=True!
                    h2_code, h2_res = _call_gateway(s_gw_port, s_gw_key, "phone_mi18", "GET", "/api/health")
                    self.assertEqual(h2_code, 200, h2_res)
                    self.assertTrue(h2_res["failover_active"])

                    # Phone writes a new memory + toggles pin on Secondary PC while Host is offline
                    off_code, off_res = _call_gateway(
                        s_gw_port,
                        s_gw_key,
                        "phone_mi18",
                        "POST",
                        "/api/memories",
                        {
                            "space_id": "sp_work",
                            "summary": "离线期间由副设备记录的记忆",
                            "text": "主设备关机时，手机写入副设备的离线待回传记忆。",
                            "keywords": ["离线容灾"],
                            "category": "项目进展",
                        },
                    )
                    self.assertEqual(off_code, 201, off_res)
                    offline_mid = off_res["memory"]["memory_id"]

                    pin_code, pin_res = _call_gateway(
                        s_gw_port,
                        s_gw_key,
                        "phone_mi18",
                        "PATCH",
                        f"/api/memories/{host_mid}/metadata",
                        {"pinned": False},
                    )
                    self.assertEqual(pin_code, 200, pin_res)
                    self.assertFalse(pin_res["memory"]["pinned"])

                    # Group chat still works seamlessly on Secondary PC while Host is offline
                    gd_code, gd_res = _call_gateway(s_gw_port, s_gw_key, "phone_mi18", "GET", f"/api/groups/{sec_gid}")
                    self.assertEqual(gd_code, 200, gd_res)
                    self.assertEqual(gd_res["group"]["name"], "副设备工作群")

                    # Check pending_push_count == 2 (1 create + 1 pin patch)
                    self.assertEqual(sec_app.memory_sync.status()["pending_push_count"], 2)

                    # 6. Primary Host PC comes BACK ONLINE!
                    host_sim2 = _SimulatedHostLinkServer(h_gw_port, h_gw_key, "sec_pc")
                    try:
                        # Update target_port to the restarted host listener
                        sec_app.handle_request(
                            "POST",
                            "/api/device-link/role",
                            {},
                            {"target_port": host_sim2.port},
                        )
                        sy2_code, sy2_st = sec_app.handle_request("POST", "/api/device-link/sync-now", {}, {})
                        self.assertEqual(sy2_code, 200, sy2_st)
                        self.assertTrue(sy2_st["sync_result"]["ok"], sy2_st)
                        self.assertEqual(sy2_st["sync_result"]["pushed"], 2)
                        self.assertEqual(sy2_st["mirror_sync"]["pending_push_count"], 0)
                        self.assertFalse(sy2_st["mirror_sync"]["failover_active"])

                        # Primary Host DB now has BOTH the offline memory AND the unpin change, with zero duplicates!
                        host_mems = host_app.main_db.list_memories()
                        self.assertEqual(len(host_mems), 2, host_mems)
                        self.assertTrue(any("离线待回传记忆" in m["verbatim_quote"] for m in host_mems))
                        updated_host_orig = host_app.main_db.get_memory(host_mid)
                        self.assertIsNotNone(updated_host_orig)
                        self.assertFalse(updated_host_orig["pinned"])

                        # Secondary DB also reconciled cleanly to 2 records (no duplicate temp ID)
                        sec_mems = sec_app.main_db.list_memories()
                        self.assertEqual(len(sec_mems), 2, sec_mems)
                    finally:
                        host_sim2.close()
                finally:
                    try:
                        host_sim.close()
                    except Exception:
                        pass
            finally:
                sec_app.close()
                host_app.close()


if __name__ == "__main__":
    unittest.main()
