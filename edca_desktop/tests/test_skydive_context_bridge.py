"""Synthetic Codex stdio responses only. No desktop, account, CLI or service."""
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_model import SkydiveCodexAppServerBridge, SkydiveModelClient, SkydiveModelConfig


def process():
    proc = Mock()
    proc.poll.return_value = None
    return proc


class ScreenBridge(SkydiveCodexAppServerBridge):
    def __init__(self):
        super().__init__()
        self._initialized = True
        self._proc = process()
        self.calls = []
        self.mode = "ok"
        self.started = threading.Event()
        self.paths = []
        self._interrupt_remote = Mock()

    def _build_argv(self):
        raise AssertionError("Never launch a real process in this suite")

    def _send_raw(self, msg, proc, owner=None):
        method, params, rid = msg["method"], msg["params"], msg["id"]
        self.calls.append(msg)
        if method == "thread/start":
            if self.mode == "revoke":
                self.forget_screen()
            self._handle_message(proc, {"id": rid, "result": {"thread": {"id": f"t{rid}"}, "model": "demo"}})
            return True
        assert method == "turn/start"
        for part in params["input"]:
            if part["type"] == "localImage":
                self.paths.append(Path(part["path"]))
                assert self.paths[-1].read_bytes() == b"fixture"
        self._handle_message(proc, {"id": rid, "result": {"turn": {"id": str(rid)}}})
        self.started.set()
        if self.mode == "wait":
            return True
        if self.mode == "forget":
            self.forget_screen()
        info = {"threadId": params["threadId"], "turnId": str(rid)}
        if self.mode == "tool":
            self._handle_message(proc, {"method": "item/started", "params": {
                **info, "item": {"type": "commandExecution"}}})
        self._handle_message(proc, {"method": "item/agentMessage/delta", "params": {**info, "delta": "ok"}})
        status = "failed" if self.mode == "failed" else "completed"
        self._handle_message(proc, {"method": "turn/completed", "params": {
            **info, "turn": {"id": str(rid), "status": status}}})
        return True


