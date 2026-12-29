"""Shared local ASR + Push-to-Talk (F8) + M2 Continuous Speech adapter for EDCA Skydive.

Reuses EDCA's existing local Paraformer ASR model (`core/voice/engine.py`) and a single
in-memory audio stream (zero disk audio writes, zero competing microphones).
- Detects local ASR model availability explicitly and reports clear prompts when missing.
- Push-to-talk (M1): hold F8 -> collect in-memory 16kHz audio; release F8 -> instant processing
  callback (<5ms, well inside 300ms target) -> local Paraformer decode -> stop-priority dispatch.
- Continuous speech (M2): open once -> VAD segmentation with streaming partial preview ONLY
  (partial hypotheses are displayed on the top ball and NEVER typed into target apps until final).
- Stop priority: "停"/"停下"/"停止"/"stop" immediately interrupts active queues within <100ms.
"""

from __future__ import annotations

import collections
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from .skydive_router import ends_in_stop, is_stop_phrase

_SAMPLE_RATE = 16000
_CHUNK_SAMPLES = 1600  # 100ms frames
_VAD_SPEECH_RMS = 0.014
_VAD_SILENCE_SEC = 0.65
_MAX_UTTERANCE_SEC = 14.0
_PARTIAL_INTERVAL_SEC = 0.45


def discover_local_asr_model(override: str = "") -> Dict[str, Any]:
    """Check availability of EDCA's local sherpa-onnx Paraformer/Zipformer model."""
    try:
        from ..voice.engine import _discover_asr_model_dir, _pick_onnx_file
    except Exception:
        return {
            "available": False,
            "model_dir": "",
            "reason": "未找到 EDCA 语音引擎模块（core/voice/engine.py）。",
        }

    if override and override.strip():
        explicit = Path(override.strip()).expanduser()
        if not explicit.exists() or not (explicit / "tokens.txt").exists():
            return {
                "available": False,
                "model_dir": str(explicit),
                "reason": f"未检测到本机语音识别模型（指定目录不可用：{explicit}）。",
            }
        mdir: Optional[Path] = explicit.resolve()
    else:
        mdir = _discover_asr_model_dir("")
    if mdir is None:
        return {
            "available": False,
            "model_dir": "",
            "reason": "未检测到本机语音识别模型（请将 sherpa-onnx Paraformer 模型放入 models/voice/）。",
        }
    model_file = _pick_onnx_file(mdir, "model", prefer_int8=True)
    tokens_file = mdir / "tokens.txt"
    if not model_file or not tokens_file.exists():
        return {
            "available": False,
            "model_dir": str(mdir),
            "reason": f"本机 ASR 模型目录缺少 model.onnx 或 tokens.txt：{mdir.name}",
        }
    return {
        "available": True,
        "model_dir": str(mdir),
        "model_file": str(model_file),
        "tokens_file": str(tokens_file),
        "reason": "ok",
    }


class LocalParaformerTranscriber:
    """Thread-safe lazy loader around sherpa-onnx OfflineRecognizer (Paraformer)."""

    def __init__(self, model_dir_override: str = "") -> None:
        self._override = model_dir_override
        self._lock = threading.Lock()
        self._recognizer: Any = None
        self._error: str = ""
        self._model_dir: str = ""

    def availability(self) -> Dict[str, Any]:
        info = discover_local_asr_model(self._override)
        info["loaded"] = self._recognizer is not None
        if self._error:
            info["error"] = self._error
        return info

    def ensure_loaded(self) -> Tuple[bool, str]:
        with self._lock:
            if self._recognizer is not None:
                return (True, "ok")
            info = discover_local_asr_model(self._override)
            if not info.get("available"):
                self._error = str(info.get("reason") or "asr_model_missing")
                return (False, self._error)
            try:
                import sherpa_onnx

                rec = sherpa_onnx.OfflineRecognizer.from_paraformer(
                    paraformer=info["model_file"],
                    tokens=info["tokens_file"],
                    num_threads=2,
                    sample_rate=_SAMPLE_RATE,
                    feature_dim=80,
                    provider="cpu",
                )
                self._recognizer = rec
                self._model_dir = info["model_dir"]
                self._error = ""
                return (True, "ok")
            except Exception as exc:
                self._error = f"加载本机 ASR 模型失败：{type(exc).__name__}"
                return (False, self._error)

    def transcribe(self, pcm_f32: np.ndarray) -> Tuple[str, str]:
        if pcm_f32 is None or pcm_f32.size < 1600:
            return ("", "audio_too_short")
        ok, err = self.ensure_loaded()
        if not ok:
            return ("", err)
        try:
            with self._lock:
                rec = self._recognizer
            stream = rec.create_stream()
            stream.accept_waveform(_SAMPLE_RATE, np.asarray(pcm_f32, dtype=np.float32))
            rec.decode_stream(stream)
            text = (getattr(stream.result, "text", "") or "").strip()
            return (text, "")
        except Exception as exc:
            return ("", f"asr_decode_error:{type(exc).__name__}")


