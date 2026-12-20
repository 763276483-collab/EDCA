"""MiniMax text streaming and serialized speech for the EDCA voice service."""
import json
import re
import threading
import time
from queue import Queue
from .system_state import is_session_locked
from .tts import sanitize_spoken_text


def read_answer(response, push):
    """Accept SSE and non-streaming fallback. Never forward reasoning fields."""
    if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
        raw = response.json()["choices"][0]["message"]["content"]
        return re.sub(r"<think>.*?(?:</think>|$)", "", raw, flags=re.S).strip()
    raw = ""
    emitted = False
    finished = False
    for line in response.iter_lines(chunk_size=1):
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            finished = True
            break
        if not data:
            continue
        packet = json.loads(data)
        if packet.get("error") or (packet.get("base_resp") or {}).get("status_code"):
            raise ValueError("chat error")
        for choice in packet.get("choices") or ():
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            part = delta.get("content") or ""
            if part:
                raw += part
            if choice.get("finish_reason"):
                finished = True
            if push and not emitted and part:
                visible = re.sub(r"<think>.*?(?:</think>|$)", "", raw, flags=re.S).strip()
                match = re.match(r"[^<`]{2,}?[。！？!?\n]", visible)
                if match:
                    push(match.group())
                    emitted = True
    if not finished:
        raise ValueError("incomplete chat")
    return re.sub(r"<think>.*?(?:</think>|$)", "", raw, flags=re.S).strip()


class AnswerAudio:
    """Speak at most two segments, retaining one shared speech budget."""
    def __init__(self, voice, active, prompt_done=None):
        self.prompt_done = prompt_done
        self.voice = voice
        self.active = active
        self.settings = dict(voice._settings)
        self.maximum = int(self.settings.get("tts_max_spoken_chars",220))
        self.prefix = ""
        self.cancelled = threading.Event()
        self.parts = Queue()
        self.thread = None
        self.start = time.monotonic()

    def first(self, sentence):
        if self.prefix or self.cancelled.is_set() or len(sentence) >= self.maximum:
            return
        self.prefix = sentence
        self.parts.put(sentence)
        self.thread = threading.Thread(target=self.play, daemon=True, name="edca-speech")
        self.thread.start()

    def finish(self, answer):
        if not self.thread:
            return
        if answer.startswith(self.prefix):
            self.parts.put(answer[len(self.prefix):].strip())
        self.parts.put(None)
        self.thread.join()

    def play(self):
        try:
            if self.prompt_done is not None:
                self.prompt_done.wait()
            while True:
                part = self.parts.get()
                if part is None or self.cancelled.is_set() or not self.active() or is_session_locked():
                    return
                if not part:
                    continue
                first = part == self.prefix and not getattr(self, "played", False)
                text = sanitize_spoken_text(part, self.maximum if first else self.maximum-len(self.prefix))
                if not text:
                    continue
                if first:
                    self.voice.tts.stop()
                if self.cancelled.is_set() or not self.active():
                    return
                start = time.monotonic()
                result = self.voice.tts.speak_blocking(text, self.settings)
                if first:
                    self.played = True
                    if result.get("first_audio_ms") is not None:
                        ms = int((start-self.start)*1000)+result["first_audio_ms"]
                        self.voice._log_event("first_audio", f"从派发到首段音频返回 {ms} ms。")
                self.voice._on_tts_done(result)
                if not result.get("ok") or result.get("stopped"):
                    self.cancelled.set()
                    return
        except Exception as exc:
            self.cancelled.set()
            self.voice._log_event("tts_failed",type(exc).__name__)
