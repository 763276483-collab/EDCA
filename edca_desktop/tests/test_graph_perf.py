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
        if a['space_id'] != b['space_id'] or max(degree[i], degree[j]) >= 3:
            continue
        if any(src["memory_id"] in dst.get("fusion", {}).get("source_ids", [])
               for src, dst in ((a, b), (b, a))):
            continue
        degree[i] += 1
        degree[j] += 1
        cross = len(shared) >= 2 and a["source_agent"] != b["source_agent"]
        edges.append((a["memory_id"], b["memory_id"], "cross_agent" if cross else "semantic",
                      round(min(0.95, 0.36 + len(shared) * 0.22), 3), shared[:5]))
    return edges[:360]


class MemoryGraphTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = DesktopDB(Path(tmp.name) / "graph.db")
        self.addCleanup(self.db.close)
        self.app = SimpleNamespace(active_db=self.db, _graph_cache={}, _graph_cache_lock=threading.Lock())

    def graph(self, space="all", query=""):
        return EDCACoreApp._build_memory_graph(self.app, space, query)

    def test_rank_degree_and_fusion_match_exhaustive_same_space_graph(self):
        for sid in ("0", "1"):
            self.db.create_space("space" + sid, space_id=sid)
        for seed in range(5):
            rng = random.Random(seed)
            vocab = [f"topic_{j}" for j in range(12)]
            rows = [dict(memory_id=f"m{i}", summary=f"item{i}", verbatim_quote="",
                         source_agent=str(i % 3), space_id=str(i % 2),
                         keywords=rng.sample(vocab, rng.randrange(9))) for i in range(47)]
            rows[2]["fusion"] = {"source_ids": ["m0", "m5", "missing"]}
            rows[0]["keywords"] = rows[2]["keywords"] = rows[5]["keywords"] = vocab[:7]
            edges = reference(rows)
            with patch.object(self.db, "list_memories", return_value=rows) as fetch:
                self.app._graph_cache.clear()
                graph = self.graph()
                fetch.assert_called_once_with(space_id="all", include_superseded=False, include_vectors=False)
            self.assertEqual(graph["stats"]["fusion_edge_count"], 1)  # m5 is in another space
            self.assertEqual(graph["stats"]["fused_count"], 1)
            self.assertEqual([(e["source"], e["target"], e["kind"], e["weight"], e["shared_terms"])
                              for e in graph["edges"] if e["kind"] != "fusion"], edges)
            self.assertEqual(graph["suggestions"], [])  # shared labels without evidence are insufficient
            self.assertTrue(all(int(e["source"][1:]) % 2 == int(e["target"][1:]) % 2 for e in graph["edges"]))

    def test_common_tags_hit_limits_without_materializing_all_pairs(self):
        rows = [dict(memory_id=str(i), summary="", verbatim_quote="", space_id="personal",
                     keywords=["project", "a", "123", "project"], entities=["roadmap", "project"])
                for i in range(1_000)]
        with patch.object(self.db, "list_memories", return_value=rows):
            graph = self.graph()
        self.assertEqual(len(graph["nodes"]), 1000)
        self.assertEqual(len(graph["edges"]), 360)
        self.assertEqual(graph["suggestions"], [])
        self.assertEqual(graph["edges"][0]["shared_terms"], ["project", "roadmap"])
        degree = Counter(v for e in graph["edges"] for v in (e["source"], e["target"]))
        self.assertEqual(max(degree.values()), 3)

    def test_actionable_suggestions_use_whole_claims_and_spaces(self):
        self.db.create_space("extra", space_id="extra")
        for i in range(7):
            for _ in range(2):
                text = f"琥珀项目{i}的端口固定为 3000。"
                self.db.create_memory("personal", text, text, entities=[f"琥珀项目{i}"], category="项目约定",
                                      keywords=["项目设置", "端口"], confidence=1)
        other = "琥珀项目0的端口固定为 3000。"
        extra = self.db.create_memory("extra", other, other, entities=["琥珀项目0"], category="项目约定",
                                      keywords=["项目设置", "端口"], confidence=1)
        graph = self.graph()
        self.assertEqual(len(graph["suggestions"]), 6)
        mids = [m for g in graph["suggestions"] for m in g["memory_ids"]]
        self.assertEqual(len(set(mids)), 12)
        self.assertNotIn(extra["memory_id"], mids)
        self.assertTrue(all(g["assessment"]["state"]=="equivalent" for g in graph["suggestions"]))
        self.db.set_space_excluded("extra", True)
        self.assertNotIn(extra["memory_id"], [m["memory_id"] for m in self.graph()["nodes"]])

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

    def test_compact_search_follows_the_exact_cached_graph(self):
        self.db.create_space("Extra", space_id="extra")
        self.db.create_memory("extra", "another", "different")
        self.db.create_memory("personal", "a note", "the quote", keywords=["roadmap"])
        base = self.graph()
        revision = base["stats"]["revision"]
        def compact(q, space="all"):
            return EDCACoreApp._build_memory_graph(self.app, space, q, known=revision)
        for q in ("roadmap", "A note", "roadmap 2026", "absent", ""):
            expected = [dict(memory_id=n["memory_id"], match_score=n["match_score"], match_clues=n["match_clues"])
                        for n in self.graph(query=q)["nodes"] if n["match_score"]]
            self.assertEqual(compact(q), {"revision": revision, "matches": expected})
        self.assertEqual(compact("roadmap", "extra"), self.graph("extra", "roadmap"))
        self.assertTrue(all(not n["match_score"] for n in base["nodes"]))
        self.app._graph_cache.clear()
        self.assertIn("nodes", compact("roadmap"))
        self.db.delete_memory(base["nodes"][0]["memory_id"])
        self.assertEqual(len(compact("roadmap")["nodes"]), 1)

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
