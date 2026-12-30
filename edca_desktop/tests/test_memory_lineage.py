"""Real SQLite, synthetic claims, no network or pre-existing data."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB, now_iso
from core.fusion_store import fuse
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService


TEXT = "琥珀项目的端口固定为 3000。"
AT = "2025-12-19T11:55:00+08:00"


class Lineage(unittest.TestCase):
    def setUp(self):
        self.db = self.store()
        self.db.create_space("不相干的项目", space_id="other")
        self.db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        self.idx = MemoryIndexManager()
        self.routes = [RetrievalAndMemoryService(self.db, memory_index=i) for i in (None, self.idx)]
        self.ids = [self.add(), self.add()]

    def store(self):
        db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        return db

    def add(self, text=TEXT, space="personal", **kw):
        options = dict(recorded_at=AT, keywords=["项目设置", "琥珀项目"], entities=["琥珀项目"],
                       category="项目约定", confidence=1.0)
        return self.db.create_memory(space, text, text, **{**options, **kw})["memory_id"]

    def preview(self, ids=None, **body):
        return fuse(self.db, None, dict(source_ids=self.ids if ids is None else ids, **body), preview=True)

    def payload(self, ids=None, **override):
        ids = self.ids if ids is None else ids
        code, review = self.preview(ids)
        self.assertEqual(code, 200, review)
        payload = dict(source_ids=ids, summary=review["assessment"]["proposed_summary"] or "人工逐条核对。",
                       topic=review["topic"], preview_token=review["preview_token"])
        return {**payload, **override}

    def save(self, ids=None, **override):
        res, data = fuse(self.db, None, self.payload(ids, **override))
        self.assertEqual(res, 201, data)
        return data["memory"]

    def query(self, q="琥珀项目的端口设置", **override):
        # Alias seeds include the request time; compare the same instant
        # even when the two executions straddle a second boundary.
        opt = dict(connection_id="unit", explicit_search=True, budget_chars=1024, max_k=2,
                   query_time=now_iso())
        a, b = [svc.retrieve_k2_pack(q, ["personal"], **{**opt, **override}) for svc in self.routes]
        for key in ("status", "records_text", "memory_sigs", "lineage_folded", "duplicates_folded"):
            self.assertEqual(a.get(key), b.get(key), key)
        return b

    def verify_untouched(self):
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_fusion_links").fetchone()[0], 0)
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual([(m["status"],m["valid_to"]) for m in self.db.get_memories_by_ids(self.ids)],
                         [("active", None)] * 2)

    def test_relabelled_topic_is_only_visible_on_request_and_cannot_collapse(self):
        code, preview = self.preview()
        self.assertTrue(preview["assessment"]["auto_eligible"])
        payload = self.payload(topic="另一个项目", strategy="supersede_sources")
        self.assertEqual(fuse(self.db, None, payload)[0], 409)
        self.verify_untouched()
        result = self.save(topic="另一个项目")
        self.assertFalse(result["fusion"]["auto_eligible"])

    def test_no_write_on_preview_and_no_duplicate_boost(self):
        n = self.db.conn.total_changes
        code, data = self.preview()
        self.assertEqual(code, 200)
        self.assertEqual(self.db.conn.total_changes, n)
        a = data["assessment"]
        self.assertTrue(a["allowed"] and a["can_supersede"])
        self.assertEqual(a["claim_count"], 1)
        self.assertEqual(sum(a["source_weights"]), 1)
        self.assertEqual([s["memory_id"] for s in data["sources"]], self.ids)
        self.assertTrue(all("verbatim_quote" not in s for s in data["sources"]))
        self.verify_untouched()

    def test_missing_reordered_repeated_and_cross_space_never_widen(self):
        other = self.add(space="other")
        for ids in ([self.ids[0]], [*self.ids, "missing"], self.ids*2, [self.ids[0], other],
                    self.ids+[False], self.ids+[" "], [str(i) for i in range(33)]):
            code, err = self.preview(ids)
            self.assertIn(code, (400, 409))
            self.assertNotIn("sources", err)
        self.assertEqual(self.preview(space_id="other")[0], 400)
        body = self.payload()
        self.assertEqual(fuse(self.db, None, {**body, "source_ids": self.ids[::-1]})[0], 409)
        del body["preview_token"]
        self.assertEqual(fuse(self.db, None, body)[0], 409)
        self.verify_untouched()

    def test_invalid_input_cannot_be_saved(self):
        payload = self.payload()
        for bad in (dict(topic="z"*65), dict(pinned="false"), dict(summary=" "), dict(summary="甲"*1201),
                    dict(strategy="oops"), dict(summary="api_key=sk-"+"a"*32)):
            self.assertEqual(fuse(self.db, None, {**payload, **bad})[0], 400, bad.keys())
        self.verify_untouched()

    def test_manual_review_does_not_become_automatic_fact(self):
        manual = self.save(summary="人工复核条目 独有线索 azure125。")
        self.assertFalse(manual["fusion"]["auto_eligible"])
        explicit = self.query("azure125")
        self.assertIn(manual["memory_id"], explicit["memory_sigs"])
        self.assertIn("|融合摘要|", explicit["records_text"])
        self.assertNotIn("|用户|", explicit["records_text"])
        # The same claim must not be passed to a hook as a separate vote.
        auto = self.query("azure125", auto_inject=True, source_channel="hook")
        self.assertNotIn(manual["memory_id"], auto.get("memory_sigs", {}))
        self.assertNotIn("azure125", auto.get("records_text", ""))

    def test_changed_text_cannot_hide_originals(self):
        code, err = fuse(self.db, None, self.payload(strategy="supersede_sources", summary="端口改为 80。"))
        self.assertEqual(code, 409)
        self.assertEqual(err["code"], "keep_required")
        self.verify_untouched()

    def test_confidence_is_not_amplified_or_made_automatic(self):
        low = self.add(confidence=0.4)
        saved = self.save([self.ids[0], low])
        self.assertEqual(saved["confidence"], 0.4)
        self.assertFalse(saved["fusion"]["auto_eligible"])
        auto = self.query("琥珀项目 端口 融合记忆", auto_inject=True, source_channel="hook")
        self.assertNotIn(saved["memory_id"], auto.get("memory_sigs", {}))

    def test_later_loss_of_confidence_withdraws_summary(self):
        mid = self.save()["memory_id"]
        self.db.update_memory_metadata(self.ids[1], confidence=0.41)
        self.assertIsNone(self.db.get_memory(mid))
        self.assertNotIn(mid, self.query(max_k=8)["memory_sigs"])

    def test_rollback_after_target_insert_and_partial_link(self):
        self.db.conn.execute("CREATE TRIGGER test_fault BEFORE INSERT ON memory_fusion_links "
                             "WHEN NEW.ordinal=1 BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        code, _ = fuse(self.db, None, self.payload(strategy="supersede_sources"))
        self.assertEqual(code, 503)
        self.assertEqual(self.db.count_active_memories(), 2)
        self.verify_untouched()

    def test_encoder_failure_and_intervening_edit(self):
        def broken(_):
            self.assertFalse(self.db.conn.in_transaction)
            raise RuntimeError("synthetic")
        holder = SimpleNamespace(status="ready", adapter=SimpleNamespace(model_path="local", encode_memories=broken))
        p = self.payload(strategy="supersede_sources")
        self.assertEqual(fuse(self.db, holder, p)[0], 503)
        self.verify_untouched()
        def change(_):
            self.assertFalse(self.db.conn.in_transaction)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(self.db.update_memory_metadata, self.ids[1], keywords=["已改"]).result(timeout=2)
            return [[1,0]], None
        holder.adapter.encode_memories = change
        self.assertEqual(fuse(self.db, holder, p)[0], 409)
        self.verify_untouched()

    def test_session_and_permission_recheck(self):
        p = self.payload()
        self.db.set_space_excluded("personal", True)
        self.assertEqual(fuse(self.db, None, p)[0], 409)
        self.db.set_space_excluded("personal", False)
        self.db.update_settings({"private_mode":True})
        self.assertEqual(fuse(self.db, None, p)[0], 403)
        self.verify_untouched()

    def test_never_rollback_callers_transaction(self):
        body = self.payload()
        self.db.conn.execute("BEGIN")
        self.db.conn.execute("UPDATE memories SET importance=0.47")
        self.assertEqual(fuse(self.db, None, body)[0], 409)
        self.assertTrue(self.db.conn.in_transaction)
        self.assertEqual(self.db.conn.execute("SELECT importance FROM memories LIMIT 1").fetchone()[0], 0.47)
        self.db.conn.rollback()
        self.verify_untouched()

    def test_conflict_and_time_checks(self):
        later = self.add(recorded_at="2099-01-01T00:00:00+08:00")
        opposite = self.add("琥珀项目的端口固定为 4000。")
        for other in (later, opposite):
            code, rev = self.preview([self.ids[0], other])
            self.assertEqual(code, 200)
            self.assertFalse(rev["assessment"]["allowed"])
            self.assertEqual((rev["preview_token"], rev["sources"]), ("", []))
        p = self.payload()
        with self.db.conn:
            self.db._link_conflict_locked("personal", self.ids[1], opposite, "testing")
        self.db.mark_memories_dirty()
        self.assertEqual(fuse(self.db, None, p)[0], 409)
        self.assertEqual(self.db.count_active_memories(), 4)

    def test_only_one_commit_on_double_submit(self):
        body = self.payload()
        barrier = threading.Barrier(5)
        def submit(_):
            barrier.wait(timeout=4)
            return fuse(self.db, None, body)[0]
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sorted(pool.map(submit, range(5))), [201,409,409,409,409])
        self.assertEqual(self.db.count_active_memories(), 3)
        self.assertEqual(self.preview(self.ids[::-1])[0], 409)

    def test_durable_provenance_not_user_speech_or_first_message(self):
        item = self.save()
        self.assertFalse(item["pinned"])
        self.assertEqual(item["speaker"], "assistant")
        self.assertIsNone(item["source_message_id"])
        self.assertIn("非逐字引用",item["verbatim_quote"])
        self.assertEqual(len(self.db.list_memories()), 3)
        for x in (item, self.db.get_memory(item["memory_id"]),self.db.get_memories_by_ids([item["memory_id"]])[0]):
            self.assertEqual(x["fusion"]["source_ids"],self.ids)
            self.assertEqual([s["memory_id"] for s in x["fusion"]["sources"]],self.ids)
        code, details = self.routes[-1].read_authorized_fragment("unit", item["memory_id"])
        self.assertEqual(code, 200)
        self.assertEqual([s["memory_id"] for s in details["memory"]["fusion_sources"]],self.ids)
        self.assertFalse(self.preview([self.ids[0],item["memory_id"]])[1]["assessment"]["allowed"])
        self.assertIsNone(self.db.update_memory_metadata(item["memory_id"],summary="impersonate"))
        self.assertIsNone(self.db.revise_memory(item["memory_id"],"impersonate"))

    def test_collapse_is_reversible_virtual_and_respects_past(self):
        original = self.query(max_k=3)
        self.assertEqual(set(original["memory_sigs"]), set(self.ids))
        item = self.save(strategy="supersede_sources")
        mid = item["memory_id"]
        self.assertEqual([r["memory_id"] for r in self.db.list_memories()], [mid])
        self.assertEqual([m["status"] for m in self.db.get_memories_by_ids(self.ids)],["active"]*2)
        for args in ({},dict(auto_inject=True, source_channel="hook")):
            r = self.query(**args)
            self.assertEqual(list(r["memory_sigs"]), [mid])
            self.assertIn("|融合摘要|", r["records_text"])
        self.assertEqual(set(self.query(explicit_as_of=AT,max_k=3)["memory_sigs"]), set(self.ids))
        self.assertEqual(set(self.query("琥珀项目的端口原话",max_k=3)["memory_sigs"]), set(self.ids))
        self.assertTrue(self.db.delete_memory(mid)["deleted"])
        self.assertEqual(set(self.query(max_k=3)["memory_sigs"]), set(self.ids))
        self.verify_untouched()

    def confirmed_pair(self):
        for mid in self.ids:
            self.db.update_memory_metadata(mid, curation_status="user_confirmed")
        row = self.save(strategy="supersede_sources")
        self.assertTrue(row["fusion"]["auto_eligible"])
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM memory_claim_members").fetchone()[0], 2)
        return row["memory_id"]

    def test_copies_share_formal_replacement_not_early_or_through_privacy_deletion(self):
        fid = self.confirmed_pair()
        a, b = self.ids
        self.assertEqual(set(self.query()["memory_sigs"]), {fid})
        at = now_iso()
        new = self.db.revise_memory(a, TEXT.replace("3000", "5001"), effective_at="2090-02-01T00:00:00+08:00")
        end = "2090-02-01T00:00:00+08:00"
        self.assertIsNone(self.db.get_memory(fid))
        self.assertIn(b, self.query(max_k=4, query_time=at)["memory_sigs"])
        for opts in ({"max_k": 1}, {"focus_tags":["琥珀项目"]}, {"auto_inject":True}, {}):
            current = self.query(query_time=end, **opts)
            self.assertEqual(set(current["memory_sigs"]), {new["memory_id"]})
        self.assertEqual(self.db.get_memory(b)["summary"], TEXT)
        self.assertEqual(self.db.get_memory(b)["status"], "active")
        with patch("core.retrieval_service.now_iso", return_value=end):
            code, detail = self.routes[1].read_authorized_fragment("unit", b)
        self.assertEqual(code, 200, detail)
        self.assertEqual(detail["memory"]["status"], "superseded")
        self.db.delete_memory(fid, mode="memory_only")
        self.assertFalse(self.db.conn.execute("SELECT 1 FROM memory_claim_members").fetchone())
        self.assertIn(b, self.query(query_time=end, max_k=8)["memory_sigs"])

    def test_multiple_tips_and_pending_copy_cannot_outvote_each_other(self):
        self.confirmed_pair()
        other = self.add(TEXT.replace("3000","8000"))
        with self.db.conn:
            self.db._link_conflict_locked("personal", self.ids[0], other, "test")
        self.db.mark_memories_dirty()
        self.assertNotIn(self.ids[1], self.query(auto_inject=True).get("memory_sigs",{}))
        self.assertTrue(self.query()["has_unresolved_conflict"])
        cid, v = self.db.conn.execute("SELECT conflict_id,version FROM memory_conflicts").fetchone()
        self.assertEqual(self.db.resolve_conflict(cid,"unlink",expected_version=v)[0],200)
        x = self.db.revise_memory(self.ids[0], TEXT.replace("3000","4011"))["memory_id"]
        y = self.db.revise_memory(self.ids[1], TEXT.replace("3000","4022"))["memory_id"]
        self.assertFalse({x,y}.intersection(self.query(auto_inject=True).get("memory_sigs",{})))
        pair = self.query(max_k=5)
        self.assertTrue(pair["has_unresolved_conflict"])
        self.assertEqual(set(pair["conflict_memory_ids"]), {x,y})
        self.assertTrue(self.routes[1].read_authorized_fragment("unit", y)[1]["memory"]["unresolved_conflicts"])

    def test_selected_winner_does_not_revive_loser_from_a_second_message(self):
        self.confirmed_pair()
        a, b = self.ids
        c = self.add(TEXT.replace("3000","9020"))
        with self.db.conn:
            self.db._link_conflict_locked("personal", a, c, "test")
        self.db.mark_memories_dirty()
        self.assertNotIn(b, {i["memory_id"] for i in self.db.list_memories()})
        self.assertNotIn(b, {i["memory_id"] for i in self.db.list_memory_manifest_filtered(include_superseded=True)})
        cid, version = self.db.conn.execute("SELECT conflict_id, version FROM memory_conflicts").fetchone()
        self.assertEqual(self.db.resolve_conflict(cid,"select",expected_version=version,winner_memory_id=c)[0], 200)
        self.assertEqual(set(self.query(max_k=5)["memory_sigs"]), {c})
        self.assertEqual({i["memory_id"] for i in self.db.list_memories()}, {c})
        self.assertEqual({i["memory_id"] for i in self.db.list_memory_manifest_filtered(include_superseded=True)}, {a,c})
        self.assertEqual(self.db.get_memory(b)["status"], "active")

    def test_confident_summary_cannot_restore_a_withdrawn_copy(self):
        self.confirmed_pair()
        self.db.create_memory("personal", "撤回", "原端口撤回。", status="withdrawn",
                              supersedes_id=self.ids[0], recorded_at=now_iso())
        for kw in ({"auto_inject":True}, {"focus_tags":["琥珀项目"]}, {}):
            self.assertFalse(self.query(**kw).get("memory_sigs"))
        self.assertEqual(self.db.get_memory(self.ids[1])["status"], "active")

    def test_partial_quote_and_added_evidence_cancel_confirmation(self):
        def message(i, text):
            msg, _, err = self.db.insert_message_idempotent(
                "unit","codex","session%d" % i,"personal","msg%d" % i,"user",text,recorded_at=AT)
            self.assertFalse(err)
            return msg["message_id"]
        outside = message(5, "只是举例。"+TEXT)
        short = self.add(source_message_id=outside, span_start=5, span_end=5+len(TEXT))
        ids = [short, self.ids[0]]
        code, preview = self.preview(ids)
        self.assertEqual(code, 200, preview)
        self.assertFalse(preview["assessment"]["can_supersede"])
        self.assertFalse(preview["assessment"]["auto_eligible"])
        self.assertNotIn("只是举例", str(preview))
        payload = self.payload()
        self.assertTrue(self.db.add_evidence_link(self.ids[0],message(6, TEXT)))
        self.assertEqual(fuse(self.db,None,payload)[0],409)
        fid = self.save()["memory_id"]
        self.assertTrue(self.db.add_evidence_link(self.ids[0],outside))
        self.assertIsNone(self.db.get_memory(fid))
        self.assertFalse(self.preview()[1]["assessment"]["auto_eligible"])

    def test_same_subject_edited_in_place_cancels_just_its_old_claim(self):
        self.confirmed_pair()
        a, b = self.ids
        self.db.update_memory_metadata(b,summary="独立记录")
        self.db.revise_memory(a,TEXT.replace("3000","9010"))
        self.assertIn(b, self.query(max_k=4)["memory_sigs"])

    def test_pin_overrides_collapse_only_for_the_named_source(self):
        mid=self.save(strategy="supersede_sources")["memory_id"]
        a,b=self.ids
        self.db.confirm_or_pin_memory(a,pinned=True)
        self.assertEqual({m["memory_id"] for m in self.db.list_memories()},{mid,a})
        self.assertEqual({m["memory_id"] for m in self.db.list_memory_manifest_filtered()},{mid,a})
        self.assertIn(a,self.query()["memory_sigs"])
        self.assertNotIn(b,self.query()["memory_sigs"])
        self.db.confirm_or_pin_memory(a,pinned=False)
        self.assertEqual(set(self.query()["memory_sigs"]),{mid})

    def test_deleting_a_legacy_fusion_never_owns_the_first_message(self):
        for i,mode in enumerate(("memory_only","memory_and_source")):
            msg,_,err=self.db.insert_message_idempotent("unit","codex","src","personal",
                            "t"+str(i),"user",TEXT,recorded_at=AT)
            self.assertFalse(err)
            original=self.add(source_message_id=msg["message_id"])
            old=self.add("历史展平内容",kind="fused",source_agent="edca_fusion",speaker="user",
                         source_message_id=msg["message_id"])
            outcome=self.db.delete_memory(old,mode=mode)
            self.assertTrue(outcome["deleted"])
            self.assertIsNone(outcome["source_message_affected"])
            self.assertEqual(outcome["mode"],"memory_only")
            self.assertTrue(self.db.get_memory(original))
            contents=self.db.conn.execute("SELECT text,deleted_at,tombstoned_no_regen FROM messages WHERE message_id=?",
                                          (msg["message_id"],)).fetchone()
            self.assertEqual(tuple(contents),(TEXT,None,0))

    def test_bulk_and_point_exclusions_during_upgrade_quarantine_and_source_edit(self):
        from core.memory_lineage import POINT_VISIBLE
        db=self.db
        mid=self.save(strategy="supersede_sources")["memory_id"]
        def check(expected):
            bulk={r[0] for r in db.conn.execute("SELECT memory_id FROM edca_withheld_memories")}
            points={r[0] for r in db.conn.execute("SELECT memory_id FROM memories WHERE NOT ("+POINT_VISIBLE+")")}
            self.assertEqual(bulk,points)
            self.assertEqual(bulk,set(expected))
        check([])
        # Simulate an installation whose first lineage views predate device isolation.
        db.conn.executescript("""
        DROP VIEW edca_withheld_sources;
        CREATE VIEW edca_withheld_sources AS SELECT memory_id FROM memories WHERE 0;
        """)
        db.initialize_fusion_tables()
        db.initialize_fusion_tables()
        a,b=self.ids
        for marker in (mid,a):
            with db.conn:
                db.conn.execute("INSERT INTO memory_mirror_quarantine VALUES (?,?)",(marker,"unknown"))
            check((mid,) if marker==mid else (mid,a))
            self.assertIsNone(db.get_memory(marker))
            self.assertFalse(db.delete_memory(marker)["deleted"])
            self.assertFalse(db.confirm_or_pin_memory(marker,pinned=True))
            self.assertIn(b,{x["memory_id"] for x in db.list_memories()})
            self.assertNotIn(mid,self.query()["memory_sigs"])
            with db.conn:
                db.conn.execute("DELETE FROM memory_mirror_quarantine WHERE memory_id=?",(marker,))
            check([])
        db.update_memory_metadata(b,summary="changed")
        check([mid])
        self.assertEqual(db.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")

    def test_source_deletion_purges_every_dependent_without_erasing_peers(self):
        third = self.add()
        first, second = self.save(), self.save([third, self.ids[0]])
        for item in (first,second):
            self.db.record_delivery(item["memory_id"],"unit","codex","personal","synthetic",
                                    "test","fixture",[],1)
        self.query()
        self.db.delete_memory(self.ids[0],mode="memory_only")
        for item in (first,second):
            self.assertIsNone(self.db.get_memory(item["memory_id"]))
            raw = self.db.conn.execute("SELECT summary,verbatim_quote,curation_json,vector_json FROM memories WHERE memory_id=?",
                                       (item["memory_id"],)).fetchone()
            self.assertEqual(tuple(raw),("","",None,None))
            self.assertEqual(self.routes[-1].read_authorized_fragment("unit",item["memory_id"])[0],404)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0],0)
        self.assertEqual(set(self.query(max_k=3)["memory_sigs"]),{third,self.ids[1]})

    def test_unrelated_metadata_changes_keep_overlay_material_edit_invalidates_cached_copy(self):
        mid = self.save(strategy="supersede_sources")["memory_id"]
        self.assertIn(mid,self.query()["memory_sigs"])
        self.db.confirm_or_pin_memory(self.ids[0],pinned=True)
        self.assertIsNotNone(self.db.get_memory(mid))
        self.db.update_memory_metadata(self.ids[1],summary="端口已更新。")
        self.assertIsNone(self.db.get_memory(mid))
        self.assertNotIn(mid,self.query()["memory_sigs"])
        self.db.update_memory_metadata(self.ids[1],summary=TEXT)
        self.assertIsNone(self.db.get_memory(mid))  # an edit back is not a new confirmation
        self.assertNotIn(mid,[it["memory_id"] for it in self.db.list_memory_manifest_filtered()])
        self.assertEqual(len(self.db.list_memories()),2)

    def test_session_exclusion_withholds_overlay_and_hidden_originals(self):
        msg, _, err = self.db.insert_message_idempotent("unit","codex","src1","personal","t1","user",TEXT,recorded_at=AT)
        self.assertFalse(err)
        source = self.add(source_message_id=msg["message_id"],session_id="src1")
        result = self.save([source,self.ids[1]])
        fid = result["memory_id"]
        self.query(max_k=8)
        self.assertTrue(self.db.set_session_excluded("src1", True, connection_id="unit", space_id="personal")["ok"])
        for mid in (source,fid):
            self.assertIsNone(self.db.get_memory(mid))
            self.assertNotIn(mid,self.query(max_k=8)["memory_sigs"])
            self.assertEqual(self.routes[-1].read_authorized_fragment("unit",mid)[0],404)
        self.assertTrue(self.db.set_session_excluded("src1", False, connection_id="unit", space_id="personal")["ok"])
        self.assertTrue(self.db.get_memory(fid))

    def test_mirror_out_of_order_does_not_publish_an_unbound_summary(self):
        f = self.save(strategy="supersede_sources")
        for reverse in (False,True):
            mirror = self.store()
            source_rows = self.db.get_memories_by_ids(self.ids)
            if reverse:
                mirror.upsert_synced_memory(f)
                self.assertIsNone(mirror.get_memory(f["memory_id"]))
                mirror.upsert_synced_memories_batch(source_rows)
            else:
                mirror.upsert_synced_memories_batch(source_rows+[f])
            self.assertEqual([r["memory_id"] for r in mirror.list_memories()],[f["memory_id"]])
            mirror.soft_delete_synced_memory(self.ids[0])
            self.assertIsNone(mirror.get_memory(f["memory_id"]))
            self.assertEqual(len(mirror.list_memories()),1)

    def test_bad_mirror_stamp_cannot_consume_live_claim(self):
        f = self.save(strategy="supersede_sources")
        source_rows = self.db.get_memories_by_ids(self.ids)
        source_rows[0]["summary"] = "该记忆已被改动。"
        mirror = self.store()
        mirror.upsert_synced_memories_batch([f,*source_rows])
        self.assertIsNone(mirror.get_memory(f["memory_id"]))
        self.assertEqual(len(mirror.list_memories()),2)

    def test_route_and_graph(self):
        app = SimpleNamespace(active_db=self.db,bge_holder=None,_graph_cache={},
                              _graph_cache_lock=threading.Lock())
        app._fuse_memories = lambda b, **k: EDCACoreApp._fuse_memories(app,b,**k)
        graph = lambda: EDCACoreApp._build_memory_graph(app, "all", "")
        self.assertEqual(len(graph()["suggestions"]), 1)
        def call(route, payload):
            return EDCACoreApp._handle_local_request(app, "POST", "/api/memories/fuse"+route, {}, payload)
        b = dict(source_ids=self.ids)
        code, a = call("/preview", b)
        self.assertEqual(code, 200)
        b.update(preview_token=a["preview_token"],summary=TEXT)
        self.assertEqual(call("",b)[0],201)
        g = graph()
        self.assertEqual(g["stats"]["fusion_edge_count"],2)
        self.assertEqual(g["suggestions"],[])

    def test_reopen_file_keeps_lineage_and_reversible_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"synthetic.sqlite3"
            db = DesktopDB(path)
            try:
                db.upsert_synced_memories_batch(self.db.get_memories_by_ids(self.ids))
                review = fuse(db,None,dict(source_ids=self.ids),preview=True)[1]
                code,res = fuse(db,None,dict(source_ids=self.ids,preview_token=review["preview_token"],
                                           strategy="supersede_sources",summary=TEXT))
                self.assertEqual(code,201,res)
            finally:
                db.close()
            db = DesktopDB(path)
            try:
                self.assertEqual([r["fusion"]["source_ids"] for r in db.list_memories()],[self.ids])
                db.delete_memory(res["memory"]["memory_id"])
                self.assertEqual(len(db.list_memories()),2)
                self.assertEqual(db.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")
            finally:
                db.close()
