"""Offline Codex stdio tests. No CLI launch, model account or desktop access."""
import io
import threading
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_model import (
    SkydiveCodexAppServerBridge, SkydiveModelClient, SkydiveModelConfig,
)


class FakeBridge(SkydiveCodexAppServerBridge):
    def __init__(self, delay=False):
        super().__init__()
        self._proc = Mock()
        self._proc.poll.return_value = None
        self._initialized = True
        self.delay = delay
        self.sent = threading.Event()
        self.cancel_sent = threading.Event()
        self.started = []
        self.stopped = []

    def _send_raw(self, msg, proc, owner=None):
        if msg["method"] == "thread/start":
            self._handle_message(proc, {"id": msg["id"], "result": {"thread": {"id": "t"}}})
        if msg["method"] == "turn/start":
            self.started.append(msg["id"])
            if not self.delay:
                self.ack(msg["id"])
            self.sent.set()
        if msg["method"] == "turn/interrupt":
            self.stopped.append(msg["params"]["turnId"])
            self.cancel_sent.set()
        return True

    def ack(self, rid):
        self._handle_message(self._proc, {"id": rid, "result": {"turn": {"id": str(rid)}}})

    def delta(self, rid, text, proc=None):
        self._handle_message(proc or self._proc, {"method": "item/agentMessage/delta",
                             "params": {"threadId": "t", "turnId": str(rid), "delta": text}})

    def complete(self, rid, status="completed"):
        self._handle_message(self._proc, {"method": "turn/completed", "params": {
            "threadId": "t", "turn": {"id": str(rid), "status": status}}})


class BridgeTests(unittest.TestCase):
    def start(self, b):
        result, deltas = {}, []
        b.sent.clear()
        worker = threading.Thread(target=lambda: result.update(
            b.run_turn("test", on_delta=deltas.append, timeout_sec=2)), daemon=True)
        worker.start()
        self.assertTrue(b.sent.wait(1))
        return worker, result, deltas, b.started[-1]

    def test_cancellation_before_ack_does_not_interrupt_new_turn(self):
        b = FakeBridge(delay=True)
        first, result, deltas, old = self.start(b)
        self.assertFalse(b.run_turn("concurrent")["ok"])
        b.interrupt()
        first.join(1)
        self.assertTrue(result["interrupted"])
        b.delay = False
        second, current, received, new = self.start(b)
        b.ack(old)
        self.assertTrue(b.cancel_sent.wait(1))
        self.assertEqual(b.stopped, [str(old)])
        b.delta(old, "old")
        b.complete(old)
        b.delta(new, "wrong process", Mock())
        b.delta(new, "current")
        b.complete(new)
        b.delta(new, "late")
        second.join(1)
        self.assertEqual(current["text"], "current")
        self.assertEqual(deltas, [])
        self.assertEqual(received, ["current"])

    def test_disconnect_or_failure_never_accepts_partial_output(self):
        for mode in ["disconnect", "failed"]:
            b = FakeBridge()
            worker, result, _, rid = self.start(b)
            b.delta(rid, "partial")
            if mode == "disconnect":
                b._proc.stdout = io.BytesIO()
                b._read_loop(b._proc)
                self.assertFalse(b._initialized)
            else:
                b.complete(rid, "failed")
            worker.join(1)
            self.assertFalse(result["ok"])
            self.assertNotIn("text", result)

    def test_old_reader_eof_does_not_disconnect_new_process(self):
        b = FakeBridge()
        old = Mock(stdout=io.BytesIO())
        b._read_loop(old)
        self.assertTrue(b._initialized)

    def test_empty_malformed_and_failed_probes_clear_cached_models(self):
        b = FakeBridge()
        with patch.object(b, "_request") as request:
            request.return_value = {"result": {"data": [{"id": "local-test"}]}}
            self.assertTrue(b.probe_capabilities()["available"])
            for response in [None, {}, {"error": "disconnected"}, {"result": []},
                             {"result": {"data": []}}, {"result": {"data": [{"id": " "}]}}]:
                request.return_value = response
                info = b.probe_capabilities(force=True)
                self.assertFalse(info["available"])
                self.assertEqual(info["models"], [])
                self.assertIsNone(b._last_verified_caps)

    def test_no_cli_replay_on_transport_failure(self):
        client = SkydiveModelClient(SkydiveModelConfig.from_raw(provider="codex"), secret_store=Mock())
        with patch.object(client._codex_bridge, "run_turn", return_value={"ok": False, "error": "timeout"}), \
                patch.object(client, "_call_local_cli") as cli:
            self.assertFalse(client.complete_prompt("test")["ok"])
            cli.assert_not_called()


if __name__ == "__main__":
    unittest.main()
