"""In-memory wake-word configuration and service/session integration tests."""
import unittest
from pathlib import Path
from unittest.mock import Mock

from core.desktop_assistant.models import AssistantConfig, DEFAULT_CONFIG
from core.desktop_assistant.service import DesktopAssistantService
from core.desktop_assistant.skydive_session import SkydiveSessionService


KEY = "desktop_assistant_wake_word"


class TestWakeSettings(unittest.TestCase):
    def setUp(self):
        self.settings = {"desktop_assistant_enabled": True, "desktop_assistant_engine": "skydive_voice"}
        state = Mock()
        state.exists.return_value = False
        self.service = DesktopAssistantService(
            data_dir=Path("."), state_file=state,
            get_settings=self.settings.copy, update_settings=self.settings.update,
        )
        self.addCleanup(self.service.close)

    def test_defaults_and_round_trip(self):
        self.assertEqual(DEFAULT_CONFIG[KEY], "龙龙")
        for value in (None, "", "停", "stop", "取消", "a b"):
            self.assertEqual(AssistantConfig.from_settings({KEY: value}).wake_word, "龙龙")
        self.assertEqual(self.service.get_skydive_status()["wake_word"], "龙龙")
        for word in ("小飞", "MiniSky", "小星2", "Ab1234567890", "龙龙"):
            result = self.service.update_config({KEY: f" {word} "})
            self.assertTrue(result["ok"])
            self.assertEqual(self.settings[KEY], word)
            self.assertEqual(result["config"]["wake_word"], word)
            self.assertEqual(result["status"]["wake_word"], word)
            self.assertEqual(result["status"]["skydive"]["wake_word"], word)
            self.assertEqual(self.service.get_config().to_settings_patch()[KEY], word)
            self.assertNotIn("wake_word", self.service.get_status(remote=True))

    def test_invalid_patch_is_not_partially_applied(self):
        before = self.settings.copy()
        for invalid in (None, True, 44, [], "", "小", "a" * 13, "hello world", "小飞！",
                        "停止", "取消", "停下", "STOP", "Cancel", "确认", "别动", "取消操作",
                        "不要", "先不", "请不要", "禁止", "取消这次操作", "输入", "点击", "帮我"):
            with self.subTest(word=invalid):
                result = self.service.update_config({KEY: invalid, "desktop_assistant_ptt_hotkey": "F9"})
                self.assertEqual(result, {"ok": False, "error": "invalid_wake_word"})
                self.assertEqual(self.settings, before)

    def test_followup_setting_persists_and_rejects_non_boolean(self):
        key = "desktop_assistant_followup"
        self.assertTrue(self.service.get_config().followup)
        for value in (False, True):
            result = self.service.update_config({key: value})
            self.assertTrue(result["ok"])
            self.assertIs(result["status"]["followup"], value)
            self.assertIs(self.service.get_config().to_settings_patch()[key], value)
        self.assertFalse(self.service.update_config({key: "false"})["ok"])

    def test_display_positions_are_validated_and_survive_a_new_config(self):
        first, second = "desktop_assistant_ball_position", "desktop_assistant_card_position"
        self.assertTrue(self.service.update_config({first: {"x": -1300, "y": 24}, second: {"x": 0, "y": 80}})["ok"])
        config = AssistantConfig.from_settings(self.settings)
        self.assertEqual(config.ball_position, {"x": -1300, "y": 24})
        self.assertEqual(config.card_position, {"x": 0, "y": 80})
        for pos in ([], {"x": True, "y": 0}, {"x": 2**32, "y": 0}, {"y": 24}):
            self.assertFalse(self.service.update_config({first: pos})["ok"])
        result = self.service.update_config({first: None, second: None})
        self.assertIsNone(result["status"]["ball_position"])
        self.assertIsNone(result["status"]["card_position"])

    def test_running_session_changes_without_reopening_microphone_or_executor(self):
        exe = Mock(running=True)
        exe.start.return_value = {"ok": True}
        exe.send_command.return_value = {"ok": True, "data": {}}
        voice = Mock()
        voice.status.return_value = {"asr": {"available": True}, "continuous_enabled": True}
        voice.set_continuous.return_value = {"ok": True, "continuous_enabled": True}
        sky = SkydiveSessionService(client=exe, voice=voice)
        self.service._skydive = sky
        self.settings[KEY] = "小飞"
        started = self.service.start_skydive(start_mic=True, continuous_voice=True)
        self.assertTrue(started["ok"])
        self.assertEqual(started["status"]["wake_word"], "小飞")
        self.assertEqual(sky.execute_voice_command("小飞")["status"], "wake_only")
        voice.reset_mock()
        exe.reset_mock()
        result = self.service.update_config({KEY: "蓝风铃"})
        current = result["status"]["skydive"]
        self.assertEqual(current["session_id"], started["session_id"])
        self.assertEqual(current["wake_word"], "蓝风铃")
        self.assertFalse(current["wake_pending"])
        self.assertTrue(current["continuous_voice"])
        self.assertEqual(sky.execute_voice_command("小飞，几点了")["status"], "ignored_background")
        self.assertEqual(sky.execute_voice_command("蓝风铃")["status"], "wake_only")
        voice.set_continuous.assert_not_called()
        voice.stop_stream.assert_not_called()
        exe.start.assert_not_called()
        exe.close.assert_not_called()
