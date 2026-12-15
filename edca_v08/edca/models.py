"""Core logical data objects defined in EDCA v0.8 Section 2.2 & Section 5."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass
class SourceSpan:
    """Exact Unicode codepoint span [start, end) on unnormalized turn text."""
    turn_id: str
    start: int
    end: int
    excerpt: str
    checksum: str = ""

    def __post_init__(self) -> None:
        if not self.checksum:
            self.checksum = text_sha256(self.excerpt)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SourceSpan":
        return cls(
            turn_id=d["turn_id"],
            start=int(d["start"]),
            end=int(d["end"]),
            excerpt=d["excerpt"],
            checksum=d.get("checksum", ""),
        )


@dataclass
class TurnRecord:
    turn_id: str
    owner_id: str
    space: str
    session_id: str
    actor: str
    text: str
    recorded_at: str
    retention: str = "keep"
    deleted_at: Optional[str] = None
    ext_key: Optional[str] = None


@dataclass
class EventRecord:
    event_id: str
    owner_id: str
    space: str
    kind: str
    body: str
    summary: str
    event_at: Optional[str]
    source_spans: List[SourceSpan]
    status: str = "active"
    actor: str = "user"
    topic: str = "general"
    salience: float = 0.0
    w_score: float = 0.0
    queued_for_structuring: bool = False
    recorded_at: str = ""
    deleted_at: Optional[str] = None


@dataclass
class FactRecord:
    fact_id: str
    event_id: str
    owner_id: str
    space: str
    subject: str
    predicate: str
    value: str
    unit: Optional[str] = None
    polarity: str = "affirmative"
    modality: str = "actual"
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    recorded_at: str = ""
    supersedes: Optional[str] = None
    source_spans: List[SourceSpan] = field(default_factory=list)
    deleted_at: Optional[str] = None


@dataclass
class EdgeRecord:
    edge_id: str
    owner_id: str
    space: str
    from_id: str
    relation: str
    to_id: str
    source_spans: List[SourceSpan] = field(default_factory=list)
    confirmed: bool = True
    scope: str = "local"
    deleted_at: Optional[str] = None


@dataclass
class ImpressionRecord:
    impression_id: str
    owner_id: str
    space: str
    topic: str
    proposition: str
    member_event_ids: List[str]
    exception_ids: List[str]
    missing_count: int
    ratio: float
    as_of: str
    status: str = "candidate"


@dataclass
class CandidateScore:
    event_id: str
    Q: float
    H: float
    R: float
    a_used: float
    best_history_turn_idx: Optional[int]
    lexical_q: Optional[float]
    semantic_q: Optional[float]
    lexical_h: Optional[float]
    semantic_h: Optional[float]
    matched_view: str
    query_variant_used: str = "full"
    exact_anchor: bool = False
    conflict_reason: Optional[str] = None
    topic: str = "general"


@dataclass
class AssociationGroup:
    topic: str
    event_ids: List[str]
    n_distinct_actual: int
    salience: float
    R_group: float
    F_score: float
    A_score: float


@dataclass
class EvidenceItem:
    ref_id: str
    event_id: str
    turn_id: str
    start: int
    end: int
    source_category: str
    recorded_at: str
    event_at: Optional[str]
    excerpt: str
    supported_attribute: str
    cost_units: int
    covered_slots: List[str] = field(default_factory=list)

    def to_external_dict(self) -> Dict[str, Any]:
        """Sanitized structured record safe for external answer model (no raw DB IDs or user IDs)."""
        return {
            "ref": self.ref_id,
            "source_type": self.source_category,
            "event_time": self.event_at,
            "recorded_at": self.recorded_at,
            "supported_slot": self.supported_attribute,
            "quoted_memory_data": self.excerpt,
        }

    def to_external_line(self) -> str:
        """Compact serialized evidence line containing all 5 mandatory Section 5.3 fields."""
        t_str = (self.event_at or self.recorded_at or "")[:10]
        return f"[{self.ref_id}|{self.source_category}|{t_str}|{self.supported_attribute}] {self.excerpt}"


@dataclass
class PendingClarification:
    session_id: str
    owner_id: str
    space: str
    original_question: str
    candidate_event_ids: List[str]
    target_attribute: Optional[str]
    created_at: str
    expires_at: str
    rounds: int = 1


@dataclass
class DecisionOutput:
    query_id: str
    snapshot: Dict[str, Any]
    intent: Dict[str, Any]
    action: str
    reason: str
    activated_event_ids: List[str]
    selected_event_ids: List[str]
    answer_slots: Dict[str, Any]
    evidence: List[EvidenceItem]
    clarification: Optional[Dict[str, Any]]
    associations: List[AssociationGroup]
    candidates: List[CandidateScore]
    cost: Dict[str, Any]
    mode: Dict[str, Any]
    external_payload: Optional[Dict[str, Any]] = None
    query_variants: Dict[str, str] = field(default_factory=dict)
    r_gap: Optional[float] = None
    latency_ms: float = 0.0

    def to_trace_dict(self) -> Dict[str, Any]:
        return {
            "query_id": self.query_id,
            "snapshot": self.snapshot,
            "intent": self.intent,
            "action": self.action,
            "reason": self.reason,
            "activated_event_ids": self.activated_event_ids,
            "selected_event_ids": self.selected_event_ids,
            "answer_slots": self.answer_slots,
            "evidence": [asdict(e) for e in self.evidence],
            "clarification": self.clarification,
            "associations": [asdict(a) for a in self.associations],
            "candidates": [asdict(c) for c in self.candidates[:8]],
            "r_gap": self.r_gap,
            "query_variants": self.query_variants,
            "cost": self.cost,
            "mode": self.mode,
            "latency_ms": round(self.latency_ms, 3),
        }
