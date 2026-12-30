"""Peer changes, user-visible scope isolation and lost manual acknowledgements."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.device_link import DeviceLink
from core.fusion_store import fuse
from core.mirror_identity import installation_id


class Peer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        app = self.app = EDCACoreApp.__new__(EDCACoreApp)
        self.db = app.main_db = DesktopDB(str(self.folder / "peer.sqlite3"))
        self.addCleanup(self.db.close)
        self.host = app.mirror_host_id = installation_id(self.folder)
        self.assertEqual(self.host, installation_id(self.folder))
        self.assertEqual(len(self.host), 32)
        app._role_writes = 0
        app._role_lock = threading.Lock()
        app._role_epoch = object()
        app._role_ready, app._role_changing = True, False
        app.memory_sync = SimpleNamespace(status=lambda: {}, on_role_changed=lambda: None)
        self.link = app.device_link = DeviceLink(self.folder, app.handle_request,
                                              health_extra=app._gateway_health_extra, mirror_host_id=self.host)
        self.gw = self.link.gateway
        self.gw.grants = {"p": ["memory"], "other": ["memory"], "chat": ["chat"], "agent": ["mcp"]}
        self.key = "a" * 32
        self.create = {"text": "松针项目使用蓝色选框，不能影响其他工程。", "space_id": "personal",
                       "keywords": ["松针项目"], "importance": .8, "confidence": 1,
                       "_mirror_operation": self.key, "_mirror_host_id": self.host}
        self.cancel = dict(_mirror_host_id=self.host, _mirror_operation=self.key, _mirror_cancel=True)

    def route(self, body=None, peer="p", path="/api/memories", method="POST"):
        return self.gw.route(peer, {"method": method, "path": path, "body": self.create if body is None else body})

    def count(self):
        return self.db.conn.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL").fetchone()[0]

    def switch(self, **options):
        return self.app.handle_request("POST", "/api/device-link/role", {}, options)

    def test_peers_learn_only_their_capabilities(self):
        for who in ("chat", "agent", "p"):
            code, fields = self.route({}, who, "/api/health", "GET")
            self.assertEqual(code, 200)
            self.assertEqual(fields.get("mirror_host_id"), self.host if who == "p" else None)
            self.assertEqual(fields.get("mirror_manual_replay"), 1 if who == "p" else None)
        self.assertEqual(self.route({}, "unknown", "/api/health", "GET")[0], 403)
        self.assertEqual(self.route(peer="agent")[0], 403)
        self.assertEqual(self.route(peer="chat")[0], 403)
        self.assertEqual(self.route({"peer": "p", **self.create}, "chat")[0], 403)
        self.assertEqual(self.route({}, "p", "/api/local/memory-review")[0], 403)
        self.assertEqual(self.route(path="/api/memories/fuse")[0], 400)
        self.assertEqual(self.app.handle_request("POST", "/api/memories", {"_linked_memory": ["1"]},
                                                 self.create)[0], 403)
        self.assertEqual(self.count(), 0)

    def test_installation_bound_in_body_and_query(self):
        wrong = "0" * 32
        self.assertEqual(self.route({**self.create, "_mirror_host_id": wrong})[0], 409)
        same = "/api/memories?_mirror_host_id=" + self.host
        self.assertEqual(self.route(path=same)[0], 409)
        self.assertEqual(self.route({}, "p", same + "&_mirror_host_id=", "GET")[0], 409)
        body = dict(self.create)
        del body["_mirror_host_id"]
        self.assertEqual(self.route(body)[0], 409)
        self.assertEqual(self.route(body, path=same)[0], 201)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.switch(role="client", target_host="test.invalid")[0], 200)
        self.assertNotIn("mirror_manual_replay", self.route({}, "p", "/api/health", "GET")[1])
        self.assertEqual(self.route(self.cancel)[0], 409)
        self.assertEqual(self.count(), 1)

    def test_no_redelivery_after_peer_identity_change(self):
        health = lambda who: self.route({}, who, "/api/health", "GET")[1]
        self.assertNotIn("mirror_peer_id", health("chat"))
        tag = health("p")["mirror_peer_id"]
        self.assertRegex(tag, r"^[a-f0-9]{32}$")
        self.assertNotEqual(tag, health("other")["mirror_peer_id"])
        body = {**self.create, "_mirror_peer_id": tag}
        self.assertEqual(self.route(body)[0], 201)
        self.assertEqual(self.route(body, "other"), (409, {"error": "mirror_peer_changed"}))
        self.assertEqual(self.route({**self.cancel, "_mirror_peer_id": tag}, "other")[0], 409)
        self.assertEqual(self.route(body)[0], 200)
        self.assertEqual(self.count(), 1)

    def test_replay_is_not_text_dedup(self):
        first = self.route()
        self.assertEqual(first[0], 201)
        self.assertIs(first[1]["replayed"], False)
        self.assertEqual(first[1]["mirror_operation"], self.key)
        self.assertNotIn("deliveries", first[1]["memory"])
        self.assertNotIn("_vector", first[1]["memory"])
        before = self.db.conn.total_changes
        again = self.route()
        self.assertEqual(again[0], 200)
        self.assertIs(again[1]["replayed"], True)
        self.assertEqual(first[1]["memory"], again[1]["memory"])
        self.assertEqual(before, self.db.conn.total_changes)
        for field in ({"text": "内容已变"}, {"pinned": True}, {"space_id": "other"}, {"importance": .5}):
            self.assertEqual(self.route({**self.create, **field})[0], 409)
        self.assertEqual(self.route({**self.create, "_mirror_operation": "b"*32})[0], 201)
        self.assertEqual(self.route(peer="other")[0], 201)
        self.assertEqual(self.count(), 3)

    def test_replay_after_restart_and_installation_separation(self):
        mid = self.route()[1]["memory"]["memory_id"]
        db = DesktopDB(str(self.folder / "peer.sqlite3"))
        self.addCleanup(db.close)
        self.app.main_db = db
        self.assertEqual(mid, self.route()[1]["memory"]["memory_id"])
        self.gw.mirror_host_id = self.app.mirror_host_id = "e" * 32
        self.assertEqual(self.route()[0], 409)
        self.assertEqual(self.route({**self.cancel, "_mirror_host_id": "e" * 32})[0], 200)
        self.assertIsNotNone(db.get_memory(mid))

    def test_concurrent_duplicate_requests(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(lambda _: self.route(), range(36)))
        self.assertEqual(sum(r[0] == 201 for r in rows), 1)
        self.assertEqual(len({r[1]["memory"]["memory_id"] for r in rows}), 1)
        self.assertEqual(self.count(), 1)
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(lambda n: self.route(self.cancel if n%2 else self.create), range(36)))
        self.assertTrue(all(r[0] in (200,409) for r in rows))
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.route()[0], 409)

    def test_cancel_before_and_after_lost_reply(self):
        self.assertEqual(self.route(self.cancel)[1], {"mirror_operation": self.key, "cancelled": True, "replayed": False})
        self.assertTrue(self.route(self.cancel)[1]["replayed"])
        self.assertEqual(self.route()[0], 409)
        mid = self.route(peer="other")[1]["memory"]["memory_id"]
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.route(self.cancel, "other")[0], 200)
        self.assertTrue(self.route(self.cancel, "other")[1]["replayed"])
        self.assertEqual(self.route(peer="other")[0], 409)
        self.assertIsNone(self.db.get_memory(mid))
        receipts = self.db.conn.execute("SELECT * FROM memory_mirror_receipts").fetchall()
        self.assertEqual(len(receipts), 2)
        for r in receipts:
            self.assertEqual(tuple(r)[1:], (None, None, None))

    def test_replay_and_cancel_never_override_edits(self):
        mid = self.route()[1]["memory"]["memory_id"]
        self.db.confirm_or_pin_memory(mid, pinned=True)
        self.assertEqual(self.route()[0], 409)
        self.assertEqual(self.route(self.cancel)[0], 409)
        self.assertTrue(self.db.get_memory(mid)["pinned"])
        self.db.delete_memory(mid, "memory_only")
        self.assertEqual(self.route()[0], 409)
        self.assertTrue(self.route(self.cancel)[1]["replayed"])
        self.assertEqual(self.count(), 0)

    def test_cancellation_cannot_cascade_through_fusion(self):
        ids = [self.route(peer=x)[1]["memory"]["memory_id"] for x in ("p","other")]
        _, meta = fuse(self.db, None, {"source_ids": ids}, preview=True)
        code, _ = fuse(self.db, None, dict(source_ids=ids, summary=meta["assessment"]["proposed_summary"] or "已核对松针项目的选框。",
                                         preview_token=meta["preview_token"], topic=meta["topic"]))
        self.assertEqual(code, 201)
        self.assertEqual(self.route(self.cancel)[0], 409)
        self.assertEqual(self.count(), 3)

    def test_privacy_exclusion_and_role_rollback(self):
        for key, value, reset in (("private_mode", True, False), ("active_db_mode", "demo", "main")):
            self.db.update_settings({key: value})
            self.assertEqual(self.route()[0], 403)
            self.assertEqual(self.route(self.cancel)[0], 403)
            self.db.update_settings({key: reset})
        self.db.set_space_excluded("personal", True)
        self.assertEqual(self.route()[0], 403)
        self.db.set_space_excluded("personal", False)
        self.assertEqual(self.route()[0], 201)
        self.db.set_space_excluded("personal", True)
        self.assertEqual(self.route(self.cancel)[0], 409)
        self.assertEqual(self.route()[0], 409)
        self.assertEqual(self.count(), 1)
        self.assertFalse(self.db.conn.in_transaction)

    def test_revoke_while_saving_fails_without_body(self):
        original = self.db.create_memory
        def revoked(*args, **kw):
            saved = original(*args, **kw)
            self.gw.grants = {}
            return saved
        with patch.object(self.db, "create_memory", revoked):
            self.assertEqual(self.route(), (403, {"error": "memory_scope_missing"}))
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_mirror_receipts").fetchone()[0], 0)
        self.assertFalse(self.db.conn.in_transaction)

    def test_failed_receipt_rolls_back_memory_and_caller_tx_is_not_ours(self):
        self.db.conn.execute("BEGIN")
        self.assertEqual(self.route()[0], 503)
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.rollback()
        self.db.conn.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON memory_mirror_receipts
                              BEGIN SELECT RAISE(ABORT,'test'); END""")
        self.assertEqual(self.route()[0], 503)
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual(self.count(), 0)
        self.db.conn.execute("DROP TRIGGER reject_receipt")
        self.assertEqual(self.route()[0], 201)
        self.assertEqual(self.count(), 1)

    def test_illegal_bodies_fail_closed(self):
        for field in ({"_mirror_operation":"0"}, {"_mirror_operation":"B"*32}, {"_mirror_operation":3},
                      {"text": "  "}, {"_mirror_cancel": 1}, {"_mirror_cancel": True},
                      {"pinned": 1}, {"kind": "fused"}, {"confidence": float("nan")},
                      {"entities": [1, "标签"]}, {"source_agent": "assistant"}, {"peer": "x"}):
            self.assertEqual(self.route({**self.create, **field})[0], 400, field)
        self.assertEqual(self.route({"text":"甲", "kind":"fused"})[0], 400)
        self.assertEqual(self.count(), 0)

    def graph_fixture(self):
        self.app._graph_cache, self.app._graph_cache_lock = {}, threading.Lock()
        return self.db.create_memory("personal", "松针项目的阅读界面使用蓝色选框。",
            "松针项目的检索特征词是绿翡翠，阅读界面使用蓝色选框。",
            keywords=["松针项目", "阅读界面"], curation_status="user_confirmed")["memory_id"]

    def local_graph(self, **filters):
        code, p = self.app.handle_request("GET", "/api/memories/graph",
            {k:[v] for k,v in {"view":"stars", **filters}.items()}, {})
        self.assertEqual(code, 200, p)
        return p

    def test_star_cache_retains_search_but_hydrates_only_current_local_details(self):
        mid = self.graph_fixture()
        chart = self.local_graph()
        stable = chart["stats"]["revision"]
        node, = chart["nodes"]
        self.assertTrue(node["detail_deferred"])
        self.assertNotIn("绿翡翠", str(chart))
        self.assertEqual(node["verbatim_quote"], "")
        self.assertFalse(node.get("deliveries"))
        compact = self.local_graph(known=stable, q="绿翡翠")
        self.assertEqual(set(compact), {"revision", "matches"})
        self.assertEqual([m["memory_id"] for m in compact["matches"]], [mid])
        self.db.record_delivery(mid,"unit","codex","personal","unit","仅主机查询","仅主机片段",[])
        self.assertEqual(self.local_graph(known=stable), {"revision":stable,"matches":[]})
        self.assertIn("仅主机片段", str(self.local_graph(view="full")))
        code, part = self.app.handle_request("POST", "/api/memories/batch", {}, {"ids":[mid]})
        self.assertEqual(code, 200, part)
        local, = part["memories"]
        self.assertEqual(node["revision"], local["revision"])
        self.assertIn("仅主机片段", str(part))
        self.assertIn("绿翡翠", local["verbatim_quote"])
        paths = (("/api/memories/graph?view=stars&known="+stable, "GET"),
                 ("/api/memories/graph", "GET"), ("/api/memories/batch", "POST"))
        for path, method in paths:
            code, part = self.route({"ids":[mid]}, path=path, method=method)
            self.assertEqual(code, 200, path)
            self.assertNotIn("仅主机", str(part))
            if "stars" in path:
                self.assertIn("nodes", part)
                self.assertNotIn("绿翡翠", str(part))
                self.assertNotEqual(part["stats"]["revision"], stable)
            else:
                self.assertIn("绿翡翠", str(part))

    def test_star_cache_cannot_reuse_an_older_snapshot_across_spaces_and_permissions(self):
        mid = self.graph_fixture()
        previous = self.local_graph()["stats"]["revision"]
        def refresh():
            nonlocal previous
            result = self.local_graph(known=previous)
            self.assertIn("nodes", result)
            self.assertNotEqual(result["stats"]["revision"], previous)
            previous = result["stats"]["revision"]
            return result["nodes"]
        self.db.confirm_or_pin_memory(mid, pinned=True)
        self.assertTrue(refresh()[0]["pinned"])
        self.db.update_memory_metadata(mid, summary="元数据已改", keywords=["琥珀针叶"])
        self.assertIn("琥珀针叶", refresh()[0]["keywords"])
        self.db.create_space("其他松林",space_id="wood")
        refresh()
        mid2 = self.db.create_memory("wood","云杉标签","云杉标签")["memory_id"]
        self.assertIn(mid2, [x["memory_id"] for x in refresh()])
        self.db.set_space_excluded("wood",True)
        self.assertNotIn(mid2, [x["memory_id"] for x in refresh()])
        self.assertNotIn("云杉标签", str(self.local_graph(q="云杉")))
        self.db.set_pause("private")
        refresh()
        self.assertEqual(self.route({}, path="/api/memories/graph?view=stars", method="GET")[0],403)

    def test_read_in_flight_is_discarded_on_regrant_but_other_peers_are_independent(self):
        mid = self.graph_fixture()
        original = self.gw.dispatch
        for subject in ("other", "p"):
            def race(*args, **kw):
                reply = original(*args, **kw)
                state = {"mode":"tsnet", "peers":[{"id":subject}]}
                for scopes in ([], ["memory"]):
                    self.gw.grant({"peer_id":subject,"scopes":scopes}, state)
                return reply
            with patch.object(self.gw, "dispatch", race):
                result = self.route({"ids":[mid]}, path="/api/memories/batch")
            if subject == "p":
                self.assertEqual(result, (403, {"error": "device_not_authorized"}))
            else:
                self.assertEqual(result[0],200)
                self.assertIn("绿翡翠", str(result))

    def test_private_transition_between_read_and_return_drops_even_transient_results(self):
        mid = self.graph_fixture()
        original = self.app._route_request
        def race(*args, **kw):
            reply = original(*args, **kw)
            self.assertIn("绿翡翠", str(reply))
            self.db.set_pause("private")
            self.db.set_pause("resume")
            return reply
        with patch.object(self.app, "_route_request", race):
            result = self.route({"ids":[mid]}, path="/api/memories/batch")
        self.assertEqual(result[0],409)
        self.assertNotIn("绿翡翠", str(result))

    def test_invalid_switch_is_atomic_and_resets_stale_probe(self):
        start = self.link.role_config.copy()
        for field in ({"target_port": True}, {"target_port": 47821}, {"target_host": ["bad"]},
                      {"client_transport": "unknown"}, {"target_hostname": "a\nb"}):
            self.assertEqual(self.switch(role="client", **field)[0], 400)
            self.assertEqual(start, self.link.role_config)
            self.assertFalse(self.link.role_file.exists())
        with patch.object(self.link, "_save_role_config", side_effect=OSError()):
            self.assertEqual(self.switch(role="client")[0], 503)
        self.assertEqual(start, self.link.role_config)
        self.assertTrue(self.app._role_ready)
        self.link.last_probe = {"memory_ready": True}
        self.assertEqual(self.switch(target_host="test.invalid")[0], 200)
        self.assertIsNone(self.link.last_probe)

    def test_discard_read_in_flight_and_fence_switch_during_save(self):
        original = self.app._route_request
        def intercept(method, path, *args, **kwargs):
            if path == "/api/spaces":
                self.assertEqual(self.switch(target_host="p.invalid")[0], 200)
                return 200, {"old": True}
            if path == "/api/memories":
                self.assertEqual(self.switch(target_host="q.invalid")[0], 409)
            return original(method, path, *args, **kwargs)
        with patch.object(self.app, "_route_request", intercept):
            self.assertEqual(self.app.handle_request("GET", "/api/spaces", {}, {}),
                             (409, {"error": "设备的记忆范围已变化，请重新加载。", "code": "scope_changed"}))
            self.assertEqual(self.route()[0], 201)
        self.assertEqual(self.link.role_config["target_host"], "p.invalid")
        self.assertEqual(self.app._role_writes, 0)
        self.assertEqual(self.switch(target_host="q.invalid")[0], 200)

    def test_failed_scope_reconciliation_prevents_reads_and_saves(self):
        with patch.object(self.app.memory_sync, "on_role_changed", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                self.switch(target_host="test.invalid")
        self.assertEqual(self.app.handle_request("GET", "/api/spaces", {}, {})[0], 409)
        self.assertEqual(self.route()[0], 409)
        self.assertFalse(self.app._role_changing)
        self.assertEqual(self.switch(role="host")[0], 200)
        self.assertEqual(self.route()[0], 201)
