"""Study agent adapters must work without a group, member, session or database."""
import io
import json
import subprocess
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from core.study_chat import StudyChat, Turn, _study_answer
from core.voice.agent_runner import _codex_turn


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
        self.assertIsNone(turn.call_args.args[2])
        self.assertTrue(callable(turn.call_args.kwargs["on_event"]))

    def test_silence_is_not_a_deadline_and_polling_is_not_activity(self):
        turn = Turn(started=10, last_event=11, phase="waiting")
        self.service.turns[(None, self.path.split("/")[-1])] = turn
        with patch("core.study_chat.time.monotonic", return_value=501):
            for _ in range(2):
                _, data = self.service.handle("GET", self.path, {}, {})
                self.assertEqual(data["state"], "running")
                self.assertEqual(data["progress"]["idleSeconds"], 490)
            self.service._progress(turn, {"type":"item.completed","item":{"type":"reasoning","text":"private"}})
            self.assertNotIn("private", str(turn.response()))
            self.service._progress(turn, {"type":"error","message":"Reconnecting... details"})
            self.assertEqual(turn.response()["progress"]["phase"], "retrying")
            self.assertNotIn("details", str(turn.response()))
            self.service._progress(turn, {"type":"item.updated","item":{"type":"agent_message","text":"a"*5000}})
            progress = turn.response()["progress"]
            self.assertEqual((progress["elapsedSeconds"], progress["idleSeconds"]), (491, 0))
            self.assertEqual(len(progress["preview"]), 4000)
            self.assertEqual(turn.text, "")

    def test_recovered_codex_stream_uses_only_completed_answer(self):
        messages = [
            {"type":"turn.started"},
            {"type":"error","message":"Reconnecting..."},
            {"type":"item.completed","item":{"type":"reasoning","text":"hidden"}},
            {"type":"item.updated","item":{"type":"agent_message","text":"draft"}},
            {"type":"item.completed","item":{"type":"agent_message","text":"answer"}},
            {"type":"turn.completed"},
        ]
        raw = "\n".join(map(json.dumps, messages)) + "\n"
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(raw.encode()), stderr=io.BytesIO())
        events = []
        out, _, rc = _codex_turn(proc, b"sample", None, on_event=events.append)
        self.assertEqual(rc, 0)
        self.assertEqual(events, messages)
        self.assertEqual(_study_answer(out.decode()), "answer")
        self.assertFalse(_study_answer("\n".join(map(json.dumps, messages[:4]))))
        self.assertFalse(_study_answer(raw + '{"type":"turn.failed"}'))

    @patch("core.study_chat.kill_process_tree")
    @patch("core.study_chat.subprocess.Popen")
    @patch("core.study_chat._codex_turn")
    def test_stop_during_wait_cannot_publish_late_reply(self, run, popen, kill):
        waiting, release, done = threading.Event(), threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            kwargs["on_event"]({"type":"item.updated","item":{"type":"agent_message","text":"partial"}})
            waiting.set()
            release.wait(3)
            return b'{"type":"item.completed","item":{"type":"agent_message","text":"late"}}', b"", 0
        run.side_effect = delayed
        popen.return_value.poll.return_value = None
        popen.return_value.wait.side_effect = lambda **kwargs: done.set()
        self.service.handle("POST", self.path, dict(agent="codex",prompt="q",purpose="study"), {})
        try:
            self.assertTrue(waiting.wait(2))
            _, res = self.service.handle("DELETE", self.path, {}, {})
            self.assertEqual(res["state"], "cancelled")
            self.assertNotIn("progress", res)
            kill.assert_called_once_with(popen.return_value.pid)
        finally:
            release.set()
        self.assertTrue(done.wait(2))
        self.assertEqual(self.service.handle("GET", self.path, {}, {})[1], res)

    @patch("core.study_chat.subprocess.Popen")
    @patch("core.study_chat._codex_turn")
    def test_automated_and_mobile_calls_keep_their_limits(self, run, popen):
        run.return_value = b'{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}', b"", 0
        for purpose, peer in [("summary",None), ("workflow",None), ("study","mobile")]:
            path = "/api/study/turns/" + str(uuid.uuid4())
            _, result = self.service.handle("POST", path, dict(agent="codex",prompt="q",purpose=purpose), {}, peer)
            self.assertNotIn("progress", result)
            for _ in range(100):
                _, result = self.service.handle("GET", path, {}, {}, peer)
                if result["state"] != "running":
                    break
                time.sleep(.01)
            self.assertEqual(result["text"], "ok")
            self.assertEqual(run.call_args.args[2], 120)

    def test_finite_deadline_still_applies_to_other_codex_callers(self):
        proc = Mock(stdin=io.BytesIO(), stderr=io.BytesIO())
        release = threading.Event()
        def blocked():
            release.wait(2)
            return iter(())
        proc.stdout = Mock()
        proc.stdout.__enter__ = Mock(side_effect=blocked)
        proc.stdout.__exit__ = Mock(return_value=False)
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                _codex_turn(proc, b"", .02)
        finally:
            release.set()

    def test_terminal_event_without_answer_does_not_wait_for_process_exit(self):
        for kind in ("turn.completed", "turn.failed"):
            stream = io.BytesIO((json.dumps({"type": kind}) + "\n").encode())
            proc = Mock(stdin=io.BytesIO(), stdout=stream, stderr=io.BytesIO())
            _, _, rc = _codex_turn(proc, b"", None)
            self.assertNotEqual(rc, 0)
            proc.wait.assert_not_called()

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
        self.assertIsNone(proc.communicate.call_args.kwargs["timeout"])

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
        self.assertIsNone(proc.communicate.call_args.kwargs["timeout"])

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
        turn = Turn()
        def check_cleanup(path, proc):
            import shutil
            self.assertEqual((turn.state, turn.text, turn.error), ("complete", "ready", ""))
            shutil.rmtree(path)
        with patch.object(self.service, "_invoke", return_value=("ready","")), patch("core.study_chat._cleanup", side_effect=check_cleanup):
            self.service._run(turn, "codex", "", "example")
