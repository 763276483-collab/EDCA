"""Synthetic local-neighbourhood tests and scan/index parity for the optional second slot."""
import math
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core import memory_adaptive as rule, retrieval_service as rs
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager

MODEL = "bge-small-zh-v1.5"
QUERY = "我通常用哪个印章？"


def make(mid, entity, raw, lex, semantic):
    return dict(memory_id=mid, space_id="personal", actor="user", status="active", modality="actual",
                kind="fact", raw_score=raw, lexical_score=lex, semantic_score=semantic,
                _origin={"entities":[entity], "keywords":["习惯"]})


class TestAdaptiveSecond(unittest.TestCase):
    def test_never_drop_a_complement_to_a_matching_topical_entity_or_field(self):
        first, other = make("a", "小楷", .57, .2, .76), make("b", "案头", .41, .09, .58)
        self.assertTrue(rule.weak_second(QUERY, [first, other], .37, {}))
        self.assertFalse(rule.weak_second(QUERY, [first, other], .19, {}))
        self.assertFalse(rule.weak_second(QUERY, [first, other], .37, {"b":["x"]}))
        for second in ({"kind":"event"}, {"modality":"planned"}, {"raw_score":.54}, {"status":"pending_confirm"},
                       {"semantic_score":None}, {"semantic_score":float("nan")}, {"_overlay":True},
                       {"_origin":{"entities":["小楷项目"]}}, {"_origin":{"entities":[]}},
                       {"_origin":{"entities":["案头"], "keywords":["印章"]}}, {"space_id":"other"},
                       {"_origin":{"entities":["案头"], "pinned":True}}, {"match_clues":["独立要点"]}):
            self.assertFalse(rule.weak_second(QUERY, [first, {**other, **second}], .37, {}), second)
        self.assertFalse(rule.eligible(QUERY,"different-encoder"))
        self.assertTrue(rule.eligible(QUERY,"folder/"+MODEL))
        for q in ("比较两个印章", "印章和墨盒是什么关系", "印章用哪个？颜色呢？", "请给我原文", "我以前的印章是什么颜色"):
            self.assertFalse(rule.eligible(q, MODEL), q)

    @unittest.skipUnless(rs.VECTOR_SUPPORT, "requires vector runtime")
    def test_adaptive_size_on_both_paths_and_manual_override(self):
        db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        encoder = SimpleNamespace(model_path=MODEL, encode_queries=lambda _: ([[1.,0.]],None))
        holder = rs.SharedBGEHolder()
        holder.adapter, holder.status, holder.model_dir = encoder, "ready", MODEL
        for i, cosine in enumerate((.92, .52, .51, .50, .49, .48, .47)):
            label = "小楷" if not i else "案头%d" % i
            text = "我的印章选小楷。" if not i else "案头%d放好陶罐。" % i
            db.create_memory("personal", text, text, entities=[label], recorded_at="2025-01-01T02:00:00+08:00",
                             vector=[cosine, math.sqrt(1-cosine**2)], vector_model=MODEL)
        for index in (None, MemoryIndexManager()):
            svc = rs.RetrievalAndMemoryService(db, bge_holder=holder, memory_index=index)
            def search(enabled, **overrides):
                with patch.dict(os.environ, EDCA_ADAPTIVE_SECOND=str(enabled), EDCA_ENABLE_MEMORY_INDEX="1"):
                    return svc.retrieve_k2_pack(QUERY,["personal"],connection_id="unit",agent_type="codex",
                        **{"explicit_search":True,"max_k":2,"record_delivery":False,"budget_chars":512,
                           "source_channel":"local_assistant", **overrides})
            normal, adaptive = search(0), search(1)
            # Some genuine two-fact queries have a large leading gap.
            # Full recall is the default unless explicitly in the experiment.
            with patch.dict(os.environ, EDCA_ENABLE_MEMORY_INDEX="1"):
                os.environ.pop("EDCA_ADAPTIVE_SECOND", None)
                default = svc.retrieve_k2_pack(QUERY, ["personal"], connection_id="unit", agent_type="codex",
                    explicit_search=True, max_k=2, record_delivery=False, budget_chars=512,
                    source_channel="local_assistant")
            self.assertEqual(default["memory_sigs"], normal["memory_sigs"])
            self.assertEqual(len(normal["items"]), 2)
            self.assertEqual(adaptive["scope_reason"], "isolated_first", adaptive.get("status"))
            self.assertEqual(list(adaptive["memory_sigs"]), list(normal["memory_sigs"])[:1])
            for options in ({"source_channel":"mcp"}, {"recent_history":["之前介绍过印泥"]},
                            {"explicit_as_of":"2026-01-24"}, {"max_k":3}):
                self.assertEqual(len(search(1, **options)["items"]), options.get("max_k", 2))