class ScreenBridgeTests(unittest.TestCase):
    def setUp(self):
        self.client = SkydiveModelClient(SkydiveModelConfig(provider="codex"), secret_store=Mock())
        self.b = self.client._codex_bridge = ScreenBridge()
        self.addCleanup(self.client.close)

    def ask(self, key="screen-only-key", reuse=True, system="reading"):
        return self.client.complete_prompt("question", system_prompt=system, screen_key=key,
                                           reuse_screen=reuse, image_png_bytes=b"fixture", timeout_sec=2)

    def test_reuse_keeps_original_png_and_never_sends_key(self):
        first = self.ask(reuse=False)
        self.assertTrue(first["used_vision"])
        self.assertFalse(first["reused_screen"])
        self.assertTrue(self.b.paths[0].is_file())
        second = self.ask()
        self.assertTrue(second["used_vision"] and second["reused_screen"])
        self.assertEqual(len(self.b.paths), 1)
        self.assertEqual([m["method"] for m in self.b.calls], ["thread/start", "turn/start", "turn/start"])
        thread, original, follow = [m["params"] for m in self.b.calls]
        self.assertEqual((thread["ephemeral"], thread["approvalPolicy"], thread["sandbox"]), (True, "never", "read-only"))
        self.assertEqual(original["threadId"], follow["threadId"])
        self.assertEqual(follow["input"], [{"type": "text", "text": "question"}])
        self.assertNotIn("screen-only-key", str((self.b.calls, first, second)))
        self.client.forget_screen()
        self.assertFalse(self.b.paths[0].exists())

    def test_isolated_unkeyed_chat_action_and_new_keys(self):
        self.ask()
        thread = self.b.calls[-1]["params"]["threadId"]
        for kwargs in ({}, {"image_png_bytes": b"fixture"}, {"output_schema": {}, "screen_key": "screen-only-key",
                                                              "image_png_bytes": b"fixture", "reuse_screen": True}):
            result = self.client.complete_prompt("other", **kwargs)
            self.assertFalse(result["reused_screen"])
            self.assertNotEqual(self.b.calls[-1]["params"]["threadId"], thread)
        self.assertFalse(self.ask(key="new")["reused_screen"])
        self.assertFalse(self.b.paths[0].exists())
        self.assertFalse(self.ask(key="new", system="another")["reused_screen"])
        self.assertFalse(self.ask(key="new", system="another", reuse=False)["reused_screen"])

    def test_bounded_lifetime_process_stop_configuration_and_disconnect(self):
        self.assertEqual([self.ask()["reused_screen"] for _ in range(5)], [False, True, True, True, False])
        self.assertFalse(self.b.paths[0].exists())
        self.b._proc = process()
        self.assertFalse(self.ask()["reused_screen"])
        self.client.interrupt_active_turn()
        self.assertFalse(self.b.paths[-1].exists())
        self.assertFalse(self.ask()["reused_screen"])
        self.client.set_config(SkydiveModelConfig(provider="codex", model="new"))
        self.assertFalse(self.b.paths[-1].exists())
        self.assertFalse(self.ask()["reused_screen"])
        with self.b._lock:
            self.b._disconnect_locked()
        self.assertFalse(self.b.paths[-1].exists())

    def test_no_retry_after_failed_reuse_and_no_cache_after_forget(self):
        self.ask()
        self.b.mode = "failed"
        result = self.ask()
        self.assertFalse(result["ok"])
        self.assertEqual(len(self.b.calls), 3)
        self.assertFalse(self.b.paths[-1].exists())
        self.b.mode = "forget"
        self.assertFalse(self.ask()["reused_screen"])
        self.assertFalse(self.b.paths[-1].exists())
        self.b.mode = "ok"
        self.assertFalse(self.ask()["reused_screen"])

    def test_forgetting_before_image_submission_cancels_the_upload(self):
        self.b.mode = "revoke"
        self.assertFalse(self.ask()["ok"])
        self.assertEqual([m["method"] for m in self.b.calls], ["thread/start"])
        self.assertEqual(self.b.paths, [])

    def test_expiry_does_not_slide_or_delete_a_new_owner(self):
        self.ask()
        original = self.b._screen
        self.assertEqual(original.timer.interval, 90)
        self.assertTrue(self.ask()["reused_screen"])
        self.assertEqual(original.expires, self.b._screen.expires)
        self.b._expire_screen(original)
        self.assertTrue(self.b.paths[-1].exists())
        self.b._screen.expires = 0
        self.assertFalse(self.ask()["reused_screen"])
        self.assertFalse(self.b.paths[-2].exists())
        self.b._expire_screen(self.b._screen)
        self.assertFalse(self.b.paths[-1].exists())
        self.assertIsNone(self.b._screen)

    def test_idle_file_is_removed_without_a_subsequent_call(self):
        with patch("core.desktop_assistant.skydive_model._SCREEN_TTL_SECONDS", 0.15):
            self.ask()
            timer = self.b._screen.timer
            timer.join(1)
            self.assertFalse(self.b.paths[-1].exists())
            self.assertIsNone(self.b._screen)

    def test_cancelled_reuse_releases_image_and_unblocks_next_turn(self):
        self.ask()
        self.b.mode = "wait"
        self.b.started.clear()
        result = {}
        worker = threading.Thread(target=lambda: result.update(self.ask()), daemon=True)
        worker.start()
        self.assertTrue(self.b.started.wait(1))
        self.assertTrue(self.b.paths[-1].exists())
        self.client.interrupt_active_turn()
        worker.join(1)
        self.assertTrue(result["interrupted"])
        self.assertFalse(self.b.paths[-1].exists())
        self.b.mode = "ok"
        self.assertFalse(self.ask()["reused_screen"])

    def test_tool_item_interrupts_first_and_followup_turn(self):
        for reuse in (False, True):
            if reuse:
                self.b.mode = "ok"
                self.ask(reuse=False)
            self.b.mode = "tool"
            self.assertFalse(self.ask(reuse=reuse)["ok"])
            self.assertFalse(self.b.paths[-1].exists())
        self.assertEqual(self.b._interrupt_remote.call_count, 2)

    def test_non_codex_provider_always_receives_fallback_image(self):
        self.client.set_config(SkydiveModelConfig(provider="openai_compatible"))
        with patch.object(self.client, "_call_openai_http", return_value={"ok": True}) as call:
            self.ask()
            self.assertEqual(call.call_args.kwargs["image_png_bytes"], b"fixture")
            self.assertNotIn("screen_key", call.call_args.kwargs)
            self.assertNotIn("reuse_screen", call.call_args.kwargs)
