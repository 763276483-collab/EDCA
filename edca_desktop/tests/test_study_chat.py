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
