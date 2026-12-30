"""Same-turn deduplication and conflict candidates must respect visibility."""
from __future__ import annotations

import unittest

from core.db import DesktopDB, synthetic_mcp_session_id


SPACE = "personal"
CONNECTION = "relation-unit"
SYNTHETIC = synthetic_mcp_session_id(CONNECTION, SPACE)
FIRST = "《光舟》项目，服务端口设为3200"
OTHER = "《光舟》项目，服务端口设为4900"


class TestMemoryWriteVisibility(unittest.TestCase):
    def database(self):
        db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        db.upsert_connection(CONNECTION, "codex", "synthetic", allowed_spaces=(SPACE,))
        return db

    def write(self, db, session, text, turn):
        channel = "mcp" if session == SYNTHETIC else "hook"
        db.upsert_session(session, CONNECTION, "codex", SPACE)
        msg, _, error = db.insert_message_idempotent(
            CONNECTION, "codex", session, SPACE, turn, "user", text, source_channel=channel,
        )
        self.assertIsNone(error)
        return db.commit_ingested_memory_if_authorized(
            connection_id=CONNECTION, space_id=SPACE, session_id=session, role="user",
            source_channel=channel, source_agent="codex", speaker="user", kind="fact",
            summary=text, verbatim_quote=text, entities=["光舟"], keywords=["光舟项目"],
            source_message_id=msg["message_id"], expected_msg_text=msg["text"],
            expected_msg_version=msg["msg_version"], require_auto_extract=False,
            mode="create", turn_key=turn, curation_status="llm_curated",
            category="项目约定", confidence=0.95, importance=0.8,
        )

    def existing(self, db, condition, session="first"):
        out = self.write(db, session, FIRST, "turn-scope-first")
        self.assertTrue(out["committed"])
        mid = out["memory"]["memory_id"]
        if condition == "excluded":
            self.assertTrue(db.set_session_excluded(
                session, True, space_id=SPACE, connection_id=CONNECTION,
            )["ok"])
        elif condition == "quarantine":
            with db.conn:
                db.conn.execute(
                    "INSERT INTO memory_mirror_quarantine(memory_id,reason) VALUES(?,?)",
                    (mid, "unverified"),
                )
        elif condition == "legacy_fused":
            with db.conn:
                db.conn.execute("UPDATE memories SET kind='fused' WHERE memory_id=?", (mid,))
        else:
            self.assertEqual(condition, "visible")
        return mid

    def candidates(self, db, session, turn=None):
        rows = db.find_conflict_candidates(
            connection_id=CONNECTION, space_id=SPACE, session_id=session,
            source_agent="codex", source_channel="mcp" if session == SYNTHETIC else "hook",
            turn_key=turn,
        )
        return {m["memory_id"] for m in rows}

    def assert_new_active(self, out):
        self.assertTrue(out["committed"], out.get("reason"))
        self.assertEqual(out["memory"]["status"], "active")
        self.assertFalse(out["conflict_memory_ids"])

    def test_ineligible_rows_cannot_block_a_new_write(self):
        for condition in ("excluded", "quarantine", "legacy_fused"):
            for session in ("first", SYNTHETIC):
                if condition == "excluded" and session == "first":
                    continue  # Writing into the excluded session itself is disallowed.
                with self.subTest(condition=condition, session=session):
                    db = self.database()
                    mid = self.existing(db, condition)
                    self.assertNotIn(mid, self.candidates(db, session))
                    self.assert_new_active(self.write(db, session, OTHER, "turn-scope-next"))

    def test_ineligible_synthetic_replay_does_not_consume_authorized_hook(self):
        for condition in ("excluded", "quarantine", "legacy_fused"):
            with self.subTest(condition=condition):
                db = self.database()
                mid = self.existing(db, condition, SYNTHETIC)
                out = self.write(db, "real", FIRST, "turn-scope-first")
                self.assert_new_active(out)
                self.assertNotEqual(mid, out["memory"]["memory_id"])

    def test_filtering_candidates_does_not_invent_a_unique_real_session(self):
        for condition in ("visible", "excluded", "quarantine", "legacy_fused"):
            with self.subTest(condition=condition):
                db = self.database()
                self.existing(db, condition)
                peer = self.write(db, "second", FIRST, "turn-scope-second")["memory"]["memory_id"]
                self.assertNotIn(peer, self.candidates(db, SYNTHETIC))
                self.assert_new_active(self.write(db, SYNTHETIC, OTHER, "turn-scope-next"))
                self.assertEqual(db.get_memory(peer)["status"], "active")

    def test_real_sessions_do_not_gain_a_conflict_from_a_shared_project(self):
        db = self.database()
        mid = self.existing(db, "visible")
        self.assertNotIn(mid, self.candidates(db, "other-real"))
        self.assert_new_active(self.write(db, "other-real", OTHER, "turn-other"))
        self.assertEqual(db.get_memory(mid)["status"], "active")

    def test_one_visible_session_still_produces_a_real_conflict(self):
        db = self.database()
        mid = self.existing(db, "visible")
        self.assertIn(mid, self.candidates(db, SYNTHETIC))
        out = self.write(db, SYNTHETIC, OTHER, "turn-scope-next")
        self.assertTrue(out["committed"])
        self.assertEqual(out["conflict_memory_ids"], [mid])
        self.assertEqual(out["memory"]["status"], "pending_confirm")
        self.assertEqual(db.get_memory(mid)["status"], "pending_confirm")

    def test_authorized_same_turn_replay_still_deduplicates(self):
        db = self.database()
        mid = self.existing(db, "visible", SYNTHETIC)
        out = self.write(db, "real", FIRST, "turn-scope-first")
        self.assertFalse(out["committed"])
        self.assertEqual(out["reason"], "skipped_duplicate_hook")
        self.assertEqual(out["existing_memory_id"], mid)


if __name__ == "__main__":
    unittest.main()
