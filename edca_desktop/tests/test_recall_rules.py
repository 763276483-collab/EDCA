"""Retrieval-level safety invariants exercised through both production paths."""
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB, turn_content_matches
from core.mcp_server import handle_jsonrpc_message
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService

def stamp(day, minute=0):
    return f"2026-03-{day:02d}T12:{minute:02d}:00+08:00"


class Rules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = DesktopDB(Path(self.tmp.name)/"memory.sqlite")
        self.addCleanup(self.db.close)
        self.db.create_space("其它",space_id="extra")
        self.conn("personal","extra")
        self.index = MemoryIndexManager()
        self.fast = RetrievalAndMemoryService(self.db,memory_index=self.index)
        self.scan = RetrievalAndMemoryService(self.db,memory_index=None)

    def conn(self,*spaces):
        self.db.upsert_connection("unit","codex","Unit","1.0","connected",True,list(spaces))

    def add(self, text="蓝湾配置项端口使用 4100 号端口。", **kw):
        options = dict(space_id="personal", recorded_at=stamp(4), summary=text, verbatim_quote=text,
                       category="项目约定", keywords=["蓝湾","默认端口"], entities=["BlUe"], confidence=1)
        return self.db.create_memory(**{**options,**kw})["memory_id"]

    def link(self,*ids):
        with self.db.conn:
            for a,b in zip(ids,ids[1:]):
                self.db._link_conflict_locked("personal", a,b, "test")
        self.db.mark_memories_dirty()

    def query(self,q="蓝湾默认端口",spaces=("personal",),*,runner=None,**kw):
        options=dict(query_time=stamp(20), connection_id="unit",agent_type="codex",
                     explicit_search=True,record_delivery=False,budget_chars=256)
        r=(runner or self.fast).retrieve_k2_pack(q,spaces,**{**options,**kw})
        self.assertEqual(len(r["items"]),r["sent_count"])
        self.assertLessEqual(len(r["records_text"]),kw.get("budget_chars",256))
        self.assertEqual(set(r.get("memory_sigs",{})), {x["memory_id"] for x in r["items"]})
        return r

    def compare(self,*args,**kw):
        a,b=[self.query(*args,runner=runner,**kw) for runner in (self.fast,self.scan)]
        for k in ("items","records_text","status","memory_sigs","conflict_memory_ids","scope_reason","duplicates_folded"):
            self.assertEqual(a.get(k),b.get(k),k)
        return a

    def test_normalized_all_tags_strict_filters(self):
        a=self.add()
        self.add("蓝湾默认端口是候选 B。",entities=["Blueboard"])
        self.add("蓝湾默认端口是候选 C。",keywords=["其它"])
        self.add("蓝湾默认端口是候选 D。",space_id="extra")
        r=self.compare(focus_tags=[" ＢＬＵｅ ", "默认端口"])
        self.assertEqual(list(r["memory_sigs"]),[a])
        self.assertTrue(r["focus_applied"])
        self.assertEqual(self.compare(focus_tags=["B"])["status"],"empty")
        self.assertEqual(len(self.compare(max_k=12)["items"]),3)
        self.conn("personal")
        self.assertFalse(self.compare(spaces=["extra"],focus_tags=["blue"])["items"])

    def test_invalid_focus_is_closed_and_writes_nothing(self):
        self.add()
        for focus in (["","Blue"], 12, "Blue", False, [], ["Blue"]*9, ["X"*97], ["A\nB"]):
            r=self.query(focus_tags=focus,record_delivery=True)
            self.assertEqual(r["status"],"invalid_focus_tags")
            self.assertEqual(r["items"],[])
        self.assertFalse(self.db.conn.execute("SELECT 1 FROM memory_deliveries").fetchone())

    def test_concurrent_queries_do_not_share_filter_state(self):
        mids = {key:self.add(entities=[key]) for key in ("a","b","c","d","e","f")}
        def check(k):
            r=self.query(focus_tags=[k])
            self.assertEqual(list(r["memory_sigs"]),[mids[k]])
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(check,list(mids)*9))
        self.assertEqual(self.fast._focus_tags,frozenset())

    def test_active_transaction_sees_committed_scope_and_conflicts(self):
        a=self.add()
        b=self.add(entities=["nothing"])
        self.query()
        self.db.conn.execute("UPDATE memories SET entities_json='[]'")
        r=self.query(focus_tags=["blue"],record_delivery=True)
        self.assertEqual(list(r["memory_sigs"]),[a])
        self.assertFalse(r["delivery_recorded"])
        self.assertTrue(self.db.conn.in_transaction)
        self.db.conn.rollback()
        self.link(a,b)
        self.db.conn.execute("UPDATE memories SET entities_json='[]'")
        partial=self.query(focus_tags=["blue"])
        self.assertEqual(partial["status"],"conflict_pending")
        self.assertNotIn(b,json.dumps(partial))
        self.db.conn.rollback()

    def test_exact_fold_one_delivery_durable_originals(self):
        a=self.add()
        b=self.add(recorded_at=stamp(4,1))
        self.assertEqual(self.compare()["duplicates_folded"],1)
        r=self.query(record_delivery=True)
        self.assertEqual([i["memory_id"] for i in r["items"]],[a])
        self.assertEqual([m[0] for m in self.db.conn.execute("SELECT memory_id FROM memory_deliveries")],[a])
        self.assertEqual(len(self.db.list_memories()),2)
        self.assertIn(b,self.compare("蓝湾端口说过几次")["memory_sigs"])
        for kw in (dict(explicit_as_of=stamp(5)),dict(recent_history=["之前的话题"]),dict(max_k=3)):
            self.assertEqual(self.compare(**kw)["sent_count"],2)
        self.db.confirm_or_pin_memory(b,pinned=True)
        self.assertEqual(self.compare()["sent_count"],2)

    def test_do_not_fold_events_different_provenance_or_qualifiers(self):
        pairs = [(dict(),dict(recorded_at=stamp(5))), (dict(),dict(kind="event")),
                 (dict(),dict(importance=0.4)), (dict(),dict(source_agent="other")),
                 (dict(),dict(curation_status="pending_semantic",source_agent="hook")),
                 (dict(),dict(keywords=["蓝湾","另一端口"])),
                 (dict(),dict(verbatim_quote="蓝湾配置项端口不使用 4100 号端口。")),
                 (dict(),dict(space_id="extra")), (dict(kind="event"),dict(kind="event"))]
        for a,b in pairs:
            x,y=self.add(**a),self.add(**b)
            result=self.compare(spaces=["personal","extra"])
            self.assertEqual(result["sent_count"],2,(a,b))
            for mid in (x,y):
                self.db.delete_memory(mid,mode="memory_only")

    def test_no_case_unit_sign_or_context_loss_at_write(self):
        for a,b in (("电流固定为 1mA。","电流固定为 1MA。"),
                    ("工位温度设为 -1°C。","工位温度设为 1°C。"),
                    ("桌面端口设为 4100。","手机端口设为 4100。"),
                    ("项目在运行时不准联网。","项目在运行时准联网。"),
                    ("用户不再使用外置远程日志服务，全部改为本地写入。","我决定不再用远程日志服务了，全部本地写。")):
            self.assertFalse(turn_content_matches(a,[],b,b,[]))
        a="蓝湾配置项端口使用 4100 号端口。"
        self.assertTrue(turn_content_matches(a,[],a,a,[]))

    def test_complete_connected_components_do_not_invent_a_c_edge(self):
        ids=[self.add("蓝湾记录内容"+str(i)+("结尾。"*50),keywords=["leaf"+str(i)]) for i in range(5)]
        self.link(*ids)
        for limit in (0,1,11,40,256,900,3000):
            r=self.compare("leaf0",max_k=1,budget_chars=limit)
            self.assertTrue(r["has_unresolved_conflict"])
            self.assertEqual(set(r["conflict_memory_ids"]),set(ids))
            self.assertEqual(set(r["memory_sigs"]),set(ids))
            by_id={i["memory_id"]:i for i in r["items"]}
            self.assertEqual(by_id[ids[0]]["conflict_peer_ids"],[ids[1]])
            self.assertNotIn(ids[0],by_id[ids[2]]["conflict_peer_ids"])
            if r["status"]=="budget_blocked":
                self.assertTrue(all(not i["summary"] and not i["excerpt"] and i["reference_only"] for i in r["items"]))
                if limit==256:
                    self.assertIn("c5",r["records_text"])
                    self.assertEqual(r["records_text"].count("2026-03-04"), 5)
                    self.assertNotIn("蓝湾", r["records_text"])
            else:
                self.assertEqual(r["records_text"].count("冲突待确认"),5)
        self.assertEqual(r["status"],"ok")

    def test_reference_stamp_is_uniform_bounded_and_uses_recording_clock(self):
        from core.recall_rules import conflict_notice
        ids = ["alpha", "bravo", "charlie"]
        rows = {"alpha": dict(actor="user", modality="planned", recorded_at="2026-03-01T16:33:00Z"),
                "bravo": dict(actor="assistant", modality="speculated", recorded_at="2026-03-05"),
                "charlie": dict(actor="bad_payload", modality="bad_payload", recorded_at="bad_payload")}
        for budget in range(150):
            s = conflict_notice([ids[:2], ids[2:]], ids, budget, rows)
            self.assertLessEqual(len(s), budget)
            self.assertNotIn("bad_payload", s)
            self.assertNotIn("alpha", s)
            self.assertIn(s.count("c"), (0, 3))
            self.assertEqual("用户" in s, "助手" in s)
            self.assertEqual("用户" in s, "来源未知" in s)
        self.assertIn("c1 2026-03-02 用户·计划", s)
        self.assertIn("c2 2026-03-05 助手·推测", s)
        self.assertIn("c3 日期未知 来源未知", s)

    def test_late_excerpt_retains_warning_and_budget(self):
        a=self.add("背景信息。"*100+"特殊测试后置案例。")
        b=self.add("另一段补充信息。"*90+"特殊测试后置案例。")
        self.link(a,b)
        r=self.compare("特殊测试后置案例",budget_chars=900)
        self.assertEqual(r["records_text"].count("冲突待确认"),2)
        self.assertIn("特殊测试后置案例",r["records_text"])
        cap=len(r["records_text"])-1
        self.assertEqual(self.compare("特殊测试后置案例",budget_chars=cap)["status"],"budget_blocked")

    def test_incomplete_component_no_ids_no_sided_claim(self):
        a=self.add()
        b=self.add(entities=["other"])
        self.link(a,b)
        r=self.compare(focus_tags=["Blue"])
        self.assertEqual(r["status"],"conflict_pending")
        self.assertEqual(r["items"],[])
        self.assertFalse(any(k in json.dumps(r,ensure_ascii=False) for k in (a,b,"4100")))
        self.assertEqual(self.compare(auto_inject=True,source_channel="hook")["items"],[])
        ids=[self.add(keywords=["chain"+str(i)]) for i in range(33)]
        self.link(*ids)
        r=self.compare("chain0")
        self.assertEqual(r["status"],"conflict_pending")
        self.assertFalse(r["conflict_memory_ids"])

    def test_future_revision_current_as_of_historical(self):
        a=self.add()
        b=self.add("蓝湾配置项端口使用 9000 号端口。",recorded_at=stamp(10),effective_at=stamp(17),supersedes_id=a)
        for day,mid in ((6,a),(10,a),(16,a),(17,b),(18,b)):
            r=self.compare(explicit_as_of=stamp(day))
            self.assertEqual(list(r["memory_sigs"]),[mid])
            self.assertEqual(r["items"][0]["status"],"active")
            if mid==a:
                self.assertNotIn("已被修订",r["records_text"])
                self.assertNotIn("9000",json.dumps(r))
        self.assertIsNone(self.compare(focus_tags=["Blue"])["items"][0]["previous_version"])
        self.assertEqual(set(self.compare("蓝湾之前的默认端口")["memory_sigs"]),{a,b})

    def test_scheduled_unlinked_fact_and_visible_plan_are_distinct(self):
        actual = self.add(effective_at=stamp(16))
        planned = self.add("蓝湾项目计划迁移默认端口。",modality="planned",effective_at=stamp(16))
        old=self.compare(explicit_as_of=stamp(12))
        self.assertEqual(list(old["memory_sigs"]),[planned])
        self.assertIn(actual,self.compare()["memory_sigs"])

    def test_new_branch_before_delivery_forces_retry_and_withholds_auto(self):
        old=self.add()
        new=self.add("蓝湾默认端口为 4200。",recorded_at=stamp(10),supersedes_id=old)
        verify = self.db.verify_and_record_deliveries
        branch=[]
        def race(**kw):
            if not branch:
                branch.append(self.add("蓝湾默认端口为 4300。",recorded_at=stamp(11),supersedes_id=old))
            return verify(**kw)
        with patch.object(self.db,"verify_and_record_deliveries",side_effect=race):
            r=self.query(record_delivery=True)
        self.assertTrue(r["has_unresolved_conflict"])
        self.assertEqual(set(r["memory_sigs"]),{new,branch[0]})
        self.assertFalse(self.query(auto_inject=True,source_channel="hook")["items"])

    def test_focus_permission_revocation_during_verify_no_delivery(self):
        self.add()
        verify=self.db.verify_and_record_deliveries
        def revoke(**kw):
            self.conn("extra")
            return verify(**kw)
        with patch.object(self.db,"verify_and_record_deliveries",side_effect=revoke):
            r=self.query(record_delivery=True,focus_tags=["BLUE"])
        self.assertFalse(r["items"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0],0)

    def test_mcp_roundtrip_explicit_args_invalid_and_unconfirmed(self):
        a=self.add()
        b=self.add(entities=["other"])
        app=SimpleNamespace(_resolve_active_db_with_deadline=lambda dl:self.db,service=lambda **k:self.fast)
        def dispatch(method,path,payload):
            code,data=EDCACoreApp._handle_local_request(app,method,path,{},payload)
            self.assertEqual(code,200)
            return data
        client=SimpleNamespace(call=dispatch)
        def invoke(**params):
            return handle_jsonrpc_message({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
                "name":"edca_search_memory","arguments":dict(query="蓝湾默认端口",**params)}},"unit","codex",client)
        args=dict(focus_tags=["BLUE"],as_of=stamp(8))
        out=json.loads(invoke(**args)["result"]["content"][0]["text"])
        self.assertEqual([r["memory_id"] for r in out["meta"]["references"]],[a])
        self.assertTrue(out["meta"]["focus_applied"])
        self.assertNotIn(b,json.dumps(out))
        for invalid in (dict(as_of="胡乱填写"), dict(as_of="2026-02-30"),dict(focus_tags=[])):
            self.assertEqual(invoke(**invalid)["error"]["code"],-32602)
        client.call=lambda *a,**k:dict(status="ok",items=[],records_text="must-never-escape")
        fail=invoke(**args)
        self.assertNotIn("must-never-escape",json.dumps(fail))
        self.assertTrue(fail["result"]["isError"])
