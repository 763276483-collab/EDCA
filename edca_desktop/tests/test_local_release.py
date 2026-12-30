"""Local HTTP and cold-model invariants. No personal data, live audio or online models."""
import gzip
import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.daemon import run_daemon_server


class LocalReleaseTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, EDCA_MODEL_MODE="on_demand", EDCA_DISABLE_MODEL_AUTOLOAD="0",
                         EDCA_DISABLE_MIRROR_SYNC="1")
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch("core.daemon._discover_bundled_model", return_value="mock-model") as discover:
            self.srv, self.app, port = run_daemon_server(data_dir=tmp.name)
            self.addCleanup(self.app.close)
            self.addCleanup(self.srv.server_close)
            discover.assert_not_called()
        fake = patch("core.daemon._discover_bundled_model", return_value="mock-model")
        fake.start()
        self.addCleanup(fake.stop)
        self.loaded = []
        self.ready = threading.Event()
        def load(holder, name):
            def fake_load(directory):
                holder.status = "loading"
                self.loaded.append(name)
                self.ready.set()
            holder.load_async = fake_load
        load(self.app.bge_holder, "bge")
        load(self.app.uie_holder, "uie")
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(self.c.close)

    def request(self, path, method="GET", body=None, status=200, **extra):
        headers = {"X-EDCA-Token": self.app.master_secret, **extra}
        self.c.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = self.c.getresponse()
        raw = response.read()
        self.assertEqual(response.status, status, (path, raw[:120]))
        if response.getheader("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw)

    def test_idle_never_starts_models(self):
        h = self.request("/api/health")
        self.assertEqual(h["model_mode"], "on_demand")
        self.assertGreater(h["setup_ms"], 0)
        for path in ("/api/settings", "/api/memories", "/api/memories/graph"):
            self.request(path)
        self.assertFalse(self.loaded)

    def test_search_then_warmup_single_flight(self):
        self.request("/api/memories?q=release")
        self.assertTrue(self.ready.wait(2))
        self.assertEqual(self.loaded, ["bge"])
        self.request("/api/models/warmup", "POST", {})
        self.request("/api/models/warmup", "POST", {})
        self.assertEqual(self.loaded, ["bge", "uie"])

    def test_chat_service_preloads_only_search(self):
        self.app.service()
        self.assertTrue(self.ready.wait(2))
        self.assertEqual(self.loaded, ["bge"])

    def test_bulk_import_warms_both_models(self):
        result = self.request("/api/connections/history/import-all", "POST", {})
        self.assertEqual(result["connected_agents"], 0)
        self.assertEqual(self.loaded, ["bge", "uie"])

    def test_metadata_change_drops_only_stale_vector(self):
        db = self.app.main_db
        row = db.create_memory("personal", "before", "before", vector=[1., 0.], vector_model="mock")
        mid = row["memory_id"]
        self.assertTrue(db.update_memory_metadata(mid, keywords=["new-tag"])["has_vector"])
        self.request(f"/api/memories/{mid}/metadata", "PATCH", {"summary": "after"})
        self.assertTrue(self.ready.wait(2))
        self.assertEqual(self.loaded, ["bge"])
        self.assertFalse(db.get_memory(mid)["has_vector"])
        self.assertIsNone(db.get_memory(mid)["vector_model"])

    def test_cached_graph_bytes_invalidated_and_search_isolated(self):
        db = self.app.main_db
        for i in range(12):
            db.create_memory("personal", f"summary {i}", "sample for unit testing")
        path = "/api/memories/graph?space=all"
        compress = {"Accept-Encoding": "gzip"}
        a = self.request(path, **compress)
        self.assertTrue(any("_wire_gzip" in g for _, g in self.app._graph_cache.values()))
        with patch("core.daemon.gzip.compress", side_effect=AssertionError("not cached")):
            self.assertEqual(a, self.request(path, **compress))
        hits = self.request(path + "&q=summary", **compress)
        self.assertTrue(any(n["match_score"] for n in hits["nodes"]))
        self.assertEqual(a, self.request(path, **compress))
        self.assertEqual(a, self.request(path))
        mid = db.create_memory("personal", "extra", "extra")["memory_id"]
        self.assertEqual(13, len(self.request(path, **compress)["nodes"]))
        db.delete_memory(mid)
        self.assertEqual(12, len(self.request(path, **compress)["nodes"]))

    def test_search_with_known_revision_never_returns_stale_or_mixed_nodes(self):
        db = self.app.main_db
        mid = db.create_memory("personal", "before", "quote")["memory_id"]
        path = "/api/memories/graph?space=personal"
        rev = self.request(path)["stats"]["revision"]
        query = path + "&known=" + rev + "&q=bef"
        self.assertEqual(self.request(query), {"revision": rev, "matches": [
            {"memory_id": mid, "match_score": .92, "match_clues": ["bef"]}]})
        self.assertIn("nodes", self.request(path + "&q=bef"))
        db.delete_memory(mid)
        self.assertEqual(self.request(query)["nodes"], [])

    def test_local_request_guards(self):
        self.request("/api/health", status=403, Host="invalid.test")
        self.request("/api/settings", "PATCH", [], status=400)
        self.request("/api/settings", "PATCH", status=413, **{"Content-Length": "9000000"})
        self.assertTrue(self.request("/api/health")["ok"])

    def test_settings_toggle_is_persistent_and_explicit(self):
        self.request("/api/settings", "PATCH", {"preload_local_models": True})
        self.assertEqual(self.loaded, ["bge", "uie"])
        self.assertEqual(self.request("/api/health")["model_mode"], "preload")


if __name__ == "__main__":
    unittest.main()
