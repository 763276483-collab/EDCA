"""Regression tests for local review, version writes and scan/index agreement."""
import json
import os
import unittest
from unittest.mock import patch

from core.db import DesktopDB, decode_memory_labels, memory_version_sig
from core.memory_index import MemoryIndexManager
from core.memory_review import review_memories
from core.retrieval_service import RetrievalAndMemoryService


QUERY = "薄荷项目默认端口"
WITHDRAWALS = ("withdrawn", "retracted", "revoked", "cancelled", "canceled")


def stamp(day):
    return f"2026-05-{day:02d}T09:00:00+08:00"


class ReviewEdges(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_connection("unit", "codex", "Synthetic", "1", "connected", True, ["personal"])
        self.index = MemoryIndexManager()

    def add(self, day=1, **options):
        text = QUERY + str(day)
        row = self.db.create_memory("personal", text, "私有原文 " + text,
                                    recorded_at=stamp(day), category="项目约定", **options)
        self.assertIsNotNone(row)
        return row["memory_id"]

    def timeline(self, now=20, hot=False, code=200, **kwargs):
        args = dict(date="2026-05-05", space_id="personal", **kwargs)
        result, data = review_memories(self.db, self.index if hot else None, args, now=stamp(now))
        self.assertEqual(result, code, data)
        self.assertNotIn("私有原文", str(data))
        return data

    def pack(self, prefix="", as_of=None):
        def query(index):
            return RetrievalAndMemoryService(self.db, memory_index=index).retrieve_k2_pack(
                prefix + QUERY, ["personal"], query_time=stamp(20), explicit_as_of=as_of,
                connection_id="unit", agent_type="codex", explicit_search=True,
                record_delivery=True, source_channel="mcp", max_k=10, budget_chars=2400)

        with patch.dict(os.environ, {"EDCA_ENABLE_MEMORY_INDEX": "1"}), \
                patch("core.db.now_iso", return_value=stamp(20)):
            scan = query(None)
            with patch.object(RetrievalAndMemoryService, "_retrieve_k2_pack_legacy",
                              side_effect=AssertionError("unexpected scan fallback")):
                hot = query(self.index)
        for key in ("status", "memory_sigs", "delivery_recorded", "records_text", "items"):
            self.assertEqual(scan.get(key), hot.get(key), key)
        self.assertEqual(scan["status"], "ok", scan)
        self.assertTrue(scan["delivery_recorded"])
        return scan["items"]

    def test_blank_metadata_does_not_gain_attribution_after_warmup(self):
        mid = self.add(speaker="", source_agent="", modality="")
        cold = self.timeline()
        snap = self.index.get_snapshot(self.db, "personal")
        self.assertEqual(self.timeline(hot=True), cold)
        row = cold["items"][0]
        self.assertEqual((row["speaker"], row["modality"]), ("", ""))
        entry = snap.entries[snap.entry_index_by_id[mid]]
        self.assertEqual((entry.speaker, entry.source_agent, entry.modality), ("", "", ""))
        self.assertEqual(self.pack()[0]["memory_id"], mid)

    def test_labels_normalized_identically_in_index_scan_and_delivery(self):
        mid = self.add()
        for keywords, entities, expected in (
            ('["蓝",5,{},null,{"bad":"冒名标签"}]', '["玻璃",true]', ["玻璃", "蓝"]),
            ('{"invalid":"冒名标签"}', '"not an array"', []),
            ("not JSON", "{", []),
            (r'["\ud800","蓝","\ud83d\udc0d"]', r'["\udfff","玻璃"]', ["玻璃", "蓝", "🐍"]),
        ):
            with self.subTest(keywords=keywords):
                with self.db.conn:
                    self.db.conn.execute(
                        "UPDATE memories SET keywords_json=?,entities_json=? WHERE memory_id=?",
                        (keywords, entities, mid))
                self.db.mark_memories_dirty()
                cold = self.timeline()
                self.index.get_snapshot(self.db, "personal")
                self.assertEqual(self.timeline(hot=True), cold)
                self.assertEqual(cold["items"][0]["labels"], expected)
                self.assertEqual(self.timeline(hot=True, q="冒名标签")["total"], 0)
                self.assertEqual(self.pack()[0]["memory_id"], mid)

    def test_valid_labels_retain_order_spaces_unicode_and_duplicates(self):
        raw = ["蓝", "C++", " 标签 ", "蓝", "🐍"]
        encoded = json.dumps(raw, ensure_ascii=True, indent=1)
        self.assertEqual(decode_memory_labels(encoded), raw)
        args = dict(space_id="personal", status="active", modality="actual", summary="a",
                    verbatim_quote="b", category="", recorded_at=stamp(1), effective_at=stamp(1),
                    supersedes_id=None, curation_json=None, entities_json=[])
        sig = memory_version_sig(keywords_json=raw, **args)
        self.assertEqual(sig, memory_version_sig(keywords_json=encoded, **args))
        self.assertNotEqual(sig, memory_version_sig(keywords_json=raw[::-1], **args))

    def test_late_comparison_change_without_db_write_invalidates_page(self):
        root = self.add()
        for _ in range(28):
            self.add(2)
        self.add(8, effective_at=stamp(3), supersedes_id=root)
        first = self.timeline(7)
        self.index.get_snapshot(self.db, "personal")
        token = first["revision"]
        self.timeline(7, hot=True, page=1, revision=token)
        self.timeline(9, hot=True, page=1, revision=token, code=409)
        later = self.timeline(9, hot=True)
        self.assertEqual(first["total"], later["total"])
        self.assertEqual(first["counts"]["replaced"], 0)
        self.assertEqual(later["counts"]["replaced"], 1)

    def test_count_change_alone_invalidates_page(self):
        self.add()
        self.add(9)
        first = self.timeline(7)
        second = self.timeline(10)
        self.assertEqual(first["items"], second["items"])
        self.assertNotEqual(first["counts"]["current"], second["counts"]["current"])
        self.timeline(10, page=1, revision=first["revision"], code=409)

    def test_deleted_marker_cannot_replace_a_record(self):
        root = self.add(kind="plan", modality="planned", effective_at=stamp(12))
        original = self.db.get_memory(root)
        self.assertIsNone(self.db.create_memory("personal", "X", "X", recorded_at=stamp(8),
                                                status="deleted", supersedes_id=root))
        self.assertFalse(self.db.conn.in_transaction)
        self.assertEqual(self.db.get_memory(root), original)
        self.assertEqual(self.timeline()["items"][0]["memory_id"], root)

    def test_all_withdrawal_spellings_block_reopening_a_retired_parent(self):
        for status in WITHDRAWALS:
            with self.subTest(status=status):
                root = self.add(kind="plan", modality="planned", effective_at=stamp(12))
                self.add(7, status=status, effective_at=stamp(14), supersedes_id=root)
                before = self.db.get_memory(root)
                self.assertIsNone(self.db.create_memory("personal", "X", "X", recorded_at=stamp(8),
                                                        supersedes_id=root))
                with patch("core.db.now_iso", return_value=stamp(8)):
                    self.assertIsNone(self.db.revise_memory(root, "Y"))
                self.assertEqual(self.db.get_memory(root), before)
                self.assertFalse(self.db.conn.in_transaction)
                self.assertIn(root, {r["memory_id"] for r in self.timeline()["items"]})
                self.assertFalse(self.timeline(view="current")["items"])

    def test_withdrawal_alongside_a_live_sibling_is_a_soft_endpoint(self):
        root = self.add(kind="plan", modality="planned", effective_at=stamp(20))
        left = self.add(2, supersedes_id=root, effective_at=stamp(21))
        self.add(3, status="cancelled", effective_at=stamp(4), supersedes_id=root)
        right = self.add(5, supersedes_id=root, effective_at=stamp(22))
        later = self.timeline(23, view="current")["items"]
        self.assertEqual({r["memory_id"] for r in later}, {left, right})
        self.assertTrue(all(r["disputed"] for r in later))

    def test_scheduled_replacement_does_not_erase_known_plan_or_deliver_it_early(self):
        root = self.add(kind="plan", modality="planned", effective_at=stamp(12))
        before = self.timeline()
        next_id = self.add(8, kind="plan", modality="planned", effective_at=stamp(15),
                           supersedes_id=root)
        for view in ("known", "review"):
            self.assertEqual(before["items"], self.timeline(view=view)["items"])
        for prefix in ("截至2026-05-05，", "现在回看2026-05-05，"):
            self.assertEqual([r["memory_id"] for r in self.pack(prefix)], [root])
        self.assertEqual([r["memory_id"] for r in self.pack(as_of=stamp(5))], [root])
        self.assertEqual([r["memory_id"] for r in self.pack()], [next_id])

    def test_a_later_plan_is_not_disclosed_as_an_earlier_previous_version(self):
        plan = self.add(8, kind="plan", modality="planned", effective_at=stamp(1))
        fact = self.add(10, supersedes_id=plan, effective_at=stamp(2))
        self.assertFalse(self.timeline()["items"])
        result = self.pack("现在回看2026-05-05，")
        self.assertEqual([r["memory_id"] for r in result], [fact])
        self.assertIsNone(result[0]["previous_version"])


if __name__ == "__main__":
    unittest.main()
