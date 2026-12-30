"""Synthetic in-process SQLite mirrors. No sockets, services, or model loading."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.fusion_store import fuse
from core.memory_lineage import mirror_revision
from core.memory_sync import MemoryMirrorSync


MANIFEST = "/api/memories/manifest"
BATCH = "/api/memories/batch"
CREATE = "/api/memories"
FACT = "星砂项目的端口设为3000"


def add(db, text=FACT, space="personal", **kwargs):
    return db.create_memory(space, text, text, keywords=["星砂项目", "服务配置"],
                            entities=["星砂项目"], category="项目约定", confidence=1.0, **kwargs)["memory_id"]


class LocalHost:
    """Dispatch the real linked routes and optionally corrupt one response."""

    def __init__(self, db):
        self.app = SimpleNamespace(main_db=db, active_db=db, bge_holder=SimpleNamespace(status="offline"))
        self.role_config = {"target_host": "unit"}
        self.scopes = ["memory"]
        self.legacy = False
        self.calls = []
        self.filter = None

    def is_client_mode(self):
        return True

    def call_host(self, method, target, body, timeout):
        url = urlsplit(target)
        path = url.path
        self.calls.append(path)
        query = parse_qs(url.query)
        query["_linked_memory"] = ["1"]
        if self.legacy:
            query.pop("mirror", None)
        if path == "/api/health":
            code, data = 200, {"ok": True, "scopes": self.scopes}
        elif path == "/api/agent/ingest":
            code, data = 200, {"accepted": False}
        else:
            if method == "DELETE":
                body = {"mode": "memory_only"}
            code, data = EDCACoreApp._handle_local_request(self.app, method, path, query, body)
        if self.legacy:
            data.pop("mirror", None)
            for record in data.get("items", data.get("memories", [])):
                record.pop("revision", None)
                if path == MANIFEST:
                    record.pop("space_id", None)
        if self.filter:
            return self.filter(path, body, code, data)
        return code, data


class MirrorConsistencyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "mirror.json"
        self.host, self.db = DesktopDB(":memory:"), DesktopDB(":memory:")
        self.addCleanup(self.host.close)
        self.addCleanup(self.db.close)
        self.link = LocalHost(self.host)
        self.app = SimpleNamespace(main_db=self.db, device_link=self.link)
        self.mirror = MemoryMirrorSync(self.app, self.path)

    def sync(self, expect=True):
        result = self.mirror.sync_once()
        self.assertIs(result["ok"], expect, result)
        if not expect:
            self.assertTrue(result["last_error"])
        return result

    def retiring(self):
        mid = add(self.host)
        self.sync()
        self.host.delete_memory(mid, mode="memory_only")
        return mid

    def overlay(self):
        ids = [add(self.host), add(self.host)]
        _, preview = fuse(self.host, None, {"source_ids": ids}, preview=True)
        code, reply = fuse(self.host, None, dict(source_ids=ids, strategy="supersede_sources",
                          preview_token=preview["preview_token"], topic=preview["topic"],
                          summary=preview["assessment"]["proposed_summary"]))
        self.assertEqual(code, 201)
        return ids, reply["memory"]["memory_id"]

    def test_metadata_edits_invalidate_overlay_without_clock_change(self):
        ids, overlay = self.overlay()
        self.assertEqual(self.sync()["pulled"], 3)
        self.assertEqual([m["memory_id"] for m in self.db.list_memories()], [overlay])
        previous = self.db.conn.total_changes
        self.assertEqual(self.sync()["pulled"], 0)
        self.assertEqual(self.db.conn.total_changes, previous)
        self.host.update_memory_metadata(ids[0], summary="星砂项目的服务配置", confidence=0.4)
        updated = self.sync()
        self.assertEqual((updated["pulled"], updated["deleted"]), (1, 1))
        self.assertEqual(self.db.get_memory(ids[0])["confidence"], 0.4)
        self.assertEqual(self.db.get_memory(ids[0])["summary"], "星砂项目的服务配置")
        self.assertIsNone(self.db.get_memory(overlay))
        row = self.db.conn.execute("SELECT summary,curation_json FROM memories WHERE memory_id=?", (overlay,)).fetchone()
        self.assertEqual(tuple(row), ("", None))

    def test_overlay_across_batches_requires_exact_source_stamps(self):
        sources, overlay = self.overlay()
        for _ in range(50):
            add(self.host)
        invalid = self.host.get_memory(overlay)
        invalid["curation"]["fusion"]["source_stamps"][0] = "0" * 64
        revision = mirror_revision(invalid)

        def split(path, body, code, data):
            if path == MANIFEST:
                def priority(row):
                    mid = row["memory_id"]
                    return -1 if mid == overlay else int(mid in sources)
                data["items"].sort(key=priority)
                data["items"][0]["revision"] = revision
            if path == BATCH:
                for row in data["memories"]:
                    if row["memory_id"] == overlay:
                        row.update(curation=invalid["curation"], revision=revision)
            return code, data

        self.link.filter = split
        self.assertEqual(self.sync(False)["error"], "invalid_lineage")
        self.assertIsNone(self.db.get_memory(overlay))
        self.assertEqual(self.sync(False)["error"], "invalid_lineage")
        self.link.filter = None
        self.sync()
        self.assertIsNotNone(self.db.get_memory(overlay))
        self.assertEqual(self.sync()["pulled"], 0)

    def test_invalid_manifest_never_retires_copies_or_local_only_notes(self):
        old = self.retiring()
        local = add(self.db, "这条内容只在本机保存")
        previous = self.mirror.status()
        item = {"memory_id": "x", "updated_at": "t", "pinned": False, "revision": "v"}
        for data in ({}, {"items": []}, {"items": [], "total": False}, {"items": [], "total": 1},
                     {"items": [], "total": 0, "partial": True}, {"items": [item, item], "total": 2},
                     {"items": [], "total": 0, "mirror": False}, {"items": [None], "total": 1},
                     {"items": [{**item, "revision": ""}], "total": 1, "mirror": True}):
            with self.subTest(data=data):
                self.link.filter = lambda p, b, c, d: (200, data) if p == MANIFEST else (c, d)
                result = self.sync(False)
                self.assertEqual(result["last_sync_at"], previous["last_sync_at"])
                self.assertEqual(result["synced_count"], 1)
                self.assertIsNotNone(self.db.get_memory(old))
        self.link.filter = None
        self.assertEqual(self.sync()["deleted"], 1)
        self.assertIsNone(self.db.get_memory(old))
        self.assertIsNotNone(self.db.get_memory(local))

    def test_no_partial_extra_or_corrupt_batch_even_for_old_hosts(self):
        old = self.retiring()
        a, b = add(self.host), add(self.host)
        for mode in ("fail", "empty", "short", "duplicate", "unexpected", "tampered", "owner", "legacy_extra"):
            def corrupt(path, body, code, data):
                if path == BATCH:
                    rows = data["memories"]
                    if mode == "fail":
                        return 503, {"error": "never echo secrets"}
                    if mode == "empty":
                        rows.clear()
                    if mode == "short":
                        rows.pop()
                    if mode == "duplicate":
                        rows[0] = rows[1]
                    if mode == "unexpected":
                        rows[0]["memory_id"] = "outside-request"
                    if mode == "tampered":
                        rows[0]["summary"] = "批次与清单不符"
                    if mode == "owner":
                        rows[0]["owner_id"] = "other"
                    if mode == "legacy_extra":
                        rows.append(dict(rows[0], memory_id="extra"))
                return code, data
            with self.subTest(mode=mode):
                self.link.legacy = mode == "legacy_extra"
                self.link.filter = corrupt
                status = self.sync(False)
                self.assertEqual((status["pulled"], status["synced_count"]), (0, 1))
                self.assertNotIn("never echo", str(status))
                self.assertEqual(set(self.db.list_local_memory_manifest()), {old})
        self.link.filter = None
        self.sync()
        self.assertEqual(set(self.db.list_local_memory_manifest()), {a, b})

    def test_later_batch_failure_and_changing_snapshot_defer_cleanup(self):
        old = self.retiring()
        for _ in range(51):
            add(self.host)
        self.link.calls.clear()
        self.link.filter = lambda p, b, c, d: (503, {}) if p == BATCH and len(b["ids"]) == 1 else (c, d)
        result = self.sync(False)
        self.assertEqual((result["pulled"], result["synced_count"]), (50, 1))
        self.assertIsNotNone(self.db.get_memory(old))
        self.link.calls.clear()

        def change_during_pull(path, body, code, data):
            if path == BATCH:
                add(self.host)
            return code, data

        self.link.filter = change_during_pull
        self.assertEqual(self.sync(False)["error"], "manifest_changed")
        self.assertEqual(self.link.calls.count(MANIFEST), 2)
        self.assertIsNotNone(self.db.get_memory(old))
        self.link.filter = None
        final = self.sync()
        self.assertEqual((final["pulled"], final["deleted"], final["synced_count"]), (1, 1, 52))

    def test_scope_and_space_exclusion_before_failure_reenable_after_success(self):
        self.host.create_space("合成项目", space_id="demo-space")
        mid = add(self.host, space="demo-space")
        self.sync()
        self.host.set_space_excluded("demo-space", True)
        self.link.filter = lambda p, b, c, d: (503, {}) if p == MANIFEST else (c, d)
        self.sync(False)
        space = lambda: next(s for s in self.db.list_spaces() if s["space_id"] == "demo-space")
        self.assertTrue(space()["excluded"])
        self.assertNotEqual(space()["name"], "合成项目")
        self.assertIn(mid, self.db.list_local_memory_manifest())
        self.link.filter = None
        self.assertEqual(self.sync()["deleted"], 1)
        self.host.set_space_excluded("demo-space", False)
        self.link.filter = lambda p, b, c, d: (200, {"memories": []}) if p == BATCH else (c, d)
        self.sync(False)
        self.assertTrue(space()["excluded"])
        self.link.filter = None
        self.sync()
        self.assertFalse(space()["excluded"])
        self.assertEqual(space()["name"], "合成项目")
        self.assertIsNotNone(self.db.get_memory(mid))

    def test_explicit_space_must_match_both_scope_and_batch(self):
        self.host.create_space("项目", space_id="project")
        add(self.host)
        for sid, error in (("unknown", "invalid_manifest"), ("project", "manifest_changed")):
            def wrong_scope(path, body, code, data):
                if path == MANIFEST:
                    data["items"][0]["space_id"] = sid
                return code, data
            self.link.filter = wrong_scope
            self.assertEqual(self.sync(False)["error"], error)
            self.assertEqual(self.db.list_local_memory_manifest(), {})
        self.link.filter = None
        self.sync()

    def test_legacy_host_pin_fallback_and_rebinding_preserve_history(self):
        old = add(self.host)
        fresh = add(self.host, "星砂项目的端口设为7000", supersedes_id=old)
        self.assertEqual(self.sync()["pulled"], 2)
        self.db.conn.execute("DELETE FROM memory_mirror_origins WHERE memory_id=?", (fresh,))
        self.db.conn.commit()
        self.link.legacy = True
        self.assertEqual(self.sync()["pulled"], 1)
        self.assertEqual(self.sync()["pulled"], 0)
        self.assertTrue(self.db.list_local_memory_manifest()[fresh]["mirrored"])
        self.host.confirm_or_pin_memory(fresh, pinned=True)
        self.assertEqual(self.sync()["pulled"], 1)
        self.assertTrue(self.db.get_memory(fresh)["pinned"])
        self.assertEqual(self.db.get_memory(old)["status"], "superseded")

    def test_acknowledged_create_restarts_without_duplicate_or_early_delete(self):
        temp = add(self.db)
        self.mirror.record_offline_op("create", temp)
        self.link.filter = lambda p, b, c, d: (503, {}) if p == BATCH else (c, d)
        first = self.sync(False)
        self.assertEqual((first["pending_push_count"], first["pushed"]), (1, 1))
        self.assertIsNotNone(self.db.get_memory(temp))
        self.mirror = MemoryMirrorSync(self.app, self.path)
        self.link.filter = None
        done = self.sync()
        self.assertEqual((done["pending_push_count"], done["pushed"]), (0, 0))
        self.assertEqual(self.link.calls.count(CREATE), 1)
        self.assertIsNone(self.db.get_memory(temp))
        self.assertEqual(len(self.db.list_memories()), 1)
        self.assertEqual(self.db.list_memories()[0]["memory_id"], self.host.list_memories()[0]["memory_id"])

    def test_new_local_edit_during_create_is_not_overwritten_by_ack(self):
        temp = add(self.db)
        self.mirror.record_offline_op("create", temp)

        def edit_while_pushing(path, body, code, data):
            if path == CREATE:
                self.db.confirm_or_pin_memory(temp, pinned=True)
                self.mirror.record_offline_op("patch", temp, {"pinned": True})
            return code, data

        self.link.filter = edit_while_pushing
        self.assertEqual(self.sync(False)["pending_push_count"], 2)
        self.link.filter = None
        self.assertEqual(self.sync()["pending_push_count"], 0)
        self.assertEqual(self.link.calls.count(CREATE), 1)
        self.assertTrue(self.host.list_memories()[0]["pinned"])
        self.assertTrue(self.db.list_memories()[0]["pinned"])

    def test_mixed_patch_concurrent_with_pull_survives_for_next_cycle(self):
        mid = add(self.host)
        self.sync()
        self.host.update_memory_metadata(mid, summary="远端修改")

        def edit_while_pulling(path, body, code, data):
            if path == BATCH:
                self.db.update_memory_metadata(mid, summary="本机新编辑")
                self.db.confirm_or_pin_memory(mid, pinned=True)
                self.mirror.record_offline_op("patch", mid, {"summary": "本机新编辑", "pinned": True})
            return code, data

        self.link.filter = edit_while_pulling
        self.assertEqual(self.sync(False)["pending_push_count"], 1)
        self.assertEqual(self.db.get_memory(mid)["summary"], "本机新编辑")
        self.link.filter = None
        self.assertEqual(self.sync()["pending_push_count"], 0)
        self.assertTrue(self.host.get_memory(mid)["pinned"])
        self.assertEqual(self.host.get_memory(mid)["summary"], "本机新编辑")

    def test_missing_permission_or_changed_target_cannot_replay_offline_notes(self):
        temp = add(self.db)
        self.mirror.record_offline_op("create", temp)
        self.link.scopes = []
        self.assertEqual(self.sync(False)["error"], "memory_scope_missing")
        self.link.scopes = ["memory"]
        self.link.role_config["target_host"] = "elsewhere"
        self.assertEqual(self.sync(False)["error"], "target_changed")
        self.link.role_config["target_host"] = "unit"
        self.db.update_settings({"private_mode": True})
        self.assertEqual(self.sync(False)["error"], "sync_paused")
        self.assertNotIn(CREATE, self.link.calls)
        self.assertIsNotNone(self.db.get_memory(temp))

    def test_assistant_notes_require_modern_host_and_original_role(self):
        self.db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        msg, _, _ = self.db.insert_message_idempotent(
            "unit", "codex", "source", "personal", "turn", "assistant", FACT, source_channel="hook")
        temp = add(self.db, source_message_id=msg["message_id"], speaker="assistant", source_agent="codex")
        self.mirror.record_offline_op("create", temp)
        self.assertEqual(self.sync(False)["error"], "origin_unavailable")
        self.link.scopes.append("mcp")
        self.link.legacy = True
        self.assertEqual(self.sync(False)["error"], "origin_unavailable")
        self.assertNotIn(CREATE, self.link.calls)
        self.link.legacy = False
        requests = []

        def accept_ingest(path, body, code, data):
            if path == "/api/agent/ingest":
                requests.append(body)
                remote = add(self.host, body["text"], speaker=body["role"], source_agent=body["agent_type"])
                return 200, {"accepted": True, "memory_created": remote}
            return code, data

        self.link.filter = accept_ingest
        self.sync()
        self.assertEqual([(r["role"], r["source_channel"], r["session_id"]) for r in requests],
                         [("assistant", "hook", "source")])
        self.assertEqual(self.db.list_memories()[0]["speaker"], "assistant")

    def test_failover_denial_survives_restart_but_not_healthy_sync(self):
        add(self.host)
        self.sync()
        self.link.filter = lambda p, b, c, d: (503, {})
        self.sync(False)
        self.assertTrue(self.mirror.is_failover_active())
        self.assertFalse(self.mirror.failover_blocked())
        self.link.filter = None
        self.link.scopes.clear()
        self.sync(False)
        self.mirror = MemoryMirrorSync(self.app, self.path)
        self.assertTrue(self.mirror.failover_blocked())
        self.link.is_client_mode = lambda: False
        self.assertFalse(self.mirror.failover_blocked())
        self.link.is_client_mode = lambda: True
        self.link.scopes = ["memory"]
        self.link.filter = lambda p, b, c, d: (503, {})
        self.sync(False)
        self.assertTrue(self.mirror.failover_blocked())
        self.assertFalse(self.mirror.is_failover_active())
        self.link.filter = None
        self.sync()
        self.assertFalse(self.mirror.failover_blocked())

        def simultaneous_denial(path, body, code, data):
            if path == MANIFEST:
                self.mirror.block_failover()
            return code, data

        self.link.filter = simultaneous_denial
        self.sync(False)
        self.assertTrue(self.mirror.failover_blocked())

    def test_hidden_session_then_batch_failure_locks_offline_reads(self):
        self.host.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        msg, _, _ = self.host.insert_message_idempotent(
            "unit", "codex", "session", "personal", "turn", "user", FACT)
        source = add(self.host, source_message_id=msg["message_id"], session_id="session")
        self.sync()
        self.host.set_session_excluded("session", True, connection_id="unit", space_id="personal")
        add(self.host)
        self.link.filter = lambda p, b, c, d: (503, {}) if p == BATCH else (c, d)
        self.sync(False)
        self.assertIn(source, self.db.list_local_memory_manifest())
        self.assertTrue(self.mirror.failover_blocked())
        self.link.filter = None
        self.sync()
        self.assertNotIn(source, self.db.list_local_memory_manifest())
        self.assertFalse(self.mirror.failover_blocked())

    def test_only_legacy_protocol_can_skip_unsigned_fusion(self):
        ordinary = add(self.host)
        bad = add(self.host)

        def unsupported_summary(path, body, code, data):
            if path == BATCH:
                invalid = next(m for m in data["memories"] if m["memory_id"] == bad)
                invalid.update(kind="fused", source_agent="edca_fusion")
            return code, data

        self.link.filter = unsupported_summary
        self.assertEqual(self.sync(False)["pulled"], 0)
        self.link.legacy = True
        partial = self.sync(False)
        self.assertEqual(partial["error"], "legacy_fusion")
        self.assertEqual(partial["pulled"], 1)
        self.assertIsNotNone(self.db.get_memory(ordinary))
        self.assertIsNone(self.db.get_memory(bad))

    def test_failed_state_save_does_not_report_a_successful_sync(self):
        add(self.host)
        self.path.write_text("placeholder", encoding="utf-8")
        self.mirror = MemoryMirrorSync(self.app, self.path / "not-writable.json")
        result = self.sync(False)
        self.assertEqual(result["error"], "state_write_failed")
        self.assertEqual((result["synced_count"], result["last_sync_at"]), (0, ""))


if __name__ == "__main__":
    unittest.main()
