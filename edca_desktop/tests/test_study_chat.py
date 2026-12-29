"""Study agent adapters must work without a group, member, session or database."""
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from core.study_chat import StudyChat


class StudyChatTests(unittest.TestCase):
    def setUp(self):
        self.agents = Mock(spec=["_resolve_agent_info_fast", "list_agent_models"])
        self.agents._resolve_agent_info_fast.return_value = {"installed": True, "path": __file__}
        self.service = StudyChat(self.agents)
        self.path = "/api/study/turns/" + str(uuid.uuid4())

    def tearDown(self):
        self.service.shutdown()

    def submit(self, agent):
        data = {"agent": agent, "model": "test-model", "prompt": "test\npassword=sample-value"}
        self.assertEqual(200, self.service.handle("POST", self.path, data, {})[0])
        for _ in range(150):
            _, response = self.service.handle("GET", self.path, {}, {})
            if response["state"] != "running":
                self.assertEqual(response["text"], "answer", response)
                return
            time.sleep(.02)
        self.fail("study request did not finish")

    def test_invalid_parameters(self):
        for agent, model in [("not-an-agent",""), ("codex","--flag"), ("dsh","abc\nxyz")]:
            code, _ = self.service.handle("POST", self.path, {"agent":agent,"prompt":"a","model":model},{})
            self.assertEqual(code,400)
        self.assertFalse(self.service.turns)

    @patch("core.study_chat.subprocess.Popen")
    @patch("core.study_chat._codex_turn")
    def test_codex(self, turn, popen):
        turn.return_value = (b'{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}', b'', 0)
        self.submit("codex")
        self.submit("codex")
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertIn("--ephemeral", argv)
        self.assertNotIn("resume", argv)
        self.assertIn("read-only", argv)
        self.assertNotIn(b"sample-value", turn.call_args.args[1])

    @patch("core.group_chat._resolve_agy_exe", return_value=__file__)
    @patch("core.study_chat.subprocess.Popen")
    def test_antigravity(self, popen, exe):
        proc = popen.return_value
        proc.returncode = 0
        proc.communicate.return_value = (b'{"event":"result","result":{"status":"success","response":"answer"}}', b'')
        self.submit("antigravity")
        argv = popen.call_args.args[0]
        self.assertIn("--sandbox", argv)
        self.assertNotIn("--conversation", argv)
        self.assertNotIn("--settings", argv)
        self.assertIn("test-model", argv)
        self.assertNotIn("sample-value", argv[-1])

    @patch("core.study_chat._create_dsh_headless_patch", return_value=None)
    @patch("core.study_chat.subprocess.Popen")
    def test_dsh(self, popen, make_patch):
        proc = popen.return_value
        proc.returncode = 0
        proc.communicate.return_value = (b'{"sessionId":"other","text":"answer"}', b'')
        self.submit("dsh")
        argv = popen.call_args.args[0]
        self.assertNotIn("--session-id", argv)
        self.assertIn("headless", argv)
        self.assertNotIn(b"sample-value", proc.communicate.call_args.kwargs["input"])

    def test_mobile_study_authorization_and_isolation(self):
        from core.link_gateway import Gateway
        from tempfile import TemporaryDirectory
        from pathlib import Path
        def dispatch(method, path, query, body, mobile_peer=None):
            return self.service.handle(method, path, body, query, peer=mobile_peer)
        with TemporaryDirectory() as root, patch.object(self.service, "_invoke", return_value=("sample", "")):
            gw = Gateway(Path(root), dispatch)
            gw.grants = {"a":["chat"], "b":["chat"], "c":["memory"]}
            request = dict(path=self.path, method="POST", body={"agent":"codex","prompt":"hello"})
            self.assertEqual(gw.route("c", request)[0], 403)
            self.assertEqual(gw.route("a", dict(request,body={"agent":"dsh","prompt":"test"}))[0], 400)
            self.assertEqual(gw.route("a", request)[0], 200)
            for _ in range(100):
                code, result = gw.route("a", dict(path=self.path, method="GET"))
                if result.get("state") != "running":
                    break
                time.sleep(.01)
            self.assertEqual(result.get("text"), "sample")
            for method in ["DELETE", "GET"]:
                self.assertEqual(gw.route("b",dict(path=self.path,method=method))[0],404)
                self.assertEqual(self.service.handle(method,self.path,{}, {})[0],404)

    def test_reply_published_before_cleanup(self):
        from core.study_chat import Turn
        turn = Turn()
        def check_cleanup(path, proc):
            import shutil
            self.assertEqual((turn.state, turn.text, turn.error), ("complete", "ready", ""))
            shutil.rmtree(path)
        with patch.object(self.service, "_invoke", return_value=("ready","")), patch("core.study_chat._cleanup", side_effect=check_cleanup):
            self.service._run(turn, "codex", "", "example")
