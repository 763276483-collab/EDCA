"""Desktop study dictation. Decode in memory without invoking a voice assistant."""
from __future__ import annotations

import base64
import binascii
import re
import threading
import time


# One bounded chunk of mono 16 kHz signed 16-bit PCM. A dictation can span
# many chunks. No filenames, media containers or remote URLs are accepted.
MAX_PCM = 20 * 16000 * 2
MAX_BASE64 = 4 * ((MAX_PCM + 2) // 3)
MAX_BODY = MAX_BASE64 + 128


class _MicFocus:
    """Ignore ambient commands during explicit dictation, even across study windows.

    This never opens a device or changes a setting. Expiry restores normal
    handling if a webview vanishes without releasing its recording.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._owner = None
        self._until = 0.

    def active(self):
        with self._lock:
            return time.monotonic() < self._until

    def handle(self, body):
        key, action = body.get("id"), body.get("action")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f-]{36}", key):
            return 400, {"error": "录音编号无效。"}
        with self._lock:
            now = time.monotonic()
            if action == "end":
                if self._owner == key:
                    self._owner, self._until = None, 0.
            elif action in ("start", "renew"):
                if self._owner != key and self._until > now:
                    return 409, {"error": "已有语音输入正在进行，请先完成或取消。"}
                if action == "renew" and (self._owner != key or self._until <= now):
                    return 409, {"error": "语音输入已中断，请重新开始。"}
                self._owner, self._until = key, now + 12
            else:
                return 400, {"error": "录音操作无效。"}
        return 200, {"ok": True}


mic_focus = _MicFocus()


class StudyDictation:
    def __init__(self):
        self._decoder = None
        self._lock = threading.Lock()

    def transcribe(self, body):
        if not isinstance(body, dict) or set(body) != {"pcm16"} or not isinstance(body["pcm16"], str):
            return 400, {"error": "语音数据格式错误。"}
        if len(body["pcm16"]) > MAX_BASE64:
            return 413, {"error": "单段语音过长。"}
        try:
            raw = base64.b64decode(body["pcm16"], validate=True)
        except (ValueError, binascii.Error):
            return 400, {"error": "无法读取这段语音。"}
        if not raw or len(raw) % 2 or len(raw) > MAX_PCM:
            return 400, {"error": "这段语音不完整。"}
        try:
            import numpy as np
            from .desktop_assistant.skydive_voice import LocalParaformerTranscriber, _has_voice_activity
        except (ImportError, OSError):
            return 503, {"error": "本机语音识别组件不可用，请检查 EDCA 安装。"}
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if not _has_voice_activity(pcm, continuous=False):
            return 200, {"text": ""}
        # Do not tie up StudyChat.lock during model loading or decoding.
        if not self._lock.acquire(timeout=5):
            return 503, {"error": "本机语音识别正忙，请稍后再试。"}
        try:
            if self._decoder is None:
                self._decoder = LocalParaformerTranscriber()
            text, error = self._decoder.transcribe(pcm)
            if error:
                if not self._decoder.availability().get("available"):
                    return 503, {"error": "未找到本机语音模型，请检查 models/voice 目录。"}
                return 503, {"error": "本机语音识别失败，请检查语音组件后重试。"}
            return 200, {"text": text.strip()}
        finally:
            self._lock.release()
