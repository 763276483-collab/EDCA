"""Peer TTS engines: Local Windows SAPI (default, offline) & MiniMax Streaming T2A V2.

Design rules:
- Two peer modes: "local" (default, offline, zero API key) and "api" (MiniMax streaming).
- Switching modes only changes speech synthesis; never affects KWS, ASR, or Agent choice.
- Local mode NEVER auto-falls back to cloud.
- API mode NEVER auto-switches to local silently and NEVER re-runs Agent tasks on failure.
- API keys are read strictly from Windows Credential Manager (never logged or returned).
- Only redacted short spoken summaries are sent to MiniMax.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import requests

from ..privacy import redact_sensitive_text
from .config import MINIMAX_MODELS, MINIMAX_PRESET_VOICES, MINIMAX_REGIONS
from .secrets import MINIMAX_CRED_TARGET, MINIMAX_GROUP_CRED_TARGET, get_secret, secret_status


def sanitize_spoken_text(text: str, max_chars: int = 220) -> str:
    """Redact secrets/tokens and trim output to a short safe spoken summary."""
    raw = (text or "").strip()
    if not raw:
        return ""
    redacted, _ = redact_sensitive_text(raw)
    # Remove markdown code blocks / long paths / URLs for clean spoken output
    cleaned = re.sub(r"```[\s\S]*?```", "（已省略代码块）", redacted)
    cleaned = re.sub(r"https?://\S+", "（链接）", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip("，。；,; ") + "……其余内容请看屏幕。"
    return cleaned


class LocalWindowsTTS:
    """Offline Windows System.Speech TTS backend (zero external requests, zero API keys)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._voices_cache: Optional[List[Dict[str, Any]]] = None
        self._stopped = False

    def list_voices(self, refresh: bool = False) -> Dict[str, Any]:
        if os.name != "nt":
            return {"supported": False, "voices": [], "has_zh_voice": False, "install_hint": "仅 Windows 支持系统本地语音。"}
        if self._voices_cache is not None and not refresh:
            voices = self._voices_cache
        else:
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$out = @($s.GetInstalledVoices() | ForEach-Object { "
                "$v = $_.VoiceInfo; "
                "@{ name = $v.Name; culture = $v.Culture.Name; gender = $v.Gender.ToString(); enabled = $_.Enabled } "
                "}); "
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$out | ConvertTo-Json -Compress"
            )
            voices = []
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                r = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-Command", ps],
                    capture_output=True, text=True, encoding="utf-8", errors="ignore",
                    timeout=8, creationflags=flags,
                )
                txt = (r.stdout or "").strip()
                if txt:
                    parsed = json.loads(txt)
                    if isinstance(parsed, dict):
                        parsed = [parsed]
                    if isinstance(parsed, list):
                        voices = parsed
            except Exception:
                voices = []
            self._voices_cache = voices

        has_zh = any(str(v.get("culture", "")).lower().startswith("zh") and v.get("enabled", True) for v in voices)
        hint = "" if has_zh else "未检测到 Windows 中文语音包。请打开：设置 → 时间和语言 → 语音 → 添加语音 → 选择「中文(简体)」，安装完成后刷新列表。不会自动切换到云端。"
        return {
            "supported": True,
            "voices": voices,
            "has_zh_voice": has_zh,
            "install_hint": hint,
        }

    def speak(self, text: str, voice: str = "", rate: float = 1.0, volume: float = 0.9) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error": "本地 Windows 语音仅支持 Windows 系统。"}
        spoken = sanitize_spoken_text(text, max_chars=500)
        if not spoken:
            return {"ok": False, "error": "播报文本为空。"}

        # System.Speech Rate is -10..10 (0 = 1.0x); Volume is 0..100
        sapi_rate = max(-10, min(10, int(round((float(rate) - 1.0) * 6.0))))
        sapi_vol = max(0, min(100, int(round(float(volume) * 100.0))))
        text_b64 = base64.b64encode(spoken.encode("utf-8")).decode("ascii")
        voice_b64 = base64.b64encode((voice or "").encode("utf-8")).decode("ascii")

        # Strict base64 parameter passing avoids any script injection / escaping bugs
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {sapi_rate}; $s.Volume = {sapi_vol}; "
            f"$vn = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{voice_b64}')); "
            "if ($vn) { try { $s.SelectVoice($vn) } catch {} } "
            "else { "
            "$zh = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'zh*' } | Select-Object -First 1; "
            "if ($zh) { $s.SelectVoice($zh.VoiceInfo.Name) } "
            "} "
            f"$txt = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{text_b64}')); "
            "$s.Speak($txt);"
        )

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._stopped = False
        try:
            proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-Command", ps],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
            with self._lock:
                self._proc = proc
            _, err_bytes = proc.communicate(timeout=60)
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            if self._stopped:
                return {"ok": True, "stopped": True, "engine": "local", "external_requests": 0}
            if proc.returncode != 0:
                err_msg = (err_bytes or b"").decode("utf-8", errors="ignore").strip()
                return {"ok": False, "error": f"本地语音播报失败：{err_msg or f'exit {proc.returncode}'}", "engine": "local", "external_requests": 0}
            return {"ok": True, "engine": "local", "external_requests": 0}
        except subprocess.TimeoutExpired:
            self.stop()
            return {"ok": False, "error": "本地语音播报超时。", "engine": "local", "external_requests": 0}
        except Exception as exc:
            return {"ok": False, "error": f"本地语音异常：{type(exc).__name__}", "engine": "local", "external_requests": 0}

    def stop(self) -> None:
        self._stopped = True
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


