"""Offline memory graph regressions, independent of the daemon lifecycle."""
from collections import Counter
from contextlib import closing
from itertools import combinations
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.db import DesktopDB


def reference(rows):
    """Exhaustive original ranking on small fixtures, using stable tag order."""
    tags = [set(row["keywords"]) for row in rows]
    postings = {}
    for i, ts in enumerate(tags):
        for tag in sorted(ts):
            postings.setdefault(tag, []).append(i)
    pairs = {}
    for indices in postings.values():
        for i, j in combinations(indices, 2):
            pairs[i, j] = sorted(tags[i] & tags[j])
    degree = Counter()
    edges = []
    for (i, j), shared in sorted(pairs.items(), key=lambda p: -min(5, len(p[1]))):
        a, b = rows[i], rows[j]
        if max(degree[i], degree[j]) >= 3:
            continue
        if any(src["memory_id"] in dst.get("fusion", {}).get("source_ids", [])
               for src, dst in ((a, b), (b, a))):
            continue
        degree[i] += 1
        degree[j] += 1
        cross = len(shared) >= 2 and a["source_agent"] != b["source_agent"]
        edges.append((a["memory_id"], b["memory_id"], "cross_agent" if cross else "semantic",
                      round(min(0.95, 0.36 + len(shared) * 0.22), 3), shared[:5]))
    groups, used = [], set()
    for i, row in enumerate(rows):
        if i in used or row.get("fusion"):
            continue
        others = [j for j in range(i + 1, len(rows))
                  if j not in used and not rows[j].get("fusion")
                  and rows[j]["space_id"] == row["space_id"] and len(tags[i] & tags[j]) >= 2][:3]
        if others:
            group = [i] + others
            used.update(group)
            terms = set().union(*(tags[i] & tags[j] for j in others))
            groups.append(([rows[j]["memory_id"] for j in group], sorted(terms)[:5]))
    return edges[:360], groups[:6]


class MemoryGraphTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = DesktopDB(Path(tmp.name) / "graph.db")
        self.addCleanup(self.db.close)
        self.app = SimpleNamespace(active_db=self.db, _graph_cache={}, _graph_cache_lock=threading.Lock())

    def graph(self, space="all", query=""):
        return EDCACoreApp._build_memory_graph(self.app, space, query)

    def test_rank_degree_fusion_and_suggestions_match_exhaustive_graph(self):
        for seed in range(5):
            rng = random.Random(seed)
            vocab = [f"topic_{j}" for j in range(12)]
            rows = [dict(memory_id=f"m{i}", summary=f"item{i}", verbatim_quote="",
                         source_agent=str(i % 3), space_id=str(i % 2),
                         keywords=rng.sample(vocab, rng.randrange(9))) for i in range(47)]
            rows[2]["fusion"] = {"source_ids": ["m0", "m5", "missing"]}
            rows[0]["keywords"] = rows[2]["keywords"] = rows[5]["keywords"] = vocab[:7]
            edges, groups = reference(rows)
            with patch.object(self.db, "list_memories", return_value=rows) as fetch:
                self.app._graph_cache.clear()
                graph = self.graph()
                fetch.assert_called_once_with(space_id="all", include_superseded=False, include_vectors=False)
            self.assertEqual(graph["stats"]["fusion_edge_count"], 2)
            self.assertEqual(graph["stats"]["fused_count"], 1)
            self.assertEqual([(e["source"], e["target"], e["kind"], e["weight"], e["shared_terms"])
                              for e in graph["edges"] if e["kind"] != "fusion"], edges)
            self.assertEqual([(g["memory_ids"], g["shared_terms"]) for g in graph["suggestions"]], groups)

    def test_common_tags_hit_limits_without_materializing_all_pairs(self):
        rows = [dict(memory_id=str(i), summary="", verbatim_quote="", space_id="personal",
                     keywords=["project", "a", "123", "project"], entities=["roadmap", "project"])
                for i in range(1_000)]
        with patch.object(self.db, "list_memories", return_value=rows):
            graph = self.graph()
        self.assertEqual(len(graph["nodes"]), 1000)
        self.assertEqual(len(graph["edges"]), 360)
        self.assertEqual(len(graph["suggestions"]), 6)
        self.assertEqual(graph["edges"][0]["shared_terms"], ["project", "roadmap"])
        degree = Counter(v for e in graph["edges"] for v in (e["source"], e["target"]))
        self.assertEqual(max(degree.values()), 3)
        self.assertEqual(graph["suggestions"][0]["memory_ids"], ["0", "1", "2", "3"])

    def test_visibility_queries_and_cache_invalidation(self):
        self.db.create_space("Extra", space_id="extra")
        old = self.db.create_memory("personal", "old", "quote")
        item = self.db.create_memory("personal", "new", "quote", keywords=["roadmap"],
                                     supersedes_id=old["memory_id"], vector=[0.5])
        self.db.create_memory("extra", "another", "different")
        graph = self.graph()
        self.assertEqual(len(graph["nodes"]), 2)
        self.assertEqual([n["memory_id"] for n in self.graph("personal")["nodes"]], [item["memory_id"]])
        self.assertTrue(all("_vector" not in node for node in graph["nodes"]))
        self.assertIs(self.graph()["nodes"], graph["nodes"])
        query = self.graph(query=" RoadMap ")
        self.assertEqual(max(n["match_score"] for n in query["nodes"]), 0.92)
        self.assertEqual(sum(n["match_score"] for n in graph["nodes"]), 0)
        self.assertEqual(set(query), {"nodes", "edges", "suggestions", "spaces", "stats"})
        self.assertEqual(set(self.graph()), set(query))
        self.db.create_memory("extra", "third", "new text")
        self.assertEqual(len(self.graph()["nodes"]), 3)
        self.db.delete_memory(item["memory_id"])
        self.assertEqual(self.graph("personal")["nodes"], [])
        self.assertEqual(len(self.graph()["nodes"]), 2)

    def test_uncommitted_data_and_external_writes_never_poison_cache(self):
        self.db.create_memory("personal", "first", "quote")
        self.assertEqual(self.graph()["nodes"][0]["summary"], "first")
        with closing(sqlite3.connect(self.db.db_path)) as other:
            other.execute("UPDATE memories SET summary='second'")
            other.commit()
        self.assertEqual(self.graph()["nodes"][0]["summary"], "second")
        self.db.conn.execute("UPDATE memories SET summary='pending'")
        self.assertEqual(self.graph()["nodes"][0]["summary"], "pending")
        self.db.conn.rollback()
        self.assertEqual(self.graph()["nodes"][0]["summary"], "second")

    def test_cache_evicts_least_recent_graph_and_respects_size_budget(self):
        self.db.create_memory("personal", "first", "quote")
        self.graph("personal")
        for i in range(7):
            self.graph(str(i))
        self.graph("personal")
        self.graph("new")
        cache = self.app._graph_cache
        self.assertEqual(len(cache), 8)
        spaces = [space for db, space in cache]
        self.assertIn("personal", spaces)
        self.assertNotIn("0", spaces)
        # Simulate a full budget without allocating tens of thousands of records.
        cache.clear()
        self.graph("personal")
        next(iter(cache.values()))[1]["_cache_weight"] = 60_000
        self.graph()
        self.assertEqual([key[1] for key in cache], ["all"])


if __name__ == "__main__":
    unittest.main()
