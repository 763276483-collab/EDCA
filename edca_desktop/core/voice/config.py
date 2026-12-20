"""Configuration defaults and validation for EDCA Desktop Voice Assistant.

NOTE: wake_word MUST remain empty by default (no hardcoded fixed assistant name).
Users enter their own wake word on first enable; hotkey push-to-talk still works
when wake_word is unconfigured.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

DEFAULT_AGENT_PROFILES: Dict[str, Dict[str, Any]] = {
    "codex": {
        "agent_type": "codex",
        "display_name": "Codex CLI",
        "aliases": ["codex", "考代克斯", "科代克斯", "蔻德克斯", "code x"],
        "project_dir": "",
        "enabled": True,
        "notes": "优先使用 codex exec --json -s read-only，只读沙箱隔离。",
    },
    "antigravity": {
        "agent_type": "antigravity",
        "display_name": "Antigravity (agy)",
        "aliases": ["antigravity", "agy", "反重力", "安提", "阿吉"],
        "project_dir": "",
        "enabled": True,
        "notes": "使用 agy -p --output-format stream-json --sandbox 单次调用。",
    },
    "dsh": {
        "agent_type": "dsh",
        "display_name": "DeepSeek Harness (DSH)",
        "aliases": ["dsh", "deepseek", "deepseek harness", "深度求索", "迪艾斯艾奇"],
        "project_dir": "",
        "enabled": True,
        "notes": "使用 dsh --profile headless --json；未确认只读沙箱前仅限只读检查或需本机确认。",
    },
    "workbuddy": {
        "agent_type": "workbuddy",
        "display_name": "WorkBuddy",
        "aliases": ["workbuddy", "work buddy", "沃克巴迪", "工友"],
        "project_dir": "",
        "enabled": True,
        "notes": "若本机无官方 headless CLI 入口，仅显示未验证外部调用并提供手动复制指令。",
    },
}

MINIMAX_PRESET_VOICES: List[Dict[str, str]] = [
    {"voice_id": "male-qn-qingse", "name": "青涩青年（男声）", "lang": "zh-CN"},
    {"voice_id": "male-qn-jingying", "name": "精英青年（男声）", "lang": "zh-CN"},
    {"voice_id": "male-qn-badao", "name": "霸道青年（男声）", "lang": "zh-CN"},
    {"voice_id": "female-shaonv", "name": "少女音色（女声）", "lang": "zh-CN"},
    {"voice_id": "female-yujie", "name": "御姐音色（女声）", "lang": "zh-CN"},
    {"voice_id": "female-chengshu", "name": "成熟女性（女声）", "lang": "zh-CN"},
    {"voice_id": "female-tianmei", "name": "甜美女性（女声）", "lang": "zh-CN"},
    {"voice_id": "presenter_male", "name": "男性播音员", "lang": "zh-CN"},
    {"voice_id": "presenter_female", "name": "女性播音员", "lang": "zh-CN"},
]

MINIMAX_REGIONS: Dict[str, str] = {
    "cn": "https://api.minimaxi.com/v1/t2a_v2",
    "intl": "https://api.minimax.io/v1/t2a_v2",
}

MINIMAX_MODELS: List[str] = [
    "speech-2.8-hd",
    "speech-2.8-turbo",
    "speech-2.6-hd",
    "speech-02-hd",
    "speech-02-turbo",
]


def default_voice_settings() -> Dict[str, Any]:
    return {
        "enabled": False,
        "wake_enabled": False,
        "continuous_voice": True,
        "followup_seconds": 30,
        "wake_word": "",
        "wake_keywords_score": 1.5,
        "wake_keywords_threshold": 0.25,
        "mic_device": None,
        "hotkey": "Ctrl+Alt+V",
        "vad_silence_ms": 1100,
        "max_command_sec": 12,
        "two_step_timeout_sec": 8,
        "echo_suppress_mode": "pause_during_tts",
        "lock_screen_policy": "minimal_notice",
        "chat_memory": True,
        "chat_auto_save": True,
        "default_agent": "codex",
        "default_project_dir": "",
        "confirm_risky_ops": True,
        "allow_unattended_readonly": True,
        "agents": copy.deepcopy(DEFAULT_AGENT_PROFILES),
        # Peer TTS modes: "local" (default, offline) or "api" (MiniMax streaming)
        "tts_mode": "local",
        "tts_local_voice": "",
        "tts_minimax_region": "cn",
        "tts_minimax_model": "speech-02-hd",
        "tts_minimax_voice": "male-qn-qingse",
        "tts_rate": 1.0,
        "tts_volume": 0.9,
        "tts_max_spoken_chars": 220,
        # Optional model path overrides
        "kws_model_dir": "",
        "asr_model_dir": "",
        # Hard privacy default: never write raw microphone audio to disk
        "persist_raw_audio": False,
    }


def merge_voice_settings(stored: Any) -> Dict[str, Any]:
    base = default_voice_settings()
    if not isinstance(stored, dict):
        return base
    for key, val in stored.items():
        if key == "agents" and isinstance(val, dict):
            merged_agents = copy.deepcopy(DEFAULT_AGENT_PROFILES)
            for aid, prof in val.items():
                if isinstance(prof, dict):
                    if aid in merged_agents:
                        merged_agents[aid].update(prof)
                    else:
                        merged_agents[aid] = prof
            base["agents"] = merged_agents
        elif key in base:
            base[key] = val
    # Enforce hard safety/privacy invariants
    if base.get("tts_mode") not in ("local", "api"):
        base["tts_mode"] = "local"
    if base.get("tts_minimax_region") not in MINIMAX_REGIONS:
        base["tts_minimax_region"] = "cn"
    if base.get("lock_screen_policy") not in ("minimal_notice", "silent_reject"):
        base["lock_screen_policy"] = "minimal_notice"
    base["persist_raw_audio"] = False
    try:
        base["tts_rate"] = max(0.5, min(2.0, float(base.get("tts_rate", 1.0))))
    except Exception:
        base["tts_rate"] = 1.0
    try:
        base["tts_volume"] = max(0.0, min(1.0, float(base.get("tts_volume", 0.9))))
    except Exception:
        base["tts_volume"] = 0.9
    return base
