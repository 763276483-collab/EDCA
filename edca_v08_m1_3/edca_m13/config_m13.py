"""Configuration loader and condition specs for EDCA v0.8 M1.3."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import sqlite3
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional


CONDITION_SPECS: Dict[str, Dict[str, Any]] = {
    "N": {"inject_records": False, "source_mode": "none", "max_k": 0},
    "V": {"inject_records": True, "source_mode": "m12_b_verified", "max_k": 1},
    "K2": {"inject_records": True, "source_mode": "fixed_d_topk", "max_k": 2},
    "K3": {"inject_records": True, "source_mode": "fixed_d_topk", "max_k": 3},
    "F": {"inject_records": True, "source_mode": "full_visible_history", "max_k": None},
}


@dataclass
class M13Config:
    version: str = "0.8-M1.3"
    timezone_offset: str = "+08:00"
    seed: int = 42
    budget_chars: int = 256
    max_single_record_chars: int = 220
    full_history_max_chars: int = 24000
    weight_semantic: float = 0.65
    weight_lexical: float = 0.35
    top_k_lexical: int = 12
    top_k_semantic: int = 12
    max_history_turns: int = 6
    history_decay: float = 0.80
    use_vectorized_numpy: bool = True
    bge_model_name: str = "BAAI/bge-small-zh-v1.5"
    bge_query_prefix: str = ""
    bge_pooling: str = "cls"
    bge_normalize: bool = True
    bge_max_length: int = 512
    bge_batch_size: int = 32
    bge_num_threads: int = 4
    bge_device: str = "cpu"
    subagent_name: str = "hydrogen"
    reader_prompt_path: str = "prompts/EDCA-Hydrogen-Reader.md"
    temperature: float = 0.0
    max_output_tokens: int = 256
    total_logical_request_cap: int = 382
    bootstrap_resamples: int = 5000
    bootstrap_seed: int = 42
    pricing_per_million: Dict[str, Optional[float]] = field(
        default_factory=lambda: {"input_uncached": None, "input_cached": None, "output": None, "reasoning": None}
    )

    @classmethod
    def from_json_file(cls, path: str | Path) -> "M13Config":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        cfg = cls()
        cfg.version = raw.get("version", cfg.version)
        cfg.timezone_offset = raw.get("timezone_offset", cfg.timezone_offset)
        cfg.seed = int(raw.get("seed", cfg.seed))
        ret = raw.get("retrieval", {})
        for k in (
            "weight_semantic", "weight_lexical", "top_k_lexical", "top_k_semantic",
            "max_history_turns", "history_decay", "use_vectorized_numpy",
            "bge_model_name", "bge_query_prefix", "bge_pooling", "bge_normalize",
            "bge_max_length", "bge_batch_size", "bge_num_threads", "bge_device",
        ):
            if k in ret:
                setattr(cfg, k, ret[k])
        pk = raw.get("packing", {})
        cfg.budget_chars = int(pk.get("budget_chars", cfg.budget_chars))
        cfg.max_single_record_chars = int(pk.get("max_single_record_chars", cfg.max_single_record_chars))
        f_spec = raw.get("conditions", {}).get("F", {})
        cfg.full_history_max_chars = int(f_spec.get("max_context_chars", cfg.full_history_max_chars))
        hy = raw.get("hydrogen", {})
        cfg.subagent_name = hy.get("subagent_name", cfg.subagent_name)
        cfg.reader_prompt_path = hy.get("reader_prompt_path", cfg.reader_prompt_path)
        cfg.temperature = float(hy.get("temperature", cfg.temperature))
        cfg.max_output_tokens = int(hy.get("max_output_tokens", cfg.max_output_tokens))
        eb = raw.get("execution_budget", {})
        cfg.total_logical_request_cap = int(eb.get("total_logical_request_cap", cfg.total_logical_request_cap))
        ev = raw.get("evaluation", {})
        cfg.bootstrap_resamples = int(ev.get("bootstrap_resamples", cfg.bootstrap_resamples))
        cfg.bootstrap_seed = int(ev.get("bootstrap_seed", cfg.bootstrap_seed))
        if "pricing_per_million" in ev:
            cfg.pricing_per_million = {
                k: ev["pricing_per_million"].get(k) for k in ("input_uncached", "input_cached", "output", "reasoning")
            }
        return cfg

    def clone(self) -> "M13Config":
        return copy.deepcopy(self)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def config_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]

    def env_manifest(self) -> Dict[str, Any]:
        return {
            "m13_version": self.version,
            "config_hash": self.config_hash(),
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "budget_chars": self.budget_chars,
            "bge_model": self.bge_model_name,
            "subagent_name": self.subagent_name,
            "seed": self.seed,
        }
