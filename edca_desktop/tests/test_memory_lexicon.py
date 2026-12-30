"""EDCA integration checks for the segmented memory index.
All memory rows are synthetic. This runner never reads an existing memory file.
"""
import os
import unittest
import time
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager,SpaceMemorySnapshot
from core.retrieval_service import RetrievalAndMemoryService

NOW=datetime(2026,11,5,13,0,0,tzinfo=timezone.utc)
def stamp(i):
    return (NOW-timedelta(minutes=i)).isoformat()

class BlockTests(unittest.TestCase):
    def setUp(self):
        self.assertIn("lex_blocks",SpaceMemorySnapshot.__slots__,
                      "Requires the segmented memory index")
        self.db=DesktopDB(':memory:')
        self.addCleanup(self.db.close)
        self.db.create_space('移动端',space_id='mobile')
        self.db.upsert_connection('fixture','codex','test','1.0','connected',True,['personal','mobile'])
        self.index=MemoryIndexManager()
        self.enabled=RetrievalAndMemoryService(self.db,memory_index=self.index)
        self.baseline=RetrievalAndMemoryService(self.db,memory_index=MemoryIndexManager())
        self.ids=[]
        for i in range(260):self.ids.append(self.insert(i))
    def insert(self,i,scope='personal',value=None):
        body=value or f'蓝湾沙盒的第{i}组图标使用编号 asset{i}。'
        return self.db.create_memory(scope,body,body,recorded_at=stamp(500+i),
                                      keywords=[f'key{i}'])['memory_id']
    def snapshot(self,space='personal'):
        with patch.dict(os.environ,EDCA_ENABLE_LEXICAL_BLOCKS='1'):
            s=self.index.get_snapshot(self.db,space,deadline=time.perf_counter()+5)
        self.assertIsNotNone(s.lex_blocks)
        live={e.memory_id:e.d_terms for e in s.entries}
        covered=set()
        for b,(ids,postings) in enumerate(s.lex_blocks):
            self.assertEqual(len(ids),128)
            expected={}
            for j,mid in enumerate(ids):
                self.assertNotIn(mid,covered)
                self.assertEqual(s.lex_slots[s.entry_index_by_id[mid]],128*b+j)
                covered.add(mid)
                for term in live[mid]:expected.setdefault(term,[]).append(j)
            self.assertEqual(dict(postings),{k:bytes(v) for k,v in expected.items()})
        tail={e.memory_id for e,pos in zip(s.entries,s.lex_slots) if pos<0}
        self.assertLess(len(tail),128)
        self.assertFalse(tail & covered)
        self.assertEqual(tail|covered,set(live))
        return s
    def query(self,q,spaces=('personal',),**opts):
        args=dict(query_time=stamp(0),record_delivery=False,explicit_search=True,
                  connection_id='fixture',source_channel='mcp',agent_type='codex')
        args.update(opts)
        with patch.dict(os.environ,EDCA_ENABLE_LEXICAL_BLOCKS='0'):
            a=self.baseline.retrieve_k2_pack(q,spaces,**args)
        with patch.dict(os.environ,EDCA_ENABLE_LEXICAL_BLOCKS='1'):
            b=self.enabled.retrieve_k2_pack(q,spaces,**args)
        for field in ('status','records_text','memory_sigs','has_unresolved_conflict'):
            self.assertEqual(a.get(field),b.get(field),field)
        def tops(r):return [(it['memory_id'],it['raw_score']) for it in r['items']]
        self.assertEqual(tops(a),tops(b))
        return b
    def test_shared_terms_keep_visibility_and_fallback_exact(self):
        from types import SimpleNamespace
        from core import memory_lexicon as index
        a, b = frozenset(["设置", "导出", "SVG"]), frozenset(["设置", "导出", "EPS"])
        for exceptions in (0, 17, 128, 129, 190):
            rows = [SimpleNamespace(memory_id=i, d_terms=b if i < exceptions else a) for i in range(512)]
            with patch.object(index, "_MAX_BLOCKS", 1), patch.dict(os.environ, EDCA_ENABLE_LEXICAL_BLOCKS="1"):
                blocks, slots, _ = index.build_lexicon(rows, None, None)
            self.assertEqual(len(blocks), 1)
            snap = SimpleNamespace(entries=rows, lex_blocks=blocks, lex_slots=slots)
            visible = [(i, 511 - i) for i in range(511, -1, -1) if i != 201]
            for terms in ({"EPS"}, {"导出", "SVG"}, {"雪庭"}):
                want = [None] * 512
                for i, pos in visible:
                    want[pos] = len(terms & rows[i].d_terms) / len(terms)
                out = [None] * 512
                index.score_visible(snap, visible, terms, out)
                self.assertEqual(out, want)

    def test_reorder_append_and_fill(self):
        initial=self.snapshot()
        self.assertEqual(len(initial.lex_blocks),2)
        for i in range(124):
            self.insert(300+i,value=f'追加测试 case{i} 的内容。')
            if i in (39,79):self.snapshot()
        full=self.snapshot()
        self.assertEqual(len(full.lex_blocks),3)
        self.assertTrue(initial.lex_blocks[0] is full.lex_blocks[0])
        self.assertTrue(initial.lex_blocks[1] is full.lex_blocks[1])
        self.query('蓝湾沙盒 key37')
        self.query('追加测试 case101')
        self.query('它的图标呢？',recent_history=['刚才的 key37 设置是什么？'])
    def test_batch_exceeding_change_log_rebuilds(self):
        initial=self.snapshot()
        for i in range(124):self.insert(300+i,value=f'追加测试 case{i} 的内容。')
        full=self.snapshot()
        self.assertEqual(len(full.lex_blocks),3)
        self.assertEqual(len(full.entries),384)
        self.assertFalse(any(x is y for x in initial.lex_blocks for y in full.lex_blocks))
        self.query('蓝湾沙盒 key37')
        self.query('追加测试 case101')
    def test_edit_drops_terms_and_reuses_other_blocks(self):
        initial=self.snapshot()
        self.db.update_memory_metadata(self.ids[11],keywords=['newcoralname'])
        changed=self.snapshot()
        self.assertTrue(any(block is initial.lex_blocks[1] for block in changed.lex_blocks))
        self.assertFalse(any('key11' in mp for ids,mp in changed.lex_blocks))
        self.assertTrue(self.query('newcoralname')['items'])
        self.query('key11')
    def test_mirrored_and_local_deletion(self):
        self.snapshot()
        self.db.soft_delete_synced_memory(self.ids[55])
        s=self.snapshot()
        self.assertNotIn(self.ids[55],s.entry_index_by_id)
        self.assertFalse(any('key55' in mp for ids,mp in s.lex_blocks))
        self.db.delete_memory(self.ids[210],mode='memory_only')
        s=self.snapshot()
        self.assertNotIn(self.ids[210],s.entry_index_by_id)
        self.assertFalse(any('key210' in mp for ids,mp in s.lex_blocks))
        self.assertNotIn(self.ids[55],[i['memory_id'] for i in self.query('key55')['items']])
        self.assertNotIn(self.ids[210],[i['memory_id'] for i in self.query('key210')['items']])
    def test_revision_and_conflict(self):
        self.snapshot()
        body='蓝湾沙盒里的图标最新改为红花 floreta。'
        new=self.db.create_memory('personal',body,body,recorded_at=stamp(50),supersedes_id=self.ids[57])
        self.snapshot()
        self.assertEqual(self.query('蓝湾沙盒 floreta')['items'][0]['memory_id'],new['memory_id'])
        self.assertNotIn(self.ids[57],[i['memory_id'] for i in self.query("key57")['items']])
        with self.db.conn:self.db._link_conflict_locked('personal',self.ids[100],self.ids[200],'fixture')
        self.db.mark_memories_dirty(['personal'])
        self.snapshot()
        out=self.query('key100')
        self.assertTrue(out['has_unresolved_conflict'])
        self.assertTrue(all(i['memory_id'] not in [self.ids[100],self.ids[200]]
                for i in self.query('key100',explicit_search=False,auto_inject=True,source_channel='hook')['items']))
    def test_no_cross_space_on_revoke(self):
        for i in range(134):self.insert(i,'mobile',f'移动端测试 mobile{i} 的缓存目录。')
        for name in ['personal','mobile']:self.snapshot(name)
        self.assertTrue(self.query('mobile10',['mobile'])['items'])
        self.query('蓝湾沙盒 key37',['mobile','personal'])
        self.db.upsert_connection('fixture','codex','test','1.0','connected',True,['personal'])
        self.assertFalse(self.query('mobile10',['mobile'])['items'])
        r=self.query('移动端 mobile10',['mobile','personal'])
        self.assertTrue(all(it['space_id']=='personal' for it in r['items']))

if __name__=="__main__":
    unittest.main()
