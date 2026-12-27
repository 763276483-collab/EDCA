"""Standalone Python + SQLite GitHub Repository Collector & 24h Net Growth Leaderboard.

Note: Verified via local EDCA memory (`mem_98b12cf69df841`) that EDCA Media collector does
not yet exist on disk ("当前仅方案，未建项目"), so this implements an independent Python +
SQLite collector reusable by future EDCA Media workflows.

Key guarantees:
- Topic-rotating GitHub REST search + fixed watchlist merge
- Deduplication strictly by numeric `repo_id` (handles repo renames transparently)
- Excludes archived repos, forks, and repos without verified OSI SPDX open-source license
- All timestamps stored internally in UTC; configurable daily local time (default 09:00)
- 24h net star growth matches prior snapshot of the SAME `repo_id` closest to `t - 24h`
  within `±30 min` tolerance (`abs(dt - 86400s) <= 1800s`)
- Preserves negative deltas (400 -> 395 => -5) and actual interval; missing prior snapshot
  marks `insufficient_history = True` (e.g. a brand-new 900-star repo NEVER enters net-growth ranking)
- Stable deterministic ordering: `(-net_delta, repo_id)`
- Handles rate-limit headers (403/429, `X-RateLimit-Remaining`, `X-RateLimit-Reset`, `Retry-After`),
  ETag caching, pagination, resumable checkpoints, and duplicate trigger deduplication
- Production leaderboard ALWAYS runs this deterministic code (never LLM-generated code)
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config import DEFAULT_OSI_LICENSES, LearnConfig
from .ledger import LearnLedger, new_learn_id, utc_now_iso


def parse_utc_iso(ts: str) -> datetime:
    s = (ts or "").strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class RateLimitError(RuntimeError):
    def __init__(self, message: str, *, remaining: int = 0, reset_at: str = "", retry_after_s: int = 60) -> None:
        super().__init__(message)
        self.remaining = remaining
        self.reset_at = reset_at
        self.retry_after_s = retry_after_s


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str]
    body: Any


class GitHubRestTransport:
    """Minimal stdlib GitHub REST transport with ETag cache and rate-limit inspection."""

    def __init__(self, api_base: str = "https://api.github.com", token: Optional[str] = None, timeout_s: float = 15.0) -> None:
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout_s = timeout_s
        self._etag_cache: Dict[str, Tuple[str, Any]] = {}

    def get_json(self, path_or_url: str, params: Optional[Dict[str, Any]] = None) -> HttpResponse:
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url
        else:
            url = f"{self.api_base}/{path_or_url.lstrip('/')}"
        if params:
            qs = urllib.parse.urlencode(params)
            url = f"{url}?{qs}"

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "EDCA-Experience-Learner/0.9",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        cached = self._etag_cache.get(url)
        if cached:
            headers["If-None-Match"] = cached[0]

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip() else {}
                etag = resp_headers.get("etag")
                if etag:
                    self._etag_cache[url] = (etag, data)
                return HttpResponse(status=int(resp.status), headers=resp_headers, body=data)
        except urllib.error.HTTPError as exc:
            resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            if exc.code == 304 and cached:
                return HttpResponse(status=304, headers=resp_headers, body=cached[1])
            rem = int(resp_headers.get("x-ratelimit-remaining", "0") or "0")
            reset_epoch = int(resp_headers.get("x-ratelimit-reset", "0") or "0")
            reset_iso = (
                format_utc_iso(datetime.fromtimestamp(reset_epoch, tz=timezone.utc))
                if reset_epoch > 0
                else ""
            )
            retry_after = int(resp_headers.get("retry-after", "60") or "60")
            if exc.code in (403, 429) and (rem == 0 or "retry-after" in resp_headers or exc.code == 429):
                raise RateLimitError(
                    f"GitHub API rate limit hit (HTTP {exc.code})",
                    remaining=rem,
                    reset_at=reset_iso,
                    retry_after_s=retry_after,
                ) from exc
            raise


def filter_eligible_repo(
    item: Dict[str, Any],
    allowed_licenses: Sequence[str] = DEFAULT_OSI_LICENSES,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Validate and normalize a GitHub repo JSON object.

    Excludes archived repos, forks, and repos without a verified open-source SPDX license.
    """
    repo_id = item.get("id")
    if isinstance(repo_id, bool) or not isinstance(repo_id, int) or repo_id <= 0:
        return (False, "invalid_repo_id", None)
    if bool(item.get("archived")):
        return (False, "archived", None)
    if bool(item.get("fork")):
        return (False, "fork", None)

    lic_obj = item.get("license")
    spdx = ""
    if isinstance(lic_obj, dict):
        spdx = str(lic_obj.get("spdx_id") or "").strip()
    elif isinstance(lic_obj, str):
        spdx = lic_obj.strip()
    if not spdx or spdx.upper() in ("NOASSERTION", "NONE", "OTHER") or spdx not in set(allowed_licenses):
        return (False, f"unverified_license:{spdx or 'none'}", None)

    full_name = str(item.get("full_name") or "").strip()
    if not full_name:
        return (False, "missing_full_name", None)

    stars = int(item.get("stargazers_count", 0))
    return (
        True,
        "ok",
        {
            "repo_id": repo_id,
            "full_name": full_name,
            "license_spdx": spdx,
            "license_verified": True,
            "archived": False,
            "is_fork": False,
            "stars": stars,
            "default_branch": str(item.get("default_branch") or "main"),
            "topics": [str(t) for t in (item.get("topics") or []) if isinstance(t, str)],
            "html_url": str(item.get("html_url") or f"https://github.com/{full_name}"),
            "description": str(item.get("description") or ""),
            "head_sha": str(item.get("head_sha") or ""),
        },
    )


