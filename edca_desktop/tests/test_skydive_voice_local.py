"""Offline Skydive regressions. No microphone, real input, desktop or cloud model."""

from __future__ import annotations

import queue
import sys
import threading
import types
import unittest
from unittest.mock import patch

import numpy as np

from core.desktop_assistant.skydive_voice import SkydiveVoiceController


def voiced(samples=8000):
    # A deterministic test signal with a speech-like envelope.
    t = np.arange(samples, dtype=np.float32) / 16000
    return (0.055 + 0.035 * np.sin(28 * t)) * np.sin(2 * np.pi * 190 * t)


class FakeASR:
    def __init__(self):
        self.pcm = []
        self.entered = threading.Event()
        self.resume = threading.Event()
        self.resume.set()
        self.result = ("输入蓝色风铃", "")

    def availability(self):
        return {"available": True}

    def ensure_loaded(self):
        return True, "ok"

    def transcribe(self, pcm):
        self.pcm.append(pcm.copy())
        result = self.result
        self.entered.set()
        if not self.resume.wait(3):
            raise RuntimeError("test did not release ASR")
        return result


class FakeStream:
    def __init__(self):
        self.reads = queue.Queue()
        self.frames = queue.Queue()
        self.closed = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed.set()

    def read(self, count):
        self.reads.put(count)
        data, overflow = self.frames.get(timeout=3)
        return data.reshape(-1, 1), overflow


