"""Shared local ASR + Push-to-Talk (F8) + M2 Continuous Speech adapter for EDCA Skydive.

Reuses EDCA's existing local Paraformer ASR model (`core/voice/engine.py`) and a single
in-memory audio stream (zero disk audio writes, zero competing microphones).
- Detects local ASR model availability explicitly and reports clear prompts when missing.
- Push-to-talk (M1): short previews while held, one complete command on release.
- Continuous speech (M2): open once -> VAD segmentation with streaming partial preview ONLY
  (partial hypotheses are displayed on the top ball and NEVER typed into target apps until final).
- Drop stale reads, previews and final results after cancellation or a new press.
"""

from __future__ import annotations

import collections
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from .skydive_router import ends_in_stop, is_stop_phrase
from ..study_dictation import mic_focus

_SAMPLE_RATE = 16000
_CHUNK_SAMPLES = 1600  # 100ms frames
_PTT_BLOCK = 320  # 20ms, so releasing the hotkey loses at most one short read
_VAD_SPEECH_RMS = 0.014
_VAD_SILENCE_SEC = 0.65
_MAX_UTTERANCE_SEC = 14.0
_PARTIAL_INTERVAL_SEC = 0.45
# Paraformer decodes the whole prefix. Limit speculative work to the beginning
# of a command so a long dictation cannot stall release behind a long preview.
_PTT_PREVIEW_INTERVAL = int(0.4 * _SAMPLE_RATE)
_PTT_PREVIEW_LIMIT = int(2.4 * _SAMPLE_RATE)


