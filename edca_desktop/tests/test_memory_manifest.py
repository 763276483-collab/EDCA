"""Check manifest equivalence and isolation. Optional timing: python -m tests.test_memory_manifest --bench"""

import json
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import memory_lineage, memory_manifest
from core.db import DesktopDB
from core.memory_manifest import fetch_manifest_rows


def host_sql(db):
    return (f"SELECT {db._MEMORY_COLS_NO_VEC} FROM memories WHERE deleted_at IS NULL "
            "AND status<>'deleted' AND memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories) "
            "AND space_id IN (SELECT space_id FROM spaces WHERE excluded=0) "
            "AND (kind<>'fused' OR (speaker='assistant' AND source_agent='edca_fusion')) "
            "ORDER BY recorded_at DESC, memory_id")


def local_sql(db):
    return (f"SELECT {db._MEMORY_COLS_NO_VEC}, EXISTS(SELECT 1 FROM memory_mirror_origins o "
            "WHERE o.memory_id=memories.memory_id) AS mirrored FROM memories WHERE deleted_at IS NULL")


def reference(db, sql, params=(), *, local=False):
    """Independent direct read with the original conversion and no cache."""
    result = []
    for row in db.conn.execute(sql, params).fetchall():
        item = {"memory_id": str(row["memory_id"]), "pinned": bool(row["pinned"]),
                "updated_at": str(row["recorded_at"] or ""), "revision": memory_lineage.mirror_revision(row)}
        if local:
            item.update(updated_at=str(row["recorded_at"] or row["effective_at"] or ""),
                        mirrored=bool(row["mirrored"]), status=str(row["status"] or "active"),
                        summary=str(row["summary"] or ""))
        else:
            item.update(space_id=str(row["space_id"]))
        result.append(item)
    return result


