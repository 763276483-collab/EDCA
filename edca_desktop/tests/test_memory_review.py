"""The desktop timeline is local, read-only and agrees with both clock projections."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import memory_review as review
from core.daemon import EDCACoreApp
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager


def stamp(day, hour=8, minute=0):
    return f"2025-03-{day:02d}T{hour:02d}:{minute:02d}:00+08:00"


def ids(r):
    return {x["memory_id"] for x in r["items"]}


class Review(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        self.ix = MemoryIndexManager()
        self.db.create_space("另外的地方", space_id="outside")
        self.body = dict(date="2025-03-05", space_id="personal")
        self.path = "/api/local/memory-review"
        self.app = EDCACoreApp.__new__(EDCACoreApp)
        self.app.main_db = self.db
        self.app.memory_index = self.ix
        self.app.device_link = SimpleNamespace(is_client_mode=lambda: False)

    def add(self, day, text, **options):
        args = {"keywords":["陶杯","玻璃"], "entities":["Blue"], "recorded_at":stamp(day), **options}
        m = self.db.create_memory("personal", text, "ORIGINAL VERBATIM IS PRIVATE", **args)
        return m["memory_id"]

    def call(self, code=200, now=stamp(20), index=True, **kw):
        before = self.db.conn.total_changes
        status, result = review.review_memories(self.db, self.ix if index else None, {**self.body,**kw}, now=now)
        self.assertEqual(code, status, result)
        if status == 200:
            self.assertEqual(before, self.db.conn.total_changes)
            self.assertNotIn("ORIGINAL VERBATIM", str(result))
        return result

    def test_late_correction_and_scheduled_transition_are_different(self):
        first = self.add(1,"初稿为白")
        late = self.add(8,"补正为蓝",effective_at=stamp(3),supersedes_id=first)
        current = self.add(9,"改为青",effective_at=stamp(12),supersedes_id=late)
        self.add(25,"未发生")
        self.db.create_memory("outside","另一空间","私密",recorded_at=stamp(1))
        for view,mid,delta in [("known",first,"replaced"),("review",late,"later"),("current",current,"")]:
            result = self.call(view=view)
            self.assertEqual(ids(result),{mid})
            self.assertEqual(result["counts"],dict(known=1,review=1,current=1,later=1,replaced=1))
            self.assertEqual(result["items"][0]["difference"],delta)
        self.assertEqual(self.call(view="review",q="白")["total"],0)
        self.assertNotIn("补正",str(self.call(view="known")))
        self.assertEqual(self.ix.stats()["snapshot_count"],0)
        self.ix.get_snapshot(self.db,"personal")
        for v in ("known","review","current"):
            self.assertEqual(self.call(view=v),self.call(view=v,index=False))

    def test_filter_never_resurrects_previous_version(self):
        root = self.add(1,"雪白")
        other = self.add(3,"云蓝",entities=["Yellow"], supersedes_id=root)
        self.assertEqual(self.call(q="雪白")["total"],0)
        self.assertEqual(self.call(focus_tags=["Blue"])["total"],0)
        self.assertEqual(ids(self.call(focus_tags=["ＹＥＬＬＯＷ","陶杯"],q=" 蓝 ")),{other})
        self.assertEqual(self.call(focus_tags=["blu"])["total"],0)
        self.assertEqual(self.call(q="private")["total"],0)

    def test_changes_filter_and_exclusion_of_derived_rows(self):
        old = self.add(3,"同一条记忆")
        late = self.add(8,"这是一条补录",effective_at=stamp(4))
        self.add(1,"旧融合",kind="fused")
        self.assertEqual(ids(self.call()),{old})
        self.assertEqual(ids(self.call(view="review",changes_only=True)),{late})
        self.assertEqual(ids(self.call(view="known",changes_only=True)),set())
        self.db.delete_memory(old)
        self.assertFalse(ids(self.call()))
        self.assertNotIn("同一条",str(self.call(view="review")))

    def test_end_of_minute_and_today_are_capped(self):
        a = self.add(5,"时刻",recorded_at=stamp(5,12,30))
        b = self.add(5,"时刻",recorded_at="2025-03-05T04:30:59.999999Z")
        self.add(5,"时刻",recorded_at=stamp(5,12,31))
        self.assertFalse(ids(self.call(minute="12:29")))
        self.assertEqual(ids(self.call(minute="12:30")),{a,b})
        self.assertEqual(ids(self.call(now=stamp(5,12,30))),{a})
        self.call(code=400,now=stamp(5,12,30),minute="12:31")
        self.assertEqual(self.call()["total"],3)

    def test_pending_and_conflicts_never_imply_confirmation(self):
        a = self.add(1,"甲")
        b = self.add(9,"乙")
        self.add(3,"待核对",status="pending_confirm")
        with self.db.conn:
            self.db._link_conflict_locked("personal", a,b,"unit")
        self.db.mark_memories_dirty()
        self.assertFalse(self.call(q="甲")["items"][0]["disputed"])
        now = self.call(q="甲",view="current")
        self.assertTrue(now["items"][0]["disputed"])
        self.assertNotIn(b,str(now))
        self.assertTrue(self.call(q="待核对")["items"][0]["pending"])

    def test_pagination_with_equal_timestamps_warm_transition_and_changes(self):
        wanted={self.add(1,"编号"+str(i)) for i in range(53)}
        first=self.call()
        self.ix.get_snapshot(self.db,"personal")
        version=first["revision"]
        rest=[self.call(page=i,revision=version) for i in (1,2)]
        self.assertEqual([len(x["items"]) for x in [first,*rest]],[24,24,5])
        self.assertEqual(set.union(*(ids(x) for x in [first,*rest])),wanted)
        self.call(code=409,page=1,revision=version,q="编号1")
        self.add(1,"后来新增")
        self.call(code=409,page=1,revision=version)

    def test_scheduled_transition_invalidates_page_even_without_write(self):
        root = self.add(1,"白")
        self.add(3,"蓝",effective_at=stamp(10),supersedes_id=root)
        version = self.call(view="current",now=stamp(8))["revision"]
        self.call(code=409,view="current",now=stamp(10),page=1,revision=version)

    def test_record_or_scope_changed_during_review(self):
        mid = self.add(1,"不能漏出")
        render = review._render
        def mutate(*args):
            data = render(*args)
            self.db.delete_memory(mid)
            return data
        self.ix.get_snapshot(self.db,"personal")
        with patch.object(review,"_render",side_effect=mutate):
            self.assertNotIn("不能漏出",str(self.call(code=409)))
        self.db.conn.execute("BEGIN")
        self.call(code=409)
        self.db.conn.rollback()
        with self.db.conn:
            self.db.conn.execute("UPDATE spaces SET excluded=1 WHERE space_id='personal'")
        self.call(code=403)

    def test_bad_inputs_never_broaden_scope(self):
        self.add(1,"不能漏出")
        for arg in ({"space_id":"all"},{"date":"2025-02-30"},{"date":"2025-03-21"},{"minute":"25:22"},
                    {"minute":None},{"q":"a"*129},{"changes_only":"yes"},{"view":"all"},{"page":True},
                    {"view":"current","changes_only":True},{"page":1},{"revision":12},{"focus_tags":[]},
                    {"focus_tags":None},{"focus_tags":[2]}):
            self.assertNotIn("不能漏出",str(self.call(code=400,**arg)))
        self.call(code=403,space_id="missing")
        self.assertEqual(review.review_memories(self.db,self.ix,None)[0],400)

    def test_local_route_has_no_proxy_or_model_calls(self):
        self.add(2,"本机可见")
        self.app.device_link = SimpleNamespace(is_client_mode=lambda: True)
        self.app._defer_models=True
        with patch.object(self.app,"_proxy_client_mode_request",side_effect=AssertionError), \
             patch.object(self.app,"_warm_search_model",side_effect=AssertionError):
            request=lambda method="POST",query=None,**kw:self.app.handle_request(method,self.path,query or {},self.body,**kw)
            status,result = request()
            self.assertEqual(status,200)
            self.assertTrue(result["local_mirror"])
            self.assertEqual(request(method="GET")[0],405)
            self.assertEqual(request(mobile_peer=object())[0],403)
            self.assertEqual(request(query={"_linked_memory":["1"]})[0],403)
            self.db.failover_blocked=lambda:True
            self.assertEqual(request()[0],403)
            self.assertNotIn("本机可见",str(request()))
