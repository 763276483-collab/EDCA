"""Two explicit current fields covered by original rows or by overlapping summaries."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from core import fusion_store, recall_rules
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager
from core.memory_retention import reserve_current_answer
from core.retrieval_service import RetrievalAndMemoryService


NOW = datetime(2026, 11, 22, 11, 20, tzinfo=timezone(timedelta(hours=8)))
QUERY = "雾帘项目的字号、主题，两项都要。"


class PairedFields(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.initialize_fusion_tables()
        self.db.upsert_connection("unit", "codex", "Synthetic", "1", "connected", True, ["personal"])
        self.index = MemoryIndexManager()
        self.a = self.put("端口", "设为7712")
        self.b = self.put("字号", "设为18")
        self.c = self.put("主题", "是灰色")
        self.first = self.fuse(self.a, self.b)

    def put(self, field, value, text=None):
        raw = text or f"雾帘项目的{field}{value}。"
        stamp = (NOW - timedelta(days=2)).isoformat()
        return self.db.create_memory("personal", raw, raw, recorded_at=stamp, effective_at=stamp,
                                     category="项目约定", keywords=["雾帘项目", field], entities=["雾帘项目"],
                                     confidence=1., curation_status="user_confirmed")["memory_id"]

    def fuse(self, *ids):
        args = dict(space_id="personal", source_ids=list(ids))
        stamp = (NOW - timedelta(days=1)).isoformat()
        with patch.object(fusion_store, "now_iso", return_value=stamp):
            status, prep = fusion_store.fuse(self.db, None, args, preview=True)
            self.assertEqual(status, 200)
            self.assertTrue(prep["assessment"]["auto_eligible"])
            status, result = fusion_store.fuse(self.db, None, dict(
                args, preview_token=prep["preview_token"], summary=prep["assessment"]["proposed_summary"]))
        self.assertEqual(status, 201)
        return result["memory"]["memory_id"]

    def query(self, hot, enabled=True, q=QUERY, **overrides):
        worker = RetrievalAndMemoryService(self.db, memory_index=self.index if hot else None)
        opts = dict(query_time=NOW.isoformat(), connection_id="unit", agent_type="codex",
                    max_k=2, explicit_search=True, record_delivery=True, budget_chars=256,
                    source_channel="hook", auto_inject=True)
        opts.update(overrides)
        count = lambda: self.db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0]
        before = count()
        with patch.dict(os.environ, EDCA_ENABLE_MEMORY_INDEX="1", EDCA_PRESERVE_CONFIRMED_ANSWER=str(int(enabled))):
            result = worker.retrieve_k2_pack(q, ["personal"], **opts)
        ids = [row["memory_id"] for row in result["items"]]
        self.assertLessEqual(len(ids), opts["max_k"])
        self.assertEqual(count() - before, len(ids))
        self.assertFalse(result.get("timed_out"))
        return ids, result["records_text"]

    def unchanged(self, **opts):
        for hot in (True, False):
            self.assertEqual(self.query(hot, False, **opts), self.query(hot, True, **opts))

    def test_lost_field_recovered_on_both_paths(self):
        for hot in (True, False):
            self.assertEqual(self.query(hot, False)[0], [self.b])
            ids, text = self.query(hot)
            self.assertEqual(ids, [self.b, self.c])
            self.assertIn("字号设为18。", text)
            self.assertIn("主题是灰色。", text)
            self.assertNotIn("7712", text)
        self.unchanged(q="雾帘项目的端口和字号是多少？")  # already complete in the verified summary

    def test_overlapping_summaries_are_replaced_only_by_verified_originals(self):
        second = self.fuse(self.a, self.c)
        rows = []
        for mid in (self.first, second, self.a, self.b, self.c):
            row = self.db.get_memory(mid)
            rows.append(dict(_origin=row, _overlay=recall_rules.overlay_info(row["kind"], row.get("curation"))))
        top = rows[:2]
        opts = dict(ordinary=True, now=NOW, origin=lambda t: t["_origin"], score=lambda t: .5,
                    lexical=lambda t: .5, conflicted=lambda t: False, scope_reason="ambiguous",
                    budget_chars=256, allow_pair=True)
        for order in (rows, rows[::-1]):
            self.assertEqual(reserve_current_answer(QUERY, order, top, **opts), rows[3:])
        for subset in (rows[:-1], rows[:2] + rows[3:]):
            self.assertIs(reserve_current_answer(QUERY, subset, top, **opts), top)
        for change in (dict(ordinary=False), dict(allow_pair=False), dict(deadline=-1),
                       dict(conflicted=lambda t: t is rows[-1])):
            self.assertIs(reserve_current_answer(QUERY, rows, top, **{**opts, **change}), top)

    def test_ambiguous_values_and_field_aliases_veto(self):
        self.put("字体大小", "为22")
        self.unchanged()

    def test_platform_only_in_tags_still_vetoes(self):
        self.db.update_memory_metadata(self.c, keywords=["雾帘项目", "主题", "手机端"])
        self.unchanged()

    def test_partial_change_still_vetoes(self):
        self.put("主题", "", text="改用浅蓝色。")
        self.unchanged()

    def test_other_modes_and_tight_budgets_stay_unchanged(self):
        for opts in (dict(max_k=1), dict(max_k=3), dict(recent_history=["刚才提到过"]),
                     dict(explicit_as_of=NOW.isoformat()), dict(budget_chars=71),
                     dict(q="雾帘项目的字号、端口和主题是什么？"),
                     dict(q="雾帘项目的字号和青塔项目的主题是多少？"),
                     dict(q="雾帘项目之前的字号和主题是多少？")):
            self.unchanged(**opts)


if __name__ == "__main__":
    unittest.main()
