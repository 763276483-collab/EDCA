"""End-to-end manual mirror replay. Real Gateway and SQLite, in-process only."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace
from urllib.parse import urlsplit

from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.link_gateway import Gateway
from core.memory_sync import MemoryMirrorSync
from tests.test_memory_mirror_consistency import CREATE, FACT, add


HOST = "a" * 32
PEER = "synthetic-peer"


class Peer:
    def __init__(self):
        self.role_config = dict(target_host="unit", target_port=5301, client_transport="direct")
        self.peer = PEER
        self.before = self.after = self.health = None
        self.supported = True
        self.posts = []
        self.results = []

    def is_client_mode(self):
        return True

    def call_host(self, method, path, body, timeout):
        request = {"method": method, "path": path, "body": dict(body)}
        manual = method == "POST" and urlsplit(path).path == CREATE
        if manual:
            self.posts.append(request)
            if self.before:
                override = self.before(request)
                if override:
                    return override
        code, data = self.gateway.route(self.peer, request)
        if path == "/api/health" and self.health:
            self.health(data)
        if path == "/api/health" and not self.supported:
            data.pop("mirror_manual_replay", None)
        if manual:
            self.results.append((code, data))
            if self.after:
                return self.after(request, code, data)
        return code, data


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state = self.dir / "sync.json"
        self.link = Peer()
        self.client = self.host = None
        self.addCleanup(self.close)
        self.start()

    def close(self):
        if self.client:
            self.client.close()
        if self.host:
            self.host.close()

    def start(self):
        self.close()
        self.host = DesktopDB(self.dir / "host.sqlite3")
        self.client = DesktopDB(self.dir / "client.sqlite3")
        app = SimpleNamespace(
            main_db=self.host, active_db=self.host, mirror_host_id=HOST,
            device_link=SimpleNamespace(is_client_mode=lambda: False), bge_holder=SimpleNamespace(status="offline"))
        for name in ("handle_request", "_route_request", "_handle_local_request", "_gateway_health_extra"):
            setattr(app, name, MethodType(getattr(EDCACoreApp, name), app))
        self.link.gateway = app.device_link.gateway = Gateway(
            self.dir, app.handle_request, health_extra=app._gateway_health_extra, mirror_host_id=HOST)
        self.link.gateway.grants = {PEER: ["memory"]}
        self.app = app
        self.syncer = MemoryMirrorSync(SimpleNamespace(main_db=self.client, device_link=self.link), self.state)
        self.client.failover_blocked = self.syncer.failover_blocked

    def create(self):
        mid = add(self.client)
        self.syncer.record_offline_op("create", mid)
        return mid

    def delete(self, mid):
        self.client.delete_memory(mid, mode="memory_only")
        self.syncer.record_offline_op("delete", mid)

    def sync(self, error=""):
        result = self.syncer.sync_once()
        self.assertEqual(result.get("error", ""), error, result)
        self.assertIs(result["ok"], not error, result)
        self.assertNotIn(FACT, str(result))
        return result

    def drop_reply(self):
        mid = self.create()
        self.link.after = lambda req, code, data: (503, {})
        self.assertEqual(self.sync("host_unavailable")["pending_push_count"], 1)
        self.link.after = None
        self.assertEqual(len(self.host.list_memories()), 1)
        self.assertIsNotNone(self.client.get_memory(mid))
        self.assertNotIn(FACT, self.state.read_text("utf-8"))
        return mid

    def test_first_reply_lost_then_both_databases_restart(self):
        temp = self.drop_reply()
        before = self.link.posts[0]["body"]
        self.assertRegex(before["_mirror_operation"], r"^[0-9a-f]{32}$")
        self.assertEqual(before["_mirror_host_id"], HOST)
        self.start()
        self.link.role_config["target_port"] += 1
        result = self.sync()
        self.assertEqual((result["pushed"], result["deleted"], result["pending_push_count"]), (1, 1, 0))
        self.assertEqual(self.link.posts[-1]["body"], before)
        self.assertEqual([code for code, _ in self.link.results], [201, 200])
        self.assertEqual([body["replayed"] for _, body in self.link.results], [False, True])
        self.assertEqual(len(self.host.list_memories()), 1)
        self.assertIsNone(self.client.get_memory(temp))
        self.assertEqual(len(self.client.list_memories()), 1)
        self.assertEqual(self.sync()["pushed"], 0)
        self.assertEqual(len(self.link.posts), 2)

    def test_identical_notes_have_independent_keys_and_reentrant_sync_is_busy(self):
        self.create()
        self.create()

        def overlap(req):
            self.assertTrue(self.syncer.sync_once()["busy"])
        self.link.before = overlap
        self.assertEqual(self.sync()["pushed"], 2)
        self.assertEqual(len({req["body"]["_mirror_operation"] for req in self.link.posts}), 2)
        self.assertEqual(len(self.host.list_memories()), 2)
        self.assertEqual(len(self.client.list_memories()), 2)

    def test_no_unprotected_retry_even_after_a_legacy_host_upgrades(self):
        self.link.supported = False
        temp = self.drop_reply()
        self.assertNotIn("_mirror_operation", self.link.posts[0]["body"])
        self.sync("manual_reply_unknown")
        self.link.supported = True
        self.start()
        self.sync("manual_reply_unknown")
        self.assertIsNotNone(self.client.get_memory(temp))
        self.delete(temp)
        self.assertEqual(self.sync("manual_reply_unknown")["pending_push_count"], 1)
        self.assertEqual(len(self.link.posts), 1)
        self.assertEqual(len(self.host.list_memories()), 1)

    def test_unavailable_receipts_denial_or_another_installation_do_not_replay(self):
        self.drop_reply()
        self.link.supported = False
        self.sync("manual_reply_unknown")
        self.link.supported = True
        self.link.gateway.grants = {}
        self.sync("not_authorized")
        self.link.gateway.grants = {PEER: ["memory"]}
        self.app.mirror_host_id = self.link.gateway.mirror_host_id = "b" * 32
        self.sync("target_changed")
        self.assertEqual(len(self.link.posts), 1)
        self.start()
        self.assertEqual(self.sync()["pending_push_count"], 0)
        self.assertEqual(len(self.host.list_memories()), 1)

    def test_new_authenticated_peer_cannot_replay_an_old_installation_queue(self):
        temp = self.drop_reply()
        before = self.link.posts[0]["body"]
        self.assertRegex(before["_mirror_peer_id"], r"^[0-9a-f]{32}$")
        self.start()
        self.link.peer = "another-test-account"
        self.link.gateway.grants = {self.link.peer: ["memory"]}
        self.sync("invalid_peer")
        self.assertTrue(self.syncer.failover_blocked())
        self.assertIsNotNone(self.client.get_memory(temp))
        self.assertEqual(len(self.host.list_memories()), 1)
        self.assertEqual(len(self.link.posts), 1)
        self.link.peer = PEER
        self.start()
        self.sync()
        self.assertIs(self.link.results[-1][1]["replayed"], True)
        self.assertEqual(len(self.host.list_memories()), 1)

    def test_pending_attempt_cannot_acquire_a_missing_peer_during_upgrade(self):
        self.drop_reply()
        saved = json.loads(self.state.read_text("utf-8"))
        saved.pop("observed_peer", None)
        saved.pop("active_peer", None)
        saved["pending_ops"][0].pop("peer_id", None)
        self.state.write_text(json.dumps(saved), "utf-8")
        self.start()
        self.assertEqual(self.sync("invalid_peer")["pending_push_count"], 1)
        self.assertEqual(len(self.host.list_memories()), 1)
        self.assertEqual(len(self.link.posts), 1)

    def test_peer_change_between_handshake_and_post_rejected_at_gateway(self):
        self.create()

        def replace_peer(request):
            self.link.peer = "another-test-account"
            self.link.gateway.grants = {self.link.peer: ["memory"]}
        self.link.before = replace_peer
        self.sync("invalid_peer")
        self.assertEqual(self.link.results[-1], (409, {"error": "mirror_peer_changed"}))
        self.assertEqual(self.host.list_memories(), [])
        self.link.peer = PEER
        self.link.before = None
        self.start()
        self.sync()
        self.assertEqual(len(self.host.list_memories()), 1)

    def test_malformed_peer_identification_never_spends_a_retry(self):
        self.drop_reply()
        for invalid in ("", None, 1, "NOT-A-LABEL"):
            self.link.health = lambda body: body.update(mirror_peer_id=invalid)
            self.sync("invalid_peer")
        self.link.health = lambda body: body.pop("mirror_peer_id")
        self.sync("invalid_peer")
        self.assertEqual(len(self.link.posts), 1)
        self.link.health = None
        self.sync()
        self.assertEqual(len(self.host.list_memories()), 1)

    def test_unconfirmed_operation_echo_never_cleans_the_local_note(self):
        temp = self.create()
        self.link.after = lambda req, code, data: (code, dict(data, mirror_operation="c" * 32))
        self.sync("manual_reply_unknown")
        self.assertIsNotNone(self.client.get_memory(temp))
        self.link.after = None
        self.sync()
        self.assertEqual(len(self.host.list_memories()), 1)

    def test_local_edits_after_a_lost_reply_are_preserved_without_a_second_post(self):
        temp = self.drop_reply()
        self.client.update_memory_metadata(temp, summary="副机后来又改过")
        self.syncer.record_offline_op("patch", temp, {"summary": "副机后来又改过"})
        self.start()
        self.assertEqual(self.sync("manual_replay_changed")["pending_push_count"], 1)
        self.assertEqual(self.client.get_memory(temp)["summary"], "副机后来又改过")
        self.assertEqual(len(self.link.posts), 1)
        self.assertEqual(self.host.list_memories()[0]["summary"], FACT)

    def test_a_modified_host_record_cannot_be_overwritten_or_cancelled(self):
        temp = self.drop_reply()
        mid = self.host.list_memories()[0]["memory_id"]
        self.host.update_memory_metadata(mid, summary="主机修订过的版本")
        self.sync("manual_replay_conflict")
        self.assertIsNotNone(self.client.get_memory(temp))
        self.delete(temp)
        self.assertEqual(self.sync("manual_replay_conflict")["pending_push_count"], 1)
        self.assertEqual(self.host.get_memory(mid)["summary"], "主机修订过的版本")
        self.assertEqual(self.client.list_memories(), [])

    def test_deleted_host_record_does_not_reappear_after_retry(self):
        temp = self.drop_reply()
        self.host.delete_memory(self.host.list_memories()[0]["memory_id"], mode="memory_only")
        self.sync("manual_replay_conflict")
        self.assertIsNotNone(self.client.get_memory(temp))
        self.assertEqual(self.host.list_memories(), [])
        self.delete(temp)
        self.assertEqual(self.sync()["pending_push_count"], 0)
        self.assertEqual(self.host.list_memories(), [])

    def test_cancellation_also_survives_lost_reply_and_restart(self):
        temp = self.drop_reply()
        self.delete(temp)
        self.link.after = lambda req, code, data: (503, {})
        self.sync("host_unavailable")
        self.assertEqual(self.host.list_memories(), [])
        self.link.after = None
        self.start()
        self.assertEqual(self.sync()["pending_push_count"], 0)
        for request in self.link.posts[1:]:
            self.assertEqual(set(request["body"]), {"_mirror_cancel", "_mirror_host_id", "_mirror_operation", "_mirror_peer_id"})
            self.assertIs(request["body"]["_mirror_cancel"], True)
            self.assertEqual(request["body"]["_mirror_operation"], self.link.posts[0]["body"]["_mirror_operation"])
        self.assertIs(self.link.results[-1][1]["replayed"], True)
        self.assertEqual(self.client.list_memories(), [])
        self.assertEqual(self.host.list_memories(), [])

    def test_delayed_first_request_cannot_overtake_its_cancellation(self):
        temp = self.create()
        self.link.before = lambda req: (503, {})
        self.sync("host_unavailable")
        late = self.link.posts[0]
        self.delete(temp)
        self.link.before = None
        self.sync()
        code, result = self.link.gateway.route(PEER, late)
        self.assertEqual((code, result["error"]), (409, "mirror_operation_conflict"))
        self.assertEqual(self.host.list_memories(), [])

    def test_delete_while_original_post_in_flight_uses_receipt_only(self):
        temp = self.create()

        def concurrent_delete(req, code, data):
            self.delete(temp)
            return code, data
        self.link.after = concurrent_delete
        self.assertEqual(self.sync("local_changed")["pending_push_count"], 1)
        self.link.after = None
        self.sync()
        self.assertIs(self.link.posts[1]["body"]["_mirror_cancel"], True)
        self.assertEqual(self.host.list_memories(), [])
        self.assertEqual(self.client.list_memories(), [])


if __name__ == "__main__":
    unittest.main()