def add(db, label="sample", space="personal", **kw):
    return db.create_memory(space, "summary-" + label, "quote-" + label,
                            keywords=["tag-" + label], recorded_at="2026-01-02T11:00:00+08:00", **kw)["memory_id"]


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)

    def test_filters_order_and_ownership_match_direct_sql(self):
        db = self.db
        db.create_space("Project", space_id="project")
        first = add(db, "first")
        second = add(db, "second", space="project", pinned=True, source_agent="unit")
        add(db, "third", supersedes_id=first)
        add(db, "old-overlay", source_agent="edca_fusion", kind="fused")
        full = reference(db, host_sql(db))
        self.assertEqual(db.list_memory_manifest_filtered(include_superseded=True), full)
        self.assertEqual([r["memory_id"] for r in db.list_memory_manifest_filtered(
            space_id="project", tab="pinned", source_agent="unit")], [second])
        self.assertNotIn(first, {r["memory_id"] for r in db.list_memory_manifest_filtered()})
        sql = (f"SELECT {db._MEMORY_COLS_NO_VEC} FROM memories WHERE (space_id=? OR pinned=?) "
               "AND status<>? ORDER BY pinned DESC, memory_id LIMIT ? OFFSET ?;")
        for params in (("personal", 1, "superseded", 2, 1), ("project", 0, "deleted", 1, 0)):
            self.assertEqual(fetch_manifest_rows(db, sql, params), reference(db, sql, params))
        db.set_space_excluded("project", True)
        expected = reference(db, local_sql(db), local=True)
        self.assertEqual(db.list_local_memory_manifest(), {r["memory_id"]: r for r in expected})
        self.assertNotIn(second, {r["memory_id"] for r in db.list_memory_manifest_filtered()})
        db.set_space_excluded("project", False)
        self.assertEqual(db.list_memory_manifest_filtered(include_superseded=True), full)

    def test_only_changed_ids_are_rehashed_and_raw_text_is_never_cached(self):
        db = self.db
        first = add(db, "secret-fixture-a")
        other = add(db, "secret-fixture-b")
        with patch.object(memory_lineage, "mirror_revision", wraps=memory_lineage.mirror_revision) as digest:
            original = db.list_local_memory_manifest()
            self.assertEqual(digest.call_count, 2)
            original[first].update(revision="fake", summary="return-value-tamper")
            db.list_memory_manifest_filtered(tab="pinned")
            fresh = db.list_local_memory_manifest()
            self.assertEqual(digest.call_count, 2)
            self.assertEqual(fresh[first]["summary"], "summary-secret-fixture-a")
            self.assertNotEqual(fresh[first]["revision"], "fake")
            db.update_memory_metadata(first, summary="changed", confidence=0.25)
            # An intervening query that excludes the dirty ID must still
            # invalidate its old digest for the next broader request.
            db.list_memory_manifest_filtered(tab="pinned")
            self.assertEqual(digest.call_count, 2)
            after = db.list_local_memory_manifest()
            self.assertEqual(digest.call_count, 3)
            self.assertNotEqual(after[first]["revision"], fresh[first]["revision"])
            self.assertEqual(after[other], fresh[other])
        self.assertNotIn("secret-fixture", repr(db._manifest_cache))
        self.assertNotIn("changed", repr(db._manifest_cache))

    def test_session_exclusion_revokes_warm_host_rows_without_hiding_cleanup_ids(self):
        db = self.db
        db.upsert_connection("unit", "codex", "Unit", "1", "connected", True, ["personal"])
        msg, _, _ = db.insert_message_idempotent("unit", "codex", "session", "personal", "turn", "user", "test")
        mid = add(db, source_message_id=msg["message_id"], session_id="session")
        self.assertEqual(db.list_memory_manifest_filtered()[0]["memory_id"], mid)
        for excluded in (True, False, True):
            db.set_session_excluded("session", excluded, connection_id="unit", space_id="personal")
            self.assertIn(mid, db.list_local_memory_manifest())
            host = db.list_memory_manifest_filtered(include_superseded=True)
            self.assertEqual([r["memory_id"] for r in host], [] if excluded else [mid])

    def test_open_transaction_never_publishes_and_rollback_forces_recheck(self):
        db = self.db
        mid = add(db)
        initial = db.list_local_memory_manifest()
        db.conn.execute("UPDATE memories SET summary='uncommitted' WHERE memory_id=?", (mid,))
        with self.assertRaisesRegex(RuntimeError, "manifest_uncommitted"):
            db.list_memory_manifest_filtered()
        self.assertTrue(db.conn.in_transaction)
        db.conn.rollback()
        with patch.object(memory_lineage, "mirror_revision", wraps=memory_lineage.mirror_revision) as digest:
            self.assertEqual(db.list_local_memory_manifest(), initial)
            self.assertEqual(digest.call_count, 1)
        generation = db._memory_generation
        with db.conn:
            db.conn.execute("UPDATE memories SET summary='raw-write' WHERE memory_id=?", (mid,))
            db.conn.execute("INSERT INTO memory_mirror_origins VALUES(?)", (mid,))
        updated = db.list_local_memory_manifest()
        self.assertEqual(updated[mid]["summary"], "raw-write")
        self.assertTrue(updated[mid]["mirrored"])
        self.assertNotEqual(initial[mid]["revision"], updated[mid]["revision"])
        self.assertGreater(db._memory_generation, generation)
        self.assertEqual(db._expected_total_changes, db.conn.total_changes)

    def test_log_rollover_and_bounded_cache_do_not_lose_rows(self):
        db = self.db
        ids = [add(db, str(i)) for i in range(5)]
        db.list_memory_manifest_filtered()
        for i in range(65):
            db.confirm_or_pin_memory(ids[0], pinned=i % 2 == 0)
        with patch.object(memory_lineage, "mirror_revision", wraps=memory_lineage.mirror_revision) as digest:
            db.list_memory_manifest_filtered()
            self.assertEqual(digest.call_count, len(ids))
        with patch.object(memory_manifest, "_MAX_IDS", 2):
            db.mark_memories_dirty()
            direct = reference(db, host_sql(db))
            for _ in range(3):
                self.assertEqual(db.list_memory_manifest_filtered(), direct)
                cache = db._manifest_cache
                self.assertTrue(cache is None or len(cache.revisions) <= 2)

    def test_external_wal_commit_replaces_revision_and_respects_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mirror.sqlite3"
            db = DesktopDB(path)
            other = sqlite3.connect(str(path))
            try:
                mid = add(db)
                before = db.list_local_memory_manifest()
                other.execute("UPDATE memories SET summary='external' WHERE memory_id=?", (mid,))
                self.assertEqual(db.list_local_memory_manifest(), before)
                other.commit()
                after = db.list_local_memory_manifest()
                self.assertEqual(after[mid]["summary"], "external")
                self.assertNotEqual(before[mid]["revision"], after[mid]["revision"])
                other.execute("UPDATE memories SET summary='discard'")
                other.rollback()
                with patch.object(db, "open_committed_readonly_view", side_effect=sqlite3.OperationalError("busy")):
                    self.assertEqual(db.list_local_memory_manifest(), after)
            finally:
                other.close()
                db.close()

    def test_readonly_view_cannot_bypass_connection_specific_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            db = DesktopDB(Path(folder) / "scope.sqlite3")
            try:
                add(db)
                self.assertEqual(len(db.list_memory_manifest_filtered()), 1)
                db.conn.create_function("visible_to_this_session", 1, lambda _: 0)
                sql = host_sql(db).replace("WHERE deleted_at", "WHERE visible_to_this_session(memory_id) AND deleted_at")
                self.assertEqual(fetch_manifest_rows(db, sql, ()), [])
                db.conn.execute("CREATE TEMP VIEW edca_withheld_memories AS SELECT memory_id FROM memories")
                self.assertEqual(reference(db, host_sql(db)), [])
                self.assertEqual(db.list_memory_manifest_filtered(), [])
                db.conn.execute("DROP VIEW temp.edca_withheld_memories")
                self.assertEqual(len(db.list_memory_manifest_filtered()), 1)
            finally:
                db.close()

    def test_exclusion_while_hashing_cannot_publish_a_stale_snapshot(self):
        db = self.db
        add(db)
        hashing = threading.Event()
        finished = threading.Event()
        original = memory_lineage.mirror_revision

        def writer():
            if hashing.wait(3):
                db.set_space_excluded("personal", True)
                finished.set()

        def digest(row):
            hashing.set()
            self.assertTrue(finished.wait(3), "hashing held the database lock")
            return original(row)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            with patch.object(memory_lineage, "mirror_revision", side_effect=digest):
                self.assertEqual(db.list_memory_manifest_filtered(), [])
        finally:
            thread.join(4)
        self.assertFalse(thread.is_alive())

    def test_continuously_changing_read_fails_instead_of_returning_an_empty_list(self):
        db = self.db
        mid = add(db)
        original = memory_lineage.mirror_revision

        def digest(row):
            db.confirm_or_pin_memory(mid, pinned=not row["pinned"])
            return original(row)

        with patch.object(memory_lineage, "mirror_revision", side_effect=digest):
            with self.assertRaisesRegex(RuntimeError, "manifest_changed"):
                db.list_memory_manifest_filtered()
        self.assertEqual(db.list_memory_manifest_filtered(), reference(db, host_sql(db)))


