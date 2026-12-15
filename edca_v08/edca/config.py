"""Centralized configuration and version manifest for EDCA v0.8."""

from __future__ import annotations

import copy
import json
import platform
import sqlite3
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List


@dataclass
class WriteConfig:
    w_d: float = 0.50
    w_b: float = 0.30
    w_u: float = 0.20
    w_threshold: float = 0.50
    summary_min_chars: int = 30
    summary_max_chars: int = 80
    importance_mode: str = "rule"  # "rule" | "model"


@dataclass
class ImpressionConfig:
    min_independent_events: int = 3
    min_ratio: float = 2.0 / 3.0


@dataclass
class RetrievalConfig:
    weight_semantic: float = 0.65
    weight_lexical: float = 0.35
    top_k_per_channel: int = 12
    extra_exact_entity_k: int = 4
    extra_related_k: int = 4
    max_history_turns: int = 6
    history_decay: float = 0.80
    a_topic_switch: float = 0.0
    a_clarify_or_anaphora: float = 0.65
    a_partial_context: float = 0.25
    a_default: float = 0.0
    enable_history: bool = True
    enable_raw_text_channel: bool = True
    enable_semantic_channel: bool = False
    enable_uie_channel: bool = False
    enable_confirmed_relations: bool = True
    enable_embedding_cache: bool = True


@dataclass
class AssociationConfig:
    base_coeff: float = 0.91
    freq_coeff: float = 0.05
    salience_coeff: float = 0.04
    freq_log_cap: int = 1000
    top_groups: int = 3
    enable_association_boost: bool = True


@dataclass
class DecisionConfig:
    r_min_threshold: float = 0.45
    r_ambiguity_gap: float = 0.10
    pending_timeout_minutes: int = 10
    max_clarify_rounds: int = 1
    enable_detail_verification: bool = True
    summary_only_retrieval: bool = False
    direct_top2_bypass: bool = False
    call_value_mode: str = "rule"  # "rule" | "model"


@dataclass
class EvidenceConfig:
    budget_limit: int = 256
    budget_unit: str = "chars"
    test_budgets: List[int] = field(default_factory=lambda: [128, 256, 512])
    llm_mode: str = "preview"


@dataclass
class EDCAConfig:
    version: str = "0.8-draft.1"
    timezone_offset: str = "+08:00"
    write: WriteConfig = field(default_factory=WriteConfig)
    impression: ImpressionConfig = field(default_factory=ImpressionConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    association: AssociationConfig = field(default_factory=AssociationConfig)
    decision: DecisionConfig = field(default_factory=DecisionConfig)
    evidence: EvidenceConfig = field(default_factory=EvidenceConfig)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EDCAConfig":
        cfg = cls()
        if "version" in data:
            cfg.version = data["version"]
        if "timezone_offset" in data:
            cfg.timezone_offset = data["timezone_offset"]
        for section_name, sub_cls in [
            ("write", WriteConfig),
            ("impression", ImpressionConfig),
            ("retrieval", RetrievalConfig),
            ("association", AssociationConfig),
            ("decision", DecisionConfig),
            ("evidence", EvidenceConfig),
        ]:
            if section_name in data and isinstance(data[section_name], dict):
                valid_fields = {k: v for k, v in data[section_name].items() if hasattr(sub_cls, k)}
                setattr(cfg, section_name, sub_cls(**valid_fields))
        return cfg

    @classmethod
    def from_json_file(cls, path: str | Path) -> "EDCAConfig":
        with open(path, "r", encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def clone(self) -> "EDCAConfig":
        return EDCAConfig.from_dict(copy.deepcopy(self.to_dict()))

    def version_manifest(
        self,
        semantic_plugin: str = "disabled",
        uie_plugin: str = "disabled",
        importance_plugin: str = "rule_w_formula",
        call_value_plugin: str = "rule_baseline",
    ) -> Dict[str, Any]:
        return {
            "edca_version": self.version,
            "python_version": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "semantic_plugin": semantic_plugin,
            "uie_plugin": uie_plugin,
            "importance_plugin": importance_plugin,
            "call_value_plugin": call_value_plugin,
            "budget_unit": self.evidence.budget_unit,
            "llm_mode": self.evidence.llm_mode,
        }
