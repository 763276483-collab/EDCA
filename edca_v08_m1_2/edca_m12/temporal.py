"""Fix 1 (Review Section 3): Bi-Temporal Knowledge Cutoff vs Effective Date Resolution.

Enforces strict temporal visibility BEFORE retrieval, so records recorded after the
effective knowledge cutoff NEVER enter:
  - candidate pool
  - raw text fallback
  - clarification prompts / distinguishing cues
  - query/candidate cache keys
  - verified evidence packs

Supports BOTH:
  1. Natural-language temporal perspective recognition (e.g. "3月6日当时已知..." vs "按现在知道的情况，3月6日...")
  2. Explicit snapshot `as_of` cutoff passed by caller/replay harness.
When both exist, knowledge_cutoff = min(explicit_as_of, parsed_knowledge_cutoff).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional


def parse_iso_dt(ts: str) -> datetime:
    s = (ts or "").strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt


def iso_lte(ts_a: Optional[str], ts_b: Optional[str]) -> bool:
    if ts_a is None or ts_b is None:
        return False
    return parse_iso_dt(ts_a) <= parse_iso_dt(ts_b)


def iso_lt(ts_a: Optional[str], ts_b: Optional[str]) -> bool:
    if ts_a is None or ts_b is None:
        return False
    return parse_iso_dt(ts_a) < parse_iso_dt(ts_b)


def iso_min(ts_a: Optional[str], ts_b: Optional[str]) -> Optional[str]:
    if ts_a is None:
        return ts_b
    if ts_b is None:
        return ts_a
    return ts_a if parse_iso_dt(ts_a) <= parse_iso_dt(ts_b) else ts_b


_CHINESE_DIGIT_MAP = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _parse_cn_or_int(s: str) -> Optional[int]:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = _CHINESE_DIGIT_MAP.get(parts[0], 1) if parts[0] else 1
        ones = _CHINESE_DIGIT_MAP.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    if s in _CHINESE_DIGIT_MAP:
        return _CHINESE_DIGIT_MAP[s]
    return None


@dataclass
class TemporalPerspective:
    mode: str                         # "current" | "retrospective_known_now" | "historical_known_then"
    query_time: str                   # Wall-clock time of query
    explicit_as_of: Optional[str]     # Explicit snapshot cutoff if supplied
    parsed_date: Optional[str]        # Date mentioned in query (end of day ISO)
    knowledge_cutoff: str             # HARD visibility boundary for recorded_at <= knowledge_cutoff
    effective_date: str               # Target validity point for valid_from <= effective_date < valid_to
    source: str                       # "default_query_time" | "explicit_as_of" | "nl_historical_known_then" | "nl_retrospective_known_now"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def resolve_temporal_perspective(
    query: str,
    query_time: str,
    explicit_as_of: Optional[str] = None,
    tz_offset: str = "+08:00",
) -> TemporalPerspective:
    """Resolve both knowledge_cutoff (何时得知) and effective_date (何时生效) strictly from
    query language and explicit_as_of without touching any query IDs or gold labels.
    """
    base_cutoff = iso_min(query_time, explicit_as_of) or query_time
    base_dt = parse_iso_dt(query_time)

    # Match Arabic or Chinese month/day (optional year), e.g., "3月6日", "2026年3月6日", "三月六日"
    m_date = re.search(
        r"(?:(20\d{2})年)?(\d{1,2}|十[一二]|[一二三四五六七八九十])月(\d{1,2}|[二三]?十[一二三四五六七八九]?|[一二三四五六七八九])[日号]",
        query,
    )
    parsed_date: Optional[str] = None
    if m_date:
        y = int(m_date.group(1)) if m_date.group(1) else base_dt.year
        mo = _parse_cn_or_int(m_date.group(2))
        d = _parse_cn_or_int(m_date.group(3))
        if mo is not None and d is not None and 1 <= mo <= 12 and 1 <= d <= 31:
            parsed_date = f"{y:04d}-{mo:02d}-{d:02d}T23:59:59{tz_offset}"

    known_then_cue = bool(
        re.search(r"(当时已知|当时知道|那时已知|那时你知道|截止当时|在当时看|当时掌握|当时收到的消息)", query)
    )
    known_now_cue = bool(
        re.search(r"(按现在知道|现在回看|以现在所知|根据后来的说明|事后来看|按目前知道)", query)
    )

    if parsed_date is not None and known_then_cue and not known_now_cue:
        # HARD knowledge boundary: cannot see ANY record written after parsed_date!
        kc = iso_min(base_cutoff, parsed_date) or parsed_date
        return TemporalPerspective(
            mode="historical_known_then",
            query_time=query_time,
            explicit_as_of=explicit_as_of,
            parsed_date=parsed_date,
            knowledge_cutoff=kc,
            effective_date=parsed_date,
            source="nl_historical_known_then",
        )

    if parsed_date is not None and known_now_cue:
        # Knowledge cutoff remains base_cutoff (now), while effective_date is the past target date
        return TemporalPerspective(
            mode="retrospective_known_now",
            query_time=query_time,
            explicit_as_of=explicit_as_of,
            parsed_date=parsed_date,
            knowledge_cutoff=base_cutoff,
            effective_date=parsed_date,
            source="nl_retrospective_known_now",
        )

    if explicit_as_of is not None:
        return TemporalPerspective(
            mode="current",
            query_time=query_time,
            explicit_as_of=explicit_as_of,
            parsed_date=parsed_date,
            knowledge_cutoff=base_cutoff,
            effective_date=base_cutoff,
            source="explicit_as_of",
        )

    return TemporalPerspective(
        mode="current",
        query_time=query_time,
        explicit_as_of=None,
        parsed_date=parsed_date,
        knowledge_cutoff=base_cutoff,
        effective_date=parsed_date or base_cutoff,
        source="default_query_time",
    )


def extract_statement_effective_date(text: str, recorded_at: str, tz_offset: str = "+08:00") -> Optional[str]:
    """Extract an explicit effective/occurrence date mentioned inside a memory statement."""
    base_dt = parse_iso_dt(recorded_at)
    m_full = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})[日号]", text)
    if m_full:
        return f"{int(m_full.group(1)):04d}-{int(m_full.group(2)):02d}-{int(m_full.group(3)):02d}T00:00:00{tz_offset}"
    m_md = re.search(
        r"(?:已在|于|在)?(\d{1,2}|十[一二]|[一二三四五六七八九十])月(\d{1,2}|[二三]?十[一二三四五六七八九]?|[一二三四五六七八九])[日号]",
        text,
    )
    if m_md:
        mo = _parse_cn_or_int(m_md.group(1))
        d = _parse_cn_or_int(m_md.group(2))
        if mo is not None and d is not None and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{base_dt.year:04d}-{mo:02d}-{d:02d}T00:00:00{tz_offset}"
    return None
