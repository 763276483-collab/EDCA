import base64
import json
import tempfile
import unittest
from unittest.mock import patch
from learn.service import ExperienceLearningService
from learn.collector import HttpResponse
from learn.config import LearnConfig


class Repo:
    def get_json(self, path, params=None):
        repo = dict(id=123, full_name="example/agent-memory", license={"spdx_id":"MIT"}, stargazers_count=99)
        if path == "/search/repositories":
            body = {"items":[repo]}
        elif path.endswith("/commits"):
            body = [{"sha":"a"*40}]
        elif "/git/trees/" in path:
            body = dict(tree=[dict(path="README.md", type="blob", size=55, sha="b"*40)])
        elif "/git/blobs/" in path:
            body = dict(content=base64.b64encode(b"hello\nUse a local index for memory lookup.").decode())
        else:
            body = repo
        return HttpResponse(200, {}, body)


class ReadTests(unittest.TestCase):
    def test_consent(self):
        with self.assertRaises(ValueError):
            LearnConfig.from_dict(dict(summary_provider="minimax", summary_model="MiniMax-M3.1-Flash"))

    @patch("core.curation.local_model")
    def test_daily(self, model):
        with tempfile.TemporaryDirectory() as tmp:
            service = ExperienceLearningService(tmp, github_transport=Repo())
            try:
                service.update_config(dict(enabled=True, summary_provider="local", summary_model="one"))
                data = dict(path="README.md", quote="Use a local index", mechanism="index", scope="lookup",limit="space",suggestion="measure latency")
                model.return_value = {"result":json.dumps(data)}
                result = service.run_daily_discovery()
                self.assertTrue(result["readings"][0]["done"], result)
                self.assertEqual(model.call_args.args[1],"one")
                self.assertEqual(service.ledger.list_lessons()[0]["status"],"candidate")
                self.assertFalse(service.reader.run(Repo(),result["leaderboard"]))
                service.update_config(dict(summary_model="two"))
                data["quote"] = "invented quote here"
                model.return_value = {"result":json.dumps(data)}
                self.assertFalse(service.reader.run(Repo(),result["leaderboard"])[0].get("done"))
                self.assertEqual(model.call_args.args[1],"two")
                service.reader.run(Repo(),result["leaderboard"])
                self.assertFalse(service.reader.run(Repo(),result["leaderboard"]))
                self.assertEqual(model.call_count,3)
            finally:
                service.close()
