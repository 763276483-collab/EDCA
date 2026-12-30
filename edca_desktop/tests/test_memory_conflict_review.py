"""Real SQLite transactions. No peer, live database, models or network involved."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService

PATH = "/api/local/conflict-review"
AT = "2026-03-06T12:00:00+08:00"
Q = "枫叶项目默认字号"


class Comparison(unittest.TestCase):
    def setUp(self):
        app = self.app = EDCACoreApp.__new__(EDCACoreApp)
        self.db = app.main_db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        app._role_lock = threading.Lock()
        app._role_epoch = object()
        app._role_changing, app._role_ready, app._role_writes = False, True, 0
        app.device_link = SimpleNamespace(is_client_mode=lambda: False)
        self.db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        self.routes = [RetrievalAndMemoryService(self.db, memory_index=i) for i in (None, MemoryIndexManager())]
        self.a, self.b = self.add(16), self.add(18)
        self.link(self.a, self.b)

    def add(self, n, **opts):
        text = Q + "为%d。" % n
        return self.db.create_memory("personal", text, text,
            **dict(dict(keywords=["枫叶项目","字号"], recorded_at=AT, source_agent="unit"), **opts))["memory_id"]

    def link(self, a, b, **opts):
        with self.db._lock, self.db.conn:
            self.db._link_conflict_locked("personal", a, b, "mutually_exclusive_assignment", **opts)
        self.db.mark_memories_dirty()

    def call(self, body=None, **opts):
        return self.app.handle_request("POST",PATH,{},body or {},**opts)

    def pair(self, **opts):
        code, page = self.call(opts)
        self.assertEqual(code,200,page)
        self.assertNotIn("vector",str(page))
        self.assertNotIn("delivery",str(page))
        return page["pair"]

    def decision(self, pair, keep=None):
        fields = {k:pair[k] for k in ("version","conflict_id","preview_token")}
        return dict(fields,action="select",winner_memory_id=keep) if keep else dict(fields,action="unlink")

    def flags(self):
        return [tuple(r) for r in self.db.conn.execute(
            "SELECT memory_id,status,valid_to,curation_status,pending_before_revision FROM memories ORDER BY memory_id")]

    def auto(self, expected):
        for s in self.routes:
            r = s.retrieve_k2_pack(Q,["personal"],connection_id="unit",agent_type="codex",
                explicit_search=True,source_channel="local_assistant",budget_chars=256,record_delivery=False)
            self.assertEqual(set(r.get("memory_sigs",{})),set(expected),r.get("status"))

    def test_isolated_choose_and_undo_restore_pending_and_previous_status(self):
        before = self.flags()
        self.auto([])
        pair = self.pair()
        self.assertTrue(pair["can_select"])
        self.assertTrue(pair["can_unlink"])
        self.assertFalse(pair["related"])
        self.assertEqual(set(x["memory_id"] for x in pair["members"]), {self.a,self.b})
        args = self.decision(pair,self.b)
        code, reply = self.call(args)
        self.assertEqual(code,200,reply)
        self.assertNotIn("memory",reply)
        self.assertFalse(self.pair())
        self.auto([self.b])
        self.assertEqual(self.db.get_memory(self.a)["status"],"superseded")
        self.assertEqual(self.db.get_memory(self.a)["pending_before_revision"],1)
        self.assertEqual(self.call(args)[0],409)
        self.assertEqual(self.call({"undo":"wrong"})[0],409)
        self.assertEqual(self.call({"undo":reply["undo"]})[0],200)
        self.assertEqual(self.flags(),before)
        self.assertEqual(self.pair()["version"],pair["version"]+2)
        self.assertEqual(self.call(args)[0],409)
        self.assertEqual(self.call({"undo":reply["undo"]})[0],409)
        self.auto([])

    def test_unlink_returns_both_records_without_confirming_them(self):
        before = self.flags()
        code, reply = self.call(self.decision(self.pair()))
        self.assertEqual(code,200)
        self.auto([self.a,self.b])
        self.assertEqual(self.db.get_memory(self.b)["curation_status"],"pending_semantic")
        self.db.record_delivery(self.b,"unit","codex","personal","s","q","ignored",[])
        self.assertEqual(self.call({"undo":reply["undo"]})[0],200)
        self.assertEqual(self.flags(),before)
        self.auto([])

    def test_a_sibling_prevents_automatic_expiration_and_cannot_be_ignored_by_a_stale_view(self):
        pair = self.pair()
        c = self.add(20)
        self.link(self.b,c,prev_status_1="pending_confirm")
        self.assertEqual(self.call(self.decision(pair,self.a))[0],409)
        linked = self.pair(memory_id=self.a)
        self.assertTrue(linked["related"])
        self.assertFalse(linked["can_select"])
        self.assertEqual(self.call(self.decision(linked,self.a))[0],409)
        self.assertEqual(self.call({"memory_id":self.b,"index":50})[1]["index"],1)
        self.assertEqual(self.call(self.decision(linked))[0],200)
        self.assertEqual(self.db.get_memory(self.b)["status"],"pending_confirm")
        self.auto([self.a])
        self.assertEqual(self.call(self.decision(self.pair(memory_id=c)))[0],200)
        self.assertEqual(self.db.get_memory(self.b)["status"],"active")

    def test_a_standalone_pending_record_remains_pending_after_unlink(self):
        c = self.add(19,status="pending_confirm")
        self.link(c,self.b,prev_status_1="pending_confirm",prev_status_2="pending_confirm")
        self.assertEqual(self.call(self.decision(self.pair(memory_id=c)))[0],200)
        self.assertEqual(self.db.get_memory(c)["status"],"pending_confirm")
        self.auto([])

    def test_edited_or_pinned_source_invalidates_snapshot(self):
        old = self.pair()
        self.db.update_memory_metadata(self.a,summary="完全不同的字段")
        self.assertEqual(self.call(self.decision(old))[0],409)
        fresh = self.pair()
        self.assertNotEqual(old["preview_token"],fresh["preview_token"])
        self.db.confirm_or_pin_memory(self.b,pinned=True)
        self.assertEqual(self.call(self.decision(fresh))[0],409)
        self.assertFalse(self.pair()["can_select"])

    def test_an_intervening_change_or_expired_timer_prevents_undo(self):
        for mode in ("time","additional_record"):
            if mode=="additional_record":
                self.link(self.a,self.b)
            response = self.call(self.decision(self.pair()))[1]
            if mode=="time":
                saved = self.db._review_undo
                self.db._review_undo = (saved[0],0,*saved[2:])
            else:
                self.add(30)
            before = self.flags()
            self.assertEqual(self.call({"undo":response["undo"]})[0],409)
            self.assertEqual(self.flags(),before)

    def test_visibility_and_local_device_fences(self):
        pair = self.pair()
        self.assertEqual(self.call(mobile_peer="hidden")[0],403)
        self.assertEqual(self.app.handle_request("POST",PATH,{"_linked_memory":["1"]},{})[0],403)
        self.assertEqual(self.app.handle_request("GET",PATH,{},{} )[0],405)
        with patch.object(self.app.device_link,"is_client_mode",lambda:True):
            self.assertEqual(self.call()[0],403)
            self.assertEqual(self.call(self.decision(pair))[0],403)
        self.assertIsNone(self.pair(space_id="nonexistent"))
        self.db.set_space_excluded("personal",True)
        self.assertIsNone(self.pair())
        self.assertEqual(self.call(self.decision(pair))[0],409)
        self.db.set_space_excluded("personal",False)
        self.assertEqual(self.call(self.decision(pair))[0],409)
        self.db.update_settings({"active_db_mode":"demo"})
        self.assertEqual(self.call()[0],403)

    def test_competing_decisions_allow_only_one_and_never_delete_the_originals(self):
        pair = self.pair()
        decisions = [self.decision(pair,self.a),self.decision(pair,self.b),self.decision(pair)]
        with ThreadPoolExecutor(max_workers=3) as executor:
            codes = [row[0] for row in executor.map(self.call, decisions)]
        self.assertEqual(sorted(codes),[200,409,409])
        self.assertEqual(len(self.flags()),2)
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual(self.app._role_writes,0)

    def test_invalid_action_and_tampered_or_stale_inputs_never_write(self):
        pair = self.pair()
        before = self.flags()
        req = self.decision(pair,self.b)
        for change in ({"version":True},{"index":1},{"winner_memory_id":"missing"},
                       {"action":"revise"},{"preview_token":"other"},{"space_id":"other"}):
            self.assertIn(self.call({**req,**change})[0],(400,409))
        self.assertEqual(self.flags(),before)
        self.assertFalse(self.db.conn.in_transaction)

    def post(self, mid, action, **fields):
        return self.app.handle_request("POST", "/api/memories/%s/%s" % (mid, action), {}, fields)

    def revision(self, mid):
        from core.memory_lineage import mirror_revision
        return mirror_revision(self.db.get_memory(mid))

    def test_manual_revision_rechecks_under_lock_and_refreshes_only_visible_leaf(self):
        before = self.pair()
        stale = self.revision(self.a)
        self.assertEqual(self.post(self.a, "revise", summary="   ")[0], 400)
        self.assertEqual(self.post(self.a, "revise", summary="字号", verbatim_quote=[])[0], 400)
        self.assertEqual(self.post(self.a, "revise", summary="字号", expected_revision="stale")[0], 409)
        self.app.bge_holder = SimpleNamespace(status="ready", adapter=SimpleNamespace(
            encode_memories=lambda texts: ([[0.6, 0.8]], {}), model_path="local-test-model"))
        original = self.db.get_memory(self.b)
        code, body = self.post(self.a, "revise", summary=Q+"为20。", expected_revision=stale)
        self.assertEqual(code, 200, body)
        self.assertNotIn("_vector", body["memory"])
        item = body["memory"]
        mid = item["memory_id"]
        self.assertEqual(item["supersedes_id"], self.a)
        self.assertEqual(item["status"], "pending_confirm")
        self.assertEqual(item["revision"], self.revision(mid))
        self.assertEqual(self.db.get_memory(mid)["_vector"], [0.6, 0.8])
        self.assertEqual(self.db.get_memory(self.b), original)
        self.assertEqual(self.post(self.a, "revise", summary="过期修改", expected_revision=stale)[0], 409)
        self.assertEqual(self.db.get_memory(self.a)["pending_before_revision"], 1)
        self.assertEqual(self.call(self.decision(before))[0], 409)
        pair = self.pair(memory_id=mid)
        self.assertEqual(pair["conflict_id"], before["conflict_id"])
        self.assertGreater(pair["version"], before["version"])
        self.assertTrue(pair["can_select"])
        self.assertTrue(pair["can_unlink"])
        self.assertIn("修正", pair["reason"])
        self.auto([])
        result = self.call(self.decision(pair, mid))
        self.assertEqual(result[0], 200, result)
        self.auto([mid])
        self.assertEqual(self.call({"undo":result[1]["undo"]})[0], 200)
        self.auto([])
        self.assertEqual(self.db.get_memory(self.b), original)
        self.assertEqual(self.db.get_memory(self.a)["status"], "superseded")

    def test_revision_triangle_preserves_edges_pins_and_preexisting_pending(self):
        c = self.add(23, status="pending_confirm")
        self.link(self.a, c, prev_status_1="pending_confirm", prev_status_2="pending_confirm")
        self.link(self.b, c, prev_status_1="pending_confirm", prev_status_2="pending_confirm")
        self.db.confirm_or_pin_memory(self.b, pinned=True)
        def peers():
            return [self.db.get_memory(mid) for mid in (self.b, c)]
        original = peers()
        for resolve in (False, True, True, False):
            self.a = self.db.revise_memory(self.a, Q+"为15。", resolve_conflicts=resolve)["memory_id"]
            self.assertEqual(peers(), original)
            self.assertEqual(self.call()[1]["total"], 3)
            self.assertTrue(self.pair(memory_id=self.a)["related"])
            self.assertFalse(self.pair(memory_id=self.a)["can_select"])
        for _ in range(3):
            self.assertEqual(self.call(self.decision(self.pair()))[0], 200)
        self.assertEqual(self.db.get_memory(c)["status"], "pending_confirm")
        self.assertTrue(self.db.get_memory(self.b)["pinned"])
        self.assertEqual(self.db.get_memory(self.b)["status"], "active")
        self.assertEqual(self.db.get_memory(self.a)["status"], "active")

    def test_older_pair_endpoint_never_closes_unrelated_or_hidden_edges(self):
        c = self.add(21)
        self.link(self.a, c)
        self.link(self.b, c)
        # Keep a/b as the visible endpoints regardless of random ID order.
        cid, v = self.db.conn.execute(
            "SELECT conflict_id, version FROM memory_conflicts WHERE memory_a_id=? AND memory_b_id=?",
            tuple(sorted((self.a, self.b)))).fetchone()
        for hide in (False, True):
            if hide:
                with self.db.conn:
                    self.db.conn.execute("INSERT INTO memory_mirror_quarantine VALUES(?, 'hold')", (c,))
            before = self.flags()
            for action in ("revise", "select"):
                response = self.db.resolve_conflict(cid, action, expected_version=v,
                    winner_memory_id=self.a, new_summary=Q+"为19。")
                self.assertEqual(response[0], 409)
                self.assertEqual(self.flags(), before)
                self.assertEqual(self.db.conn.execute(
                    "SELECT count(*) FROM memory_conflicts WHERE status='unresolved'").fetchone()[0], 3)
                self.assertFalse(self.db.conn.in_transaction)
        with self.db.conn:
            self.db.conn.execute("DELETE FROM memory_mirror_quarantine WHERE memory_id=?", (c,))
        self.assertEqual(self.call()[1]["total"], 3)

    def test_older_pair_endpoint_keeps_an_explicit_isolated_revision(self):
        pair = self.pair()
        response = self.db.resolve_conflict(pair["conflict_id"], "revise",
            expected_version=pair["version"], new_summary=Q+"为21。")
        self.assertEqual(response[0], 200, response)
        self.assertEqual(self.call()[1]["total"], 0)
        self.assertEqual(self.db.get_memory(self.a)["status"], "superseded")
        self.assertEqual(self.db.get_memory(self.b)["status"], "superseded")
        self.assertEqual(len([r for r in self.flags() if r[1] == "active"]), 1)

    def test_pin_and_confirm_never_cross_a_dispute(self):
        s = self.revision(self.a)
        code, result = self.post(self.a, "pin", pinned=True, expected_revision=s)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["memory"]["pinned"])
        self.assertEqual(result["memory"]["status"], "pending_confirm")
        self.assertEqual(self.post(self.a, "pin", confirm=True)[0], 409)
        self.assertEqual(self.post(self.a, "pin", pinned=False, expected_revision=s)[0], 409)
        self.assertEqual(self.post(self.a, "pin", confirm="false")[0], 400)
        self.assertTrue(self.db.get_memory(self.a)["pinned"])
        self.auto([])
        c = self.add(24, status="pending_confirm")
        self.assertEqual(self.post(c, "pin", pinned=True)[1]["memory"]["status"], "pending_confirm")
        code, body = self.post(c, "pin", confirm=True, expected_revision=self.revision(c))
        self.assertEqual(code, 200, body)
        self.assertTrue(body["memory"]["pinned"])
        self.assertEqual(body["memory"]["status"], "active")
        self.assertEqual(body["memory"]["curation_status"], "user_confirmed")

    def test_concurrent_metadata_and_model_failure_are_safe(self):
        def encode(texts):
            self.db.update_memory_metadata(self.a, keywords=["不能覆盖"])
            raise RuntimeError("adapter stopped")
        self.app.bge_holder = SimpleNamespace(status="ready", adapter=SimpleNamespace(
            encode_memories=encode, model_path="changed"))
        code, _ = self.post(self.a, "revise", summary="不会生效", expected_revision=self.revision(self.a))
        self.assertEqual(code, 409)
        self.assertEqual(len(self.flags()), 2)
        self.assertEqual(self.db.get_memory(self.a)["keywords"], ["不能覆盖"])
        with patch.object(self.db, "_transfer_revision_edges_locked", side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):
                self.db.revise_memory(self.a, "修正")
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual(len(self.flags()), 2)
        self.assertEqual(self.db.get_memory(self.a)["status"], "pending_confirm")
        self.assertTrue(self.pair()["can_unlink"])
