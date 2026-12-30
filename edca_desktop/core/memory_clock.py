"""Clock rules shared by EDCA's hot index, SQLite scan and final delivery.

K is the time through which records may be known. V is the time at which
the facts must hold. A natural calendar day includes its last microsecond,
whereas the API's explicit date is an exact midnight snapshot. Never float
an invalid timestamp to the present. No database or query text is cached.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional


_LOCAL = timezone(timedelta(hours=8))
_OFFSET = r"[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]"
_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.([0-9]{1,6}))?)?"
    r"(?:[Zz]|" + _OFFSET + r")?)?"
)


def parse_iso_dt(value) -> datetime:
    """Strict ISO subset. Normalize fractional widths unsupported by Python 3.9."""
    try:
        if isinstance(value, datetime):
            dt = value
        else:
            match = _STAMP.fullmatch(value) if isinstance(value, str) and len(value) <= 35 else None
            if match is None:
                raise ValueError()
            fraction = match[1]
            if fraction and len(fraction) not in (3, 6):
                value = value[:match.end(1)] + "0" * (6 - len(fraction)) + value[match.end(1):]
            if value.endswith(("Z", "z")):
                value = value[:-1] + "+00:00"
            dt = datetime.fromisoformat(value)
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=_LOCAL)
        if dt.year in (1, 9999):
            dt.astimezone(timezone.utc)  # ensure a UTC instant exists
        return dt
    except (ValueError, TypeError, OverflowError, NotImplementedError):
        raise ValueError("请提供有效的 ISO 日期或时间") from None


def checked_as_of(value) -> str:
    """Public API accepts strings only, including date-only local midnight."""
    if not isinstance(value, str):
        raise ValueError("请提供 ISO 日期或时间")
    return parse_iso_dt(value).isoformat()


def safe_parse_dt(value) -> Optional[datetime]:
    try:
        return parse_iso_dt(value)
    except ValueError:
        return None


def iso_lte(ts_a, ts_b) -> bool:
    """Fail closed for a corrupt record or missing cutoff, even on equality."""
    try:
        return parse_iso_dt(ts_a) <= parse_iso_dt(ts_b)
    except ValueError:
        return False


@dataclass(frozen=True)
class TemporalPerspective:
    # Preserve the fields used by edca_m12 consumers without requiring the
    # frozen retrieval package when SQLite or an isolated index starts up.
    mode: str
    query_time: str
    explicit_as_of: Optional[str]
    parsed_date: Optional[str]
    knowledge_cutoff: str
    effective_date: str
    source: str

    def to_dict(self):
        return asdict(self)


_CN = "零〇一二两三四五六七八九"
_DIGIT = str.maketrans(_CN, "001223456789")
_NUMBER = rf"[0-9{_CN}十]{{1,4}}"
_FULLWIDTH = str.maketrans("０１２３４５６７８９：－／", "0123456789:-/")
_YEAR = {"前": -2, "去": -1, "上": -1, "本": 0, "今": 0, "明": 1, "后": 2}
_RELATIVE = {"前天": -2, "昨天": -1, "昨日": -1, "今天": 0, "今日": 0,
             "明天": 1, "明日": 1, "后天": 2}
_DAY = re.compile(
    rf"(?<![0-9{_CN}十])(?:(?:([0-9{_CN}]{{1,6}}|[前去上本今明后])\s*年\s*)?"
    rf"({_NUMBER})\s*月\s*({_NUMBER})\s*[日号]"
    r"|([0-9]{4})\s*([-/])\s*([0-9]{1,4})\s*\5\s*([0-9]{1,4})(?![0-9])"
    r"|(" + "|".join(_RELATIVE) + r"))"
)
_PERIOD = re.compile(r"\s*(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)")
_CLOCK = re.compile(
    r"(?:[Tt](?=[0-9])|\s*(?=[0-9]+:))([0-9]{1,2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]+)?)?(?:[Zz]|[+-][0-9]+:[0-9]+)?)(?![0-9:Zz+-]|\.[0-9])"
)
_CN_CLOCK = re.compile(
    rf"\s*({_NUMBER})\s*[点时]\s*(?:(半|一刻|三刻)|({_NUMBER})(?:\s*分(?:\s*({_NUMBER})\s*秒)?)?|整|正)?"
)
_CLOCK_PREFIX = re.compile(r"[Tt][0-9]|\s*[0-9]+[:点时]")
_THEN = re.compile(
    r"(?:当|那)时(?:你|我们?)?(?:已经|就)?(?:已知|知道|掌握|收到的消息|所知)|截止当时|在当时看"
)
_NOW = re.compile(r"按现在知道|现在回看|以现在所知|根据后来的说明|事后来看|按目前知道")
_UNTIL = re.compile(r"(?:截至(?:到)?|截止[至到于]?|\bas\s+of)\s*:?\s*$", re.I)
_THROUGH = re.compile(r"\s*(?:为止|截止时)")
_LOOKBACK = re.compile(r"(?:回看|回溯(?:到)?|还原到|回到)\s*[:，,]?\s*$")
_EFFECTIVE = re.compile(
    r"\s*(?:为准|时点|的?(?:配置|记忆|版本)?快照|(?:当时|那时|时)的(?:配置|约定|状态|规则|设置|版本)|"
    r"(?:当日|当天|那天|当时|时)?的?(?:仍然?|正在)?(?:有效|生效|适用)的?"
    r"(?:配置|约定|状态|规则|设置|参数|偏好|方案|版本|政策|标准|权限|记录|记忆))"
)
_EXCLUSIVE = re.compile(
    r"\s*(?:之前|以前|前)(?=\s*(?:$|[，,。；;:？?!！]|的?(?:配置|约定|已知|有效|版本|状态|规则|默认)))"
)
_RANGE = re.compile(r"\s*(?:至|到|[-~～—–])\s*")
_FILE_TAIL = re.compile(r"[\\/_]|\.[A-Za-z0-9]")
_BEFORE = re.compile(r"\s*(?:之前|以前|前(?!后|端|台|往|沿|景|缀|置|言|文))")


def _number(word: str) -> int:
    word = word.translate(_DIGIT)
    if "十" not in word:
        if len(word) > 2:
            raise ValueError()
        return int(word)
    tens, _, ones = word.partition("十")
    if len(tens) > 1 or len(ones) > 1 or tens == "0" or ones == "0":
        raise ValueError()
    return int(tens or "1") * 10 + int(ones or "0")


def _clock_tokens(text, pos):
    part = _PERIOD.match(text, pos)
    if part:
        pos = part.end()
    stamp = _CLOCK.match(text, pos)
    chinese = None if stamp else _CN_CLOCK.match(text, pos)
    return part, stamp, chinese


def _wall_clock(date, text, pos, tz_offset):
    part, stamp, chinese = _clock_tokens(text, pos)
    if stamp:
        time = stamp[1]
        if time[1] == ":":
            time = "0" + time
        if not re.search(r"[Zz+-]", time):
            time += tz_offset
        date = parse_iso_dt(date.date().isoformat() + "T" + time)
        pos = stamp.end()
    elif chinese:
        minute = ({"半": 30, "一刻": 15, "三刻": 45}[chinese[2]]
                  if chinese[2] else _number(chinese[3] or "0"))
        date = date.replace(hour=_number(chinese[1]), minute=minute, second=_number(chinese[4] or "0"))
        pos = chinese.end()
    elif part or _CLOCK_PREFIX.match(text, pos):
        raise ValueError()
    else:
        return date, pos, False
    if part:
        if date.hour > 12 or (date.hour == 12 and part[1] == "晚上"):
            raise ValueError()
        if part[1] in ("下午", "傍晚", "晚上") or (part[1] == "中午" and date.hour < 6):
            date = date.replace(hour=date.hour % 12 + 12)
        elif part[1] == "凌晨" and date.hour == 12:
            date = date.replace(hour=0)
    return date, pos, True


def _target(match, text: str, base: datetime, tz_offset: str):
    zone = parse_iso_dt("2000-01-01T00:00" + tz_offset).tzinfo
    today = base.astimezone(zone)
    if match[8]:
        date = today.replace(hour=0, minute=0, second=0, microsecond=0)
        date += timedelta(days=_RELATIVE[match[8]])
    else:
        year = match[1] or match[4]
        if year in _YEAR:
            year = today.year + _YEAR[year]
        elif year and len(year) != 4:
            raise ValueError()
        else:
            year = int(year.translate(_DIGIT)) if year else today.year
        date = datetime(year, _number(match[2] or match[6]), _number(match[3] or match[7]), tzinfo=zone)

    until = _UNTIL.search(text, 0, match.start())
    date, pos, timed = _wall_clock(date, text, match.end(), tz_offset)
    before = _BEFORE.match(text, pos)
    if before:
        date -= timedelta(microseconds=1)
    elif not timed:
        date = date.replace(hour=23, minute=59, second=59, microsecond=999999)
    through = _THROUGH.match(text, pos)
    bound = before or through or until
    lookback = _LOOKBACK.search(text, 0, match.start())
    explicit_bound = until or (through and not lookback)
    validity = lookback or _EFFECTIVE.match(text, before.end() if before else pos)
    # "Through today" cannot import a scheduled change from this evening
    # into a morning answer. A specified future time remains addressable.
    parsed = parse_iso_dt(date)
    effective = min(parsed, today) if not timed and parsed.date() == today.date() else parsed
    return parsed, bool(bound), effective, bool(explicit_bound), bool(validity)


def _time_requests(text, explicit):
    """Decide intent before parsing. A date in a path, an event, a deadline
    or a range is normally lexical evidence, not a database snapshot.
    """
    dates = list(_DAY.finditer(text))
    for i, match in enumerate(dates):
        start, end = match.span()
        if (start and text[start - 1] in r"\/_") or _FILE_TAIL.match(text, end):
            continue
        if ((i and _RANGE.fullmatch(text, dates[i - 1].end(), start))
                or (i + 1 < len(dates) and _RANGE.fullmatch(text, end, dates[i + 1].start()))):
            continue
        if explicit or _UNTIL.search(text, 0, start) or _LOOKBACK.search(text, 0, start):
            yield match
            continue
        # Check any cue *after* the clock without validating an incidental
        # date (e.g. a malformed example embedded in a technical question).
        part, stamp, chinese = _clock_tokens(text, end)
        tail = (stamp or chinese or part or match).end()
        if (_EFFECTIVE.match(text, tail) or _THROUGH.match(text, tail)
                or _EXCLUSIVE.match(text, tail)):
            yield match


def _dated_question(text, cutoff, tz_offset):
    """A specifically bound day takes priority over an unrelated first date.

    A request like "截至6月4日，现在回看6月3日" has two different clocks.
    With several possible knowledge boundaries use the earliest one.
    """
    text = text.translate(_FULLWIDTH)
    then, hindsight = _THEN.search(text), _NOW.search(text)
    bounds, targets = [], []
    cutoffs, requested = [], []
    for match in _time_requests(text, then or hindsight):
        date, bound, effective, fixed, validity = _target(match, text, cutoff, tz_offset)
        if fixed:
            cutoffs.append(date)
        elif validity:
            requested.append((date, effective))
        (bounds if bound else targets).append((date, effective))
        hindsight = hindsight or _LOOKBACK.search(text, 0, match.start())
    if not bounds and not targets:
        return None, cutoff, "current", cutoff
    # "As of K, look back before V": "before" qualifies V. Do not
    # silently advance K to now or choose K as the effective date.
    if cutoffs and requested:
        date, valid = requested[0]
        mode = "historical_known_then" if then else "retrospective_known_now"
        return date, min(cutoff, min(cutoffs)), mode, valid
    if then or (bounds and not hindsight):
        date, valid = min(bounds or targets)
        return date, min(cutoff, date), "historical_known_then", valid
    if hindsight and bounds and (targets or len(bounds) > 1):
        cutoff = min(cutoff, min(bounds)[0])
    date, valid = (targets or bounds)[0]
    return date, cutoff, "retrospective_known_now", valid


def resolve_temporal_perspective(query: str, query_time, explicit_as_of=None,
                                 tz_offset: str = "+08:00") -> TemporalPerspective:
    """Interpret explicit K and a dated question without consulting memories.

    Bare calendar mentions stay lexical. A known-then cue constrains both
    clocks. An explicit validity question or hindsight keeps K, still bounded
    by the snapshot. A date-only API snapshot means exact local midnight.
    """
    if not isinstance(query, str):
        raise ValueError("请提供有效的查询文本")
    now = parse_iso_dt(query_time)
    snapshot = parse_iso_dt(explicit_as_of) if explicit_as_of is not None else None
    cutoff = min(now, snapshot) if snapshot is not None else now
    try:
        parsed, cutoff, mode, effective = _dated_question(query, cutoff, tz_offset)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("问题中的日期或时间无效") from None
    source = "nl_" + mode
    if mode == "current":
        source = "explicit_as_of" if snapshot is not None else "default_query_time"
        if snapshot is not None:
            effective = cutoff
    return TemporalPerspective(mode, now.isoformat(), snapshot.isoformat() if snapshot else None,
                               parsed.isoformat() if parsed else None, cutoff.isoformat(),
                               effective.isoformat(), source)
