"""Configuration & 2x2 experimental arm specifications for EDCA v0.8 M1.2."""

from __future__ import annotations

import copy
import json
import os
import platform
import sqlite3
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List


ARM_SPECS: Dict[str, Dict[str, Any]] = {
    "M12_A": {
        "label": "A_common_fixes_only",
        "parser_mode": "legacy",
        "verifier_mode": "single_top1",
        "top_k_verify": 1,
    },
    "M12_B": {
        "label": "B_parser_upgrade_only",
        "parser_mode": "enhanced",
        "verifier_mode": "single_top1",
        "top_k_verify": 1,
    },
    "M12_C": {
        "label": "C_top3_verifier_only",
        "parser_mode": "legacy",
        "verifier_mode": "multi_top3",
        "top_k_verify": 3,
    },
    "M12_D": {
        "label": "D_parser_and_top3_verifier",
        "parser_mode": "enhanced",
        "verifier_mode": "multi_top3",
        "top_k_verify": 3,
    },
    "M12_D_top2": {
        "label": "D_top2_cost_control",
        "parser_mode": "enhanced",
        "verifier_mode": "multi_top2",
        "top_k_verify": 2,
    },
}


@dataclass
class M12Config:
    version: str = "0.8-M1.2"
    base_v08_version: str = "0.8-draft.1"
    timezone_offset: str = "+08:00"
    arm: str = "M12_D"
    parser_mode: str = "enhanced"         # "legacy" | "enhanced"
    verifier_mode: str = "multi_top3"     # "single_top1" | "multi_top2" | "multi_top3"
    top_k_verify: int = 3
    use_bge: bool = True                  # D reference keeps lexical + frozen BGE
    use_uie: bool = False                 # UIE deferred to optional experiments
    enable_history: bool = True
    enable_detail_verification: bool = True
    use_vectorized_numpy: bool = True
    weight_semantic: float = 0.65
    weight_lexical: float = 0.35
    top_k_lexical: int = 12
    top_k_semantic: int = 12
    max_history_turns: int = 6
    history_decay: float = 0.80
    r_min_threshold: float = 0.45
    r_ambiguity_gap: float = 0.10
    budget_limit: int = 256
    budget_unit: str = "chars"
    primary_format: str = "5_field"
    fallback_compress_format: str = "compact"
    bge_model_name: str = "BAAI/bge-small-zh-v1.5"
    bge_query_prefix: str = ""
    bge_pooling: str = "cls"
    bge_normalize: bool = True
    bge_max_length: int = 512
    bge_batch_size: int = 32
    bge_num_threads: int = 4
    bge_device: str = "cpu"

    @classmethod
    def from_json_file(cls, path: str | Path) -> "M12Config":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        cfg = cls()
        cfg.version = raw.get("version", cfg.version)
        cfg.base_v08_version = raw.get("base_v08_version", cfg.base_v08_version)
        cfg.timezone_offset = raw.get("timezone_offset", cfg.timezone_offset)
        ret = raw.get("retrieval", {})
        for k in ("weight_semantic", "weight_lexical", "top_k_lexical", "top_k_semantic", "max_history_turns", "history_decay", "r_min_threshold", "r_ambiguity_gap", "use_vectorized_numpy"):
            if k in ret:
                setattr(cfg, k, ret[k])
        ev = raw.get("evidence", {})
        cfg.budget_limit = ev.get("budget_limit", cfg.budget_limit)
        cfg.budget_unit = ev.get("budget_unit", cfg.budget_unit)
        cfg.primary_format = ev.get("primary_format", cfg.primary_format)
        cfg.fallback_compress_format = ev.get("fallback_compress_format", cfg.fallback_compress_format)
        bge = raw.get("models", {}).get("bge", {})
        cfg.bge_model_name = bge.get("model_name", cfg.bge_model_name)
        cfg.bge_query_prefix = bge.get("query_prefix", cfg.bge_query_prefix)
        cfg.bge_pooling = bge.get("pooling", cfg.bge_pooling)
        cfg.bge_normalize = bge.get("normalize_embeddings", cfg.bge_normalize)
        cfg.bge_max_length = bge.get("max_length", cfg.bge_max_length)
        cfg.bge_batch_size = bge.get("batch_size", cfg.bge_batch_size)
        cfg.bge_num_threads = bge.get("num_threads", cfg.bge_num_threads)
        cfg.bge_device = bge.get("device", cfg.bge_device)
        return cfg

    def with_arm(self, arm_name: str) -> "M12Config":
        if arm_name not in ARM_SPECS:
            raise ValueError(f"Unknown arm {arm_name!r}. Valid: {list(ARM_SPECS)}")
        c = copy.deepcopy(self)
        spec = ARM_SPECS[arm_name]
        c.arm = arm_name
        c.parser_mode = spec["parser_mode"]
        c.verifier_mode = spec["verifier_mode"]
        c.top_k_verify = int(spec["top_k_verify"])
        return c

    def clone(self) -> "M12Config":
        return copy.deepcopy(self)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def env_manifest(self) -> Dict[str, Any]:
        return {
            "m12_version": self.version,
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "arm": self.arm,
            "parser_mode": self.parser_mode,
            "verifier_mode": self.verifier_mode,
            "top_k_verify": self.top_k_verify,
            "use_bge": self.use_bge,
            "use_vectorized_numpy": self.use_vectorized_numpy,
        }