class MiniMaxStreamingTTS:
    """MiniMax official T2A V2 streaming HTTP PCM playback (zero ffmpeg dependency)."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._active_resp: Optional[requests.Response] = None
        self._http = requests.Session()
        self._prompt_cache = {}

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            resp = self._active_resp
            self._active_resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def speak(
        self,
        text: str,
        region: str = "cn",
        model: str = "speech-02-hd",
        voice_id: str = "male-qn-qingse",
        rate: float = 1.0,
        volume: float = 0.9,
        max_chars: int = 220,
        play_audio: bool = True,
    ) -> Dict[str, Any]:
        api_key = get_secret(MINIMAX_CRED_TARGET)
        if not api_key:
            return {
                "ok": False,
                "error_code": "missing_api_key",
                "error": "未配置 MiniMax API Key。请先在「API 语音」中保存密钥（存放在 Windows 凭据管理器），或手动切换为「本地语音」。",
                "engine": "api",
                "external_requests": 0,
            }

        spoken = sanitize_spoken_text(text, max_chars=max_chars)
        if not spoken:
            return {"ok": False, "error_code": "empty_text", "error": "播报文本为空。", "engine": "api"}

        base_url = MINIMAX_REGIONS.get(region, MINIMAX_REGIONS["cn"])
        group_id = get_secret(MINIMAX_GROUP_CRED_TARGET)
        url = f"{base_url}?GroupId={group_id}" if group_id else base_url

        speed = max(0.5, min(2.0, float(rate)))
        vol = max(0.1, min(2.0, float(volume) * 1.2))
        sample_rate = 32000

        payload = {
            "model": model or "speech-02-hd",
            "text": spoken,
            "stream": True,
            "voice_setting": {
                "voice_id": voice_id or "male-qn-qingse",
                "speed": round(speed, 2),
                "vol": round(vol, 2),
                "pitch": 0,
            },
            "audio_setting": {
                "sample_rate": sample_rate,
                "format": "pcm",
                "channel": 1,
            },
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        self._stop_event.clear()
        pcm_chunks = 0
        total_bytes = 0
        first_chunk_ms: Optional[int] = None
        t0 = time.monotonic()

        stream_out = None
        try:
            cache_key = (region, model, voice_id, speed, vol)
            wake = spoken in ("请说", "收到")
            fingerprint, cached = self._prompt_cache.get(spoken, (None, b""))
            if wake and cached and fingerprint == cache_key:
                if play_audio:
                    import sounddevice as sd
                    stream_out = sd.RawOutputStream(samplerate=sample_rate,channels=1,dtype="int16")
                    stream_out.start()
                    for i in range(0,len(cached),3200):
                        if self._stop_event.is_set():
                            break
                        stream_out.write(cached[i:i+3200])
                return {"ok":True,"engine":"api","cached":True,"external_requests":0,
                        "bytes":len(cached),"first_audio_ms":0}
            resp = self._http.post(url, headers=headers, json=payload, stream=True, timeout=(8, 45))
            with self._lock:
                self._active_resp = resp

            if resp.status_code == 401 or resp.status_code == 403:
                return {
                    "ok": False,
                    "error_code": "auth_failed",
                    "error": f"MiniMax 鉴权失败（HTTP {resp.status_code}）。请核对 API Key 与账号区域（中国区 / 国际区）。",
                    "engine": "api",
                    "external_requests": 1,
                }
            if resp.status_code == 429:
                return {
                    "ok": False,
                    "error_code": "quota_exceeded",
                    "error": "MiniMax 请求受限或额度不足（HTTP 429）。可手动切换至「本地语音」。",
                    "engine": "api",
                    "external_requests": 1,
                }
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "error_code": "http_error",
                    "error": f"MiniMax 接口返回异常（HTTP {resp.status_code}）。",
                    "engine": "api",
                    "external_requests": 1,
                }

            if play_audio:
                import sounddevice as sd
                stream_out = sd.RawOutputStream(samplerate=sample_rate, channels=1, dtype="int16")
                stream_out.start()

            carry = b""
            # MiniMax can end a PCM stream with a full copy of the utterance.
            # Compare before sample alignment so odd-length chunks also match.
            streamed = bytearray()
            final = False
            for raw_line in resp.iter_lines():
                if self._stop_event.is_set():
                    break
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line or line == "[DONE]":
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue

                base_resp = obj.get("base_resp") or {}
                sc = base_resp.get("status_code", 0)
                if sc and sc != 0:
                    msg = str(base_resp.get("status_msg") or "未知错误")
                    # Never leak key or raw headers in message
                    return {
                        "ok": False,
                        "error_code": "api_error",
                        "error": f"MiniMax 返回错误（{sc}）：{msg}。可手动切换至「本地语音」。",
                        "engine": "api",
                        "external_requests": 1,
                    }

                data = obj.get("data") or {}
                audio_hex = data.get("audio")
                final = str(data.get("status")) == "2"
                if audio_hex and isinstance(audio_hex, str):
                    try:
                        pcm = bytes.fromhex(audio_hex)
                    except ValueError:
                        pcm = b""
                    if final and streamed and pcm.startswith(streamed):
                        pcm = pcm[len(streamed):]
                    if pcm:
                        if not final or wake:
                            streamed.extend(pcm)
                        if first_chunk_ms is None:
                            first_chunk_ms = int((time.monotonic() - t0) * 1000)
                        pcm_chunks += 1
                        total_bytes += len(pcm)
                        if stream_out is not None and not self._stop_event.is_set():
                            # Align to 16-bit sample boundary (2 bytes)
                            buf = carry + pcm
                            even_len = (len(buf) // 2) * 2
                            carry = buf[even_len:]
                            if even_len > 0:
                                stream_out.write(buf[:even_len])
                if final:
                    break

            if self._stop_event.is_set():
                return {"ok": True, "stopped": True, "engine": "api", "external_requests": 1}
            if pcm_chunks == 0:
                return {
                    "ok": False,
                    "error_code": "no_audio",
                    "error": "MiniMax 未返回有效音频流。请检查模型名称与音色 ID 是否与当前账号匹配。",
                    "engine": "api",
                    "external_requests": 1,
                }
            if wake and final and streamed and len(streamed) <= 320000:
                self._prompt_cache[spoken] = (cache_key,bytes(streamed[:len(streamed)//2*2]))
            return {
                "ok": True,
                "engine": "api",
                "chunks": pcm_chunks,
                "bytes": total_bytes,
                "first_audio_ms": first_chunk_ms,
                "external_requests": 1,
            }
        except requests.exceptions.RequestException as exc:
            return {
                "ok": False,
                "error_code": "network_error",
                "error": f"MiniMax 网络请求失败（{type(exc).__name__}）。不会自动切换云端或重发 Agent 任务，你可手动切换至「本地语音」。",
                "engine": "api",
                "external_requests": 1,
            }
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "playback_error",
                "error": f"MiniMax 音频播放异常：{type(exc).__name__}",
                "engine": "api",
                "external_requests": 1,
            }
        finally:
            with self._lock:
                if self._active_resp is not None:
                    try:
                        self._active_resp.close()
                    except Exception:
                        pass
                    self._active_resp = None
            if stream_out is not None:
                try:
                    stream_out.stop()
                    stream_out.close()
                except Exception:
                    pass


class TTSManager:
    """Peer TTS coordinator with echo suppression callbacks & instant interrupt."""

    def __init__(
        self,
        on_start: Optional[Callable[[], None]] = None,
        on_end: Optional[Callable[[], None]] = None,
    ) -> None:
        self.local = LocalWindowsTTS()
        self.api = MiniMaxStreamingTTS()
        self._on_start = on_start
        self._on_end = on_end
        self._lock = threading.Lock()
        self._speaking = False
        self._active_engine: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_result: Optional[Dict[str, Any]] = None
        self._worker: Optional[threading.Thread] = None

    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "speaking": self._speaking,
                "active_engine": self._active_engine,
                "last_error": self._last_error,
                "last_result": self._last_result,
                "minimax_key": secret_status(MINIMAX_CRED_TARGET),
                "minimax_group": secret_status(MINIMAX_GROUP_CRED_TARGET),
            }

    def list_all_voices(self, refresh: bool = False) -> Dict[str, Any]:
        local_info = self.local.list_voices(refresh=refresh)
        return {
            "local": local_info,
            "api": {
                "provider": "MiniMax T2A V2",
                "regions": list(MINIMAX_REGIONS.keys()),
                "models": MINIMAX_MODELS,
                "voices": MINIMAX_PRESET_VOICES,
                "key_status": secret_status(MINIMAX_CRED_TARGET),
                "group_status": secret_status(MINIMAX_GROUP_CRED_TARGET),
            },
        }

    def stop(self) -> None:
        self.local.stop()
        self.api.stop()
        with self._lock:
            self._speaking = False
            self._active_engine = None

    def speak_async(
        self,
        text: str,
        settings: Dict[str, Any],
        on_done: Optional[Callable[[Dict[str, Any]], None]] = None,
        play_audio: bool = True,
    ) -> None:
        self.stop()

        def _run() -> None:
            res = self.speak_blocking(text, settings, play_audio=play_audio)
            if on_done is not None:
                try:
                    on_done(res)
                except Exception:
                    pass

        t = threading.Thread(target=_run, daemon=True)
        self._worker = t
        t.start()

    def speak_blocking(self, text: str, settings: Dict[str, Any], play_audio: bool = True) -> Dict[str, Any]:
        mode = "api" if settings.get("tts_mode") == "api" else "local"
        with self._lock:
            self._speaking = True
            self._active_engine = mode
            self._last_error = None
        if self._on_start is not None:
            try:
                self._on_start()
            except Exception:
                pass
        try:
            if mode == "api":
                res = self.api.speak(
                    text=text,
                    region=str(settings.get("tts_minimax_region") or "cn"),
                    model=str(settings.get("tts_minimax_model") or "speech-02-hd"),
                    voice_id=str(settings.get("tts_minimax_voice") or "male-qn-qingse"),
                    rate=float(settings.get("tts_rate", 1.0)),
                    volume=float(settings.get("tts_volume", 0.9)),
                    max_chars=int(settings.get("tts_max_spoken_chars", 220)),
                    play_audio=play_audio,
                )
            else:
                res = self.local.speak(
                    text=text,
                    voice=str(settings.get("tts_local_voice") or ""),
                    rate=float(settings.get("tts_rate", 1.0)),
                    volume=float(settings.get("tts_volume", 0.9)),
                )
            with self._lock:
                self._last_result = res
                self._last_error = None if res.get("ok") else res.get("error")
            return res
        finally:
            with self._lock:
                self._speaking = False
                self._active_engine = None
            if self._on_end is not None:
                try:
                    self._on_end()
                except Exception:
                    pass
