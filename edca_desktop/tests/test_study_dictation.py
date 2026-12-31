"""Local study dictation accepts PCM only and has no model-agent side effects."""
import base64
import unittest
import uuid
from unittest.mock import Mock, patch

import numpy as np

from core.study_chat import StudyChat
from core.study_dictation import MAX_PCM, mic_focus


class DictationTests(unittest.TestCase):
    def setUp(self):
        self.service = StudyChat(Mock())
        self.path = "/api/study/transcribe"

    def post(self, raw, **kwargs):
        body = {"pcm16": base64.b64encode(raw).decode()}
        return self.service.handle("POST", self.path, body, {}, **kwargs)

    def test_invalid_inputs(self):
        for raw in (b"", b"odd", bytes(MAX_PCM + 2)):
            self.assertGreaterEqual(self.post(raw)[0], 400)
        for invalid in (None, {"path": "one.wav"}, {"pcm16": "!!"}, {"pcm16": ["a"]}):
            self.assertEqual(400, self.service.handle("POST", self.path, invalid, {})[0])
        self.assertIsNone(self.service.dictation._decoder)

    def test_only_local_post(self):
        self.assertEqual(403, self.post(bytes(6000), peer="phone")[0])
        self.assertEqual(405, self.service.handle("GET", self.path, {}, {})[0])
        self.assertEqual(403, self.service.handle("POST", self.path, {}, {"x": ["test"]})[0])
        self.assertIsNone(self.service.dictation._decoder)

    def test_continuous_voice_drops_dictation_and_trailing_speech(self):
        from core.desktop_assistant.skydive_voice import SkydiveVoiceController
        controller = SkydiveVoiceController(transcriber=Mock())
        controller._continuous_enabled = True
        controller._mode = "continuous"
        key = str(uuid.uuid4())
        path = "/api/study/dictation"
        def focus(action, token=key, peer=None):
            return self.service.handle("POST", path, {"id":token, "action":action}, {}, peer=peer)[0]
        self.addCleanup(focus, "end")
        self.assertEqual(403, focus("start", peer="other"))
        self.assertEqual(200, focus("start"))
        self.assertEqual(409, focus("start", str(uuid.uuid4())))
        self.assertEqual(200, focus("renew"))
        speech = np.sin(np.arange(1600)*.12).astype(np.float32)
        controller.feed_audio_chunk(speech)
        self.assertFalse(controller._vad_has_speech)
        self.assertEqual(200, focus("end"))
        self.assertEqual(409, focus("renew"))
        controller.feed_audio_chunk(speech)
        self.assertFalse(controller._vad_has_speech)
        for _ in range(8):
            controller.feed_audio_chunk(np.zeros(1600))
        controller.feed_audio_chunk(speech)
        self.assertTrue(controller._vad_has_speech)
        self.assertTrue(controller.activity()["continuous_enabled"])

    def test_webview_disappearing_releases_focus(self):
        with patch("core.study_dictation.time.monotonic") as clock:
            clock.return_value = 40
            key = str(uuid.uuid4())
            self.addCleanup(mic_focus.handle, dict(action="end",id=key))
            self.assertEqual(200, mic_focus.handle(dict(action="start",id=key))[0])
            self.assertTrue(mic_focus.active())
            clock.return_value = 53
            self.assertFalse(mic_focus.active())

    def test_silence_does_not_load_model(self):
        self.assertEqual((200, {"text": ""}), self.post(bytes(MAX_PCM)))
        self.assertIsNone(self.service.dictation._decoder)

    @patch("core.desktop_assistant.skydive_voice.LocalParaformerTranscriber")
    def test_literal_transcript_only(self, decoder):
        samples = (np.sin(np.arange(16000) * .15) * np.linspace(200, 8000, 16000)).astype("<i2")
        recognizer = decoder.return_value
        recognizer.transcribe.return_value = ("  停止然后打开浏览器  ", "")
        for _ in range(2):
            self.assertEqual((200, {"text": "停止然后打开浏览器"}), self.post(samples.tobytes()))
        decoder.assert_called_once()
        np.testing.assert_allclose(recognizer.transcribe.call_args.args[0], samples / 32768.)
        self.assertFalse(self.service.turns)
        self.assertFalse(self.service.agents.mock_calls)
        recognizer.availability.return_value = {"available": False}
        recognizer.transcribe.return_value = ("", "diagnostic: private path")
        code, error = self.post(samples.tobytes())
        self.assertEqual(code, 503)
        self.assertNotIn("private path", str(error))
