"""Configuration & safety defaults for EDCA Experience Learning (Harness² integration).

All secrets are omitted from persisted config files; paid model calls are disabled by default.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_TOPICS: List[str] = [
    "ai-memory",
    "retrieval-augmented-generation",
    "agent-tools",
    "context-engineering",
    "agent-harness",
]

DEFAULT_WATCHLIST: List[str] = [
    "google-research/harness2",
]

DEFAULT_OSI_LICENSES: List[str] = [
    "Apache-2.0",
    "MIT",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "MPL-2.0",
    "ISC",
    "GPL-3.0",
    "LGPL-3.0",
    "Unlicense",
]


@dataclass
class LearnConfig:
    enabled: bool = False
    allow_paid_model_calls: bool = False
    summary_provider: str = "static"
    summary_backup: str = "static"
    summary_model: str = ""
    summary_port: int = 11434
    summary_cloud_consent: bool = False
    daily_time_local: str = "09:00"
    local_tz_offset_hours: int = 8
    schedule_enabled: bool = False
    topics: List[str] = field(default_factory=lambda: list(DEFAULT_TOPICS))
    watchlist: List[str] = field(default_factory=lambda: list(DEFAULT_WATCHLIST))
    allowed_licenses: List[str] = field(default_factory=lambda: list(DEFAULT_OSI_LICENSES))
    top_leaderboard_n: int = 5
    max_deep_read_per_day: int = 3
    snapshot_window_tolerance_minutes: int = 30
    evidence_budget_chars: int = 256
    # Worker / Harness² execution caps (first version: single concurrency, max k=2)
    max_concurrency: int = 1
    max_candidates_k: int = 2
    max_total_calls: int = 20
    max_job_timeout_s: int = 120
    max_retries: int = 1
    max_cost_usd: float = 0.0
    max_message_bytes: int = 65536
    # Linux Python 3.12 WSL2 + bwrap runtime paths (all on D: drive by local convention)
    wsl_distro: str = "Ubuntu"
    wsl_runtime_dir: str = "/mnt/d/EDCA_Harness2_Runtime"
    wsl_harness2_dir: str = "/mnt/d/EDCA_Desktop_Release/edca_desktop/third_party/harness2"
    require_sandbox_isolation: bool = True
    # Host proxy allowlist for optional future model calls (never sends private personal data)
    allowed_model_endpoints: List[str] = field(default_factory=list)
    allowed_model_ids: List[str] = field(default_factory=list)
    # Optional legacy 9-param LR gate path (read-only seam; not required in EDCA Desktop v0.9)
    legacy_lr_weights_path: str = ""
    github_api_base: str = "https://api.github.com"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]]) -> "LearnConfig":
        if not isinstance(raw, dict):
            return cls()
        base = asdict(cls())
        for k in list(base.keys()):
            if k in raw and raw[k] is not None:
                base[k] = raw[k]
        from .summary_agents import PROVIDERS
        if base["summary_backup"] not in ("static", *PROVIDERS):
            raise ValueError("备用引擎无效")
        if base["summary_provider"] not in ("static","local","minimax", *PROVIDERS):
            raise ValueError("未知总结方式")
        import re
        if type(base["summary_port"]) is not int or not 1024 <= base["summary_port"] <= 65535:
            raise ValueError("本机模型端口无效")
        if base["summary_provider"] in PROVIDERS:
            if not re.fullmatch(r"[A-Za-z0-9_./:@+ -]{0,160}",base["summary_model"]):
                raise ValueError("模型名称无效")
        elif base["summary_provider"] != "static" and not re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,160}",base["summary_model"]):
            raise ValueError("请选择有效模型")
        if base["summary_backup"] != "static" and base["summary_provider"] in ("static","local",base["summary_backup"]):
            raise ValueError("备用引擎须与云端主引擎不同")
        if base["summary_provider"] in PROVIDERS:
            if base["summary_cloud_consent"] is not True:
                raise ValueError("请先授权发送公开源码片段")
        elif base["summary_provider"] == "minimax":
            if base["summary_cloud_consent"] is not True or not base["summary_model"].startswith("MiniMax-"):
                raise ValueError("请确认 MiniMax 模型及云端费用")
        else:
            base["summary_cloud_consent"] = False
        # Hard safety clamps
        base["max_concurrency"] = 1
        base["max_candidates_k"] = max(1, min(2, int(base["max_candidates_k"])))
        base["max_total_calls"] = max(1, min(200, int(base["max_total_calls"])))
        base["max_job_timeout_s"] = max(5, min(600, int(base["max_job_timeout_s"])))
        base["max_retries"] = max(0, min(2, int(base["max_retries"])))
        base["max_cost_usd"] = max(0.0, float(base["max_cost_usd"]))
        if not bool(base["allow_paid_model_calls"]):
            base["max_cost_usd"] = 0.0
        base["evidence_budget_chars"] = max(64, min(256, int(base["evidence_budget_chars"])))
        base["top_leaderboard_n"] = max(1, min(20, int(base["top_leaderboard_n"])))
        base["max_deep_read_per_day"] = max(0, min(10, int(base["max_deep_read_per_day"])))
        base["snapshot_window_tolerance_minutes"] = max(5, min(60, int(base["snapshot_window_tolerance_minutes"])))
        base["max_message_bytes"] = max(4096, min(262144, int(base["max_message_bytes"])))
        return cls(**base)


def config_file_path(data_dir: Path) -> Path:
    p = Path(data_dir) / "learn" / "learn_config.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_learn_config(data_dir: Path) -> LearnConfig:
    p = config_file_path(data_dir)
    if not p.is_file():
        return LearnConfig()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return LearnConfig.from_dict(raw)
    except Exception:
        return LearnConfig()


def save_learn_config(data_dir: Path, cfg: LearnConfig) -> LearnConfig:
    p = config_file_path(data_dir)
    clean = LearnConfig.from_dict(cfg.to_dict())
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(p))
    return clean