class SkydiveVoiceController:
    """Single shared microphone & ASR controller supporting M1 PTT and M2 Continuous Speech."""

    def __init__(
        self,
        *,
        transcriber: Optional[LocalParaformerTranscriber] = None,
        shared_voice_service: Any = None,
        on_state: Optional[Callable[[str, str], None]] = None,
        on_partial: Optional[Callable[[str], None]] = None,
        on_final: Optional[Callable[[str, Dict[str, float]], None]] = None,
        on_stop_detected: Optional[Callable[[str, float], None]] = None,
        mic_device: Optional[int] = None,
    ) -> None:
        self._transcriber = transcriber or LocalParaformerTranscriber()
        self._shared_voice_service = shared_voice_service
        self._on_state = on_state
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_stop_detected = on_stop_detected
        self._mic_device = mic_device

        self._lock = threading.RLock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._stream_active = False
        self._mic_error: str = ""

        # Modes: idle | ptt_holding | continuous
        self._mode: str = "idle"
        self._continuous_enabled: bool = False
        self._pre_roll: Deque[np.ndarray] = collections.deque(maxlen=4)
        self._ptt_chunks: List[np.ndarray] = []
        self._vad_chunks: List[np.ndarray] = []
        self._vad_has_speech: bool = False
        self._vad_started_mono: float = 0.0
        self._vad_last_speech_mono: float = 0.0
        self._last_partial_mono: float = 0.0
        self._last_partial_text: str = ""
        self._mic_level: float = 0.0

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "stream_active": self._stream_active,
                "mode": self._mode,
                "continuous_enabled": self._continuous_enabled,
                "mic_error": self._mic_error,
                "mic_level": round(self._mic_level, 4),
                "asr": self._transcriber.availability(),
            }

    def warm_asr_async(self) -> None:
        threading.Thread(
            target=self._transcriber.ensure_loaded,
            daemon=True,
            name="edca-skydive-asr-warm",
        ).start()

    def start_stream(self) -> Dict[str, Any]:
        """Start single shared audio stream (pausing legacy voice_assistant mic if active to avoid contention)."""
        with self._lock:
            if self._stream_active and self._thread and self._thread.is_alive():
                return {"ok": True, "reused": True}
            # Avoid dual microphone contention with legacy VoiceAssistantService
            if self._shared_voice_service is not None:
                try:
                    if getattr(self._shared_voice_service, "_listening", False):
                        self._shared_voice_service.stop_listening()
                except Exception:
                    pass
            self._stop_ev.clear()
            self._stream_active = True
            self._mic_error = ""
            self._thread = threading.Thread(
                target=self._audio_loop,
                daemon=True,
                name="edca-skydive-mic",
            )
            self._thread.start()
        self.warm_asr_async()
        return {"ok": True, "stream_active": True}

    def stop_stream(self) -> None:
        self._stop_ev.set()
        with self._lock:
            self._stream_active = False
            self._mode = "idle"
            self._continuous_enabled = False
            self._vad_has_speech = False
            self._pre_roll.clear()
            self._ptt_chunks.clear()
            self._vad_chunks.clear()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def set_continuous(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self._continuous_enabled = bool(enabled)
            self._pre_roll.clear()
            self._vad_chunks.clear()
            self._vad_has_speech = False
            self._last_partial_text = ""
            self._mode = "continuous" if enabled else "idle"
        if enabled:
            self.start_stream()
            self._emit_state("continuous", "连续说话已开启（可直接讲话）")
        else:
            self._emit_state("idle", "按住 F8 说话")
        return {"ok": True, "continuous_enabled": self._continuous_enabled}

    # ------------------------------------------------------------------
    # M1 Push-to-Talk (F8 hold / release)
    # ------------------------------------------------------------------

    def on_ptt_press(self) -> None:
        if not self._stream_active:
            self.start_stream()
        with self._lock:
            self._vad_chunks.clear()
            self._vad_has_speech = False
            self._mode = "ptt_holding"
            self._ptt_chunks = []  # never include room audio captured before the hotkey
            self._last_partial_text = ""
        self._emit_state("listening", "聆听中… 松开执行")

    def on_ptt_release(self) -> None:
        with self._lock:
            if self._mode != "ptt_holding":
                return
        t_release = time.perf_counter()
        # Immediately display visible "processing" feedback (<5ms, target <300ms!)
        self._emit_state("processing", "处理中…")
        feedback_ms = (time.perf_counter() - t_release) * 1000.0

        with self._lock:
            if self._mode != "ptt_holding":
                return
            chunks = list(self._ptt_chunks)
            self._ptt_chunks.clear()
            self._mode = "continuous" if self._continuous_enabled else "idle"

        if not chunks:
            self._emit_state("idle", "未检测到语音")
            return
        pcm = np.concatenate(chunks, axis=0)
        if not any(float(np.sqrt(np.mean(np.square(c)))) > 0.002 for c in chunks if c.size):
            self._emit_state("idle", "未检测到语音")
            return
        threading.Thread(
            target=self._decode_and_dispatch,
            args=(pcm, t_release, feedback_ms),
            daemon=True,
            name="edca-skydive-decode",
        ).start()

    # ------------------------------------------------------------------
    # Direct audio / text injection (used by automated latency benchmarks & tests)
    # ------------------------------------------------------------------

    def feed_audio_chunk(self, chunk: np.ndarray) -> None:
        """Process a single 16kHz float32 chunk (shared by live mic and offline tests)."""
        self._process_chunk(np.asarray(chunk, dtype=np.float32))

    def inject_partial_preview(self, partial_text: str) -> bool:
        """Deliver a streaming partial hypothesis.

        Returns True if an immediate STOP phrase was intercepted.
        Partial text is ONLY previewed on the top ball and NEVER typed into target apps.
        """
        t0 = time.perf_counter()
        clean = (partial_text or "").strip()
        if not clean:
            return False
        if is_stop_phrase(clean) or ends_in_stop(clean):
            if self._on_stop_detected:
                self._on_stop_detected("voice_partial_stop", t0)
            return True
        if self._on_partial:
            self._on_partial(clean)
        return False

    def inject_final_transcript(self, text: str, *, t_release_mono: Optional[float] = None) -> Dict[str, Any]:
        """Dispatch a stabilized final transcript with stop priority and timing capture."""
        t_start = time.perf_counter() if t_release_mono is None else t_release_mono
        self._emit_state("processing", "处理中…")
        release_to_feedback_ms = (time.perf_counter() - t_start) * 1000.0
        clean = (text or "").strip()
        if not clean:
            return {"ok": False, "error": "empty_transcript"}
        if is_stop_phrase(clean):
            if self._on_stop_detected:
                self._on_stop_detected("voice_stop", t_start)
            return {"ok": True, "stopped": True, "release_to_feedback_ms": release_to_feedback_ms}
        timings = {
            "release_to_feedback_ms": round(release_to_feedback_ms, 3),
            "asr_done_mono": time.perf_counter(),
        }
        if self._on_final:
            self._on_final(clean, timings)
        return {"ok": True, "text": clean, "timings": timings}

    # ------------------------------------------------------------------
    # Internal audio loop & VAD
    # ------------------------------------------------------------------

    def _emit_state(self, state: str, label: str) -> None:
        if self._on_state:
            try:
                self._on_state(state, label)
            except Exception:
                pass

    def _decode_and_dispatch(self, pcm: np.ndarray, t_release: float, feedback_ms: float) -> None:
        text, err = self._transcriber.transcribe(pcm)
        t_asr_done = time.perf_counter()
        if err:
            if err == "audio_too_short":
                self._emit_state("idle", "录音过短，请重试")
            else:
                self._emit_state("idle", err)
            return
        if not text:
            self._emit_state("idle", "未听清，请再说一次")
            return
        if is_stop_phrase(text):
            if self._on_stop_detected:
                self._on_stop_detected("voice_stop", t_asr_done)
            return
        timings = {
            "release_to_feedback_ms": round(feedback_ms, 3),
            "asr_ms": round((t_asr_done - t_release) * 1000.0, 3),
            "asr_done_mono": t_asr_done,
            "released_at": t_release,
        }
        if self._on_final:
            self._on_final(text, timings)

    def _audio_loop(self) -> None:
        try:
            import sounddevice as sd
        except Exception as exc:
            with self._lock:
                self._mic_error = f"音频模块不可用：{type(exc).__name__}"
                self._stream_active = False
            return

        backoff = 0.8
        while not self._stop_ev.is_set():
            try:
                with sd.InputStream(
                    samplerate=_SAMPLE_RATE,
                    channels=1,
                    dtype="float32",
                    blocksize=_CHUNK_SAMPLES,
                    device=self._mic_device,
                ) as stream:
                    with self._lock:
                        self._mic_error = ""
                    backoff = 0.8
                    while not self._stop_ev.is_set():
                        data, _ = stream.read(_CHUNK_SAMPLES)
                        chunk = np.asarray(data[:, 0], dtype=np.float32)
                        self._process_chunk(chunk)
            except Exception as exc:
                if self._stop_ev.is_set():
                    break
                with self._lock:
                    self._mic_error = f"麦克风异常（{type(exc).__name__}），正在重连…"
                time.sleep(min(backoff, 6.0))
                backoff *= 1.5

    def _process_chunk(self, chunk: np.ndarray) -> None:
        now_m = time.perf_counter()
        rms = float(np.sqrt(np.mean(np.square(chunk)) + 1e-12))
        finalize_pcm: Optional[np.ndarray] = None
        partial_pcm: Optional[np.ndarray] = None

        with self._lock:
            self._mic_level = min(1.0, rms * 8.0)
            mode = self._mode
            if mode == "continuous":
                self._pre_roll.append(chunk.copy())
            if mode == "ptt_holding":
                self._ptt_chunks.append(chunk.copy())
                return
            if mode != "continuous":
                return

            # M2 continuous open-mic VAD with streaming partial preview
            if rms >= _VAD_SPEECH_RMS:
                if not self._vad_has_speech:
                    self._vad_has_speech = True
                    self._vad_started_mono = now_m
                    self._vad_chunks = list(self._pre_roll)[:-1]
                    self._voiced_samples = 0
                    self._last_partial_mono = now_m
                self._voiced_samples += len(chunk)
                self._vad_last_speech_mono = now_m
                self._vad_chunks.append(chunk.copy())
            elif self._vad_has_speech:
                self._vad_chunks.append(chunk.copy())

            if self._vad_has_speech:
                elapsed = now_m - self._vad_started_mono
                silence = now_m - self._vad_last_speech_mono
                if silence >= _VAD_SILENCE_SEC or elapsed >= _MAX_UTTERANCE_SEC:
                    if self._voiced_samples >= int(0.18 * _SAMPLE_RATE):
                        finalize_pcm = np.concatenate(self._vad_chunks, axis=0)
                    self._vad_chunks.clear()
                    self._vad_has_speech = False
                    self._last_partial_text = ""
                elif self._voiced_samples >= int(0.18 * _SAMPLE_RATE) and (now_m - self._last_partial_mono) >= _PARTIAL_INTERVAL_SEC and len(self._vad_chunks) >= 4:
                    self._last_partial_mono = now_m
                    partial_pcm = np.concatenate(self._vad_chunks, axis=0)

        if partial_pcm is not None:
            threading.Thread(
                target=self._run_partial_preview,
                args=(partial_pcm, self._vad_started_mono),
                daemon=True,
                name="edca-skydive-partial",
            ).start()

        if finalize_pcm is not None:
            t_rel = time.perf_counter()
            self._emit_state("processing", "处理中…")
            fb_ms = (time.perf_counter() - t_rel) * 1000.0
            threading.Thread(
                target=self._decode_and_dispatch,
                args=(finalize_pcm, t_rel, fb_ms),
                daemon=True,
                name="edca-skydive-decode",
            ).start()

    def _run_partial_preview(self, pcm: np.ndarray, started: float) -> None:
        text, err = self._transcriber.transcribe(pcm)
        if err or not text:
            return
        with self._lock:
            if self._mode != "continuous" or not self._vad_has_speech or self._vad_started_mono != started:
                return
            if text == self._last_partial_text:
                return
            self._last_partial_text = text
        self.inject_partial_preview(text)
