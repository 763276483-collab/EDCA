"""Synthetic SQLite regression cases for installation identity and safe handover."""
from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from core import mirror_ownership
from core.db import DesktopDB
from core.memory_lineage import mirror_revision
from core.fusion_store import fuse
from core.memory_sync import MemoryMirrorSync
from core.mirror_consistency import MirrorError
from tests.test_memory_mirror_consistency import BATCH, CREATE, FACT, MANIFEST, LocalHost, add


A = "a" * 32
B = "b" * 32


class ScopedLink(LocalHost):
    """Use real memory handlers. Check the expected identity on every call."""

    def __init__(self, host):
        super().__init__(host)
        self.client = True
        self.role_config.update(target_port=7201, client_transport="direct")
        self.connect(host, A)
        self.offline = False
        self.reject_write = False

    def connect(self, host, key):
        self.app.active_db = self.app.main_db = host
        self.app.mirror_host_id = key

    def is_client_mode(self):
        return self.client

    def call_host(self, method, target, body, timeout):
        if self.offline:
            return 503, {}
        parts = urlsplit(target)
        if parts.path == "/api/health":
            payload = {"ok": True, "scopes": self.scopes, "mirror_host_id": self.app.mirror_host_id}
            return self.filter(parts.path, body, 200, payload) if self.filter else (200, payload)
        if method == "GET":
            expected = parse_qs(parts.query).get("_mirror_host_id", [None])[0]
        else:
            body = dict(body)
            expected = body.pop("_mirror_host_id", None)
        if expected != self.app.mirror_host_id or (self.reject_write and parts.path == CREATE):
            return 409, {"error": "mirror_host_changed"}
        return super().call_host(method, target, body, timeout)


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "sync.json"
        self.host, self.other = DesktopDB(":memory:"), DesktopDB(":memory:")
        self.addCleanup(self.host.close)
        self.addCleanup(self.other.close)
        self.link = ScopedLink(self.host)
        self.db = DesktopDB(self.folder / "client.sqlite3")
        self.addCleanup(lambda: self.db.close())

    def start(self, client=True):
        self.link.client = client
        self.db.close()
        self.db = DesktopDB(self.folder / "client.sqlite3")
        app = SimpleNamespace(main_db=self.db, device_link=self.link)
        self.syncer = MemoryMirrorSync(app, self.path)
        self.db.failover_blocked = self.syncer.failover_blocked

    def sync(self, error=""):
        result = self.syncer.sync_once()
        self.assertEqual(result.get("error", ""), error, result)
        self.assertIs(result["ok"], not error, result)
        self.assertEqual(result["last_error_code"], error, result)
        return result

    def get(self, mid):
        return self.db.get_memory(mid, include_vectors=False)

    def raw(self, mid):
        return self.db.list_local_memory_manifest().get(mid)

    def legacy_rows(self, ids):
        self.db.upsert_synced_memories_batch([self.host.get_memory(mid) for mid in ids])
        # One old build recorded no provenance. An intermediate one left just
        # a transfer hint. Neither establishes a host's write authority.
        with self.db.conn:
            self.db.conn.executemany("DELETE FROM memory_mirror_origins WHERE memory_id=?", [(i,) for i in ids[:-1]])
        self.path.write_text(json.dumps({"last_sync_at": "2025-01-01", "synced_count": len(ids)}), "utf-8")

    def test_legacy_rows_survive_three_restarts_without_bypassing_revocation(self):
        self.host.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        msg, _, _ = self.host.insert_message_idempotent("unit", "codex", "s", "personal", "u", "user", FACT)
        revoked = add(self.host, source_message_id=msg["message_id"], session_id="s")
        active, gone = add(self.host), add(self.host)
        old_summary = add(self.host, "旧摘要", kind="fused", speaker="user", source_agent="edca_fusion")
        self.legacy_rows([revoked, active, old_summary, gone])
        ambiguous = add(self.db, "没有可区分来源的历史手工条目")
        self.db.upsert_connection("other", "codex", "Other", "1.0", "connected", True, ["personal"])
        msg, _, _ = self.db.insert_message_idempotent("other", "codex", "t", "personal", "u", "user", FACT)
        own = add(self.db, source_message_id=msg["message_id"], session_id="t")
        self.host.set_session_excluded("s", True, space_id="personal", connection_id="unit")
        self.host.delete_memory(gone, mode="memory_only")
        self.start()
        self.assertIsNone(self.get(active))
        late = add(self.db, "本机后来的独立记录")
        for i in range(3):
            if i:
                self.start()
            result = self.sync()
            self.assertEqual(result["pulled"], int(i == 0))
            self.assertEqual(result["quarantine_count"], 4)
            self.assertEqual(result["local_count"], 3)
            for mid in (active, late, own):
                self.assertIsNotNone(self.get(mid))
            for mid in (revoked, gone, old_summary, ambiguous):
                self.assertIsNone(self.get(mid))
                self.assertIsNotNone(self.raw(mid))
        self.host.delete_memory(active, mode="memory_only")
        self.assertEqual(self.sync()["deleted"], 0)
        self.start(client=False)
        self.assertFalse(self.syncer.failover_blocked())
        self.assertIsNone(self.get(active))
        self.assertEqual(self.raw(active)["summary"], FACT)
        self.assertIsNotNone(self.get(late))
        self.assertEqual(self.syncer.status()["quarantine_count"], 5)

    def test_read_only_legacy_match_withdraws_on_edit_and_renews_only_if_exact(self):
        mid = add(self.host)
        self.legacy_rows([mid])
        self.start()
        self.sync()
        self.assertIsNotNone(self.get(mid))
        self.host.update_memory_metadata(mid, summary="远端有了新的版本")
        self.sync("ownership_conflict")
        self.assertIsNone(self.get(mid))
        self.assertEqual(self.raw(mid)["summary"], FACT)
        self.host.update_memory_metadata(mid, summary=FACT)
        self.sync()
        self.assertIsNotNone(self.get(mid))
        self.assertEqual(self.db.conn.execute("SELECT managed FROM memory_mirror_bindings").fetchone()[0], 0)

    def test_local_copy_never_acquires_write_or_deletion_rights_by_id(self):
        same, fork = add(self.host), add(self.host)
        self.host.conn.backup(self.db.conn)
        self.start(client=False)
        self.db.update_memory_metadata(fork, summary="本机独立编辑")
        self.link.client = True
        self.syncer.on_role_changed()
        self.sync("ownership_conflict")
        self.assertEqual(self.get(fork)["summary"], "本机独立编辑")
        self.host.delete_memory(fork, mode="memory_only")
        self.assertEqual(self.sync()["deleted"], 0)
        self.assertFalse(self.raw(same)["mirrored"])
        self.host.delete_memory(same, mode="memory_only")
        self.assertEqual(self.sync()["deleted"], 0)
        self.assertIsNotNone(self.get(same))
        self.assertIsNotNone(self.get(fork))

    def test_upload_does_not_grant_ownership_to_identical_local_clone(self):
        mid = add(self.host)
        self.host.conn.backup(self.db.conn)
        self.start(client=False)
        self.link.client = True
        self.sync()
        self.db.confirm_or_pin_memory(mid, pinned=True)
        self.syncer.record_offline_op("patch", mid, {"pinned": True})
        self.assertEqual(self.sync("ownership_conflict")["pending_push_count"], 1)
        self.assertFalse(self.host.get_memory(mid)["pinned"])
        self.assertTrue(self.get(mid)["pinned"])

    def test_mixed_batch_has_no_partial_overwrite_or_cascade(self):
        local = add(self.host)
        self.host.conn.backup(self.db.conn)
        self.start(client=False)
        self.link.client = True
        self.syncer.on_role_changed()
        self.db.update_memory_metadata(local, summary="独立内容")
        new = add(self.host, "远端新增")
        with self.assertRaises(MirrorError):
            self.db.upsert_synced_memories_batch([self.host.get_memory(k) for k in (new, local)], origin=A)
        self.assertIsNone(self.raw(new))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_mirror_bindings").fetchone()[0], 0)
        self.host.delete_memory(local, mode="memory_only")
        self.sync()
        before = self.db.list_local_memory_manifest()
        for owner, victims in ((A, [new, local]), (B, [new])):
            with self.assertRaises(MirrorError):
                self.db.soft_delete_synced_memories_batch(victims, origin=owner, expected=before)
            self.assertEqual(self.db.list_local_memory_manifest(), before)
        self.db.update_memory_metadata(new, summary="本机尚未提交的编辑")
        self.host.delete_memory(new, mode="memory_only")
        self.sync("ownership_conflict")
        self.assertEqual(self.raw(new)["summary"], "本机尚未提交的编辑")

    def test_user_tombstone_is_not_a_host_retirement(self):
        mid = add(self.host)
        self.start()
        self.sync()
        self.db.delete_memory(mid, mode="memory_only")
        self.sync("ownership_conflict")
        self.assertIsNone(self.get(mid))
        self.start()
        self.sync("ownership_conflict")
        self.assertIsNone(self.raw(mid))

    def test_switch_hides_old_copies_and_remote_space_labels_without_erasing_local_data(self):
        self.start(client=False)
        self.db.create_space("本机空间", description="本机备注", space_id="overlap")
        self.host.create_space("远端同名编号", space_id="overlap")
        self.host.create_space("甲的专属空间", description="另有备注", space_id="only-a")
        self.link.client = True
        a = add(self.host, space="only-a")
        b = add(self.other)
        own = add(self.db, "本机记录", space="overlap")
        self.sync()
        self.link.role_config["target_host"] = "other"
        self.link.connect(self.other, B)
        self.assertTrue(self.syncer.failover_blocked())
        self.start()
        self.link.offline = True
        self.sync("host_unavailable")
        self.assertTrue(self.syncer.failover_blocked())
        self.assertIsNone(self.get(a))
        spaces = {s["space_id"]: s for s in self.db.list_spaces()}
        self.assertEqual((spaces["only-a"]["name"], spaces["only-a"]["description"]), ("only-a", ""))
        self.assertTrue(spaces["only-a"]["excluded"])
        self.assertEqual((spaces["overlap"]["name"], spaces["overlap"]["description"]), ("本机空间", "本机备注"))
        self.link.offline = False
        self.assertEqual(self.sync()["deleted"], 0)
        self.assertIsNotNone(self.raw(a))
        self.assertIsNotNone(self.get(b))
        self.assertIsNotNone(self.get(own))
        self.start(client=False)
        self.assertIsNone(self.get(a))
        self.assertIsNone(self.get(b))
        self.assertIsNotNone(self.get(own))
        self.link.role_config["target_host"] = "unit"
        self.link.connect(self.host, A)
        self.start()
        self.assertEqual(self.sync()["deleted"], 0)
        self.assertIsNotNone(self.get(a))
        self.assertIsNone(self.get(b))
        self.assertIsNotNone(self.raw(b))

    def test_malformed_or_changed_installation_cannot_reuse_authorization(self):
        mid = add(self.host)
        self.start()
        self.sync()
        for value in ("", "A" * 32, "0", 2, B, None):
            with self.subTest(value=value):
                def change(path, body, code, data):
                    if path == MANIFEST:
                        if value is None:
                            data.pop("mirror_host_id")
                        else:
                            data["mirror_host_id"] = value
                    return code, data
                self.link.filter = change
                self.sync("invalid_host")
                self.assertTrue(self.syncer.failover_blocked())
                self.assertIsNone(self.get(mid))
                self.link.filter = None
                self.sync()
                self.assertIsNotNone(self.get(mid))
        self.link.connect(self.other, B)
        self.assertEqual(self.sync()["deleted"], 0)
        self.assertIsNone(self.get(mid))
        self.assertIsNotNone(self.raw(mid))

    def test_failed_first_pull_is_scoped_even_before_successful_sync(self):
        for i in range(51):
            add(self.host, "合成条目 " + str(i))
        self.start()
        self.link.filter = lambda p, b, c, d: (503, {}) if p == BATCH and len(b["ids"]) == 1 else (c, d)
        self.assertEqual(self.sync("host_unavailable")["pulled"], 50)
        self.link.connect(self.other, B)
        self.link.filter = lambda p, b, c, d: (503, {}) if p == "/api/spaces" else (c, d)
        self.assertEqual(self.sync("host_unavailable")["quarantine_count"], 50)
        self.assertEqual(self.db.list_memories(), [])
        self.link.filter = None
        self.assertEqual(self.sync()["deleted"], 0)

    def test_partial_first_installation_still_binds_future_local_edits(self):
        add(self.host)
        self.start()
        self.link.filter = lambda p, b, c, d: (503, {}) if p == BATCH else (c, d)
        self.sync("host_unavailable")
        self.start()
        temp = add(self.db, "初次连接中断后在本机记录的内容")
        self.syncer.record_offline_op("create", temp)
        self.link.filter = None
        self.link.connect(self.other, B)
        self.assertEqual(self.sync("target_changed")["pending_push_count"], 1)
        self.assertEqual(self.other.list_memories(), [])
        self.assertIsNotNone(self.get(temp))
        self.link.connect(self.host, A)
        self.assertEqual(self.sync()["pending_push_count"], 0)

    def test_failed_scope_persistence_never_sends_a_create_on_retry(self):
        self.start()
        temp = add(self.db)
        self.syncer.record_offline_op("create", temp)
        with patch.object(self.syncer, "_save_state_locked", return_value=False):
            for _ in range(2):
                self.sync("state_write_failed")
        self.assertEqual(self.host.list_memories(), [])
        self.assertEqual(self.sync()["pushed"], 1)

    def test_replacement_host_never_rehomes_a_pending_create(self):
        self.start()
        temp = add(self.db)
        self.syncer.record_offline_op("create", temp)
        self.link.reject_write = True
        self.sync("invalid_host")
        self.link.reject_write = False
        self.link.connect(self.other, B)
        self.start()
        self.assertEqual(self.sync("target_changed")["pending_push_count"], 1)
        self.assertEqual(self.other.list_memories(), [])
        self.assertIsNotNone(self.get(temp))
        self.link.connect(self.host, A)
        self.link.role_config["target_port"] += 1
        done = self.sync()
        self.assertEqual((done["pushed"], done["pending_push_count"]), (1, 0))
        self.assertIsNone(self.get(temp))

    def test_unscoped_old_queue_never_inherits_a_subsequent_target(self):
        temp = add(self.db)
        self.path.write_text(json.dumps({"pending_ops": [{"op": "create", "memory_id": temp, "target": "unit"}]}),
                             "utf-8")
        self.start()
        self.syncer.record_offline_op("patch", temp, {"pinned": True})
        self.assertEqual(self.sync("target_changed")["pending_push_count"], 1)
        self.assertNotIn(CREATE, self.link.calls)
        self.assertIsNotNone(self.get(temp))

    def test_pending_history_is_never_promoted_by_a_missed_poll(self):
        pending = add(self.host, "待确认的旧条目", status="pending_confirm")
        later_confirmed = add(self.host, "后来用户确认", status="pending_confirm")
        self.start()
        self.sync()
        self.host.confirm_or_pin_memory(later_confirmed, confirm=True)
        one = add(self.host, "待确认后直接修订", supersedes_id=pending)
        two = add(self.host, "先确认后修订", supersedes_id=later_confirmed)
        self.assertEqual(self.sync()["pulled"], 4)
        self.assertEqual(self.get(pending)["pending_before_revision"], 1)
        self.assertEqual(self.get(later_confirmed)["pending_before_revision"], 0)
        self.assertFalse(self.get(one).get("previous_version"))
        self.assertTrue(self.get(two).get("previous_version"))
        for mid in (pending, later_confirmed):
            self.assertEqual(self.host.list_local_memory_manifest()[mid]["revision"], self.raw(mid)["revision"])
        self.start()
        self.assertEqual(self.sync()["pulled"], 0)
        self.assertIsNone(self.db.get_previous_version_brief(pending))
        self.assertIsNotNone(self.db.get_previous_version_brief(later_confirmed))

    def test_missing_or_invalid_pending_history_flag_cannot_downgrade_a_record(self):
        old = add(self.host, status="pending_confirm")
        self.start()
        self.sync()
        self.host.confirm_or_pin_memory(old, confirm=True)
        add(self.host, "修订后的新版本", supersedes_id=old)
        for bad in ("0", 2, 0.0, None, "missing"):
            def change(path, body, code, data):
                if path == BATCH:
                    prior = next(row for row in data["memories"] if row["memory_id"] == old)
                    if bad == "missing":
                        prior.pop("pending_before_revision", None)
                    else:
                        prior["pending_before_revision"] = bad
                return code, data
            self.link.filter = change
            self.sync("prior_state_unconfirmed" if bad == "missing" else "invalid_batch")
            self.assertEqual(self.get(old)["status"], "pending_confirm")
        self.link.filter = None
        self.sync()
        self.assertEqual(self.get(old)["pending_before_revision"], 0)
        marked = dict(self.get(old), pending_before_revision=1)
        self.db.upsert_synced_memories_batch([marked], origin=A)
        older = self.host.get_memory(old)
        older.pop("pending_before_revision", None)
        with self.assertRaises(MirrorError) as error:
            self.db.upsert_synced_memories_batch([older], origin=A)
        self.assertEqual(error.exception.code, "prior_state_unconfirmed")
        self.assertEqual(self.get(old)["pending_before_revision"], 1)

    def test_external_writer_between_snapshot_and_release_aborts_all_unhiding(self):
        ids = [add(self.host), add(self.host)]
        self.start()
        self.sync()
        self.syncer.block_failover()
        finish = mirror_ownership.finish

        def race(*args):
            external = sqlite3.connect(self.db.db_path)
            try:
                with external:
                    external.execute("UPDATE memories SET summary=? WHERE memory_id=?", ("并发本机编辑", ids[0]))
            finally:
                external.close()
            return finish(*args)
        with patch.object(mirror_ownership, "finish", side_effect=race):
            self.assertEqual(self.sync("local_changed")["quarantine_count"], 2)
        self.assertTrue(self.syncer.failover_blocked())
        self.assertTrue(all(self.get(mid) is None for mid in ids))
        self.assertEqual(self.raw(ids[0])["summary"], "并发本机编辑")
        self.sync("ownership_conflict")
        self.assertEqual(self.raw(ids[0])["summary"], "并发本机编辑")

    def stale_overlay(self):
        ids = [add(self.host), add(self.host)]
        _, preview = fuse(self.host, None, {"source_ids": ids}, preview=True)
        _, result = fuse(self.host, None, dict(source_ids=ids, strategy="supersede_sources",
                         preview_token=preview["preview_token"], topic=preview["topic"],
                         summary=preview["assessment"]["proposed_summary"]))
        overlay = result["memory"]["memory_id"]
        self.start()
        self.sync()
        for summary in ("本机临时编辑", FACT):
            self.db.update_memory_metadata(ids[0], summary=summary)
            self.syncer.record_offline_op("patch", ids[0], {"summary": summary})
        self.assertIsNone(self.get(overlay))
        return ids, overlay

    def test_reauthorizing_a_stale_overlay_rechecks_every_source_stamp(self):
        ids, overlay = self.stale_overlay()
        self.syncer.block_failover()
        forged = copy.deepcopy(self.host.get_memory(overlay))
        forged["curation"]["fusion"]["source_stamps"][0] = "wrong-source-stamp"
        revision = mirror_revision(forged)

        def change(path, body, code, data):
            if path in (BATCH, MANIFEST):
                for row in data.get("items", data.get("memories", [])):
                    if row["memory_id"] == overlay:
                        row["revision"] = revision
                        if path == BATCH:
                            row["curation"] = forged["curation"]
            return code, data
        self.link.filter = change
        for _ in range(2):
            failed = self.sync("invalid_lineage")
            self.assertEqual(failed["quarantine_count"], 3)
            self.assertIsNone(self.get(overlay))
            self.assertTrue(all(self.get(mid) is None for mid in ids))
        self.link.filter = None
        self.assertEqual(self.sync()["quarantine_count"], 0)
        self.assertIsNotNone(self.get(overlay))

    def test_restored_source_needs_fresh_overlay_and_stable_snapshot(self):
        other = add(self.host, "稍后撤回")
        ids, overlay = self.stale_overlay()
        self.host.delete_memory(other, mode="memory_only")
        requested = []

        def change(path, body, code, data):
            if path == BATCH:
                requested.extend(body["ids"])
            if path == MANIFEST and requested:
                data["items"][0]["revision"] = "other"
            return code, data
        self.link.filter = change
        self.sync("manifest_changed")
        self.assertIn(overlay, requested)
        self.assertIsNone(self.get(overlay))
        self.assertIsNotNone(self.raw(other))
        self.start()
        self.link.filter = None
        done = self.sync()
        self.assertEqual(done["deleted"], 1)
        self.assertIsNotNone(self.get(overlay))
        self.assertIsNone(self.raw(other))
        self.assertEqual(self.sync()["pulled"], 0)


if __name__ == "__main__":
    unittest.main()