def compute_net_growth_leaderboard(
    current_snapshots: Sequence[Dict[str, Any]],
    historical_snapshots: Sequence[Dict[str, Any]],
    *,
    tolerance_minutes: int = 30,
    top_n: int = 5,
    first_run_trial_limit: int = 3,
) -> Dict[str, Any]:
    """Deterministic production 24h net star growth leaderboard.

    Rules:
    - Match prior snapshot of the SAME numeric `repo_id` closest to `observed_at - 24h`
      with `abs(actual_interval_s - 86400) <= tolerance_minutes * 60`.
    - Deduplicate duplicate samplings inside `current_snapshots` by numeric `repo_id`
      (keeping the latest `observed_at` for each `repo_id`).
    - Preserve negative deltas (`400 -> 395 => -5`) and actual interval seconds.
    - If no prior snapshot exists within the 24h ± tolerance window, mark
      `insufficient_history = True`; such repos NEVER enter net-growth ranking.
    - Stable sort: `(-net_delta, repo_id)`.
    - If NO repo has 24h history yet (cold start / first run), separate top topic items into
      `first_run_trial_reads` without mixing them into the net-growth ranking.
    """
    target_sec = 24 * 3600
    tol_sec = int(tolerance_minutes) * 60

    # 1. Deduplicate current snapshots by numeric repo_id (keep latest observed_at)
    dedup_current: Dict[int, Dict[str, Any]] = {}
    for snap in current_snapshots:
        rid = int(snap["repo_id"])
        obs_dt = parse_utc_iso(str(snap["observed_at"]))
        prev = dedup_current.get(rid)
        if prev is None or obs_dt >= parse_utc_iso(str(prev["observed_at"])):
            dedup_current[rid] = dict(snap)

    # 2. Index historical snapshots by numeric repo_id
    hist_by_repo: Dict[int, List[Tuple[datetime, Dict[str, Any]]]] = {}
    for snap in historical_snapshots:
        rid = int(snap["repo_id"])
        obs_dt = parse_utc_iso(str(snap["observed_at"]))
        hist_by_repo.setdefault(rid, []).append((obs_dt, dict(snap)))

    ranked: List[Dict[str, Any]] = []
    insufficient: List[Dict[str, Any]] = []

    for rid, cur in dedup_current.items():
        cur_dt = parse_utc_iso(str(cur["observed_at"]))
        cur_stars = int(cur["stars"])
        cur_run_id = str(cur.get("run_id") or "")

        best_prior: Optional[Dict[str, Any]] = None
        best_err: Optional[float] = None
        best_interval_s: Optional[int] = None

        for h_dt, h_snap in hist_by_repo.get(rid, []):
            if h_snap.get("run_id") == cur_run_id and h_dt == cur_dt:
                continue
            interval_s = int((cur_dt - h_dt).total_seconds())
            if interval_s <= 0:
                continue
            err = abs(interval_s - target_sec)
            if err <= tol_sec:
                if best_err is None or err < best_err or (err == best_err and h_dt > parse_utc_iso(str(best_prior["observed_at"]))):  # type: ignore[index]
                    best_err = err
                    best_prior = h_snap
                    best_interval_s = interval_s

        if best_prior is None or best_interval_s is None:
            insufficient.append({
                "repo_id": rid,
                "full_name": cur["full_name"],
                "license_spdx": cur.get("license_spdx", ""),
                "stars_now": cur_stars,
                "observed_at": format_utc_iso(cur_dt),
                "status": "insufficient_history",
                "insufficient_history": True,
                "net_delta": None,
                "actual_interval_s": None,
                "query_tag": cur.get("query_tag", ""),
            })
        else:
            prev_stars = int(best_prior["stars"])
            delta = cur_stars - prev_stars
            ranked.append({
                "repo_id": rid,
                "full_name": cur["full_name"],
                "prev_full_name": best_prior.get("full_name", cur["full_name"]),
                "renamed": best_prior.get("full_name", cur["full_name"]) != cur["full_name"],
                "license_spdx": cur.get("license_spdx", ""),
                "stars_prev": prev_stars,
                "stars_now": cur_stars,
                "net_delta": delta,
                "actual_interval_s": best_interval_s,
                "window_error_s": int(best_err or 0),
                "prev_observed_at": format_utc_iso(parse_utc_iso(str(best_prior["observed_at"]))),
                "observed_at": format_utc_iso(cur_dt),
                "status": "ranked",
                "insufficient_history": False,
                "query_tag": cur.get("query_tag", ""),
            })

    # Stable deterministic sort: net_delta DESC, repo_id ASC
    ranked.sort(key=lambda r: (-int(r["net_delta"]), int(r["repo_id"])))
    insufficient.sort(key=lambda r: (-int(r["stars_now"]), int(r["repo_id"])))

    is_first_run = len(ranked) == 0 and len(insufficient) > 0
    trial_reads = insufficient[:first_run_trial_limit] if is_first_run else []

    return {
        "board_title": "观察池近 24 小时净增榜",
        "coverage_disclaimer": "基于固定观察名单与主题轮换 GitHub REST 搜索抽样，不保证全站覆盖。",
        "tolerance_minutes": int(tolerance_minutes),
        "ranked_total": len(ranked),
        "insufficient_total": len(insufficient),
        "is_first_run_cold_start": is_first_run,
        "top_leaderboard": ranked[:top_n],
        "all_ranked": ranked,
        "insufficient_history": insufficient,
        "first_run_trial_reads": trial_reads,
    }


