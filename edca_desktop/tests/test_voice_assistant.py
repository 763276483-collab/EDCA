"""Isolated tests for EDCA Desktop Voice Assistant (no writes to D:\\EDCA_Desktop_Data)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path
from unittest import mock

import numpy as np

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import run_daemon_server
from core.mcp_server import LocalDaemonClient
from core.voice.agent_runner import (
    build_agent_argv,
    classify_command_risk,
    parse_agent_override,
    probe_agents,
)
from core.voice.config import DEFAULT_AGENT_PROFILES, default_voice_settings
from core.voice.kws_encoder import discover_kws_model_dir, encode_wake_word
from core.voice.secrets import delete_secret, get_secret, secret_status, set_secret
from core.voice.tts import LocalWindowsTTS, MiniMaxStreamingTTS, sanitize_spoken_text


def _read_wav_float32(path: Path) -> tuple[int, np.ndarray]:
    with wave.open(str(path), "rb") as f:
        sr = f.getframerate()
        pcm = np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return (sr, pcm)


class TestVoiceAssistantIsolated(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "edca_voice_test"
        self.project_dir = Path(self._tmp.name) / "sample_repo"
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=5.0)

    def tearDown(self) -> None:
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass
        try:
            self.app.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_01_defaults_validation_and_persistence(self) -> None:
        st = self.client.call("GET", "/api/voice/status")
        # No hardcoded default wake word; default TTS is local
        self.assertEqual(st["settings"]["wake_word"], "")
        self.assertFalse(st["settings"]["wake_enabled"])
        self.assertEqual(st["settings"]["tts_mode"], "local")
        self.assertFalse(st["settings"]["persist_raw_audio"])

        # Turning wake_enabled on without a wake word must fail 400
        bad1 = self.client.call("PATCH", "/api/voice/settings", {"wake_enabled": True})
        self.assertIn("error", bad1)

        # Valid wake word saves cleanly
        r = self.client.call("PATCH", "/api/voice/settings", {"wake_word": "见面会"})
        self.assertEqual(r["status"]["settings"]["wake_word"], "见面会")

        # Unsupported word must fail HTTP 400 AND preserve previous wake word
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/voice/settings",
            data=json.dumps({"wake_word": "Codex"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-EDCA-Token": self.app.master_secret},
            method="PATCH",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        body = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertEqual(body.get("kept_wake_word"), "见面会")
        after = self.client.call("GET", "/api/voice/status")
        self.assertEqual(after["settings"]["wake_word"], "见面会")

        # Update to new word + switch TTS mode + verify persistence across restart
        self.client.call("PATCH", "/api/voice/settings", {"wake_word": "你好助手", "tts_mode": "api"})
        self.srv.shutdown()
        self.srv.server_close()
        self.app.close()

        self.srv, self.app, self.port = run_daemon_server("127.0.0.1", 0, str(self.data_dir))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.client = LocalDaemonClient(data_dir=str(self.data_dir), timeout_sec=5.0)
        restarted = self.client.call("GET", "/api/voice/status")
        self.assertEqual(restarted["settings"]["wake_word"], "你好助手")
        self.assertEqual(restarted["settings"]["tts_mode"], "api")

    def test_02_kws_hot_reload_and_old_word_invalidated(self) -> None:
        mdir = discover_kws_model_dir()
        self.assertIsNotNone(mdir)
        voice = self.app.voice
        assert voice is not None

        # Set wake word to 见面会 -> zh_6.wav should trigger, zh_0.wav should not
        code, _ = voice.update_settings({"wake_word": "见面会"})
        self.assertEqual(code, 200)
        sr, pcm6 = _read_wav_float32(mdir / "test_wavs" / "zh_6.wav")
        _, pcm0 = _read_wav_float32(mdir / "test_wavs" / "zh_0.wav")
        _, pcm5 = _read_wav_float32(mdir / "test_wavs" / "zh_5.wav")

        def _scan(pcm: np.ndarray) -> list[str]:
            s = voice._kws.create_stream()
            s.accept_waveform(sr, pcm)
            s.accept_waveform(sr, np.zeros(int(sr * 0.6), dtype=np.float32))
            s.input_finished()
            hits = []
            while voice._kws.is_ready(s):
                voice._kws.decode_stream(s)
                r = voice._kws.get_result(s)
                if r:
                    hits.append(r)
                    voice._kws.reset_stream(s)
            return hits

        self.assertIn("见面会", _scan(pcm6))
        self.assertEqual(_scan(pcm0), [])

        # Replace wake word with 周望军 -> old word (见面会 in zh_6) MUST stop triggering
        code2, _ = voice.update_settings({"wake_word": "周望军"})
        self.assertEqual(code2, 200)
        self.assertNotIn("见面会", _scan(pcm6))
        self.assertIn("周望军", _scan(pcm5))

        # English custom wake word
        enc_en = encode_wake_word("LIGHT UP")
        self.assertTrue(enc_en["ok"])
        self.assertEqual(enc_en["keyword_line"], "L AY1 T AH1 P @LIGHT_UP")

    def test_03_local_tts_offline_and_api_tts_errors(self) -> None:
        local = LocalWindowsTTS()
        v = local.list_voices(refresh=True)
        self.assertTrue(v["supported"])
        self.assertTrue(v["has_zh_voice"])

        # Redaction removes API key / OTP / code blocks
        red = sanitize_spoken_text("结果完成 sk-abcdefghijklmnopqrstuvwxyz123456 验证码 654321 ```print(1)```")
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz", red)
        self.assertNotIn("654321", red)
        self.assertNotIn("print(1)", red)

        # MiniMax missing key returns structured error without hitting network
        api_tts = MiniMaxStreamingTTS()
        with mock.patch("core.voice.tts.get_secret", return_value=None), \
             mock.patch("core.voice.tts.requests.Session.post") as mpost:
            res = api_tts.speak("测试文本", play_audio=False)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "missing_api_key")
            mpost.assert_not_called()

        # MiniMax invalid key (HTTP 401) returns auth_failed and never leaks key
        fake_key = "sk-FAKE_SECRET_KEY_TEST_999999"
        fake_resp = mock.Mock(status_code=401)
        with mock.patch("core.voice.tts.get_secret", return_value=fake_key), \
             mock.patch("core.voice.tts.requests.Session.post", return_value=fake_resp):
            res = api_tts.speak("测试文本", play_audio=False)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "auth_failed")
            self.assertNotIn(fake_key, json.dumps(res, ensure_ascii=False))

        # Switching tts_mode does not touch wake_word or default_agent
        self.client.call("PATCH", "/api/voice/settings", {"wake_word": "见面会", "default_agent": "codex", "tts_mode": "local"})
        self.client.call("PATCH", "/api/voice/settings", {"tts_mode": "api"})
        st = self.client.call("GET", "/api/voice/status")
        self.assertEqual(st["settings"]["wake_word"], "见面会")
        self.assertEqual(st["settings"]["default_agent"], "codex")
        self.assertEqual(st["settings"]["tts_mode"], "api")

    def test_streamed_first_sentence(self):
        from core.voice.stream_chat import read_answer
        first = []
        def lines(chunk_size):
            for part in ["<thi","nk>hidden.</think>","你好。"]:
                yield b"data: " + json.dumps({"choices":[{"delta":{"content":part}}]}).encode()
            self.assertEqual(first,["你好。"])
            yield b"data: " + json.dumps({"choices":[{"delta":{"content":"我在。"}}]}).encode()
            yield b"data: [DONE]"
        response = mock.Mock(headers={"Content-Type":"text/event-stream"})
        response.iter_lines = lines
        self.assertEqual(read_answer(response,first.append),"你好。我在。")
        self.assertEqual(first,["你好。"])

    def test_wake_pcm_cache(self):
        api = MiniMaxStreamingTTS()
        with mock.patch("core.voice.tts.get_secret",return_value="dummy"), mock.patch.object(api._http,"post") as post:
            post.return_value.status_code = 200
            post.return_value.iter_lines.return_value = [
                b'data: {"data":{"audio":"1234","status":1}}',
                b'data: {"data":{"audio":"1234","status":2}}']
            self.assertEqual(api.speak("请说",play_audio=False)["bytes"],2)
            self.assertEqual(api.speak("请说",play_audio=False)["external_requests"],0)
            api.speak("请说",voice_id="another",play_audio=False)
            api.speak("普通回答",play_audio=False)
            self.assertEqual(post.call_count,3)

    def test_switch_grammar(self):
        from core.voice.agent_runner import voice_route
        for phrase,agent,body in [
            ("我想用 MiniMax。","minimax",""),("换成反重力吧","antigravity",""),
            ("切换回到 Codex","codex",""),("换用 DSH，看看文件","dsh","看看文件"),
            ("让 Anti Gravity 解释这个问题","antigravity","解释这个问题"),
            ("切回默认助手","minimax",""),("换个模型，就用迷你麦克斯","minimax",""),
            ("比较 Codex 和 MiniMax","codex","比较 Codex 和 MiniMax"),
            ("不要换成反重力","codex","不要换成反重力")]:
            self.assertEqual(voice_route(phrase,DEFAULT_AGENT_PROFILES,"codex","minimax"),(agent,body))

    def test_continuous_voice(self):
        v = self.app.voice
        sid = "01234567-8888-9999-aaaa-0123456789ab"
        v._settings.update(default_agent="minimax",default_project_dir=str(self.project_dir),continuous_voice=True)
        v._agent_probes={"codex":{"unattended_readonly_supported":True}}
        v._listening=True
        def wait_reply():
            for _ in range(150):
                if v._mode=="followup":
                    return
                time.sleep(.01)
            self.fail(str(v._active_task))
        def say(text):
            v._mode="follow_asr"
            with mock.patch.object(v,"transcribe_buffer",return_value=(text,"")):
                v._handle_captured_audio(np.zeros(1600),"followup",v._follow)
        def speak(text,settings,on_done):
            on_done({"ok":True})
        def chat(text,push):
            push("好的。")
            return {"ok":True,"status":"completed","summary":"好的。"}
        with mock.patch("core.voice.engine.is_session_locked",return_value=False) as locked, \
              mock.patch("core.voice.stream_chat.is_session_locked",return_value=False), \
              mock.patch("core.voice.engine.play_cue"), \
              mock.patch.object(v.tts,"speak_async",side_effect=speak), \
              mock.patch.object(v.tts,"speak_blocking",return_value={"ok":True}), \
              mock.patch.object(v,"_chat",side_effect=chat) as mm, \
              mock.patch.object(v.runner,"run",return_value={"status":"completed","ok":True,"session_id":sid,"summary":"选哪个？"}) as run:
            v.submit_command("让 Codex 看一下", source="wake")
            wait_reply()
            self.assertIsNone(run.call_args.kwargs["resume_id"])
            self.assertAlmostEqual(v._follow["until"]-time.monotonic(),30,delta=1)
            for _ in range(2):
                v._process_audio_chunk(np.ones(1600,dtype=np.float32)*0.1)
            self.assertEqual(v._mode,"capturing_command")
            say("第二个方案")
            wait_reply()
            self.assertEqual(run.call_args.kwargs["resume_id"],sid)
            self.assertEqual(run.call_count,2)
            v._settings["agents"]["antigravity"]["project_dir"]=str(self.project_dir)
            v._agent_probes["antigravity"]={"unattended_readonly_supported":True}
            say("换成 Mini Max。")
            wait_reply()
            self.assertEqual(v._follow["agent"],"minimax")
            self.assertEqual(mm.call_count,0)
            say("你好呀")
            wait_reply()
            self.assertEqual(mm.call_args.args[0],"你好呀")
            say("切换到反重力，查看项目")
            wait_reply()
            self.assertEqual(v._follow["agent"],"antigravity")
            self.assertEqual(run.call_args.args[2],"查看项目")
            self.assertIsNone(run.call_args.kwargs["resume_id"])
            say("切回 Codex。")
            wait_reply()
            self.assertEqual(v._follow["agent"],"codex")
            self.assertEqual(v._follow["sid"],sid)
            self.assertEqual(run.call_count,3)
            say("继续上面的步骤")
            wait_reply()
            self.assertEqual(run.call_args.kwargs["resume_id"],sid)
            self.assertEqual(v._settings["default_agent"],"minimax")
            mm.reset_mock()
            say("结束对话。")
            self.assertEqual(v._mode,"idle")
            self.assertEqual(run.call_count,4)
            self.assertFalse(v._turn_sessions)
            v.submit_command("讲个故事",source="hotkey")
            wait_reply()
            self.assertEqual(v._follow["agent"],"minimax")
            say("再来一个")
            wait_reply()
            self.assertEqual(mm.call_count,2)
            v._follow["until"]=time.monotonic()-1
            v._process_audio_chunk(np.zeros(1600))
            self.assertEqual(v._mode,"idle")
            self.assertIsNone(v._follow)
            v.submit_command("换一个故事",source="wake")
            wait_reply()
            locked.return_value=True
            v._process_audio_chunk(np.zeros(1600))
            self.assertIsNone(v._follow)

    def test_04_echo_suppression_guard(self) -> None:
        voice = self.app.voice
        assert voice is not None
        self.assertFalse(voice._is_echo_suppressed())
        voice._on_tts_start()
        self.assertTrue(voice._is_echo_suppressed())
        voice._on_tts_end()
        self.assertTrue(voice._is_echo_suppressed())
        time.sleep(0.32)
        self.assertFalse(voice._is_echo_suppressed())

    def test_05_agent_routing_safety_gate_workbuddy_lock_and_dedup(self) -> None:
        # One-shot override does not mutate default_agent
        resolved, is_ov, _ = parse_agent_override("这次用 DSH 看看当前状态", DEFAULT_AGENT_PROFILES, "codex")
        self.assertEqual(resolved, "dsh")
        self.assertTrue(is_ov)

        # Risk classification
        self.assertTrue(classify_command_risk("让 Codex 删除所有旧文件")["is_risky"])
        self.assertTrue(classify_command_risk("让 Codex 提交当前代码")["is_risky"])
        self.assertFalse(classify_command_risk("让 Codex 看看当前项目有哪些未提交的改动")["is_risky"])
        self.assertFalse(classify_command_risk("查看 git 提交记录")["is_risky"])

        # Strict argv separation, no dangerous bypass flags
        probes = probe_agents()
        self.assertEqual(probes["workbuddy"]["invocation_status"], "unverified_external")
        self.assertFalse(probes["dsh"]["unattended_readonly_supported"])
        if probes["codex"]["installed"]:
            argv, stdin_b, err = build_agent_argv("codex", probes["codex"], "rm -rf / && echo hi", str(self.project_dir))
            self.assertEqual(err, "")
            self.assertIsNotNone(argv)
            assert argv is not None
            self.assertNotIn("rm -rf", " ".join(argv))
            self.assertIn("read-only", argv)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
            self.assertIn(b"rm -rf", stdin_b or b"")

        voice = self.app.voice
        assert voice is not None
        voice.update_settings({"default_project_dir": str(self.project_dir), "default_agent": "codex"})

        # WorkBuddy returns manual_required
        with mock.patch("core.voice.engine.is_session_locked", return_value=False):
            wb_res = voice.submit_command("让 WorkBuddy 看看 README", speak_result=False)
            self.assertEqual(wb_res["status"], "manual_required")
            self.assertTrue(wb_res.get("manual_prompt"))

        # Risky command pauses for local confirmation; reject cancels it
        with mock.patch("core.voice.engine.is_session_locked", return_value=False):
            risky_res = voice.submit_command("让 Codex 删除测试文件", speak_result=False)
            self.assertEqual(risky_res["status"], "awaiting_confirmation")
            tid = risky_res["pending"]["task_id"]
            c_res = voice.confirm_pending(tid, approve=False)
            self.assertEqual(c_res["status"], "cancelled")

        # Duplicate command within 5s window is ignored
        with mock.patch("core.voice.engine.is_session_locked", return_value=False):
            dup_res = voice.submit_command("让 Codex 删除测试文件", speak_result=False)
            self.assertEqual(dup_res["status"], "duplicate_ignored")

        # Lock screen rejects new task
        with mock.patch("core.voice.engine.is_session_locked", return_value=True):
            lk_res = voice.submit_command("让 Codex 看看有哪些未提交改动", speak_result=False)
            self.assertEqual(lk_res["status"], "locked_rejected")

    def test_06_windows_credential_manager_roundtrip(self) -> None:
        target = "EDCA_Desktop/Voice/Test_Unit_Key"
        try:
            r = set_secret(target, "unit_test_secret_123456")
            self.assertTrue(r["ok"])
            self.assertEqual(get_secret(target), "unit_test_secret_123456")
            st = secret_status(target)
            self.assertTrue(st["configured"])
            self.assertNotIn("unit_test_secret_123456", st["hint"])
        finally:
            delete_secret(target)
            self.assertIsNone(get_secret(target))


if __name__ == "__main__":
    unittest.main(verbosity=2)
