"""Synthetic SQL + hot-index tests of veto-only edits with no field tag."""
from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import patch

from core import fusion_store
from core.db import DesktopDB
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService

NOW = datetime(2026, 11, 22, 11, 20, tzinfo=timezone(timedelta(hours=8)))
SINGLE = "岩影的导出格式具体怎么设置"
PAIR = "雾帘项目的字号、主题，两项都要。"


def stamp(age):
    return (NOW - timedelta(days=age)).isoformat()


def put(db, text, labels, entities, days=0, **overrides):
    args = dict(space_id="personal", summary=text, verbatim_quote=text, keywords=labels, entities=entities,
                recorded_at=stamp(days), effective_at=stamp(days), category="项目约定",
                curation_status="user_confirmed", confidence=1.)
    return db.create_memory(**{**args, **overrides})["memory_id"]


def source_rows(db, query):
    if query == SINGLE:
        for age, suffix in ((2, "？我还没确认。"), (1, "？")):
            put(db, query + suffix, ["岩影项目", "导出格式"], ["岩影"], age, source_agent="gemini",
                speaker="assistant", category="其他事实", curation_status="pending_semantic")
        put(db, "岩影项目的导出格式采用SVG。", ["岩影项目", "导出格式"], ["岩影"], 5)
        return
    ids = [put(db, "雾帘项目的" + key + value + "。", ["雾帘项目", key], ["雾帘项目"], 3)
           for key, value in (("端口", "设为7712"), ("字号", "设为18"), ("主题", "是灰色"))]
    args = dict(space_id="personal", source_ids=ids[:2])
    with patch.object(fusion_store, "now_iso", return_value=stamp(1)):
        status, preview = fusion_store.fuse(db, None, args, preview=True)
        assert status == 200
        status, _ = fusion_store.fuse(db, None, dict(
            args, preview_token=preview["preview_token"], summary=preview["assessment"]["proposed_summary"]))
        assert status == 201


class RetractionTests(unittest.TestCase):
    def check(self, query, text, labels=(), entities=(), *, allow=False, days=0):
        db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        db.initialize_fusion_tables()
        db.upsert_connection("test", "codex", "Synthetic", "1", "connected", True, ["personal"])
        source_rows(db, query)
        put(db, text, list(labels), list(entities), days)
        for index in (None, MemoryIndexManager()):
            worker = RetrievalAndMemoryService(db, memory_index=index)
            samples = []
            for enabled in (False, True):
                with patch.dict(os.environ, EDCA_ENABLE_MEMORY_INDEX="1", EDCA_PRESERVE_CONFIRMED_ANSWER=str(int(enabled))):
                    result = worker.retrieve_k2_pack(query, ["personal"], connection_id="test", agent_type="codex",
                        query_time=NOW.isoformat(), source_channel="hook", explicit_search=True, auto_inject=True,
                        record_delivery=True, max_k=2, budget_chars=256)
                self.assertTrue(result["delivery_recorded"])
                self.assertEqual(result.get("scope_reason") == "confirmed_answer", enabled and allow)
                samples.append([r["memory_id"] for r in result["items"]])
            self.assertEqual(samples[0] != samples[1], allow)

    def test_single_without_field_name(self):
        for line, labels, names in (
            ("岩影项目不再使用SVG。", [], []), ("岩影项目的原约定已废除。", [], []),
            ("更正为EPS。", [], ["岩影"]), ("之前的约定全部撤回。", ["岩影项目"], []),
            ("已撤回。", ["导出格式"], ["岩影"]), ("岩影项目的图像格式改为EPS。", [], [])):
            with self.subTest(line=line):
                self.check(SINGLE, line, labels, names)

    def test_competing_value_with_project_spelling_or_label_only(self):
        from core.memory_retention import _other_claim
        for query, other in (("岩影", "岩影项目"), ("岩影项目", "岩影")):
            row = dict(entities=[query, other, "寒露"], keywords=["导出格式"],
                       speaker="user", curation_status="user_confirmed")
            self.assertTrue(_other_claim(row, other + "的导出格式采用EPS。", query, "导出格式"))
            self.assertFalse(_other_claim(row, "寒露的导出格式采用EPS。", query, "导出格式"))
            self.assertTrue(_other_claim(row, "采用EPS。", query, "导出格式"))
        self.check(SINGLE, "导出格式采用EPS。", ["岩影项目"])
        self.check(SINGLE, "采用EPS。", ["导出格式"], ["岩影项目"])
        self.check(SINGLE, "寒露的导出格式采用EPS。", ["导出格式"], ["岩影项目", "岩影", "寒露"], allow=True)

    def test_pair_without_field_name(self):
        for line, labels, names in (
            ("雾帘项目取消灰色方案。", [], []), ("雾帘项目之前的设置全部撤回。", [], []),
            ("不再使用灰色。", [], ["雾帘项目"]), ("更正为浅蓝。", ["雾帘项目"], [])):
            with self.subTest(line=line):
                self.check(PAIR, line, labels, names)

    def test_separate_settings_future_and_other_projects(self):
        for query, project in ((SINGLE, "岩影项目"), (PAIR, "雾帘项目")):
            with self.subTest(query=query):
                self.check(query, "青塔项目的旧约定全部撤回。", ["青塔项目"], ["青塔"], allow=True)
                self.check(query, project + "的缓存目录改为D盘。", ["缓存目录"], [project], allow=True)
                self.check(query, project + "之前的约定全部废止。", days=-3, allow=True)


if __name__ == "__main__":
    unittest.main()