def select_daily_deep_reads(
    leaderboard_result: Dict[str, Any],
    repo_metadata_map: Dict[int, Dict[str, Any]],
    last_analyzed_sha_by_repo: Dict[int, str],
    *,
    max_deep_reads: int = 3,
    relevant_keywords: Sequence[str] = ("memory", "retrieval", "agent", "harness", "rag", "context", "tool", "llm", "mcp"),
) -> List[Dict[str, Any]]:
    """Select at most `max_deep_reads` (default 3) repos with new commits & goal relevance."""
    pool = list(leaderboard_result.get("top_leaderboard") or [])
    if not pool and leaderboard_result.get("is_first_run_cold_start"):
        pool = list(leaderboard_result.get("first_run_trial_reads") or [])

    selected: List[Dict[str, Any]] = []
    kw_set = {k.lower() for k in relevant_keywords}
    for entry in pool:
        if len(selected) >= max_deep_reads:
            break
        rid = int(entry["repo_id"])
        meta = repo_metadata_map.get(rid, {})
        head_sha = str(meta.get("head_sha") or "")
        prev_sha = str(last_analyzed_sha_by_repo.get(rid) or "")
        if head_sha and prev_sha and head_sha == prev_sha:
            continue  # Skip unchanged commit
        haystack = " ".join([
            str(entry.get("full_name") or ""),
            str(meta.get("description") or ""),
            " ".join(meta.get("topics") or []),
            str(entry.get("query_tag") or ""),
        ]).lower()
        if not any(kw in haystack for kw in kw_set):
            continue
        selected.append({
            **entry,
            "head_sha": head_sha,
            "reason": "new_commit_and_goal_relevant",
        })
    return selected