def _has_voice_activity(pcm: np.ndarray, *, continuous: bool) -> bool:
    """Conservative local noise filter. It cannot identify who is speaking."""
    n = pcm.size // _PTT_BLOCK
    minimum = 9 if continuous else 6
    if n < minimum or not np.isfinite(pcm).all():
        return False
    frames = pcm[:n * _PTT_BLOCK].reshape(n, _PTT_BLOCK)
    # Ignore the DC offset and require sustained activity, not a few key clicks.
    levels = frames.std(axis=1)
    active = levels >= (0.007 if continuous else 0.002)
    if np.count_nonzero(active) < minimum:
        return False
    if not np.any(np.convolve(active.astype(np.int8), np.ones(6, np.int8), "valid") >= 5):
        return False
    # A steady fan, static or test tone has very little envelope modulation.
    quiet, loud = np.percentile(levels[active], (10, 90))
    return bool(loud > quiet * 1.2)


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
        self._availability_cache: Tuple[float, Dict[str, Any]] = (0, {})

    @property
    def failed(self) -> bool:
        return bool(self._error)

    def availability(self) -> Dict[str, Any]:
        # An availability badge must not enumerate the model directory on
        # every refresh. ensure_loaded() always verifies the files afresh.
        until, cached = self._availability_cache
        if time.monotonic() >= until:
            cached = discover_local_asr_model(self._override)
            self._availability_cache = (time.monotonic() + 5, cached)
        info = cached.copy()
        info["loaded"] = self._recognizer is not None
        if self._error:
            info["error"] = self._error
        return info

    def ensure_loaded(self) -> Tuple[bool, str]:
        with self._lock:
            if self._recognizer is not None:
                return (True, "ok")
            info = discover_local_asr_model(self._override)
            self._availability_cache = (time.monotonic() + 5, info)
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
        on_ptt_preview: Optional[Callable[[str, int], None]] = None,
        on_final: Optional[Callable[[str, Dict[str, float]], None]] = None,
        on_stop_detected: Optional[Callable[[str, float], None]] = None,
        mic_device: Optional[int] = None,
    ) -> None:
        self._owns_transcriber = transcriber is None
        self._transcriber = transcriber or LocalParaformerTranscriber()
        self._shared_voice_service = shared_voice_service
        self._on_state = on_state
        self._on_partial = on_partial
        self._on_ptt_preview = on_ptt_preview
        self._on_final = on_final
        self._on_stop_detected = on_stop_detected
        self._mic_device = mic_device

        self._lock = threading.RLock()
        self._device_lock = threading.Lock()
        self._decode_lock = threading.Lock()
        self._generation = 0
        self._decoding = False
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._warm_thread: Optional[threading.Thread] = None
        self._stream_active = False
        self._mic_error: str = ""

        # Modes: idle | ptt_holding | continuous
        self._mode: str = "idle"
        self._continuous_enabled: bool = False
        self._pre_roll: Deque[np.ndarray] = collections.deque(maxlen=4)
        self._ptt_chunks: List[np.ndarray] = []
        self._ptt_samples = 0
        self._ptt_preview_at = _PTT_PREVIEW_INTERVAL
        self._ptt_preview_pending = False
        self._ptt_preview_worker: Optional[threading.Thread] = None
        self._vad_chunks: List[np.ndarray] = []
        self._vad_has_speech: bool = False
        self._vad_samples = 0
        self._silence_samples = 0
        self._voiced_samples = 0
        self._discard_until_quiet = False
        self._vad_started_mono: float = 0.0
        self._vad_last_speech_mono: float = 0.0
        self._last_partial_mono: float = 0.0
        self._last_partial_text: str = ""
        self._mic_level: float = 0.0

    def activity(self) -> Dict[str, Any]:
        """Hot-path stream state, with no file lookups or recognizer lock."""
        with self._lock:
            return {
                "stream_active": self._stream_active,
                "mode": self._mode,
                "continuous_enabled": self._continuous_enabled,
                "decoding": self._decoding,
                "mic_error": self._mic_error,
                "asr_issue": isinstance(self._transcriber, LocalParaformerTranscriber) and self._transcriber.failed,
                "mic_level": round(self._mic_level, 4),
            }

    def status(self) -> Dict[str, Any]:
        return {**self.activity(), "asr": self._transcriber.availability()}

    def close(self) -> None:
        self.stop_stream()
        # A warmup/decoder already in progress owns a reference to the old
        # transcriber until it exits. It cannot publish into a new session.
        with self._lock:
            if self._owns_transcriber:
                self._transcriber = LocalParaformerTranscriber()
                self._warm_thread = None
            self._mic_error = ""

    def _decoder_for(self, generation: int) -> Optional[LocalParaformerTranscriber]:
        with self._lock:
            return self._transcriber if generation == self._generation else None

    def warm_asr_async(self) -> None:
        with self._lock:
            if self._warm_thread and self._warm_thread.is_alive():
                return
            self._warm_thread = threading.Thread(
                target=self._transcriber.ensure_loaded,
                daemon=True,
                name="edca-skydive-asr-warm",
            )
            self._warm_thread.start()

    def is_current(self, generation: Optional[int]) -> bool:
        with self._lock:
            return generation is None or generation == self._generation

    def _reset_capture_locked(self) -> None:
        self._generation += 1
        self._decoding = False
        self._pre_roll.clear()
        self._ptt_chunks.clear()
        self._ptt_samples = 0
        self._ptt_preview_at = _PTT_PREVIEW_INTERVAL
        self._ptt_preview_pending = False
        self._vad_chunks.clear()
        self._vad_has_speech = False
        self._vad_samples = self._voiced_samples = self._silence_samples = 0
        self._discard_until_quiet = False
        self._last_partial_text = ""
        self._mic_level = 0.0
        self._mode = "continuous" if self._continuous_enabled else "idle"

    def _request_close_locked(self) -> None:
        # A stream gets its own event. A rapid second press cannot revive the old reader.
        self._stop_ev.set()
        self._stream_active = False
        self._mic_level = 0.0

    def cancel_pending(self) -> bool:
        """Revoke audio without waiting for hardware. Return whether a voice UI was pending."""
        with self._lock:
            pending = self._mode == "ptt_holding" or self._decoding or bool(self._last_partial_text)
            had_speech = self._vad_has_speech or self._mode == "ptt_holding" or self._discard_until_quiet
            self._reset_capture_locked()
            if not self._continuous_enabled:
                self._request_close_locked()
            elif had_speech:
                # Do not interpret the tail of the cancelled phrase as a new command.
                self._discard_until_quiet = True
            return pending

    def start_stream(self) -> Dict[str, Any]:
        """Only a held key or explicit continuous mode may open the device."""
        with self._lock:
            if self._mode == "idle":
                return {"ok": True, "stream_active": False}
            if not self._stop_ev.is_set() and self._thread and self._thread.is_alive():
                return {"ok": True, "reused": True}
            self._stop_ev = threading.Event()
            self._mic_error = ""
            self._thread = threading.Thread(
                target=self._audio_loop,
                args=(self._stop_ev,),
                daemon=True,
                name="edca-skydive-mic",
            )
            self._thread.start()
            return {"ok": True, "stream_active": self._stream_active, "starting": True}

    def stop_stream(self) -> None:
        with self._lock:
            self._continuous_enabled = False
            self._reset_capture_locked()
            self._request_close_locked()
            t = self._thread
            self._thread = None
        if t is not None and t is not threading.current_thread() and t.is_alive():
            t.join(timeout=2.0)

    def set_continuous(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self._continuous_enabled = bool(enabled)
            self._reset_capture_locked()
            gen = self._generation
            if not enabled:
                self._request_close_locked()
        if enabled:
            self.warm_asr_async()
            self.start_stream()
            self._emit_state("continuous", "连续说话已开启", gen)
        else:
            self._emit_state("idle", "按住说话键录音", gen)
        return {"ok": True, "continuous_enabled": self._continuous_enabled}

    # ------------------------------------------------------------------
    # M1 Push-to-Talk (F8 hold / release)
    # ------------------------------------------------------------------

    def on_ptt_press(self) -> None:
        with self._lock:
            if self._mode == "ptt_holding":
                return
            self._reset_capture_locked()
            self._mode = "ptt_holding"
            gen = self._generation
            active = self._stream_active
        if not active:
            self.start_stream()
        else:
            self._emit_state("listening", "聆听中… 松开执行", gen)

    def on_ptt_release(self) -> None:
        t_release = time.perf_counter()
        with self._lock:
            if self._mode != "ptt_holding":
                return
            chunks = list(self._ptt_chunks)
            self._reset_capture_locked()
            gen = self._generation
            if not self._continuous_enabled:
                self._request_close_locked()

        if not chunks:
            self._emit_state("idle", "未检测到语音", gen)
            return
        pcm = np.concatenate(chunks, axis=0)
        if not _has_voice_activity(pcm, continuous=False):
            self._emit_state("idle", "未检测到语音", gen)
            return
        self._submit_final(pcm, t_release, gen, ptt=True)

    def _schedule_ptt_preview_locked(self) -> None:
        if self._on_ptt_preview is None or not self._ptt_preview_at <= self._ptt_samples <= _PTT_PREVIEW_LIMIT:
            return
        self._ptt_preview_at = self._ptt_samples + _PTT_PREVIEW_INTERVAL
        # A single pending flag coalesces input while ASR or the UI is busy.
        self._ptt_preview_pending = True
        if self._ptt_preview_worker is None:
            self._ptt_preview_worker = threading.Thread(
                target=self._run_ptt_previews, daemon=True, name="edca-skydive-ptt-preview",
            )
            self._ptt_preview_worker.start()

    def _run_ptt_previews(self) -> None:
        while True:
            with self._lock:
                if not self._ptt_preview_pending or self._ptt_samples > _PTT_PREVIEW_LIMIT:
                    self._ptt_preview_pending = False
                    self._ptt_preview_worker = None
                    return
                self._ptt_preview_pending = False
                generation = self._generation
                chunks = tuple(self._ptt_chunks)
            try:
                pcm = np.concatenate(chunks)
                if not _has_voice_activity(pcm, continuous=False):
                    continue
                # Never queue behind a final. Release/cancel invalidates all
                # pending work and can only wait on one in-flight short decode.
                if not self._decode_lock.acquire(blocking=False):
                    continue
                try:
                    decoder = self._decoder_for(generation)
                    if decoder is None:
                        continue
                    text, err = decoder.transcribe(pcm)
                finally:
                    self._decode_lock.release()
                with self._lock:
                    if (err or not text or self._mode != "ptt_holding" or generation != self._generation
                            or self._ptt_preview_pending or text == self._last_partial_text):
                        continue
                    self._last_partial_text = text
                # Unlike continuous partials this path never interprets stop
                # words or commands. The UI rechecks generation after IPC waits.
                if self._on_ptt_preview and self.is_current(generation):
                    self._on_ptt_preview(text, generation)
            except Exception:
                # A failed speculative decode or display must not cancel speech.
                continue

    def _submit_final(self, pcm: np.ndarray, t_release: float, gen: int, ptt: bool = False) -> None:
        with self._lock:
            if gen != self._generation:
                return
            self._decoding = True
        # An open microphone must not announce every background sound as a task.
        if ptt:
            self._emit_state("processing", "处理中…", gen)
        feedback_ms = (time.perf_counter() - t_release) * 1000.0
        threading.Thread(
            target=self._decode_and_dispatch,
            args=(pcm, t_release, feedback_ms, gen, ptt),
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
            "released_at": t_start,
        }
        if self._on_final:
            self._on_final(clean, timings)
        return {"ok": True, "text": clean, "timings": timings}

    # ------------------------------------------------------------------
    # Internal audio loop & VAD
    # ------------------------------------------------------------------

    def _emit_state(self, state: str, label: str, generation: Optional[int] = None) -> None:
        if self._on_state and self.is_current(generation):
            try:
                self._on_state(state, label)
            except Exception:
                pass

    def _decode_and_dispatch(
        self, pcm: np.ndarray, t_release: float, feedback_ms: float, generation: int, ptt: bool = False
    ) -> None:
        with self._decode_lock:
            decoder = self._decoder_for(generation)
            if decoder is None:
                return
            text, err = decoder.transcribe(pcm)
        t_asr_done = time.perf_counter()
        with self._lock:
            if generation != self._generation:
                return
            self._decoding = False
        if not ptt and not text and not err:
            return
        if err or not text:
            message = "录音过短，请重试" if err == "audio_too_short" else err or "未听清，请再说一次"
            self._emit_state("idle", message, generation)
            return
        if is_stop_phrase(text):
            if self._on_stop_detected and self.is_current(generation):
                self._on_stop_detected("voice_stop", t_asr_done)
            return
        timings = {
            "release_to_feedback_ms": round(feedback_ms, 3),
            "asr_ms": round((t_asr_done - t_release) * 1000.0, 3),
            "asr_done_mono": t_asr_done,
            "released_at": t_release,
            "generation": generation,
            "ptt": ptt,
        }
        if self._on_final and self.is_current(generation):
            self._on_final(text, timings)

    def _audio_loop(self, stop: threading.Event) -> None:
        # Never clear/reuse this event. Serializing device ownership also prevents
        # contention between a closing read and a new, very fast hotkey press.
        try:
            import sounddevice as sd
        except Exception as exc:
            self._audio_failed(stop, f"音频模块不可用：{type(exc).__name__}")
            return
        backoff = 0.8
        while not stop.is_set():
            try:
                with self._device_lock:
                    if stop.is_set():
                        return
                    if getattr(self._shared_voice_service, "_listening", False):
                        self._shared_voice_service.stop_listening()
                    if stop.is_set():
                        return
                    with sd.InputStream(
                        samplerate=_SAMPLE_RATE, channels=1, dtype="float32",
                        blocksize=_PTT_BLOCK, device=self._mic_device,
                    ) as stream:
                        self._read_stream(stream, stop)
                return
            except Exception as exc:
                if stop.is_set():
                    return
                if not self._audio_failed(stop, f"麦克风异常（{type(exc).__name__}）", retry=True):
                    return
                if stop.wait(min(backoff, 6.0)):
                    return
                backoff *= 1.5

    def _audio_failed(self, stop: threading.Event, label: str, *, retry: bool = False) -> bool:
        with self._lock:
            if stop.is_set() or self._stop_ev is not stop:
                return False
            retry = retry and self._continuous_enabled
            self._stream_active = False
            self._reset_capture_locked()
            gen = self._generation
            if not retry:
                self._request_close_locked()
            self._mic_error = label + ("，正在重连…" if retry else "，请检查麦克风后重试")
        self._emit_state("idle", self._mic_error, gen)
        return retry

    def _read_stream(self, stream: Any, stop: threading.Event) -> None:
        with self._lock:
            if stop.is_set():
                return
            self._mic_error = ""
            self._stream_active = True
            gen = self._generation
            holding = self._mode == "ptt_holding"
        if holding:
            self._emit_state("listening", "聆听中… 松开执行", gen)
        while not stop.is_set():
            with self._lock:
                gen = self._generation
                count = _PTT_BLOCK if self._mode == "ptt_holding" else _CHUNK_SAMPLES
            data, overflow = stream.read(count)
            if stop.is_set():
                return
            if overflow:
                # A gap can turn a negated/dictated phrase into a different command.
                with self._lock:
                    if gen != self._generation:
                        continue
                    self.cancel_pending()
                    gen = self._generation
                    self._discard_until_quiet = self._continuous_enabled
                self._emit_state("idle", "音频中断，本次未执行，请重试", gen)
                continue
            self._process_chunk(np.asarray(data[:, 0], dtype=np.float32), gen)

    def _process_chunk(self, chunk: np.ndarray, generation: Optional[int] = None) -> None:
        if not chunk.size:
            return
        chunk = chunk.reshape(-1)
        now_m = time.perf_counter()
        rms = float(chunk.std())
        finalize_pcm: Optional[np.ndarray] = None
        partial_pcm: Optional[np.ndarray] = None
        too_long = False

        with self._lock:
            if not self.is_current(generation) or self._mode == "idle":
                return
            # A study question is not an ambient desktop command. Drop its
            # entire tail, preserving the user's explicit PTT key and settings.
            if self._mode == "continuous" and mic_focus.active():
                if not self._discard_until_quiet:
                    self._reset_capture_locked()
                    self._discard_until_quiet = True
                self._silence_samples = 0
                return
            self._mic_level = min(1.0, rms * 8.0)
            if self._mode == "ptt_holding":
                self._ptt_samples += chunk.size
                if self._ptt_samples <= int(_MAX_UTTERANCE_SEC * _SAMPLE_RATE):
                    self._ptt_chunks.append(chunk.copy())
                    self._schedule_ptt_preview_locked()
                    return
                self.cancel_pending()
                too_long = True
            elif self._discard_until_quiet:
                self._silence_samples = 0 if rms >= _VAD_SPEECH_RMS else self._silence_samples + chunk.size
                if self._silence_samples >= int(_VAD_SILENCE_SEC * _SAMPLE_RATE):
                    self._discard_until_quiet = False
                    self._silence_samples = 0
                return
            else:
                self._pre_roll.append(chunk.copy())
                if rms >= _VAD_SPEECH_RMS:
                    if not self._vad_has_speech:
                        self._vad_has_speech = True
                        self._vad_started_mono = now_m
                        self._vad_chunks = list(self._pre_roll)[:-1]
                        self._voiced_samples = self._vad_samples = 0
                        self._last_partial_mono = now_m
                    self._voiced_samples += chunk.size
                    self._vad_last_speech_mono = now_m
                    self._silence_samples = 0
                elif self._vad_has_speech:
                    self._silence_samples += chunk.size
                if not self._vad_has_speech:
                    return
                self._vad_chunks.append(chunk.copy())
                self._vad_samples += chunk.size
                silence = self._silence_samples / _SAMPLE_RATE
                voiced = self._voiced_samples >= int(0.18 * _SAMPLE_RATE)
                # Only shorten the pause for complete, unambiguous short commands.
                # Dictation, wake phrases and unfinished instructions retain the full pause.
                fast_end = self._last_partial_text in ("全选", "复制", "撤销", "重做", "粘贴", "往下滚一页", "往上滚一页")
                end_after = 0.4 if fast_end else _VAD_SILENCE_SEC
                if silence >= end_after or now_m - self._vad_last_speech_mono >= end_after:
                    if voiced:
                        pcm = np.concatenate(self._vad_chunks)
                        if _has_voice_activity(pcm, continuous=True):
                            finalize_pcm = pcm
                            self._generation += 1
                    self._vad_chunks.clear()
                    self._pre_roll.clear()
                    self._vad_has_speech = False
                    self._last_partial_text = ""
                elif self._vad_samples >= int(_MAX_UTTERANCE_SEC * _SAMPLE_RATE):
                    # Never execute a truncated command, or its tail after a reset.
                    self.cancel_pending()
                    too_long = True
                elif voiced and now_m - self._last_partial_mono >= _PARTIAL_INTERVAL_SEC:
                    self._last_partial_mono = now_m
                    pcm = np.concatenate(self._vad_chunks)
                    if _has_voice_activity(pcm, continuous=True):
                        partial_pcm = pcm
            gen = self._generation
            started = self._vad_started_mono

        if too_long:
            self._emit_state("idle", "录音超过 14 秒，本次未执行，请分段说话", gen)
        elif partial_pcm is not None:
            threading.Thread(
                target=self._run_partial_preview,
                args=(partial_pcm, started, gen),
                daemon=True,
                name="edca-skydive-partial",
            ).start()
        elif finalize_pcm is not None:
            self._submit_final(finalize_pcm, now_m, gen)

    def _run_partial_preview(self, pcm: np.ndarray, started: float, generation: int) -> None:
        # Previews never queue up behind an in-flight decode.
        if not self._decode_lock.acquire(blocking=False):
            return
        try:
            decoder = self._decoder_for(generation)
            if decoder is None:
                return
            text, err = decoder.transcribe(pcm)
        finally:
            self._decode_lock.release()
        if err or not text:
            return
        with self._lock:
            if (self._mode != "continuous" or not self._vad_has_speech
                    or self._vad_started_mono != started or generation != self._generation):
                return
            if text == self._last_partial_text:
                return
            self._last_partial_text = text
        if self.is_current(generation):
            self.inject_partial_preview(text)
