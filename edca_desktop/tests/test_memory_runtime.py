"""Regression tests for the effects of time, privacy and warm-up beyond ranking.

Synthetic sessions only. No shared daemon, microphones, network or model loaders.
"""
import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService

SPACE = "personal"
Q = "蓝陶项目默认端口"
ENV = {"EDCA_DISABLE_MODEL_AUTOLOAD":"0", "EDCA_ENABLE_MEMORY_INDEX":"1",
       "EDCA_PREWARM_PERSONAL_INDEX":"1", "EDCA_MODEL_MODE":"on_demand"}


def stamp(day, hour=10):
    return f"2026-04-{day:02d}T{hour:02d}:00:00+08:00"


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        db = self.db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        db.create_space("临时测试", space_id="other")
        db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, [SPACE])
        app = self.app = EDCACoreApp.__new__(EDCACoreApp)
        app.main_db = db
        app.memory_index = self.ix = MemoryIndexManager()
        app._auto_load_models = True
        app._defer_models = True
        app._prime_thread = app._desktop_assistant = None
        app._desktop_assistant_lock = threading.Lock()
        app._prime_lock = threading.Lock()
        app.shutdown_event = threading.Event()
        app.device_link = SimpleNamespace(is_client_mode=lambda:False)
        app.paths = SimpleNamespace(root_data_dir=Path("."))
        self.fast = RetrievalAndMemoryService(db, memory_index=self.ix)
        self.scan = RetrievalAndMemoryService(db)
        app.service = lambda: self.fast
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.stop_prime)

    def stop_prime(self):
        self.app.shutdown_event.set()
        self.join_prime()

    def join_prime(self):
        th = self.app._prime_thread
        if th:
            th.join(timeout=5)
            self.assertFalse(th.is_alive())

    def add(self, value=4100, day=1, **opts):
        text = f"{Q}使用 {value}，用作本地测试。"
        m = self.db.create_memory(SPACE, text, text, **{"keywords":["蓝陶项目", "默认端口"],
            "recorded_at":stamp(day), "category":"项目约定", "confidence":1, **opts})
        self.assertIsNotNone(m)
        return m["memory_id"]

    def query(self, day=20, text=Q, **opts):
        args = {"query":text, "allowed_spaces":[SPACE], "query_time":stamp(day),
                "connection_id":"unit", "agent_type":"codex", "explicit_search":True, **opts}
        a,b = [s.retrieve_k2_pack(**args) for s in (self.fast,self.scan)]
        for key in ("status", "memory_sigs", "records_text", "has_unresolved_conflict"):
            self.assertEqual(a.get(key),b.get(key),key)
        return a

    def verify(self,r, day=20, **opts):
        common = dict(connection_id="unit", agent_type="codex", space_id=SPACE, session_id="test",
                      query=opts.pop("query", Q), record_delivery=True, **opts)
        with patch("core.db.now_iso",return_value=stamp(day)):
            ordinary = self.db.verify_injection_before_return(**common, memory_sigs=r["memory_sigs"],
                                                             delivered_items=r["items"])
            group = self.db.verify_and_record_group_delivery(**common, group_id="", member_id="",
                        expected_sigs=r["memory_sigs"], memory_items=r["items"])
        self.assertEqual(ordinary["ok"],group["ok"],(ordinary,group))
        return ordinary["ok"]

    def test_prewarm_after_minimum_without_model_or_deliveries(self):
        for i in range(127):
            self.add(i)
        self.app._start_index_prime()
        self.join_prime()
        self.assertEqual(self.ix.stats()["snapshot_count"],0)
        self.add(128)
        self.app._start_index_prime()
        self.join_prime()
        self.assertEqual(self.ix.stats()["entry_count"],128)
        self.assertEqual(self.ix.stats()["cold_builds"],1)
        self.ix.get_snapshot(self.db, SPACE)
        self.assertEqual(self.ix.stats()["hits"],1)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0],0)

    def test_no_prewarm_when_private_paused_excluded_demo_disabled_client_or_stopped(self):
        for key,val,normal in (("private_mode",True,False), ("paused_manual",True,False),
                               ("active_db_mode","demo","main")):
            self.db.update_settings({key:val})
            self.app._start_index_prime()
            self.assertIsNone(self.app._prime_thread)
            self.db.update_settings({key:normal})
        for key in ("EDCA_ENABLE_MEMORY_INDEX","EDCA_PREWARM_PERSONAL_INDEX","EDCA_DISABLE_MODEL_AUTOLOAD"):
            with patch.dict(os.environ,{key:"1" if "DISABLE" in key else "0"}):
                self.app._start_index_prime()
                self.assertIsNone(self.app._prime_thread)
        self.db.set_space_excluded(SPACE,True)
        self.app._start_index_prime()
        self.assertIsNone(self.app._prime_thread)
        self.db.set_space_excluded(SPACE,False)
        self.app.device_link.is_client_mode = lambda:True
        self.app._start_index_prime()
        self.assertIsNone(self.app._prime_thread)
        self.app.device_link.is_client_mode = lambda:False
        self.app.shutdown_event.set()
        self.app._start_index_prime()
        self.assertIsNone(self.app._prime_thread)

    def test_prime_single_flight_and_mid_build_revocation(self):
        for i in range(128): self.add(i)
        ready, release = threading.Event(), threading.Event()
        build = self.ix.get_snapshot
        def race(*a,**kw):
            ready.set()
            release.wait(3)
            return build(*a, **kw)
        with patch.object(self.ix, "get_snapshot", side_effect=race) as build_spy:
            self.app._start_index_prime()
            self.assertTrue(ready.wait(2))
            self.app._start_index_prime()
            self.db.update_settings({"private_mode":True})
            release.set()
            self.join_prime()
            self.assertEqual(build_spy.call_count,1)
            self.assertEqual(self.ix.stats()["snapshot_count"],0)

    def get_assistant(self):
        with patch("core.desktop_assistant.DesktopAssistantService", side_effect=lambda **kw:kw):
            return self.app._ensure_desktop_assistant()["retrieve_memory"]

    def test_local_assistant_withholds_pending_conflict_and_unverified_summary(self):
        callback = self.get_assistant()
        a = self.add(status="pending_confirm")
        self.assertFalse(callback(Q,SPACE))
        self.db.confirm_or_pin_memory(a,confirm=True)
        self.assertIn("4100",callback(Q,SPACE))
        b = self.add(4200)
        with self.db.conn:
            self.db._link_conflict_locked(SPACE,a,b,"unit")
        self.db.mark_memories_dirty()
        self.assertFalse(callback(Q,SPACE))
        legacy = self.add(4300,kind="fused",source_agent="edca_fusion")
        self.assertFalse(callback(Q,SPACE))
        self.assertNotIn(legacy,self.query().get("memory_sigs",{}))
        self.assertEqual(self.fast.read_authorized_fragment("unit",legacy)[0],404)

    def test_local_assistant_rechecks_after_search(self):
        self.add()
        callback = self.get_assistant()
        self.assertIn("4100",callback(Q,SPACE))
        original = self.fast.retrieve_k2_pack
        def race(**kw):
            result = original(**kw)
            self.db.update_settings({"private_mode":True})
            return result
        with patch.object(self.fast,"retrieve_k2_pack",side_effect=race):
            self.assertEqual(callback(Q,SPACE),"")

    def test_scheduled_boundary_without_db_write_rechecks_both_consumers(self):
        root = self.add()
        new = self.add(4200,3,effective_at=stamp(8), supersedes_id=root)
        r = self.query(day=5)
        self.assertEqual(list(r["memory_sigs"]),[root])
        self.assertTrue(self.verify(r,5))
        self.assertFalse(self.verify(r,8))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0],2)
        latest = self.query(day=8)
        self.assertEqual(list(latest["memory_sigs"]), [new])
        self.assertTrue(self.verify(latest,8))

    def test_sibling_added_between_recall_and_dispatch(self):
        root = self.add()
        self.add(4200,3,supersedes_id=root)
        r = self.query()
        self.assertTrue(self.verify(r))
        self.add(4300,6,supersedes_id=root)
        self.assertFalse(self.verify(r))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0],2)

    def test_expired_during_dispatch_and_unrelated_delivery(self):
        mid = self.add()
        r = self.query()
        extra = self.add(4400)
        fail = self.db.verify_injection_before_return(connection_id="unit",agent_type="codex",
            space_id=SPACE, session_id="test", query=Q, memory_sigs=r["memory_sigs"],
            delivered_items=[{"memory_id":extra}], record_delivery=True)
        self.assertFalse(fail["ok"])
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET valid_to=? WHERE memory_id=?", (stamp(16),mid))
        self.assertFalse(self.verify(r))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0],0)

    def test_hard_expiry_and_retroactive_write_protection(self):
        root = self.add()
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET valid_to=? WHERE memory_id=?", (stamp(3),root))
        updated = self.add(4500,5,effective_at=stamp(7),supersedes_id=root)
        self.assertFalse(self.query(4)["items"])
        self.assertFalse(self.query(6)["items"])
        self.assertEqual(list(self.query(7)["memory_sigs"]),[updated])
        for stamp_value in ("bad-date", "", "2026-04-31", "2026-04-04T10:00:00+08:99"):
            self.assertIsNone(self.db.revise_memory(updated, "bad", effective_at=stamp_value))
            self.assertFalse(self.db.conn.in_transaction)
        self.assertIsNone(self.db.create_memory(SPACE,"bad","bad",recorded_at=stamp(2),
                                                effective_at=stamp(2),supersedes_id=updated))
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual(list(self.query()["memory_sigs"]),[updated])

    def test_revise_preserves_prior_expiry_and_source_visibility(self):
        a = self.add()
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET valid_to=? WHERE memory_id=?", (stamp(3),a))
        with patch("core.db.now_iso",return_value=stamp(5)):
            b = self.db.revise_memory(a,Q+"改为 4900。",effective_at=stamp(7))
        self.assertIsNotNone(b)
        self.assertFalse(self.query(4)["items"])
        self.assertFalse(self.query(6)["items"])
        self.assertEqual(list(self.query(7)["memory_sigs"]),[b["memory_id"]])

    def test_cannot_revise_withdrawal_or_excluded_session(self):
        a = self.add(status="withdrawn")
        self.assertIsNone(self.db.revise_memory(a, Q))
        m,_,err = self.db.insert_message_idempotent("unit","codex","src",SPACE,"t","user",Q)
        self.assertFalse(err)
        b=self.add(4500, source_message_id=m["message_id"])
        self.db.set_session_excluded("src", True, connection_id="unit", space_id=SPACE)
        self.assertIsNone(self.db.revise_memory(b, Q))
        self.assertFalse(self.db.get_memory_history(b))
        self.assertFalse(self.db.get_evidence_sources(b))
        self.assertFalse(self.db.get_message_source_and_context(m["message_id"]))

    def test_newer_peer_not_in_snapshot_and_bad_query_clocks_fail_closed(self):
        a,b=self.add(),self.add(4600,8)
        with self.db.conn:
            self.db._link_conflict_locked(SPACE,a,b,"unit")
        self.db.mark_memories_dirty()
        old=self.query(explicit_as_of=stamp(4))
        self.assertEqual(list(old["memory_sigs"]),[a])
        self.assertNotIn(b,str(old))
        self.assertFalse(old.get("has_unresolved_conflict"))
        for kw in ({"text":Q+"截至2月30日"},{"query_time":"not-a-date"},{"explicit_as_of":""}):
            r=self.query(**kw)
            self.assertEqual(r["status"], "invalid_time")
            self.assertFalse(r["items"])

    def test_cross_space_legacy_evidence_never_leaves_current_space(self):
        m,_,err = self.db.insert_message_idempotent("unit","codex","elsewhere","other","t","user","OTHER")
        self.assertFalse(err)
        mid = self.add()
        self.assertFalse(self.db.add_evidence_link(mid,m["message_id"]))
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET source_message_id=? WHERE memory_id=?", (m["message_id"],mid))
            self.db.conn.execute("INSERT INTO curation_sources(memory_id,message_id) VALUES(?,?)",(mid,m["message_id"]))
        status,out=self.fast.read_authorized_fragment("unit",mid)
        self.assertIn(status,(200,404))
        self.assertNotIn("OTHER",str(out))
        self.assertNotIn("elsewhere",str(out))
        self.assertFalse(self.db.get_evidence_sources(mid))
        self.db.delete_memory(mid)
        self.assertTrue(self.db.get_message_source_and_context(m["message_id"]))

    def test_curated_and_explicit_plan_labels_are_consistent_even_when_topic_is_missing(self):
        for i, (opts,label) in enumerate((
            ({"speaker":"", "curation":{"evidence":[]}}, "来源未知"),
            ({"speaker":"assistant", "curation":{"evidence":[]}}, "助手摘要"),
            ({"speaker":"user", "curation":{"evidence":[]}}, "用户摘要"),
            ({"speaker":"assistant", "modality":"planned"}, "助手计划"),
            ({"speaker":"user", "kind":"plan"}, "用户计划"),
            ({"speaker":"tool", "kind":"plan"}, "工具·计划"),
            ({"speaker":"", "modality":"speculated"}, "来源未知·推测"),
        )):
            tag = f"蓝陶服务{i}"
            mid = self.add(keywords=[tag, Q], **opts)
            with self.subTest(tag=tag, label=label):
                r = self.query(focus_tags=[tag])
                self.assertEqual(list(r["memory_sigs"]),[mid])
                self.assertIn("|"+label+"|",r["records_text"])
                for size in (1, 16, 29, len(r["records_text"])-1, len(r["records_text"]), 88):
                    p = self.query(focus_tags=[tag],budget_chars=size)
                    self.assertLessEqual(len(p["records_text"]), size)
                    self.assertEqual(p["total_records_chars"], len(p["records_text"]))
                    if p["records_text"]:
                        self.assertIn("|"+label+"|",p["records_text"])

    def test_late_match_does_not_turn_a_plan_into_an_actual_statement(self):
        line = "补充示意。" * 170 + Q + " 使用 9206。"
        m = self.db.create_memory(SPACE, Q, line, modality="planned", recorded_at=stamp(1))
        r = self.query()
        self.assertEqual(list(r["memory_sigs"]),[m["memory_id"]])
        self.assertIn("9206", r["records_text"])
        self.assertIn("|用户计划|", r["records_text"])
        self.assertLessEqual(len(r["records_text"]), 256)

    def test_malformed_evidence_cannot_leave_an_uncommitted_row(self):
        for cur in ({"topic":"标签"}, {"evidence":[None]}, {"evidence":[{"session_id":"s"}]}):
            with self.assertRaisesRegex(ValueError, "invalid_curation_evidence"):
                self.add(curation=cur)
            self.assertFalse(self.db.conn.in_transaction)
            self.assertEqual(self.db.conn.execute("select count(*) from memories").fetchone()[0],0)
        with self.assertRaises((TypeError, ValueError)):
            self.add(curation={"evidence":[],"invalid":object()})
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual(self.db.conn.execute("select count(*) from memories").fetchone()[0],0)

    def test_exact_replay_uses_local_civil_day_and_both_clocks(self):
        for i, (x,y,fold) in enumerate((
                ("2026-04-01T22:50:00Z","2026-04-02T06:50:00+08:00",True),
                ("2026-04-01T15:50:00Z","2026-04-01T16:10:00Z",False),
                ("2026-04-01T01:50:00Z","2026-04-01T02:50:00Z",True),
                ("2026-04-01T01:50:00Z","2026-04-01T02:50:01Z",False))):
            for clock in ("recorded_at","effective_at"):
                tag = f"时钟{i}{clock}"
                for t in (x,y):
                    self.add(**{"keywords":[tag],"recorded_at":stamp(4),"effective_at":x,clock:t})
                with self.subTest(tag=tag):
                    now = self.query(focus_tags=[tag])
                    self.assertEqual(now["duplicates_folded"], int(fold))
                    self.assertEqual(len(now["items"]), 1 if fold else 2)
                    before = self.query(text=Q + "的原文",focus_tags=[tag])
                    self.assertEqual(len(before["items"]), 2)

    def test_same_text_is_not_a_replay_when_the_subject_or_event_is_relative(self):
        for i,subject in enumerate(("此方案", "该方案", "另一套", "下季", "来年", "试行期", "本次", "上周")):
            tag = f"时段{i}"
            mem = Q + subject + "设置为 5521。"
            for _ in range(2):
                self.db.create_memory(SPACE, mem, mem, keywords=[tag], recorded_at=stamp(1))
            self.assertEqual(len(self.query(focus_tags=[tag])["items"]), 2, subject)

    def test_pending_predecessor_never_becomes_an_automatic_fact(self):
        root=self.add(status="pending_confirm")
        child=self.add(4200,day=4,effective_at=stamp(14),supersedes_id=root)
        self.assertEqual(self.db.get_memory(root)["pending_before_revision"],1)
        for day in (3,5):
            manual=self.query(day=day)
            self.assertEqual(list(manual["memory_sigs"]),[root])
            old=manual["items"][0]
            self.assertEqual(old["status"],"pending_confirm")
            self.assertIn("|待核|",manual["records_text"])
            self.assertFalse(self.query(day=day,auto_inject=True)["items"])
            self.assertFalse(self.verify(manual,day,require_auto_inject=True))
        current=self.query(day=15,auto_inject=True)
        self.assertEqual(list(current["memory_sigs"]),[child])
        self.assertIsNone(current["items"][0]["previous_version"])
        self.assertNotIn("4100",str(current["items"]))
        self.assertTrue(self.verify(current,15,require_auto_inject=True))
        self.assertFalse(self.db.confirm_or_pin_memory(root,confirm=True))

    def test_superseding_a_conflict_does_not_preapprove_old_material(self):
        root,other=self.add(),self.add(4150)
        with self.db.conn:
            self.db._link_conflict_locked(SPACE,root,other,"test")
        self.db.mark_memories_dirty()
        with patch("core.db.now_iso",return_value=stamp(3)):
            new=self.db.revise_memory(root,Q+"以后换成了 4180。",effective_at=stamp(15))
        self.assertTrue(new)
        for day in (2,6,14):
            r=self.query(day=day,auto_inject=True)
            self.assertNotIn(root,r["memory_sigs"] if r.get("memory_sigs") else {})
            self.assertNotIn(other,r.get("memory_sigs",{}))
        # Reaching the effective date is not consent to dismiss the peer.
        self.assertFalse(self.query(day=15,auto_inject=True)["items"])
        self.assertEqual(self.db.get_memory(other)["status"],"pending_confirm")
        cid, version = self.db.conn.execute(
            "SELECT conflict_id,version FROM memory_conflicts WHERE status='unresolved'").fetchone()
        with patch("core.db.now_iso",return_value=stamp(15)):
            code, _ = self.db.resolve_conflict(cid,"select",expected_version=version,winner_memory_id=new["memory_id"])
        self.assertEqual(code,200)
        active=self.query(day=15,auto_inject=True)
        self.assertEqual(list(active["memory_sigs"]),[new["memory_id"]])
        self.assertNotIn("4100",str(active["items"]))

    def test_today_is_not_the_end_of_a_future_evening(self):
        root=self.add()
        new=self.add(4900,day=3,supersedes_id=root,effective_at=stamp(5,15))
        for suffix in ("截至今天","现在回看今天","截至4月5日","截至2026-04-05"):
            result=self.query(text=Q+suffix,day=5)
            self.assertEqual({root},set(result["memory_sigs"]),suffix)
            self.assertEqual(result["temporal"]["effective_date"],stamp(5))
            self.assertNotIn("4900",str(result))
        later=self.query(text=Q+"截至今天16:00",day=5)
        self.assertEqual({new},set(later["memory_sigs"]))

    def test_invalid_materialized_status_never_defaults_to_active(self):
        for value in ("",None,"unknown","ACTIVE"):
            self.assertIsNone(self.db.create_memory(SPACE,Q,Q,status=value))
        mid=self.add()
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET status='' WHERE memory_id=?",(mid,))
        self.db.mark_memories_dirty()
        self.assertFalse(self.query(auto_inject=True)["items"])

    def test_previous_and_indirect_evidence_no_legacy_fused_or_excluded_material(self):
        original = self.add()
        prior = self.add(4444, day=3,kind="fused", source_agent="edca_fusion")
        msg, _, err = self.db.insert_message_idempotent("unit","codex","inner",SPACE,"t","user","SOURCE")
        self.assertFalse(err)
        self.assertTrue(self.db.add_evidence_link(original,msg["message_id"]))
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET status='superseded' WHERE memory_id=?", (prior,))
            self.db.conn.execute("UPDATE memories SET supersedes_id=? WHERE memory_id=?", (prior,original))
        for m in (self.db.get_memory(original), self.db.get_memories_by_ids([original])[0],
                  self.db.list_memories()[0]):
            self.assertIsNone(m.get("previous_version"))
        self.assertIsNone(self.db.get_previous_version_brief(prior))
        for stmt in (False,True):
            q = {"_linked_memory":["1"]} if stmt else {}
            code, out = self.app.handle_request("POST","/api/memories/batch",q,{"ids":[original]})
            self.assertEqual(code,200)
            self.assertNotIn("4444",str(out))
        self.assertTrue(self.db.get_evidence_sources(original))
        self.db.set_space_excluded(SPACE,True)
        self.assertFalse(self.db.get_evidence_sources(original))
        self.assertFalse(self.db.get_message_source_and_context(msg["message_id"]))
        self.assertIsNone(self.db.get_previous_version_brief(original))

    def test_fragment_marks_transitive_component_but_only_direct_alternatives(self):
        a,b,c = [self.add(4100+j,j+1) for j in range(3)]
        with self.db.conn:
            self.db._link_conflict_locked(SPACE,a,b,"test")
            self.db._link_conflict_locked(SPACE,b,c,"test")
        self.db.mark_memories_dirty()
        code, reply = self.fast.read_authorized_fragment("unit",a)
        self.assertEqual(code,200)
        m = reply["memory"]
        self.assertEqual({r["memory_id"] for r in m["unresolved_conflicts"]},{b})
        self.assertEqual(set(m["conflict_group"]["memory_ids"]),{a,b,c})
        self.assertEqual({tuple(sorted(x)) for x in m["conflict_group"]["edges"]},
                         {tuple(sorted(x)) for x in ((a,b),(b,c))})
        self.assertNotIn("4102",str(m))
        with self.db.conn:
            self.db.conn.execute("INSERT INTO memory_mirror_quarantine VALUES (?,?)",(c,"unit"))
        code,reply=self.fast.read_authorized_fragment("unit",a)
        self.assertEqual(code,409)
        self.assertNotIn(a,str(reply))
        self.assertNotIn(c,str(reply))

    def test_fragment_marks_divergent_version_tips(self):
        root = self.add()
        a = self.add(4105,day=3,supersedes_id=root)
        b = self.add(4166,day=6,supersedes_id=root)
        code,reply = self.fast.read_authorized_fragment("unit",a)
        self.assertEqual(code,200)
        self.assertEqual(reply["memory"]["conflict_status"],"unresolved")
        self.assertEqual([m["memory_id"] for m in reply["memory"]["unresolved_conflicts"]],[b])

    def test_previous_text_and_status_checked_at_both_delivery_gates(self):
        root=self.add()
        child=self.add(4122,day=4,supersedes_id=root)
        q=Q+"的新旧版本对比"
        current=self.query(text=q)
        self.assertEqual(set(current["memory_sigs"]),{root,child})
        self.assertTrue(self.verify(current,query=q))
        old=next(x for x in current["items"] if x["memory_id"]==root)
        self.assertEqual(old["status"],"superseded")
        old["status"]="active"
        self.assertFalse(self.verify(current,query=q))
        latest=self.query()
        item=latest["items"][0]
        self.assertTrue(item["previous_version"])
        self.assertTrue(self.verify(latest))
        item["previous_version"]["summary"]="forged"
        self.assertFalse(self.verify(latest))
        latest=self.query()
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET summary='corrected' WHERE memory_id=?",(root,))
        self.assertFalse(self.verify(latest))

    def test_no_fragment_from_changed_grant_or_uncommitted_transaction(self):
        mid = self.add()
        read = self.db.get_evidence_sources
        def race(*a):
            self.db.set_space_excluded(SPACE,True)
            return read(*a)
        with patch.object(self.db,"get_evidence_sources",side_effect=race):
            code,reply=self.fast.read_authorized_fragment("unit",mid)
        self.assertEqual(code,409)
        self.assertNotIn("4100",str(reply))
        self.db.set_space_excluded(SPACE,False)
        self.db.conn.execute("BEGIN")
        self.assertEqual(self.fast.read_authorized_fragment("unit",mid)[0],409)
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.rollback()
