"""Isolated SQL/index parity on compatible, malformed and legacy vectors."""
import math
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.db import DesktopDB
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService, SharedBGEHolder

try:
    import numpy as np
except (ImportError, OSError):
    np = None


NOW = "2026-11-22T11:20:00+08:00"
MODEL = "synthetic-A"
QUERY = "岩影的导出格式具体怎么设置"


class TestMemoryVectorParity(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_connection("unit", "codex", "Synthetic", "1", "connected", True, ["personal"])
        self.index = MemoryIndexManager()
        flags = patch.dict(os.environ, {"EDCA_ENABLE_MEMORY_INDEX": "1", "EDCA_PRESERVE_CONFIRMED_ANSWER": "1"})
        flags.start()
        self.addCleanup(flags.stop)

    def add(self, vector, model=MODEL, text=QUERY, date="2025-10-02", **kw):
        stamp = date + "T01:00:00Z"
        opts = dict(source_agent="manual", speaker="user", curation_status="user_confirmed", kind="fact",
                    category="项目约定", modality="actual", keywords=["岩影项目", "导出格式"], entities=["岩影"],
                    effective_at=stamp, recorded_at=stamp, vector=vector, vector_model=model)
        return self.db.create_memory("personal", text, text, **{**opts, **kw})["memory_id"]

    def compare(self, model=MODEL, outputs=((1., 0.),), *, swap=False, k=50):
        results = []
        for index in (None, self.index):
            holder = SimpleNamespace(status="ready")

            def encode(_):
                if swap:
                    holder.adapter = SimpleNamespace(model_path="synthetic-B")
                return outputs, 0.0

            holder.adapter = SimpleNamespace(model_path=model, encode_queries=encode)
            worker = RetrievalAndMemoryService(self.db, bge_holder=holder, memory_index=index)
            res = worker.retrieve_k2_pack(QUERY, ["personal"], connection_id="unit", query_time=NOW, max_k=k,
                                          explicit_search=True, budget_chars=4096, record_delivery=True)
            self.assertEqual(res["status"], "ok")
            self.assertTrue(res["delivery_recorded"])
            fields = ("items", "scope_reason", "records_text", "valid_vectors_scored", "retrieval_mode",
                      "semantic_executed", "dim_mismatch_skipped_vectors", "model_mismatch_skipped_vectors",
                      "degrade_reason")
            results.append({key: res.get(key) for key in fields})
        self.assertEqual(results[0], results[1])
        return results[1]

    @unittest.skipIf(np is None, "No semantic backend")
    def test_mixed_invalid_vectors_fall_back_to_lexical_individually(self):
        self.add([0, 1])
        self.add([0, 1], "incompatible")
        self.add([1, 2, 3])
        for value in (None, [], [0, 0], [0, 1e-13], [1, float("inf")], [1, float("nan")],
                      ["1", 2], ["bad", 2], [None, 1], [True, 1], [[1], 0], {"x": 1}):
            self.add(value)
        bad = self.add([1, 0])
        with self.db.conn:
            self.db.conn.execute("UPDATE memories SET vector_json='[broken' WHERE memory_id=?", (bad,))
        self.db.mark_memories_dirty()
        res = self.compare()
        self.assertEqual(res["valid_vectors_scored"], 1)
        self.assertEqual(res["dim_mismatch_skipped_vectors"], 1)
        self.assertEqual(res["model_mismatch_skipped_vectors"], 1)
        self.assertEqual(sorted(item["raw_score"] for item in res["items"]), [.35] + [1.] * 15)

    @unittest.skipIf(np is None, "No semantic backend")
    def test_unlabelled_history_survives_switches_without_relabelling(self):
        a, b = self.add([0, 1]), self.add([0, 1], "synthetic-B")
        old, blank = self.add([0, 1], None), self.add([0, 1], " ")
        for model, allowed, swap in ((MODEL, {a, old, blank}, False), ("synthetic-B", {b, old, blank}, False),
                                     (MODEL, {a, old, blank}, True), (MODEL, {a, old, blank}, False)):
            result = self.compare(model, swap=swap)
            self.assertEqual({r["memory_id"] for r in result["items"] if r["raw_score"] == .35}, allowed)
        self.assertEqual(self.compare(outputs=[[1, 0, 0]])["degrade_reason"], "dim_or_model_mismatch")
        self.assertIsNone(self.db.get_memory(old)["vector_model"])
        self.assertEqual(self.db.get_memory(blank)["vector_model"], " ")
        self.assertGreater(self.index.stats()["hits"], 0)

    @unittest.skipIf(np is None, "No semantic backend")
    def test_invalid_query_or_sole_model_mismatch_degrades_both_paths(self):
        self.add([0, 1])
        self.assertEqual(self.compare("other")["degrade_reason"], "dim_or_model_mismatch")
        for encoded in ([], None, [None], [[]], [[0, 0]], [["1", 0]], [[float("nan"), 0]], [[True, 1]]):
            self.assertEqual(self.compare(outputs=encoded)["degrade_reason"], "zero_valid_vectors")
        self.assertTrue(self.compare(outputs=np.array([[1, 0]], dtype=np.float32))["semantic_executed"])

    @unittest.skipIf(np is None, "No semantic backend")
    def test_rounded_score_cutoff_agrees_with_singleton_and_mixed_groups(self):
        for day, tail in (("2026-11-20", "？我还没确认。"), ("2026-11-21", "？")):
            self.add([1, 0], text=QUERY + tail, date=day, category="其他事实", curation_status="pending_semantic",
                     source_agent="gemini", speaker="assistant")
        # Lexical support for this answer is 5/12; the hybrid score rounds to 4 places.
        offset = .29995 - 1e-9
        dot = (offset - .35 * (5 / 12)) / .65
        answer = self.add([dot, math.sqrt(1 - dot * dot)], None, text="岩影项目的导出格式采用SVG。")
        result = self.compare(k=2)
        self.assertEqual(result["items"][0]["memory_id"], answer)
        self.assertEqual(result["items"][0]["raw_score"], .3)
        self.assertEqual(result["scope_reason"], "confirmed_answer")

    def test_lexical_retrieval_when_numpy_is_unavailable(self):
        with patch("core.memory_index.np", None), patch("core.retrieval_service.VECTOR_SUPPORT", False):
            self.add([0, 1])
            holder = SharedBGEHolder()
            holder.load_async("synthetic-offline-model")
            self.assertEqual(holder.status, "unavailable")
            result = self.compare()
            self.assertEqual(result["retrieval_mode"], "lexical_only")
            self.assertFalse(result["semantic_executed"])
            self.assertEqual(result["items"][0]["raw_score"], 1.0)


if __name__ == "__main__":
    unittest.main()
