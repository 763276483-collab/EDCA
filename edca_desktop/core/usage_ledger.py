"""Unified local Token & Cost Usage Ledger for EDCA Desktop.

Read-only incremental scanner covering:
  - Codex: ~/.codex/sessions/**/*.jsonl & ~/.codex/archived_sessions/**/*.jsonl
  - Antigravity: ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
  - DeepSeek Harness (dsh): ~/.dsh/.dshw-usage.json (+ optional session_projcache split summary)

Privacy invariant:
  Only normalized usage metadata (timestamp, day, model, tier, token counts, cost)
  is stored in <data_dir>/usage_ledger.sqlite. Conversation text, prompts, thinking,
  emails, account IDs, and credentials are NEVER stored or returned.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TZ8 = timezone(timedelta(hours=8))

# Official API-equivalent USD / 1M tokens pricing table (synced with GPT龙娘 2026-11-18).
# Unknown models keep cost_usd = None so pricing coverage is always reported honestly.
PRICE_DATE = "2026-11-18"
_GPT_62_TERMS: Dict[str, Any] = {
    "fast": 2.0,
    "flex": 0.5,
    "ultrafast": 6.0,
    "ultrafast_promo_multiplier": 3.0,
    "ultrafast_promo_ends_ms": int(datetime(2027, 3, 1, 0, 0, tzinfo=timezone(timedelta(hours=-8))).timestamp() * 1000),
    "long_threshold": 272_000,
    "effective_ms": int(datetime(2026, 11, 17, 0, 0, tzinfo=timezone(timedelta(hours=-8))).timestamp() * 1000),
}
BUILTIN_USD_PRICES: Dict[str, Dict[str, Any]] = {
    "gpt-6.2-astra": {**_GPT_62_TERMS, "input": 8.0, "cached": 0.4, "cache_write": 10.0, "output": 40.0},
    "gpt-6.2-sol": {**_GPT_62_TERMS, "input": 2.0, "cached": 0.1, "cache_write": 2.5, "output": 10.0},
    "gpt-6.1-sol": {
        "input": 2.0, "cached": 0.1, "cache_write": 2.5, "output": 10.0,
        "fast": 2.0, "flex": 0.5, "ultrafast": 6.0, "long_threshold": 272_000,
        "effective_ms": int(datetime(2026, 10, 28, 0, 0, tzinfo=TZ8).timestamp() * 1000),
    },
    "gpt-6.1-terra": {
        "input": 1.0, "cached": 0.05, "cache_write": 1.25, "output": 5.0,
        "fast": 2.0, "flex": 0.5, "long_threshold": 272_000,
        "effective_ms": int(datetime(2026, 10, 28, 0, 0, tzinfo=TZ8).timestamp() * 1000),
    },
    "gpt-6-astra": {
        "input": 10.0, "cached": 1.0, "cache_write": 12.5, "output": 50.0,
        "fast": 2.0, "flex": 0.5, "ultrafast": 6.0, "long_threshold": 272_000,
        "effective_ms": int(datetime(2026, 10, 28, 0, 0, tzinfo=TZ8).timestamp() * 1000),
    },
    "gpt-6-luna": {
        "input": 0.1, "cached": 0.01, "cache_write": 0.125, "output": 0.5,
        "fast": 2.0, "flex": 0.5, "long_threshold": 272_000,
        "effective_ms": int(datetime(2026, 10, 28, 0, 0, tzinfo=TZ8).timestamp() * 1000),
    },
}

SOURCE_LABELS: Dict[str, str] = {
    "codex": "Codex",
    "antigravity": "Antigravity",
    "dsh": "DeepSeek Harness",
}

PARSER_REVISION = "1"
AUTO_RESCAN_INTERVAL_SEC = 30.0

# Trailing thinking / reasoning effort suffixes to fold into the base model family.
# Keeps model tier names like "qwen-max" or "deepseek-flash" intact while stripping
# unambiguous effort suffixes (including optional "-tiered-" prefix or parenthesized effort).
_PAREN_EFFORT_RE = re.compile(
    r"\s*[\(\[（【]\s*(?:(?:tiered|thinking)[\s\-_:]*)?(minimal|low|medium|high|xhigh|max|thinking)\s*[\)\]）】]\s*$",
    re.IGNORECASE,
)
_SUFFIX_EFFORT_RE = re.compile(
    r"[-_:/\s]+(?:(tiered|thinking)[-_:/\s]+)?(minimal|low|medium|high|xhigh|thinking)$",
    re.IGNORECASE,
)
_QUALIFIED_MAX_EFFORT_RE = re.compile(
    r"[-_:/\s]+(tiered|thinking)[-_:/\s]+(max)$",
    re.IGNORECASE,
)


def normalize_model_family(raw_model: str) -> Tuple[str, Optional[str]]:
    """Return (base_model_name, effort_label) by folding trailing thinking-effort suffixes."""
    s = (raw_model or "").strip()
    if not s:
        return ("未知模型", None)

    m = _PAREN_EFFORT_RE.search(s)
    if m:
        base = s[: m.start()].strip(" -_:/")
        if len(base) >= 2:
            return (base, m.group(1).lower())

    m = _QUALIFIED_MAX_EFFORT_RE.search(s)
    if m:
        base = s[: m.start()].strip(" -_:/")
        if len(base) >= 2:
            return (base, f"{m.group(1).lower()}-{m.group(2).lower()}")

    m = _SUFFIX_EFFORT_RE.search(s)
    if m:
        base = s[: m.start()].strip(" -_:/")
        if len(base) >= 2:
            qual = (m.group(1) or "").lower()
            eff = m.group(2).lower()
            label = f"{qual}-{eff}" if qual else eff
            return (base, label)

    return (s, None)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="ignore")).hexdigest()[:32]


def _safe_int(val: Any) -> int:
    try:
        n = int(val)
        return n if n >= 0 else 0
    except Exception:
        return 0


def _parse_iso_ms(ts: Any) -> int:
    if not isinstance(ts, str) or not ts.strip():
        return 0
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _ms_to_local_day(ts_ms: int) -> str:
    try:
        return datetime.fromtimestamp(ts_ms / 1000.0).astimezone().strftime("%Y-%m-%d")
    except Exception:
        return ""


def _estimate_usd_cost(
    model: str,
    ts_ms: int,
    tier: str,
    input_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
) -> Optional[float]:
    price = BUILTIN_USD_PRICES.get(model)
    if not price:
        return None
    eff = price.get("effective_ms")
    if eff and ts_ms < eff:
        return None
    t = (tier or "").lower()
    if t == "ultrafast":
        promo_end = price.get("ultrafast_promo_ends_ms")
        mult = price.get("ultrafast_promo_multiplier") if (promo_end and ts_ms < promo_end) else price.get("ultrafast")
    elif t in ("priority", "fast"):
        mult = price.get("fast")
    elif t == "flex":
        mult = price.get("flex")
    else:
        mult = 1.0
    if mult is None:
        return None
    long_ctx = bool(price.get("long_threshold") and input_tokens > price["long_threshold"])
    in_mult = 2.0 if long_ctx else 1.0
    out_mult = 1.5 if long_ctx else 1.0
    uncached = max(0, input_tokens - cached_tokens - cache_write_tokens)
    cost = (
        uncached * float(price["input"]) * in_mult
        + cached_tokens * float(price["cached"]) * in_mult
        + cache_write_tokens * float(price.get("cache_write", price["input"])) * in_mult
        + output_tokens * float(price["output"]) * out_mult
    ) / 1_000_000.0 * float(mult)
    return cost if math.isfinite(cost) else None


def _parse_codex_file(fp: Path) -> List[Tuple[Any, ...]]:
    """Parse a Codex session JSONL into normalized usage rows.

    Prefers canonical `token_usage_record` events; falls back to `token_count`
    cumulative deltas only when the file contains no `token_usage_record` events.
    """
    fpath = str(fp)
    thread = ""
    model = "未知模型"
    tier = "unknown"
    started_ms = 0
    boundary: Optional[int] = None
    has_parent = False
    canonical_rows: List[Tuple[Any, ...]] = []
    delta_rows: List[Tuple[Any, ...]] = []
    prev_total: Optional[Dict[str, int]] = None
    turn = ""
    seen_keys: set[str] = set()

    with fp.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            # Fast pre-filter for irrelevant response lines
            if (
                '"session_meta"' not in line
                and '"turn_context"' not in line
                and '"thread_settings_applied"' not in line
                and '"token_usage_record"' not in line
                and '"token_count"' not in line
            ):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            ts_ms = _parse_iso_ms(ev.get("timestamp"))

            if kind == "session_meta":
                thread = str(p.get("id") or p.get("thread_id") or p.get("session_id") or thread)
                has_parent = bool(p.get("parent_thread_id") or p.get("forked_from_id"))
                started_ms = _parse_iso_ms(p.get("timestamp") or ev.get("timestamp")) or started_ms
                b_raw = p.get("subagent_history_start_ordinal")
                boundary = int(b_raw) if isinstance(b_raw, (int, float)) else None
                continue
            if kind == "turn_context":
                if p.get("model"):
                    model = str(p["model"])
                if p.get("turn_id"):
                    turn = str(p["turn_id"])
                if p.get("service_tier"):
                    tier = str(p["service_tier"])
                continue
            if p.get("type") == "thread_settings_applied":
                ts_set = p.get("thread_settings") if isinstance(p.get("thread_settings"), dict) else {}
                if ts_set.get("model"):
                    model = str(ts_set["model"])
                if ts_set.get("service_tier"):
                    tier = str(ts_set["service_tier"])
                continue

            # Skip inherited events from forked/subagent parent history
            ev_ord = ev.get("ordinal")
            inherited = (
                (boundary is not None and isinstance(ev_ord, (int, float)) and ev_ord < boundary)
                or (has_parent and ts_ms > 0 and started_ms > 0 and ts_ms < started_ms)
            )
            if kind == "token_usage_record" and isinstance(p.get("usage"), dict):
                if inherited or ts_ms <= 0:
                    continue
                p_tid = str(p.get("thread_id") or "")
                if p_tid and thread and p_tid != thread:
                    continue
                u = p["usage"]
                inp = _safe_int(u.get("input_tokens"))
                cached = _safe_int(u.get("cached_input_tokens"))
                cwrite = _safe_int(u.get("cache_write_input_tokens"))
                out = _safe_int(u.get("output_tokens"))
                reas = _safe_int(u.get("reasoning_output_tokens"))
                total = _safe_int(u.get("total_tokens")) if "total_tokens" in u else (inp + out)
                if total <= 0:
                    continue
                rid = p.get("response_id")
                raw_id = f"codex:resp:{rid}" if rid else f"codex:rec:{thread}:{ev_ord if ev_ord is not None else ts_ms}"
                key = _digest(raw_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                day = _ms_to_local_day(ts_ms)
                cost_usd = _estimate_usd_cost(model, ts_ms, tier, inp, cached, cwrite, out)
                canonical_rows.append((
                    key, fpath, "codex", _digest(thread)[:12] if thread else "",
                    ts_ms, day, model, tier, inp, cached, cwrite, out, reas, total, cost_usd, None,
                ))
            elif p.get("type") == "token_count":
                info = p.get("info") if isinstance(p.get("info"), dict) else {}
                tot_raw = info.get("total_token_usage")
                if not isinstance(tot_raw, dict):
                    continue
                nxt = {
                    "in": _safe_int(tot_raw.get("input_tokens")),
                    "cached": _safe_int(tot_raw.get("cached_input_tokens")),
                    "cwrite": _safe_int(tot_raw.get("cache_write_input_tokens")),
                    "out": _safe_int(tot_raw.get("output_tokens")),
                    "reas": _safe_int(tot_raw.get("reasoning_output_tokens")),
                }
                nxt["total"] = _safe_int(tot_raw.get("total_tokens")) if "total_tokens" in tot_raw else (nxt["in"] + nxt["out"])
                prev = prev_total
                prev_total = nxt
                if inherited or ts_ms <= 0:
                    continue
                if prev and nxt["total"] == prev["total"]:
                    continue
                reset = bool(prev and nxt["total"] < prev["total"])
                d_in = max(0, nxt["in"] - (0 if (not prev or reset) else prev["in"]))
                d_cached = max(0, nxt["cached"] - (0 if (not prev or reset) else prev["cached"]))
                d_cwrite = max(0, nxt["cwrite"] - (0 if (not prev or reset) else prev["cwrite"]))
                d_out = max(0, nxt["out"] - (0 if (not prev or reset) else prev["out"]))
                d_reas = max(0, nxt["reas"] - (0 if (not prev or reset) else prev["reas"]))
                d_total = max(0, nxt["total"] - (0 if (not prev or reset) else prev["total"]))
                if d_total <= 0:
                    continue
                key = _digest(f"codex:delta:{thread}:{turn}:{ts_ms}:{nxt['total']}")
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                day = _ms_to_local_day(ts_ms)
                cost_usd = _estimate_usd_cost(model, ts_ms, tier, d_in, d_cached, d_cwrite, d_out)
                delta_rows.append((
                    key, fpath, "codex", _digest(thread)[:12] if thread else "",
                    ts_ms, day, model, tier, d_in, d_cached, d_cwrite, d_out, d_reas, d_total, cost_usd, None,
                ))

    return canonical_rows if canonical_rows else delta_rows


def _parse_antigravity_file(fp: Path) -> List[Tuple[Any, ...]]:
    """Parse an Antigravity brain transcript JSONL.

    Verified semantics: `input_tokens` is UNCACHED input, and `cache_read_tokens`
    is cached prompt input read separately. So canonical total input is
    `input_tokens + cache_read_tokens`, and total is `input_total + output_tokens`.
    """
    fpath = str(fp)
    conv_id = ""
    try:
        # ~/.gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl
        conv_id = fp.parents[2].name
    except Exception:
        conv_id = fp.stem
    rows: List[Tuple[Any, ...]] = []
    seen_keys: set[str] = set()
    last_model = "gemini-unknown"
    with fp.open("r", encoding="utf-8", errors="ignore") as f:
        for idx, line in enumerate(f):
            if '"input_tokens"' not in line and '"output_tokens"' not in line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("model"):
                last_model = str(ev["model"]).strip()
            uncached_in = _safe_int(ev.get("input_tokens"))
            cache_read = _safe_int(ev.get("cache_read_tokens"))
            out = _safe_int(ev.get("output_tokens"))
            if uncached_in == 0 and cache_read == 0 and out == 0:
                continue
            inp_total = uncached_in + cache_read
            total = inp_total + out
            ts_ms = _parse_iso_ms(ev.get("created_at"))
            if ts_ms <= 0:
                try:
                    ts_ms = int(fp.stat().st_mtime * 1000)
                except Exception:
                    continue
            step_idx = ev.get("step_index", idx)
            key = _digest(f"ag:{conv_id}:{step_idx}:{ts_ms}:{total}")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            day = _ms_to_local_day(ts_ms)
            rows.append((
                key, fpath, "antigravity", _digest(conv_id)[:12],
                ts_ms, day, last_model or "gemini-unknown", "default",
                inp_total, cache_read, 0, out, 0, total, None, None,
            ))
    return rows


def _parse_dsh_usage_json(fp: Path) -> Tuple[List[Tuple[Any, ...]], Dict[str, Any]]:
    """Parse ~/.dsh/.dshw-usage.json events and account summary (no credentials)."""
    fpath = str(fp)
    data = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
    if not isinstance(data, dict):
        return ([], {})
    rows: List[Tuple[Any, ...]] = []
    seen_keys: set[str] = set()
    events = data.get("events")
    if isinstance(events, list):
        for idx, ev in enumerate(events):
            if not isinstance(ev, dict):
                continue
            ts_ms = _safe_int(ev.get("ts"))
            day = str(ev.get("day") or "").strip()
            if not day and ts_ms > 0:
                day = _ms_to_local_day(ts_ms)
            if not day:
                continue
            model = str(ev.get("model") or "deepseek-unknown").strip()
            total = _safe_int(ev.get("tokens"))
            if total <= 0:
                continue
            try:
                cost_cny = float(ev.get("cost")) if ev.get("cost") is not None else None
                if cost_cny is not None and not math.isfinite(cost_cny):
                    cost_cny = None
            except Exception:
                cost_cny = None
            key = _digest(f"dsh:{ts_ms}:{model}:{total}:{idx}")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rows.append((
                key, fpath, "dsh", "",
                ts_ms, day, model, "default",
                0, 0, 0, 0, 0, total, None, cost_cny,
            ))

    def _opt_float(v: Any) -> Optional[float]:
        try:
            f = float(v)
            return round(f, 4) if math.isfinite(f) else None
        except Exception:
            return None

    meta = {
        "available": True,
        "balance_cny": _opt_float(data.get("lastBalance")),
        "today_usage_cny": _opt_float(data.get("todayUsage")),
        "day_start_cny": _opt_float(data.get("dayStart")),
        "date": str(data.get("date") or ""),
    }
    return (rows, meta)


def _read_dsh_projcache_split(home: Path) -> Dict[str, Any]:
    """Read DSH session_projcache cumulative input/cache/output breakdown (supplementary only)."""
    root = home / ".dsh" / "storages" / "session_projcache" / "sessions"
    if not root.is_dir():
        return {"available": False}
    uncached = 0
    cache_read = 0
    cache_write = 0
    output = 0
    sessions = 0
    for p in root.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            rows = (d.get("record") or {}).get("rows") if isinstance(d, dict) else None
            tu = rows.get("tokenUsage") if isinstance(rows, dict) else None
            totals = (tu.get("val") or {}).get("totals") if isinstance(tu, dict) else None
            if not isinstance(totals, dict):
                continue
            sessions += 1
            uncached += _safe_int(totals.get("uncachedInputTokens"))
            cache_read += _safe_int(totals.get("cacheReadTokens"))
            cache_write += _safe_int(totals.get("cacheWriteTokens"))
            output += _safe_int(totals.get("outputTokens"))
        except Exception:
            continue
    inp_total = uncached + cache_read + cache_write
    total = inp_total + output
    cache_hit = round(cache_read / inp_total, 4) if inp_total > 0 else 0.0
    return {
        "available": sessions > 0,
        "sessions": sessions,
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "input_tokens": inp_total,
        "output_tokens": output,
        "total_tokens": total,
        "cache_hit_ratio": cache_hit,
    }


class UsageLedgerService:
    """Thread-safe incremental SQLite ledger for Codex, Antigravity, and DeepSeek Harness."""

    def __init__(self, data_dir: Path, home_override: Optional[Path] = None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "usage_ledger.sqlite"
        self.home_override = home_override
        self._lock = threading.Lock()
        self._last_scan_mono = 0.0
        self._last_scan_at = ""
        self._last_scan_stats: Dict[str, Any] = {}
        self._scan_gen = 0
        self._report_cache: Dict[Tuple[int, int, str], Dict[str, Any]] = {}
        self._dsh_split_sig: Optional[Tuple[int, int]] = None
        self._dsh_account: Dict[str, Any] = {"available": False}
        self._dsh_split: Dict[str, Any] = {"available": False}
        self._init_db()

    def _home(self) -> Path:
        return self.home_override if self.home_override is not None else Path.home()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16000")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS scan_files (
                    path TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS usage_events (
                    key TEXT PRIMARY KEY,
                    file_path TEXT NOT NULL,
                    source TEXT NOT NULL,
                    thread TEXT,
                    ts_ms INTEGER NOT NULL,
                    day TEXT NOT NULL,
                    model TEXT NOT NULL,
                    tier TEXT,
                    input_tokens INTEGER NOT NULL,
                    cached_input_tokens INTEGER NOT NULL,
                    cache_write_input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    reasoning_output_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    cost_usd REAL,
                    cost_cny REAL
                );
                CREATE INDEX IF NOT EXISTS idx_ue_day ON usage_events(day);
                CREATE INDEX IF NOT EXISTS idx_ue_source_day ON usage_events(source, day);
                CREATE INDEX IF NOT EXISTS idx_ue_file ON usage_events(file_path);
                """
            )
            rev = conn.execute("SELECT value FROM meta WHERE key='parser_revision'").fetchone()
            if not rev or str(rev["value"]) != PARSER_REVISION:
                conn.execute("DELETE FROM usage_events")
                conn.execute("DELETE FROM scan_files")
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('parser_revision', ?)",
                    (PARSER_REVISION,),
                )
            dsh_row = conn.execute("SELECT value FROM meta WHERE key='dsh_account'").fetchone()
            if dsh_row and dsh_row["value"]:
                try:
                    self._dsh_account = json.loads(dsh_row["value"])
                except Exception:
                    pass
            conn.commit()

    def _discover_source_files(self) -> List[Tuple[str, Path]]:
        home = self._home()
        items: List[Tuple[str, Path]] = []

        # 1. Codex sessions & archived_sessions (fast os.walk/scandir avoids Path.rglob overhead)
        codex_roots: List[Path] = []
        env_ch = os.environ.get("CODEX_HOME", "").strip()
        if env_ch and self.home_override is None:
            codex_roots.append(Path(env_ch))
        codex_roots.append(home / ".codex")
        seen_codex: set[str] = set()
        for base in codex_roots:
            for sub in ("sessions", "archived_sessions"):
                d = base / sub
                if not d.is_dir():
                    continue
                for root_dir, _dirs, fnames in os.walk(str(d)):
                    for fn in fnames:
                        if fn.endswith(".jsonl"):
                            full_s = os.path.join(root_dir, fn)
                            if full_s not in seen_codex:
                                seen_codex.add(full_s)
                                items.append(("codex", Path(full_s)))

        # 2. Antigravity brain transcripts (direct os.scandir avoids slow glob over 500+ dirs)
        ag_brain = home / ".gemini" / "antigravity" / "brain"
        if ag_brain.is_dir():
            try:
                with os.scandir(str(ag_brain)) as it:
                    for entry in it:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        tp = os.path.join(entry.path, ".system_generated", "logs", "transcript.jsonl")
                        if os.path.isfile(tp):
                            items.append(("antigravity", Path(tp)))
            except OSError:
                pass

        # 3. DeepSeek Harness usage JSON
        dsh_usage = home / ".dsh" / ".dshw-usage.json"
        if dsh_usage.is_file():
            items.append(("dsh", dsh_usage))

        return items

    @staticmethod
    def _dsh_projcache_signature(home: Path) -> Tuple[int, int]:
        root = home / ".dsh" / "storages" / "session_projcache" / "sessions"
        if not root.is_dir():
            return (0, 0)
        cnt = 0
        max_mt = 0
        try:
            with os.scandir(str(root)) as it:
                for entry in it:
                    if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                        cnt += 1
                        try:
                            mt = int(entry.stat(follow_symlinks=False).st_mtime_ns)
                            if mt > max_mt:
                                max_mt = mt
                        except OSError:
                            pass
        except OSError:
            return (0, 0)
        return (cnt, max_mt)

    def scan_incremental(self, *, rebuild: bool = False) -> Dict[str, Any]:
        t0 = time.monotonic()
        home = self._home()
        now_str = datetime.now(TZ8).isoformat(timespec="seconds")
        files = self._discover_source_files()
        current_paths = {str(p) for _, p in files}
        by_source_files: Dict[str, int] = {"codex": 0, "antigravity": 0, "dsh": 0}
        for src, _ in files:
            by_source_files[src] = by_source_files.get(src, 0) + 1

        files_scanned = 0
        files_removed = 0
        dsh_account_updated: Optional[Dict[str, Any]] = None

        with self._connect() as conn:
            if rebuild:
                conn.execute("DELETE FROM usage_events")
                conn.execute("DELETE FROM scan_files")
                conn.commit()

            existing = {
                row["path"]: (int(row["size"]), int(row["mtime_ns"]))
                for row in conn.execute("SELECT path, size, mtime_ns FROM scan_files").fetchall()
            }

            # Prune removed files
            removed = [p for p in existing.keys() if p not in current_paths]
            for rp in removed:
                conn.execute("DELETE FROM usage_events WHERE file_path = ?", (rp,))
                conn.execute("DELETE FROM scan_files WHERE path = ?", (rp,))
                files_removed += 1

            for src, fp in files:
                fpath = str(fp)
                try:
                    st = fp.stat()
                except Exception:
                    continue
                sig = (int(st.st_size), int(st.st_mtime_ns))
                if not rebuild and existing.get(fpath) == sig:
                    continue

                rows: List[Tuple[Any, ...]] = []
                try:
                    if src == "codex":
                        rows = _parse_codex_file(fp)
                    elif src == "antigravity":
                        rows = _parse_antigravity_file(fp)
                    elif src == "dsh":
                        rows, dsh_meta = _parse_dsh_usage_json(fp)
                        if dsh_meta:
                            dsh_account_updated = dsh_meta
                except Exception:
                    continue

                conn.execute("DELETE FROM usage_events WHERE file_path = ?", (fpath,))
                if rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO usage_events (
                            key, file_path, source, thread, ts_ms, day, model, tier,
                            input_tokens, cached_input_tokens, cache_write_input_tokens,
                            output_tokens, reasoning_output_tokens, total_tokens,
                            cost_usd, cost_cny
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        rows,
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO scan_files(path, source, size, mtime_ns, updated_at) VALUES (?,?,?,?,?)",
                    (fpath, src, sig[0], sig[1], now_str),
                )
                files_scanned += 1

            if dsh_account_updated is not None:
                self._dsh_account = dsh_account_updated
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('dsh_account', ?)",
                    (json.dumps(dsh_account_updated, ensure_ascii=False),),
                )
            elif not current_paths or str(home / ".dsh" / ".dshw-usage.json") not in current_paths:
                self._dsh_account = {"available": False}
            conn.commit()

        # Refresh supplementary DSH projcache breakdown ONLY when DSH projcache dir/files actually changed.
        dsh_sig = self._dsh_projcache_signature(home)
        if rebuild or self._dsh_split_sig != dsh_sig:
            self._dsh_split = _read_dsh_projcache_split(home)
            self._dsh_split_sig = dsh_sig

        if rebuild or files_scanned > 0 or files_removed > 0 or self._scan_gen == 0:
            self._scan_gen += 1
            self._report_cache.clear()

        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        self._last_scan_mono = time.monotonic()
        self._last_scan_at = now_str
        self._last_scan_stats = {
            "files_scanned": files_scanned,
            "files_removed": files_removed,
            "files_total": len(files),
            "scan_ms": elapsed_ms,
            "by_source_files": by_source_files,
        }
        return self._last_scan_stats

    def get_report(
        self,
        *,
        year: Optional[int] = None,
        source: str = "all",
        force_refresh: bool = False,
        rebuild: bool = False,
    ) -> Dict[str, Any]:
        src = (source or "all").strip().lower()
        if src not in ("all", "codex", "antigravity", "dsh"):
            src = "all"

        with self._lock:
            stale = (time.monotonic() - self._last_scan_mono) > AUTO_RESCAN_INTERVAL_SEC
            if rebuild or force_refresh or self._last_scan_mono == 0.0 or stale:
                self.scan_incremental(rebuild=rebuild)

            cache_key = (self._scan_gen, int(year) if year and int(year) > 1999 else 0, src)
            cached_rep = self._report_cache.get(cache_key)
            if cached_rep is not None:
                return cached_rep

            with self._connect() as conn:
                year_rows = conn.execute(
                    "SELECT DISTINCT substr(day, 1, 4) AS y FROM usage_events WHERE length(day) >= 4 ORDER BY y DESC"
                ).fetchall()
                available_years = [int(r["y"]) for r in year_rows if str(r["y"]).isdigit()]
                current_year = datetime.now(TZ8).year
                if not available_years:
                    available_years = [current_year]
                eff_year = int(year) if year and int(year) > 1999 else available_years[0]
                if eff_year not in available_years:
                    available_years = sorted(set(available_years + [eff_year]), reverse=True)

                # Use sargable ISO date bounds so SQLite utilizes idx_ue_day / idx_ue_source_day.
                day_start = f"{eff_year:04d}-01-01"
                day_end = f"{eff_year + 1:04d}-01-01"
                where_parts = ["day >= ?", "day < ?"]
                params: List[Any] = [day_start, day_end]
                if src != "all":
                    where_parts.append("source = ?")
                    params.append(src)
                where_sql = " AND ".join(where_parts)

                # Daily series + fused overall totals in a single scan (day is NOT NULL)
                daily_rows = conn.execute(
                    f"""
                    SELECT
                        day,
                        SUM(total_tokens) AS tokens,
                        SUM(input_tokens) AS input_tokens,
                        SUM(output_tokens) AS output_tokens,
                        SUM(cached_input_tokens) AS cached_tokens,
                        SUM(cache_write_input_tokens) AS cache_write_tokens,
                        SUM(reasoning_output_tokens) AS reasoning_tokens,
                        SUM(CASE WHEN input_tokens = 0 AND output_tokens = 0 THEN total_tokens ELSE 0 END) AS unsplit_tokens,
                        COUNT(*) AS events,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(cost_cny), 0.0) AS cost_cny,
                        SUM(CASE WHEN cost_usd IS NOT NULL OR cost_cny IS NOT NULL THEN total_tokens ELSE 0 END) AS priced_tokens
                    FROM usage_events
                    WHERE {where_sql}
                    GROUP BY day
                    ORDER BY day ASC
                    """,
                    params,
                ).fetchall()

                total_tok = 0
                inp_tok = 0
                cached_tok = 0
                cwrite_tok = 0
                out_tok = 0
                reas_tok = 0
                unsplit_tok = 0
                ev_cnt = 0
                cost_usd_sum = 0.0
                cost_cny_sum = 0.0
                priced_tok = 0
                daily: List[Dict[str, Any]] = []
                for r in daily_rows:
                    d_tok = int(r["tokens"] or 0)
                    d_inp = int(r["input_tokens"] or 0)
                    d_out = int(r["output_tokens"] or 0)
                    d_cached = int(r["cached_tokens"] or 0)
                    d_cwrite = int(r["cache_write_tokens"] or 0)
                    d_reas = int(r["reasoning_tokens"] or 0)
                    d_ev = int(r["events"] or 0)
                    d_usd = float(r["cost_usd"] or 0.0)
                    d_cny = float(r["cost_cny"] or 0.0)
                    total_tok += d_tok
                    inp_tok += d_inp
                    cached_tok += d_cached
                    cwrite_tok += d_cwrite
                    out_tok += d_out
                    reas_tok += d_reas
                    unsplit_tok += int(r["unsplit_tokens"] or 0)
                    ev_cnt += d_ev
                    cost_usd_sum += d_usd
                    cost_cny_sum += d_cny
                    priced_tok += int(r["priced_tokens"] or 0)
                    daily.append(
                        {
                            "day": str(r["day"]),
                            "tokens": d_tok,
                            "input_tokens": d_inp,
                            "output_tokens": d_out,
                            "cached_tokens": d_cached,
                            "reasoning_tokens": d_reas,
                            "events": d_ev,
                            "cost_usd": round(d_usd, 4),
                            "cost_cny": round(d_cny, 4),
                        }
                    )

                totals = {
                    "total_tokens": total_tok,
                    "input_tokens": inp_tok,
                    "cached_input_tokens": cached_tok,
                    "cache_write_input_tokens": cwrite_tok,
                    "output_tokens": out_tok,
                    "reasoning_output_tokens": reas_tok,
                    "unsplit_tokens": unsplit_tok,
                    "event_count": ev_cnt,
                    "active_days": len(daily),
                    "cost_usd": round(cost_usd_sum, 4),
                    "cost_cny": round(cost_cny_sum, 4),
                    "priced_tokens_ratio": round(priced_tok / total_tok, 4) if total_tok > 0 else 0.0,
                }

                # Model distribution (grouped by source + normalized base model family so
                # thinking-effort variants like *-low/medium/high/xhigh/tiered-high and
                # casing variants like MiniMax-M4 / Minimax-M4 merge cleanly).
                raw_model_rows = conn.execute(
                    f"""
                    SELECT
                        source,
                        model,
                        SUM(total_tokens) AS tokens,
                        SUM(input_tokens) AS input_tokens,
                        SUM(output_tokens) AS output_tokens,
                        SUM(cached_input_tokens) AS cached_tokens,
                        SUM(reasoning_output_tokens) AS reasoning_tokens,
                        COUNT(*) AS events,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(cost_cny), 0.0) AS cost_cny
                    FROM usage_events
                    WHERE {where_sql}
                    GROUP BY source, model
                    ORDER BY tokens DESC
                    """,
                    params,
                ).fetchall()

                merged_models: Dict[Tuple[str, str], Dict[str, Any]] = {}
                for r in raw_model_rows:
                    r_src = str(r["source"])
                    raw_name = str(r["model"])
                    base_name, effort = normalize_model_family(raw_name)
                    m_key = (r_src, base_name.lower())
                    r_tok = int(r["tokens"] or 0)
                    r_inp = int(r["input_tokens"] or 0)
                    r_out = int(r["output_tokens"] or 0)
                    r_cached = int(r["cached_tokens"] or 0)
                    r_reas = int(r["reasoning_tokens"] or 0)
                    r_ev = int(r["events"] or 0)
                    r_usd = float(r["cost_usd"] or 0.0)
                    r_cny = float(r["cost_cny"] or 0.0)

                    bucket = merged_models.get(m_key)
                    if bucket is None:
                        bucket = {
                            "model": base_name,
                            "_top_variant_tokens": r_tok,
                            "source": r_src,
                            "source_label": SOURCE_LABELS.get(r_src, r_src),
                            "tokens": 0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cached_tokens": 0,
                            "reasoning_tokens": 0,
                            "events": 0,
                            "cost_usd": 0.0,
                            "cost_cny": 0.0,
                            "variants": [],
                        }
                        merged_models[m_key] = bucket
                    elif r_tok > bucket["_top_variant_tokens"]:
                        bucket["model"] = base_name
                        bucket["_top_variant_tokens"] = r_tok

                    bucket["tokens"] += r_tok
                    bucket["input_tokens"] += r_inp
                    bucket["output_tokens"] += r_out
                    bucket["cached_tokens"] += r_cached
                    bucket["reasoning_tokens"] += r_reas
                    bucket["events"] += r_ev
                    bucket["cost_usd"] += r_usd
                    bucket["cost_cny"] += r_cny
                    bucket["variants"].append(
                        {
                            "raw_model": raw_name,
                            "effort": effort,
                            "tokens": r_tok,
                            "events": r_ev,
                        }
                    )

                models: List[Dict[str, Any]] = []
                for bucket in merged_models.values():
                    bucket.pop("_top_variant_tokens", None)
                    bucket["cost_usd"] = round(float(bucket["cost_usd"]), 4)
                    bucket["cost_cny"] = round(float(bucket["cost_cny"]), 4)
                    bucket["variants"].sort(key=lambda v: (-int(v["tokens"]), str(v["raw_model"])))
                    models.append(bucket)
                models.sort(key=lambda x: (-int(x["tokens"]), str(x["model"]).lower()))

                # Per-source summary for the selected year (always computed across all 3)
                src_map: Dict[str, Dict[str, Any]] = {}
                for r in conn.execute(
                    """
                    SELECT
                        source,
                        SUM(total_tokens) AS tokens,
                        SUM(input_tokens) AS input_tokens,
                        SUM(output_tokens) AS output_tokens,
                        SUM(cached_input_tokens) AS cached_tokens,
                        SUM(reasoning_output_tokens) AS reasoning_tokens,
                        COUNT(*) AS events,
                        COUNT(DISTINCT day) AS active_days,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(cost_cny), 0.0) AS cost_cny
                    FROM usage_events
                    WHERE day >= ? AND day < ?
                    GROUP BY source
                    """,
                    (day_start, day_end),
                ).fetchall():
                    s_key = str(r["source"])
                    src_map[s_key] = {
                        "source": s_key,
                        "label": SOURCE_LABELS.get(s_key, s_key),
                        "tokens": int(r["tokens"] or 0),
                        "input_tokens": int(r["input_tokens"] or 0),
                        "output_tokens": int(r["output_tokens"] or 0),
                        "cached_tokens": int(r["cached_tokens"] or 0),
                        "reasoning_tokens": int(r["reasoning_tokens"] or 0),
                        "events": int(r["events"] or 0),
                        "active_days": int(r["active_days"] or 0),
                        "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                        "cost_cny": round(float(r["cost_cny"] or 0.0), 4),
                    }

                sources_out = []
                by_src_files = self._last_scan_stats.get("by_source_files") or {}
                for s_key in ("codex", "antigravity", "dsh"):
                    row = src_map.get(s_key) or {
                        "source": s_key,
                        "label": SOURCE_LABELS[s_key],
                        "tokens": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cached_tokens": 0,
                        "reasoning_tokens": 0,
                        "events": 0,
                        "active_days": 0,
                        "cost_usd": 0.0,
                        "cost_cny": 0.0,
                    }
                    row["file_count"] = int(by_src_files.get(s_key, 0))
                    row["available"] = row["file_count"] > 0 or row["events"] > 0
                    sources_out.append(row)

            report_out = {
                "ok": True,
                "updated_at": self._last_scan_at or datetime.now(TZ8).isoformat(timespec="seconds"),
                "scan_stats": dict(self._last_scan_stats),
                "available_years": available_years,
                "year": eff_year,
                "source": src,
                "totals": totals,
                "daily": daily,
                "models": models,
                "sources": sources_out,
                "dsh_account": dict(self._dsh_account),
                "dsh_split": dict(self._dsh_split),
                "pricing_info": {
                    "date": PRICE_DATE,
                    "note": "Codex 按官方公开价目估算 USD（等价 API）；DSH 为 .dshw-usage.json 记录的实付 CNY；Antigravity 暂无公开单价。",
                },
            }
            if len(self._report_cache) >= 24:
                self._report_cache.clear()
            self._report_cache[cache_key] = report_out
            return report_out
