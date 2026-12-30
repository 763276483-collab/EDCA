"""Offline regressions for already-authorized candidate pairs."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import fusion_store
from core.memory_value_notice import MESSAGE, candidate_value_notice
from core.db import DesktopDB


class CandidateNoticeTests(unittest.TestCase):
    subject = "棱角港项目"
    question = "棱角港项目的端口是多少？"
    now = "2026-09-04T08:10:00+08:00"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = DesktopDB(str(Path(temp.name) / "isolated.sqlite3"))
        self.addCleanup(self.db.close)
        self.db.upsert_connection("fixture", "codex", "离线测试", allowed_spaces=["personal"])

    def fact(self, key, value, *, subject=None, suffix="", category="项目约定", prefix=""):
        topic = subject or self.subject
        text = f"{topic}{suffix}的端口设置为{value}。"
        stamp = f"2026-09-0{1 if key in ('a', 'b') else 3}T08:0{int(key == 'b')}:00+08:00"
        self.db.upsert_session(key, "fixture", "codex", "personal")
        msg, created, error = self.db.insert_message_idempotent(
            "fixture", "codex", key, "personal", key, "user", prefix + text,
            event_key="event_" + key, event_key_source="explicit", source_channel="mcp", recorded_at=stamp)
        self.assertTrue(created and not error)
        return self.db.create_memory(
            "personal", text, text, session_id=key, turn_key=key, source_agent="codex",
            source_message_id=msg["message_id"], span_start=len(prefix), span_end=len(prefix + text),
            recorded_at=stamp, entities=[topic], keywords=[topic, "端口"] + ([suffix] if suffix else []),
            category=category, confidence=1.0, curation_status="user_confirmed")

    def item(self, row):
        fields = ("memory_id", "space_id", "summary", "kind", "speaker", "source_agent",
                  "status", "modality", "recorded_at", "effective_at")
        excerpt = ("[融合摘要] " if row["kind"] == "fused" else "") + row["summary"]
        return dict({k: row[k] for k in fields}, excerpt=excerpt, line="[r1] " + excerpt,
                    source_count=len((row.get("fusion") or {}).get("source_ids", [])))

    def hint(self, items, **options):
        kwargs = dict(ordinary=True, query=self.question, now=self.now, connection_id="fixture")
        kwargs.update(options)
        return candidate_value_notice(self.db, items, **kwargs)

    def test_only_a_fixed_field_and_no_ordinary_lookup(self):
        rows = [self.item(self.fact("a", 3214)), self.item(self.fact("c", 4325))]
        original = copy.deepcopy(rows)
        count = self.db.conn.total_changes
        self.assertEqual(self.hint(rows), {"candidate_value_notice": MESSAGE})
        self.assertEqual(rows, original)
        self.assertEqual(count, self.db.conn.total_changes)
        queries = []
        self.db.conn.set_trace_callback(queries.append)
        try:
            for question in ("看场电影吧", "棱角港项目最早的端口", "棱角港项目手机端的端口",
                             "棱角港项目新分支的端口", "西棱角港项目端口", "棱角港的端口"):
                self.assertEqual(self.hint(rows, query=question), {})
            for kw in (dict(ordinary=False), dict(budget_blocked=True), dict(has_conflict=True)):
                self.assertEqual(self.hint(rows, **kw), {})
            self.assertEqual(self.hint(rows[:1]), {})
            self.assertEqual(self.hint([rows[0], dict(rows[1], excerpt="…")]), {})
        finally:
            self.db.conn.set_trace_callback(None)
        self.assertEqual(queries, [])

    def test_disjoint_scope_equal_value_partial_quote_and_revocation(self):
        a = self.item(self.fact("a", 3214))
        for row in (self.fact("b", 3214), self.fact("m", 4325, suffix="手机端"),
                    self.fact("p", 4325, subject="棱角港二期项目"),
                    self.fact("k", 4325, category="项目决策"),
                    self.fact("q", 4325, prefix="另一个版本的假设：")):
            self.assertEqual(self.hint([a, self.item(row)]), {})
        pair = [a, self.item(self.fact("c", 4325))]
        self.assertTrue(self.hint(pair))
        self.db.set_connection_status("fixture", "disconnected", authorized=False)
        self.assertEqual(self.hint(pair), {})

    def test_fused_sources_are_rechecked_even_for_a_saved_pair(self):
        ids = [self.fact(k, 3214)["memory_id"] for k in ("a", "b")]
        body = {"space_id": "personal", "source_ids": ids}
        with patch.object(fusion_store, "now_iso", return_value="2026-09-02T08:00:00+08:00"):
            code, p = fusion_store.fuse(self.db, None, body, preview=True)
            self.assertEqual(code, 200)
            code, result = fusion_store.fuse(self.db, None, dict(
                body, topic=p["topic"], summary=p["assessment"]["proposed_summary"],
                strategy="supersede_sources", preview_token=p["preview_token"]))
        self.assertEqual(code, 201)
        items = [self.item(result["memory"]), self.item(self.fact("c", 4325))]
        self.assertTrue(self.hint(items))
        self.assertEqual(self.hint(list(reversed(items))), self.hint(items))
        self.assertTrue(self.db.set_session_excluded("a", True, space_id="personal", connection_id="fixture")["ok"])
        self.assertEqual(self.hint(items), {})

    def test_delivery_adds_one_advisory_and_never_edits_the_recorded_lines(self):
        from core.retrieval_service import RetrievalAndMemoryService
        from core.memory_index import MemoryIndexManager
        import os
        for k, v in (("a", 3214), ("c", 4325)):
            self.fact(k, v)
        for index in (None, MemoryIndexManager()):
            service = RetrievalAndMemoryService(self.db, None, None, memory_index=index)

            def search(on, **kw):
                args = dict(query_time=self.now, connection_id="fixture", agent_type="codex",
                            explicit_search=True, record_delivery=False)
                with patch.dict(os.environ, EDCA_VALUE_NOTICE="1" if on else "0"):
                    return service.retrieve_k2_pack(self.question, ["personal"], **dict(args, **kw))

            off = search(False)
            result = search(True, record_delivery=True)
            self.assertNotIn("candidate_value_notice", off)
            self.assertEqual(result["candidate_value_notice"], MESSAGE)
            self.assertEqual(result["boundary_notice"].count(MESSAGE), 1)
            self.assertEqual(result["records_text"], off["records_text"])
            self.assertFalse(result["has_unresolved_conflict"])
            self.assertTrue(result["delivery_recorded"])
            self.assertEqual(result["sent_count"], 2)
            self.assertFalse(self.db.conn.execute(
                "SELECT 1 FROM memory_deliveries WHERE instr(delivered_snippet, ?) > 0", (MESSAGE,)).fetchone())
            for option in (dict(max_k=1), dict(explicit_as_of=self.now), dict(budget_chars=12),
                           dict(recent_history=["棱角港项目的测试环境"])):
                self.assertNotIn("candidate_value_notice", search(True, **option))