class GitHubCollector:
    """Resumable, rate-limit-aware GitHub collector persisting to LearnLedger."""

    def __init__(
        self,
        ledger: LearnLedger,
        cfg: LearnConfig,
        transport: Optional[GitHubRestTransport] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.ledger = ledger
        self.cfg = cfg
        self.transport = transport or GitHubRestTransport(api_base=cfg.github_api_base)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def collect(
        self,
        *,
        run_id: Optional[str] = None,
        trigger_slot: Optional[str] = None,
        topic_index: Optional[int] = None,
        max_pages_per_topic: int = 1,
        per_page: int = 10,
        resume_from_run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run one collection pass (or resume after rate limit).

        Idempotent per `(run_id, repo_id)` and per `trigger_slot`.
        """
        now_dt = self.clock().astimezone(timezone.utc)
        topics = list(self.cfg.topics) or ["ai-memory"]
        if topic_index is None:
            topic_index = now_dt.timetuple().tm_yday % len(topics)
        active_topic = topics[topic_index % len(topics)]

        resume_cursor: Dict[str, Any] = {
            "topic": active_topic,
            "next_page": 1,
            "watchlist_idx": 0,
            "seen_repo_ids": [],
        }

        if resume_from_run_id:
            prev_runs = [r for r in self.ledger.list_collector_runs(limit=50) if r["run_id"] == resume_from_run_id]
            if prev_runs and isinstance(prev_runs[0].get("resume_cursor"), dict):
                resume_cursor.update(prev_runs[0]["resume_cursor"])
                active_topic = str(resume_cursor.get("topic") or active_topic)
                run_id = resume_from_run_id

        query_conditions = {
            "topic": active_topic,
            "watchlist": list(self.cfg.watchlist),
            "per_page": per_page,
            "max_pages_per_topic": max_pages_per_topic,
            "allowed_licenses": list(self.cfg.allowed_licenses),
            "coverage_note": "GitHub REST search does not guarantee full-site coverage",
        }

        if resume_from_run_id and run_id == resume_from_run_id:
            self.ledger.update_collector_run(run_id, status="running", error="")
            eff_run_id = run_id
        else:
            created, run_rec = self.ledger.start_collector_run(
                run_id, query_conditions, trigger_slot=trigger_slot
            )
            eff_run_id = run_rec["run_id"]
            if not created:
                return {
                    "ok": True,
                    "duplicate_trigger_skipped": True,
                    "run_id": eff_run_id,
                    "status": run_rec["status"],
                }

        seen_ids: Set[int] = set(int(x) for x in resume_cursor.get("seen_repo_ids", []))
        excluded_counts: Dict[str, int] = {}
        inserted_snapshots = 0
        rate_remaining: Optional[int] = None
        rate_reset_at: Optional[str] = None

        try:
            # 1. Paginated topic search
            page = int(resume_cursor.get("next_page", 1))
            while page <= max_pages_per_topic:
                resp = self.transport.get_json(
                    "/search/repositories",
                    params={
                        "q": f"topic:{active_topic} archived:false fork:false",
                        "sort": "updated",
                        "order": "desc",
                        "per_page": per_page,
                        "page": page,
                    },
                )
                if "x-ratelimit-remaining" in resp.headers:
                    rate_remaining = int(resp.headers["x-ratelimit-remaining"])
                if "x-ratelimit-reset" in resp.headers:
                    ep = int(resp.headers["x-ratelimit-reset"] or "0")
                    if ep > 0:
                        rate_reset_at = format_utc_iso(datetime.fromtimestamp(ep, tz=timezone.utc))

                items = (resp.body or {}).get("items", []) if isinstance(resp.body, dict) else []
                obs_iso = format_utc_iso(self.clock())
                for raw_item in items:
                    ok, reason, norm = filter_eligible_repo(raw_item, self.cfg.allowed_licenses)
                    if not ok or norm is None:
                        excluded_counts[reason] = excluded_counts.get(reason, 0) + 1
                        continue
                    if norm["repo_id"] in seen_ids:
                        continue
                    seen_ids.add(norm["repo_id"])
                    ins, _ = self.ledger.upsert_repo_and_snapshot(
                        repo_id=norm["repo_id"],
                        full_name=norm["full_name"],
                        license_spdx=norm["license_spdx"],
                        license_verified=norm["license_verified"],
                        archived=norm["archived"],
                        is_fork=norm["is_fork"],
                        observed_at=obs_iso,
                        stars=norm["stars"],
                        run_id=eff_run_id,
                        query_tag=f"topic:{active_topic}",
                        default_branch=norm["default_branch"],
                        topics=norm["topics"],
                        html_url=norm["html_url"],
                        description=norm["description"],
                        head_sha=norm["head_sha"],
                    )
                    if ins:
                        inserted_snapshots += 1

                page += 1
                resume_cursor["next_page"] = page
                resume_cursor["seen_repo_ids"] = sorted(seen_ids)
                self.ledger.update_collector_run(
                    eff_run_id,
                    coverage_count=len(seen_ids),
                    rate_limit_remaining=rate_remaining,
                    rate_limit_reset_at=rate_reset_at,
                    resume_cursor=resume_cursor,
                )
                if len(items) < per_page:
                    break

            # 2. Fixed watchlist
            wl = list(self.cfg.watchlist)
            w_idx = int(resume_cursor.get("watchlist_idx", 0))
            while w_idx < len(wl):
                full_name = wl[w_idx].strip()
                if full_name:
                    resp = self.transport.get_json(f"/repos/{full_name}")
                    if "x-ratelimit-remaining" in resp.headers:
                        rate_remaining = int(resp.headers["x-ratelimit-remaining"])
                    raw_item = resp.body if isinstance(resp.body, dict) else {}
                    ok, reason, norm = filter_eligible_repo(raw_item, self.cfg.allowed_licenses)
                    if ok and norm is not None and norm["repo_id"] not in seen_ids:
                        seen_ids.add(norm["repo_id"])
                        ins, _ = self.ledger.upsert_repo_and_snapshot(
                            repo_id=norm["repo_id"],
                            full_name=norm["full_name"],
                            license_spdx=norm["license_spdx"],
                            license_verified=norm["license_verified"],
                            archived=norm["archived"],
                            is_fork=norm["is_fork"],
                            observed_at=format_utc_iso(self.clock()),
                            stars=norm["stars"],
                            run_id=eff_run_id,
                            query_tag="watchlist",
                            default_branch=norm["default_branch"],
                            topics=norm["topics"],
                            html_url=norm["html_url"],
                            description=norm["description"],
                            head_sha=norm["head_sha"],
                        )
                        if ins:
                            inserted_snapshots += 1
                    elif not ok:
                        excluded_counts[reason] = excluded_counts.get(reason, 0) + 1
                w_idx += 1
                resume_cursor["watchlist_idx"] = w_idx
                resume_cursor["seen_repo_ids"] = sorted(seen_ids)
                self.ledger.update_collector_run(
                    eff_run_id,
                    coverage_count=len(seen_ids),
                    rate_limit_remaining=rate_remaining,
                    rate_limit_reset_at=rate_reset_at,
                    resume_cursor=resume_cursor,
                )

            self.ledger.update_collector_run(
                eff_run_id,
                status="completed",
                coverage_count=len(seen_ids),
                rate_limit_remaining=rate_remaining,
                rate_limit_reset_at=rate_reset_at,
                resume_cursor=resume_cursor,
                finished=True,
            )
            return {
                "ok": True,
                "status": "completed",
                "run_id": eff_run_id,
                "topic": active_topic,
                "coverage_count": len(seen_ids),
                "inserted_snapshots": inserted_snapshots,
                "excluded_counts": excluded_counts,
                "rate_limit_remaining": rate_remaining,
            }
        except RateLimitError as exc:
            self.ledger.update_collector_run(
                eff_run_id,
                status="rate_limited",
                coverage_count=len(seen_ids),
                rate_limit_remaining=exc.remaining,
                rate_limit_reset_at=exc.reset_at,
                resume_cursor=resume_cursor,
                error=str(exc),
            )
            return {
                "ok": False,
                "status": "rate_limited",
                "resumable": True,
                "run_id": eff_run_id,
                "retry_after_s": exc.retry_after_s,
                "rate_limit_reset_at": exc.reset_at,
                "coverage_count": len(seen_ids),
                "inserted_snapshots": inserted_snapshots,
                "error": str(exc),
            }
        except Exception as exc:
            self.ledger.update_collector_run(
                eff_run_id,
                status="failed",
                coverage_count=len(seen_ids),
                resume_cursor=resume_cursor,
                error=f"{type(exc).__name__}: {exc}",
                finished=True,
            )
            return {
                "ok": False,
                "status": "failed",
                "run_id": eff_run_id,
                "error": f"{type(exc).__name__}: {exc}",
            }

    def build_leaderboard_for_run(self, run_id: str) -> Dict[str, Any]:
        cur = self.ledger.get_snapshots_for_run(run_id)
        hist: List[Dict[str, Any]] = []
        for s in cur:
            hist.extend(self.ledger.get_snapshots_for_repo(int(s["repo_id"])))
        return compute_net_growth_leaderboard(
            cur,
            hist,
            tolerance_minutes=self.cfg.snapshot_window_tolerance_minutes,
            top_n=self.cfg.top_leaderboard_n,
        )
