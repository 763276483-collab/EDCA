"""Deterministic watchdog tests with synthetic streams, no native input or desktop."""
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_client import SkydiveExecutorClient


class IpcWatchTests(unittest.TestCase):
    def setUp(self):
        self.c = SkydiveExecutorClient(sim_mode=True, use_named_pipe=False)
        self.addCleanup(self.c.close)
        self.proc = self.install()

    def install(self):
        proc = Mock()
        proc.poll.return_value = None
        proc.stdout.readline.return_value = b'{"ok":true,"action_id":"","frame_id":10}\n'
        with self.c._lock:
            self.c._proc = proc
            self.c._running = True
        return proc

    def send(self, kind="ping"):
        return self.c.send_command("sim", {"type": kind})

    def block(self, proc):
        entered, stopped = threading.Event(), threading.Event()
        def read():
            entered.set()
            stopped.wait(3)
            return b""
        proc.stdout.readline.side_effect = read
        proc.terminate.side_effect = stopped.set
        self.addCleanup(stopped.set)
        return entered, stopped

    def test_reuse_deadline_cancellation_and_close(self):
        self.assertTrue(self.send()["ok"])
        worker = self.c._watch_thread
        for _ in range(40):
            self.assertTrue(self.send()["ok"])
            self.assertIs(worker, self.c._watch_thread)
        self.assertTrue(self.send("stop_all")["ok"])
        time.sleep(.58)
        self.proc.terminate.assert_not_called()
        self.c.close()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(self.c._watch_thread)
        replacement = self.install()
        self.assertTrue(self.send()["ok"])
        self.assertIsNot(worker, self.c._watch_thread)
        self.c._abort_stuck_process(self.proc)
        replacement.terminate.assert_not_called()

    def test_wakes_early_for_stuck_stop_after_longer_deadline(self):
        self.assertTrue(self.send()["ok"])
        _, stopped = self.block(self.proc)
        t = time.monotonic()
        result = self.send("stop_all")
        self.assertTrue(stopped.is_set())
        self.assertFalse(result["ok"])
        self.assertLess(time.monotonic() - t, 2)
        self.proc.terminate.assert_called_once()

    def test_stop_does_not_queue_behind_a_stuck_read(self):
        entered, _ = self.block(self.proc)
        worker = threading.Thread(target=self.send, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1))
        self.assertEqual(self.send("stop_all")["error_code"], "ipc_busy")
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.proc.terminate.assert_called_once()

    def test_old_reply_cannot_update_replacement_frame_or_deadline(self):
        previous = self.proc
        def swap():
            self.c.close()
            self.install()
            return b'{"ok":true,"action_id":"","frame_id":99}\n'
        previous.stdout.readline.side_effect = swap
        self.assertEqual(self.send()["error_code"], "executor_disconnected")
        self.assertEqual(self.c._frame_id, 0)
        self.assertTrue(self.send()["ok"])
        self.assertEqual(self.c._frame_id, 10)

    def test_missing_watchdog_never_sends_unprotected_command(self):
        with patch("threading.Thread.start", side_effect=RuntimeError("no thread")):
            self.assertEqual(self.send()["error_code"], "ipc_watch_unavailable")
            self.proc.stdin.write.assert_not_called()
        self.assertTrue(self.send()["ok"])