def _seed(db, count):
    """Two spaces, repeated timestamps and distinct short summaries."""
    db.create_space("Synthetic project", space_id="project")
    template = add(db, "seed")
    columns = [r[1] for r in db.conn.execute("PRAGMA table_info(memories)")]
    custom = {"memory_id": "'mem_'||n", "space_id": "CASE n%4 WHEN 0 THEN 'project' ELSE 'personal' END",
              "summary": "'synthetic-summary-'||n", "verbatim_quote": "'synthetic-quote-'||n",
              "pinned": "(n%17=0)"}
    values = ",".join(custom.get(name, "t." + name) for name in columns)
    with db.conn:
        db.conn.execute(
            "WITH RECURSIVE idx(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM idx WHERE n<?) "
            f"INSERT INTO memories({','.join(columns)}) SELECT {values} "
            "FROM memories t CROSS JOIN idx WHERE t.memory_id=?", (count, template))
        db.conn.execute("DELETE FROM memories WHERE memory_id=?", (template,))
        db.conn.execute("INSERT INTO memory_mirror_origins SELECT memory_id FROM memories WHERE pinned")
    db.mark_memories_dirty()


def benchmark():
    """Direct read vs fresh projection, with exact ordered equality on each run."""
    def measure(fn):
        start = time.perf_counter()
        result = fn()
        return round((time.perf_counter() - start) * 1000, 2), result

    for size in (5_000, 50_000):
        db = DesktopDB(":memory:")
        try:
            _seed(db, size)
            for local in (False, True):
                db.mark_memories_dirty()
                sql = local_sql(db) if local else host_sql(db)
                direct = lambda: reference(db, sql, local=local)
                optimized = lambda: fetch_manifest_rows(db, sql, (), local=local)
                baseline_ms, expected = measure(direct)
                cold_ms, cold = measure(optimized)
                assert cold == expected and len(cold) == size
                del cold
                stats = {"rows": size, "local": local, "cold_ms": cold_ms,
                         "direct_ms": [baseline_ms], "correct_rows": size}
                for changed, runs in ((0, 5), (1, 3), (8, 3)):
                    elapsed = []
                    for run in range(runs):
                        for i in range(1, changed + 1):
                            db.update_memory_metadata("mem_" + str(i), summary=f"edited-{local}-{changed}-{run}-{i}")
                        duration, result = measure(optimized)
                        if changed:
                            reference_ms, expected = measure(direct)
                            stats["direct_ms"].append(reference_ms)
                        assert result == expected and len(result) == size
                        stats["correct_rows"] += size
                        elapsed.append(duration)
                    stats[f"changed_{changed}_ms"] = elapsed
                    stats[f"changed_{changed}_median_ms"] = statistics.median(elapsed)
                stats["direct_median_ms"] = statistics.median(stats["direct_ms"])
                print(json.dumps(stats, sort_keys=True), flush=True)
        finally:
            db.close()


if __name__ == "__main__":
    if "--bench" in sys.argv:
        benchmark()
    else:
        unittest.main()