class TestVoiceLocal(unittest.TestCase):
    def setUp(self):
        self.asr = FakeASR()
        self.finals, self.stops, self.states, self.previews = [], [], [], []
        self.done = queue.Queue()
        self.streams = queue.Queue()
        self.opened = []

        def open_stream(**kwargs):
            stream = FakeStream()
            self.opened.append(stream)
            self.streams.put(stream)
            return stream

        stub = types.SimpleNamespace(InputStream=open_stream)
        fake_sd = patch.dict(sys.modules, {"sounddevice": stub})
        fake_sd.start()
        self.addCleanup(fake_sd.stop)
        self.voice = SkydiveVoiceController(
            transcriber=self.asr, on_state=lambda *x: self.states.append(x),
            on_partial=self.previews.append, on_final=lambda *x: self.finals.append(x),
            on_stop_detected=lambda *x: self.stops.append(x),
        )
        self.addCleanup(self.voice.stop_stream)
        self.addCleanup(self.asr.resume.set)
        original = self.voice._decode_and_dispatch

        def tracked_decode(*args):
            try:
                original(*args)
            finally:
                self.done.put(True)

        self.voice._decode_and_dispatch = tracked_decode

    def send(self, pcm):
        self.voice.on_ptt_press()
        for i in range(0, len(pcm), 1600):
            self.voice.feed_audio_chunk(pcm[i:i + 1600])
        self.voice.on_ptt_release()

    def test_idle_never_opens_device_and_discards_prekey_and_late_audio(self):
        v = self.voice
        v.start_stream()
        v.feed_audio_chunk(voiced())
        self.assertFalse(self.opened)
        self.assertEqual(v.status()["mic_level"], 0)
        self.assertFalse(v._ptt_chunks or v._pre_roll)
        v.on_ptt_press()
        first = self.streams.get(timeout=2)
        self.assertEqual(first.reads.get(timeout=2), 320)
        v.on_ptt_press()  # OS repeat must not erase the beginning of an utterance.
        audio = voiced()
        for frame in audio.reshape(-1, 320):
            first.frames.put((frame, False))
            first.reads.get(timeout=2)
        v.on_ptt_release()
        v.on_ptt_release()
        v.on_ptt_press()  # old read is still blocked
        first.frames.put((voiced(320), False))
        second = self.streams.get(timeout=2)
        self.assertTrue(first.closed.is_set())
        second.reads.get(timeout=2)
        self.assertFalse(v._ptt_chunks)
        v.on_ptt_release()
        second.frames.put((voiced(320), False))
        self.assertTrue(second.closed.wait(2))
        self.assertFalse(v.status()["stream_active"])
        self.assertEqual(len(self.opened), 2)
        self.done.get(timeout=2)
        # If the fast second press won before decoding started, dropping the first is valid.
        for pcm in self.asr.pcm:
            np.testing.assert_array_equal(pcm, audio)
        self.assertLessEqual(len(self.finals), 1)

    def test_ptt_single_decode_and_stop_priority(self):
        with patch.object(self.voice, "start_stream"):
            self.voice.feed_audio_chunk(voiced())
            pcm = voiced()
            self.send(pcm)
            self.done.get(timeout=2)
            np.testing.assert_array_equal(self.asr.pcm[0], pcm)
            self.assertEqual(len(self.finals), 1)
            text, timing = self.finals[0]
            self.assertEqual(text, "输入蓝色风铃")
            self.assertTrue(self.voice.is_current(timing["generation"]))
            self.assertLessEqual(timing["released_at"], timing["asr_done_mono"])
            self.asr.result = ("停下", "")
            self.send(pcm)
            self.done.get(timeout=2)
            self.assertEqual(len(self.finals), 1)
            self.assertEqual(self.stops[0][0], "voice_stop")
            self.assertFalse(self.voice.is_current(timing["generation"]))

    def test_silence_dc_impulses_and_steady_noise_are_not_commands(self):
        silence = np.zeros(16000, np.float32)
        keyboard = silence.copy()
        keyboard[::1800] = 0.8
        fan = np.random.default_rng(5).normal(0, .026, 16000).astype(np.float32)
        with patch.object(self.voice, "start_stream"), patch.object(self.voice, "_submit_final") as submit:
            for sample in (silence, keyboard, silence + .1, fan, voiced(1600)):
                self.send(sample)
            self.voice.set_continuous(True)
            for sample in (silence, keyboard, silence + .1, fan, voiced(1600)):
                for frame in sample.reshape(-1, 1600):
                    self.voice.feed_audio_chunk(frame)
                self.voice.feed_audio_chunk(silence)
            submit.assert_not_called()
            self.assertFalse(self.stops or self.finals or self.asr.pcm)

    def test_cancel_close_and_new_press_discard_inflight_transcripts(self):
        v = self.voice
        with patch.object(v, "start_stream"):
            for barrier, result in [
                (v.cancel_pending, ("输入旧内容", "")),
                (v.stop_stream, ("停", "")),
                (v.on_ptt_press, ("", "decoder_failed")),
                (lambda: v.set_continuous(False), ("选第二个", "")),
            ]:
                with self.subTest(result=result):
                    self.asr.entered.clear()
                    self.asr.resume.clear()
                    self.asr.result = result
                    self.send(voiced())
                    self.assertTrue(self.asr.entered.wait(2))
                    barrier()
                    states = list(self.states)
                    self.asr.resume.set()
                    self.done.get(timeout=2)
                    self.assertFalse(self.finals or self.stops)
                    self.assertEqual(states, self.states)
                    v.cancel_pending()

    def test_new_press_replaces_pending_decode_without_losing_new_command(self):
        self.asr.resume.clear()
        with patch.object(self.voice, "start_stream"):
            self.send(voiced())
            self.assertTrue(self.asr.entered.wait(2))
            self.asr.result = ("输入新内容", "")
            self.send(voiced())
            self.asr.resume.set()
            self.done.get(timeout=2)
            self.done.get(timeout=2)
            self.assertEqual([x[0] for x in self.finals], ["输入新内容"])

    def test_hold_cancel_or_timeout_never_executes_truncated_audio(self):
        v = self.voice
        with patch.object(v, "start_stream"), patch.object(v, "_submit_final") as submit:
            v.on_ptt_press()
            v.feed_audio_chunk(voiced())
            v.cancel_pending()
            v.feed_audio_chunk(voiced())
            v.on_ptt_release()
            self.send(voiced(16000 * 15))
            self.assertEqual(v.status()["mode"], "idle")
            self.assertFalse(v._ptt_chunks)
            submit.assert_not_called()

    def test_continuous_cancel_discards_tail_and_accepts_next_phrase(self):
        with patch.object(self.voice, "start_stream"):
            self.voice.set_continuous(True)
            self.voice.feed_audio_chunk(voiced())
            self.voice.cancel_pending()
            self.voice.feed_audio_chunk(voiced())
            self.voice.feed_audio_chunk(np.zeros(12000))
            self.voice.feed_audio_chunk(voiced())
            self.voice.feed_audio_chunk(np.zeros(12000))
            self.done.get(timeout=2)
            self.assertEqual(len(self.finals), 1)
            self.assertEqual(len(self.asr.pcm), 1)
            self.assertEqual(len(self.asr.pcm[0]), 20000)

    def test_stale_continuous_stop_preview_does_not_abort_new_turn(self):
        v = self.voice
        self.asr.result = ("停", "")
        self.asr.resume.clear()
        with patch.object(v, "start_stream"):
            v.set_continuous(True)
            v.feed_audio_chunk(voiced())
            worker = threading.Thread(target=v._run_partial_preview,
                                      args=(voiced(), v._vad_started_mono, v._generation))
            worker.start()
            self.assertTrue(self.asr.entered.wait(2))
            v.cancel_pending()
            self.asr.resume.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertFalse(self.stops or self.previews)

    def test_device_overflow_drops_capture_and_shutdown_is_interruptible(self):
        v = self.voice
        v.on_ptt_press()
        stream = self.streams.get(timeout=2)
        stream.reads.get(timeout=2)
        v.feed_audio_chunk(voiced())
        stream.frames.put((voiced(320), True))
        self.assertTrue(stream.closed.wait(2))
        v.on_ptt_release()
        self.assertFalse(self.asr.pcm)
        self.assertFalse(v.status()["stream_active"])
        self.assertIn("中断", self.states[-1][1])


if __name__ == "__main__":
    unittest.main()
