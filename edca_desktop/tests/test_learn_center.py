from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest

from learn.config import LearnConfig
from learn.service import ExperienceLearningService
from learn.summary_agents import invoke
from test_learn_reading import Repo


class CenterTests(unittest.TestCase):
    def test_consent(self):
        for p in ["codex","antigravity","workbuddy"]:
            with self.assertRaises(ValueError):
                LearnConfig.from_dict({"summary_provider":p})
            cfg=LearnConfig.from_dict({"summary_provider":p,"summary_cloud_consent":True})
            self.assertEqual(cfg.summary_provider,p)
        with self.assertRaises(ValueError):
            LearnConfig.from_dict({"summary_provider":"local","summary_model":"a","summary_backup":"codex"})

    @patch("learn.summary_agents.command", side_effect=lambda p:[p])
    @patch("learn.summary_agents.subprocess.run")
    def test_agents(self, run, command):
        def respond(argv, **kw):
            self.assertFalse(kw.get("shell"))
            self.assertNotIn("--dangerously-skip-permissions",argv)
            self.assertEqual(list(Path(kw["cwd"]).iterdir()),[])
            if argv[0]=="codex":
                self.assertIn("read-only",argv)
                self.assertIn("--ephemeral",argv)
                Path(argv[argv.index("-o")+1]).write_text("ok")
            if argv[0]=="workbuddy":
                self.assertIn("--strict-mcp-config",argv)
                self.assertEqual(argv[argv.index("--tools")+1],"")
            if argv[0]=="antigravity":
                self.assertIn("--sandbox",argv)
                self.assertIn("--effort",argv)
            return SimpleNamespace(returncode=0,stdout=b"ok")
        run.side_effect=respond
        for p in ("codex","antigravity","workbuddy"):
            self.assertEqual(invoke(p,"demo@high" if p!="workbuddy" else "auto","sample"),"ok")

    @patch("learn.reading.summarize")
    def test_shared_limit(self, model):
        for cap in (1,2):
            model.reset_mock()
            with tempfile.TemporaryDirectory() as tmp:
                s=ExperienceLearningService(tmp,github_transport=Repo())
                try:
                    s.update_config(dict(enabled=True, summary_provider="codex",summary_backup="workbuddy",
                       summary_cloud_consent=True,max_deep_read_per_day=cap))
                    model.side_effect=[RuntimeError("quota"),dict(path="README.md",quote="Use a local index",mechanism="index",scope="lookup",limit="space",suggestion="measure")]
                    rec=s.run_daily_discovery()["readings"][0]
                    self.assertEqual(bool(rec.get("done")),cap==2)
                    self.assertEqual(model.call_count,cap)
                    if cap==2:
                        self.assertEqual(model.call_args.args[0].summary_provider,"workbuddy")
                    self.assertEqual(len(s.reader.history("summary_call")),cap)
                finally:
                    s.close()
