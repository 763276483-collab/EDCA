"""High-Level EDCA Experience Learning Service (integrated into core/daemon.py).

Delivery goal:
Inside EDCA Desktop, users can toggle "经验学习", view daily GitHub 24h net-growth discoveries,
launch controlled Harness² trials, inspect source permalinks & real upstream trajectories,
confirm first-time promotion, verify cross-task hits, and revoke lessons atomically —
without operating a second product, and with zero impact on existing EDCA when disabled.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .collector import (
    GitHubCollector,
    GitHubRestTransport,
    compute_net_growth_leaderboard,
    format_utc_iso,
    select_daily_deep_reads,
)
from .config import LearnConfig, load_learn_config, save_learn_config
from .evaluator import evaluate_controlled_trial, run_four_arm_offline_replay
from .evidence import (
    build_weekly_commonality_summary,
    extract_structured_evidence_from_files,
    persist_extracted_evidence_and_candidates,
)
from .ledger import LearnLedger, new_learn_id, utc_now_iso
from .scheduler import LearnScheduler, compute_next_daily_utc, generate_daily_report_markdown
from .selector import VerifiedLessonSelector
from .worker import Harness2WorkerController


def _default_offline_two_day_fixtures() -> Dict[str, Any]:
    """Deterministic 2-day snapshot + static source fixtures (works completely offline, no keys)."""
    t_now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)  # 09:00 UTC+8
    t_prev = t_now - timedelta(hours=24)
    return {
        "t_prev_iso": format_utc_iso(t_prev),
        "t_now_iso": format_utc_iso(t_now),
        "day1_repos": [
            {"id": 1001, "full_name": "google-research/harness2", "stargazers_count": 200, "archived": False, "fork": False, "license": {"spdx_id": "Apache-2.0"}, "topics": ["agent-harness", "ai-memory"], "description": "Recursive agent harnessing for an open world", "head_sha": "6868817518876de8fd170c6a8354daca273b6191"},
            {"id": 1002, "full_name": "acme-ai/snapshot-ranker", "stargazers_count": 400, "archived": False, "fork": False, "license": {"spdx_id": "MIT"}, "topics": ["retrieval", "agent-tools"], "description": "Snapshot net growth ranking with negative delta preservation", "head_sha": "abc1111111111111111111111111111111111111"},
            {"id": 1003, "full_name": "open-mem/legacy-index", "stargazers_count": 150, "archived": False, "fork": False, "license": {"spdx_id": "Apache-2.0"}, "topics": ["ai-memory", "retrieval"], "description": "Memory index with numeric repo_id join", "head_sha": "def2222222222222222222222222222222222222"},
            {"id": 1004, "full_name": "tie-org/tool-z", "stargazers_count": 300, "archived": False, "fork": False, "license": {"spdx_id": "BSD-3-Clause"}, "topics": ["agent-tools"], "description": "Deterministic agent tooling", "head_sha": "1113333333333333333333333333333333333333"},
            {"id": 1005, "full_name": "tie-org/tool-a", "stargazers_count": 300, "archived": False, "fork": False, "license": {"spdx_id": "MIT"}, "topics": ["agent-tools"], "description": "Deterministic agent tooling sibling", "head_sha": "2224444444444444444444444444444444444444"},
            # Excluded cases: archived, fork, unverified license
            {"id": 1091, "full_name": "old/archived-repo", "stargazers_count": 500, "archived": True, "fork": False, "license": {"spdx_id": "MIT"}},
            {"id": 1092, "full_name": "user/forked-repo", "stargazers_count": 500, "archived": False, "fork": True, "license": {"spdx_id": "MIT"}},
            {"id": 1093, "full_name": "closed/no-license", "stargazers_count": 500, "archived": False, "fork": False, "license": {"spdx_id": "NOASSERTION"}},
        ],
        "day2_repos": [
            # +18 (200 -> 218)
            {"id": 1001, "full_name": "google-research/harness2", "stargazers_count": 218, "archived": False, "fork": False, "license": {"spdx_id": "Apache-2.0"}, "topics": ["agent-harness", "ai-memory"], "description": "Recursive agent harnessing for an open world", "head_sha": "6868817518876de8fd170c6a8354daca273b6191"},
            # -5 negative delta (400 -> 395)
            {"id": 1002, "full_name": "acme-ai/snapshot-ranker", "stargazers_count": 395, "archived": False, "fork": False, "license": {"spdx_id": "MIT"}, "topics": ["retrieval", "agent-tools"], "description": "Snapshot net growth ranking with negative delta preservation", "head_sha": "abc2222222222222222222222222222222222222"},
            # Renamed repo, same repo_id 1003: +25 (150 -> 175)
            {"id": 1003, "full_name": "open-mem/renamed-index", "stargazers_count": 175, "archived": False, "fork": False, "license": {"spdx_id": "Apache-2.0"}, "topics": ["ai-memory", "retrieval"], "description": "Memory index with numeric repo_id join", "head_sha": "def3333333333333333333333333333333333333"},
            # Tie +10 each (1004 before 1005 by numeric repo_id)
            {"id": 1004, "full_name": "tie-org/tool-z", "stargazers_count": 310, "archived": False, "fork": False, "license": {"spdx_id": "BSD-3-Clause"}, "topics": ["agent-tools"], "description": "Deterministic agent tooling", "head_sha": "1113333333333333333333333333333333333333"},
            {"id": 1005, "full_name": "tie-org/tool-a", "stargazers_count": 310, "archived": False, "fork": False, "license": {"spdx_id": "MIT"}, "topics": ["agent-tools"], "description": "Deterministic agent tooling sibling", "head_sha": "2224444444444444444444444444444444444444"},
            # Brand-new 900-star repo (MUST NOT rank as +900; marked insufficient_history)
            {"id": 1006, "full_name": "viral/new-900-stars", "stargazers_count": 900, "archived": False, "fork": False, "license": {"spdx_id": "Apache-2.0"}, "topics": ["ai-memory"], "description": "Brand new repo without yesterday snapshot", "head_sha": "9990000000000000000000000000000000000000"},
        ],
        "sample_source_files": {
            1002: {
                "README.md": (
                    "# snapshot-ranker\n"
                    "When a repository has missing prior 24h snapshot records, mark insufficient_history instead of zero.\n"
                    "Always preserve negative delta drops (e.g. 400 -> 395 = -5) and join by numeric repo_id across renames.\n"
                ),
                "src/ranker.py": (
                    "# Pure static reference excerpt (never executed by EDCA)\n"
                    "def compute_delta(cur, prev):\n"
                    "    if prev is None:\n"
                    "        return 'insufficient_history'\n"
                    "    return cur - prev  # preserve negative delta\n"
                ),
            }
        },
    }


def _default_task_payload(task_type: str) -> Dict[str, Any]:
    """Host-side copy of offline task payload so evaluator scores independently of worker."""
    if task_type == "rank_downloads":
        return {
            "metric_field": "downloads",
            "id_field": "pkg_id",
            "name_field": "pkg_name",
            "historical_snapshots": [
                {"pkg_id": 201, "pkg_name": "pkg/fast", "downloads": 1000, "observed_at": "2026-12-26T01:00:00Z"},
                {"pkg_id": 202, "pkg_name": "pkg/drop", "downloads": 800, "observed_at": "2026-12-26T01:00:00Z"},
                {"pkg_id": 203, "pkg_name": "pkg/legacy-name", "downloads": 500, "observed_at": "2026-12-26T01:10:00Z"},
                {"pkg_id": 204, "pkg_name": "pkg/z-tie", "downloads": 200, "observed_at": "2026-12-26T01:00:00Z"},
                {"pkg_id": 205, "pkg_name": "pkg/a-tie", "downloads": 200, "observed_at": "2026-12-26T01:00:00Z"},
            ],
            "current_snapshots": [
                {"pkg_id": 201, "pkg_name": "pkg/fast", "downloads": 1120, "observed_at": "2026-12-27T01:00:00Z"},
                {"pkg_id": 202, "pkg_name": "pkg/drop", "downloads": 760, "observed_at": "2026-12-27T01:00:00Z"},
                {"pkg_id": 203, "pkg_name": "pkg/new-name", "downloads": 590, "observed_at": "2026-12-27T01:05:00Z"},
                {"pkg_id": 204, "pkg_name": "pkg/z-tie", "downloads": 250, "observed_at": "2026-12-27T01:00:00Z"},
                {"pkg_id": 205, "pkg_name": "pkg/a-tie", "downloads": 250, "observed_at": "2026-12-27T01:00:00Z"},
                {"pkg_id": 206, "pkg_name": "pkg/brand-new", "downloads": 5000, "observed_at": "2026-12-27T01:00:00Z"},
            ],
        }
    return {
        "metric_field": "stars",
        "id_field": "repo_id",
        "name_field": "full_name",
        "historical_snapshots": [
            {"repo_id": 101, "full_name": "org/alpha", "stars": 200, "observed_at": "2026-12-26T01:00:00Z"},
            {"repo_id": 102, "full_name": "org/beta", "stars": 400, "observed_at": "2026-12-26T01:05:00Z"},
            {"repo_id": 103, "full_name": "org/gamma-old", "stars": 150, "observed_at": "2026-12-26T00:50:00Z"},
            {"repo_id": 104, "full_name": "org/tie-a", "stars": 300, "observed_at": "2026-12-26T01:00:00Z"},
            {"repo_id": 105, "full_name": "org/tie-b", "stars": 300, "observed_at": "2026-12-26T01:00:00Z"},
            {"repo_id": 106, "full_name": "org/late-snap", "stars": 500, "observed_at": "2026-12-25T23:00:00Z"},
        ],
        "current_snapshots": [
            {"repo_id": 101, "full_name": "org/alpha", "stars": 218, "observed_at": "2026-12-27T01:00:00Z"},
            {"repo_id": 101, "full_name": "org/alpha", "stars": 215, "observed_at": "2026-12-27T00:55:00Z"},
            {"repo_id": 102, "full_name": "org/beta", "stars": 395, "observed_at": "2026-12-27T01:02:00Z"},
            {"repo_id": 103, "full_name": "org/gamma-renamed", "stars": 175, "observed_at": "2026-12-27T01:00:00Z"},
            {"repo_id": 104, "full_name": "org/zzz-tie", "stars": 310, "observed_at": "2026-12-27T01:00:00Z"},
            {"repo_id": 105, "full_name": "org/aaa-tie", "stars": 310, "observed_at": "2026-12-27T01:00:00Z"},
            {"repo_id": 106, "full_name": "org/late-snap", "stars": 540, "observed_at": "2026-12-27T01:00:00Z"},
            {"repo_id": 107, "full_name": "org/new-900", "stars": 900, "observed_at": "2026-12-27T01:00:00Z"},
        ],
    }


class ExperienceLearningService:
    """Facade owned by EDCACoreApp (`self.learn`) using an isolated SQLite DB & bwrap worker."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        bge_holder: Any = None,
        worker_runner_override: Optional[Callable[[Dict[str, Any], Path], Dict[str, Any]]] = None,
        github_transport: Optional[GitHubRestTransport] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.learn_dir = self.data_dir / "learn"
        self.learn_dir.mkdir(parents=True, exist_ok=True)
        self.cfg: LearnConfig = load_learn_config(self.data_dir)
        self.ledger = LearnLedger(self.learn_dir / "edca_learn.sqlite3")
        self.selector = VerifiedLessonSelector(
            self.ledger,
            bge_holder=bge_holder,
            lr_weights_path=self.cfg.legacy_lr_weights_path,
            budget_chars=self.cfg.evidence_budget_chars,
        )
        self.worker = Harness2WorkerController(
            self.cfg,
            work_base_dir=self.learn_dir / "worker_tmp",
            runner_override=worker_runner_override,
        )
        self._github_transport = github_transport
        self._last_eval_report: Optional[Dict[str, Any]] = None
        from .reading import DailyReader
        self.reader = DailyReader(self)
        self.scheduler = LearnScheduler(
            get_config=lambda: self.cfg,
            run_daily_callback=self._scheduled_discovery,
        )
        if self.cfg.enabled and self.cfg.schedule_enabled:
            self.scheduler.start()

    def _scheduled_discovery(self, slot):
        tz = timezone(timedelta(hours=self.cfg.local_tz_offset_hours))
        due = datetime.fromisoformat(slot).replace(tzinfo=tz)
        path = self.learn_dir / "learn_config.json"
        # Do not backdate a newly enabled schedule or a new provider.
        if path.exists() and path.stat().st_mtime >= due.timestamp()+60:
            return {"ok":True,"skipped":"configured_after_slot"}
        for job in self.ledger.list_collector_runs(limit=100):
            if (job.get("trigger_slot") or "")[:10] == slot[:10]:
                return {"ok":True,"skipped":"already_attempted"}
        return self.run_daily_discovery(trigger_slot=slot)

    def close(self) -> None:
        self.scheduler.stop()
        self.ledger.close()

    def update_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        merged = self.cfg.to_dict()
        for k, v in (patch or {}).items():
            if k in merged:
                merged[k] = v
        self.cfg = save_learn_config(self.data_dir, LearnConfig.from_dict(merged))
        self.worker.cfg = self.cfg
        self.selector.budget_chars = self.cfg.evidence_budget_chars
        if self.cfg.enabled and self.cfg.schedule_enabled:
            self.scheduler.start()
        else:
            self.scheduler.stop()
        self.ledger.log_audit("config_updated", "user", "learn_config", {"enabled": self.cfg.enabled, "schedule_enabled": self.cfg.schedule_enabled})
        return self.cfg.to_dict()

    def get_overview(self) -> Dict[str, Any]:
        runs = self.ledger.list_collector_runs(limit=20)
        latest_completed = next((r for r in runs if r["status"] == "completed"), None)
        leaderboard: Dict[str, Any] = {
            "board_title": "观察池近 24 小时净增榜",
            "coverage_disclaimer": "基于固定观察名单与主题轮换 GitHub REST 搜索抽样，不保证全站覆盖。",
            "ranked_total": 0,
            "insufficient_total": 0,
            "is_first_run_cold_start": False,
            "top_leaderboard": [],
            "insufficient_history": [],
            "first_run_trial_reads": [],
        }
        deep_reads: List[Dict[str, Any]] = []
        if latest_completed:
            collector = GitHubCollector(self.ledger, self.cfg, transport=self._github_transport)
            leaderboard = collector.build_leaderboard_for_run(latest_completed["run_id"])
            repos_map = {int(r["repo_id"]): r for r in self.ledger.list_repos(limit=200)}
            ev_rows = self.ledger.list_evidence(kind="source_fact", limit=200)
            analyzed_sha = {int(e["repo_id"]): str(e["sha"]) for e in ev_rows}
            deep_reads = select_daily_deep_reads(
                leaderboard,
                repos_map,
                analyzed_sha,
                max_deep_reads=self.cfg.max_deep_read_per_day,
            )

        daily_md = generate_daily_report_markdown(
            leaderboard=leaderboard,
            deep_reads=deep_reads,
            ledger=self.ledger,
        )
        next_utc = compute_next_daily_utc(self.cfg.daily_time_local, self.cfg.local_tz_offset_hours)
        return {
            "ok": True,
            "config": self.cfg.to_dict(),
            "next_scheduled_utc": format_utc_iso(next_utc),
            "environment": self.worker.probe_environment(),
            "budget": self.worker.budget_status(),
            "state_pointers": {
                "production": self.ledger.get_state_pointer("production"),
                "experiment": self.ledger.get_state_pointer("experiment"),
                "invalidation_generation": self.ledger.get_invalidation_generation(),
            },
            "readings": self.reader.history(),
            "collector_runs": runs[:10],
            "leaderboard": leaderboard,
            "deep_read_candidates": deep_reads,
            "evidence": self.ledger.list_evidence(limit=60),
            "lessons": self.ledger.list_lessons(limit=60),
            "trials": self.ledger.list_trials(limit=30),
            "adoptions": self.ledger.list_adoptions(limit=30),
            "weekly_commonality": build_weekly_commonality_summary(self.ledger),
            "daily_report_markdown": daily_md,
            "audit_logs": self.ledger.list_audit_logs(limit=40),
            "four_arm_eval": self._last_eval_report,
        }

    def run_daily_discovery(
        self,
        *,
        trigger_slot: Optional[str] = None,
        offline_fixture: bool = False,
        resume_from_run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run daily GitHub snapshot discovery (live REST or offline deterministic 2-day fixture)."""
        if offline_fixture:
            return self.run_offline_two_day_fixture()

        collector = GitHubCollector(self.ledger, self.cfg, transport=self._github_transport)
        res = collector.collect(
            trigger_slot=trigger_slot,
            resume_from_run_id=resume_from_run_id,
        )
        if res.get("ok") and res.get("run_id"):
            lb = collector.build_leaderboard_for_run(res["run_id"])
            res["leaderboard"] = lb
            if self.cfg.enabled and not res.get("duplicate_trigger_skipped"):
                res["readings"] = self.reader.run(collector.transport, lb)
        return res

    def run_offline_two_day_fixture(self) -> Dict[str, Any]:
        """Replay deterministic 2-day snapshots + static forensics completely offline (zero network)."""
        fx = _default_offline_two_day_fixtures()
        from .collector import filter_eligible_repo

        # Day 1 run
        run1_id = "offline_fixture_day1"
        created1, _ = self.ledger.start_collector_run(
            run1_id,
            {"mode": "offline_fixture", "day": 1, "note": "deterministic 2-day fixture"},
        ) if not any(r["run_id"] == run1_id for r in self.ledger.list_collector_runs(limit=50)) else (False, {"run_id": run1_id})
        if created1:
            cnt1 = 0
            for raw in fx["day1_repos"]:
                ok, _, norm = filter_eligible_repo(raw, self.cfg.allowed_licenses)
                if not ok or norm is None:
                    continue
                self.ledger.upsert_repo_and_snapshot(
                    repo_id=norm["repo_id"],
                    full_name=norm["full_name"],
                    license_spdx=norm["license_spdx"],
                    license_verified=norm["license_verified"],
                    archived=False,
                    is_fork=False,
                    observed_at=fx["t_prev_iso"],
                    stars=norm["stars"],
                    run_id=run1_id,
                    query_tag="offline_fixture",
                    topics=norm["topics"],
                    html_url=norm["html_url"],
                    description=norm["description"],
                    head_sha=norm["head_sha"],
                )
                cnt1 += 1
            self.ledger.update_collector_run(run1_id, status="completed", coverage_count=cnt1, finished=True)

        # Day 2 run (idempotent!)
        run2_id = "offline_fixture_day2"
        created2, _ = self.ledger.start_collector_run(
            run2_id,
            {"mode": "offline_fixture", "day": 2, "note": "deterministic 2-day fixture"},
        ) if not any(r["run_id"] == run2_id for r in self.ledger.list_collector_runs(limit=50)) else (False, {"run_id": run2_id})
        if created2:
            cnt2 = 0
            for raw in fx["day2_repos"]:
                ok, _, norm = filter_eligible_repo(raw, self.cfg.allowed_licenses)
                if not ok or norm is None:
                    continue
                self.ledger.upsert_repo_and_snapshot(
                    repo_id=norm["repo_id"],
                    full_name=norm["full_name"],
                    license_spdx=norm["license_spdx"],
                    license_verified=norm["license_verified"],
                    archived=False,
                    is_fork=False,
                    observed_at=fx["t_now_iso"],
                    stars=norm["stars"],
                    run_id=run2_id,
                    query_tag="offline_fixture",
                    topics=norm["topics"],
                    html_url=norm["html_url"],
                    description=norm["description"],
                    head_sha=norm["head_sha"],
                )
                cnt2 += 1
            self.ledger.update_collector_run(run2_id, status="completed", coverage_count=cnt2, finished=True)

        collector = GitHubCollector(self.ledger, self.cfg)
        lb = collector.build_leaderboard_for_run(run2_id)

        # Static source forensics on pinned commit SHA for repo 1002
        ext = extract_structured_evidence_from_files(
            repo_id=1002,
            full_name="acme-ai/snapshot-ranker",
            sha="abc2222222222222222222222222222222222222",
            files=fx["sample_source_files"][1002],
            repo_family="acme-ai",
            is_fork=False,
        )
        persisted = persist_extracted_evidence_and_candidates(self.ledger, ext)
        return {
            "ok": True,
            "status": "completed",
            "execution_kind": "offline_fixture",
            "day1_run_id": run1_id,
            "day2_run_id": run2_id,
            "leaderboard": lb,
            "persisted_evidence_ids": persisted["evidence_ids"],
            "persisted_lesson_ids": persisted["lesson_ids"],
        }

    def ingest_static_repo_evidence(
        self,
        *,
        repo_id: int,
        full_name: str,
        sha: str,
        files: Dict[str, str],
        repo_family: str = "",
        is_fork: bool = False,
    ) -> Dict[str, Any]:
        """Run static commit-pinned source forensics (with prompt-injection sanitization)."""
        prev_evs = self.ledger.list_evidence(repo_id=repo_id, kind="source_fact", limit=1)
        last_sha = str(prev_evs[0]["sha"]) if prev_evs else ""
        ext = extract_structured_evidence_from_files(
            repo_id=repo_id,
            full_name=full_name,
            sha=sha,
            files=files,
            repo_family=repo_family,
            is_fork=is_fork,
            last_analyzed_sha=last_sha,
        )
        res = persist_extracted_evidence_and_candidates(self.ledger, ext)
        return {"ok": True, **res}

    def run_controlled_trial(
        self,
        *,
        task_type: str = "rank_snapshots",
        mode: str = "parallel",
        k: int = 2,
        seed: int = 7,
        job_id: Optional[str] = None,
        evidence_ids: Optional[Sequence[str]] = None,
        context: str = "缺少昨日快照时标记历史不足，保留负增长与按数字 repo_id 关联",
        fixture_payload: Optional[Dict[str, Any]] = None,
        lesson_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Launch a controlled trial via isolated real upstream Harness² + independent evaluator."""
        eff_job_id = job_id or new_learn_id("job")
        # Build host-verified evidence set for this job
        all_ev = {e["id"]: e for e in self.ledger.list_evidence(limit=300)}
        req_ev_ids = list(evidence_ids) if evidence_ids is not None else list(all_ev.keys())[:2]
        allowed_ev_set = set(all_ev.keys())

        # Verify all requested evidence IDs exist BEFORE passing to worker
        for eid in req_ev_ids:
            if eid not in allowed_ev_set:
                self.ledger.log_audit("forged_evidence_id_blocked", "host", eid, {"job_id": eff_job_id})
                return {
                    "ok": False,
                    "status": "rejected_forged_evidence",
                    "error": f"forged_or_unknown_evidence_id:{eid}",
                    "job_id": eff_job_id,
                }

        ev_items = [all_ev[eid] for eid in req_ev_ids]
        from .selector import build_bounded_evidence_pack

        ev_pack, _ = build_bounded_evidence_pack(ev_items, budget_chars=self.cfg.evidence_budget_chars)
        eval_payload = fixture_payload or _default_task_payload(
            "rank_downloads" if task_type in ("rank_downloads", "cross_task_probe") else "rank_snapshots"
        )

        req_msg: Dict[str, Any] = {
            "v": 1,
            "job_id": eff_job_id,
            "task_type": task_type,
            "fixture_id": f"fx_{task_type}",
            "base_rev": "base_v1",
            "evidence_ids": req_ev_ids,
            "evidence_pack": ev_pack,
            "context": context,
            "mode": mode,
            "k": min(int(k), self.cfg.max_candidates_k),
            "seed": int(seed),
            "timeout_s": self.cfg.max_job_timeout_s,
            "max_calls": self.cfg.max_total_calls,
            "allow_paid_model_calls": False,
        }
        if fixture_payload is not None:
            req_msg["fixture_payload"] = fixture_payload

        resp = self.worker.execute_job(req_msg, allowed_evidence_ids=allowed_ev_set)

        # Independent ground-truth grading (never run inside proposer/editor!)
        eval_res: Optional[Dict[str, Any]] = None
        if resp.get("status") in ("proposed", "kept_base") and resp.get("deliverable") is not None:
            eval_res = evaluate_controlled_trial(
                base_deliverable=resp.get("base_deliverable"),
                candidate_deliverable=resp.get("deliverable"),
                fixture_payload=eval_payload,
            )

        # Link or create pending_verification lesson (NEVER auto-promote without user confirmation!)
        linked_lesson_id = lesson_id
        if resp.get("status") == "proposed" and eval_res is not None:
            # Record local_verification evidence row
            exp = resp.get("experience") or {}
            if not req_ev_ids:
                # Attach local verification evidence linked to upstream harness2 repo_id=1001
                _, lv = self.ledger.add_evidence(
                    repo_id=1001,
                    sha=str(resp.get("upstream_commit") or "6868817518876de8fd170c6a8354daca273b6191"),
                    path="tool_descriptions/tool_guidance.md",
                    lines="L1-L8",
                    url=f"https://github.com/google-research/harness2/commit/{resp.get('upstream_commit', '6868817518876de8fd170c6a8354daca273b6191')}",
                    content_hash=str(resp.get("trace_id") or eff_job_id),
                    claim=f"[本地验证结果] {task_type}: base={eval_res['base_score']} -> cand={eval_res['candidate_score']} ({eval_res['gain_status']})",
                    kind="local_verification",
                    mechanism=str(exp.get("lesson") or "缺失历史快照标为 insufficient_history，保留负增长并按数字 ID 稳定排序"),
                    suggestion=str(exp.get("lesson") or context),
                )
                req_ev_ids = [lv["id"]]

            if linked_lesson_id and self.ledger.get_lesson(linked_lesson_id):
                self.ledger.transition_lesson_status(
                    linked_lesson_id,
                    "pending_verification",
                    reason=f"trial:{eff_job_id}:delta={eval_res['delta_score']}",
                    actor="evaluator",
                    h2_trace_id=str(resp.get("trace_id") or ""),
                )
            else:
                exp_lesson = str(exp.get("lesson") or "").strip()
                exp_cue = str(exp.get("cue") or "").strip()
                bilingual_mech = (
                    f"缺失 24h 历史快照时标记 insufficient_history，保留负净增并按数字 ID 稳定排序。({exp_lesson})"
                    if exp_lesson
                    else "缺失 24h 历史快照时标记 insufficient_history，保留负净增并按数字 ID 稳定排序。"
                )
                bilingual_cue = (
                    f"24h 快照净增 下载量净增 缺失历史快照 负增长 排序 | {exp_cue}"
                    if exp_cue
                    else "当计算 24h 净增榜、下载量净增榜或跨日快照对比时"
                )
                bilingual_sug = (
                    "缺失昨日或超时(>30m)快照标记 insufficient_history，禁止补零，保留负增长并按 (-delta, id) 排序。"
                )
                _, created_les = self.ledger.create_lesson(
                    mechanism=bilingual_mech,
                    scope="snapshot_growth_ranking",
                    source_evidence_ids=req_ev_ids,
                    counterexample="首次冷启动期所有仓库均缺昨日快照，应单列主题试读而非混入净增榜。",
                    status="pending_verification",
                    cue=bilingual_cue,
                    suggestion=bilingual_sug,
                    repo_family="acme-ai",
                    source_sha=str(resp.get("upstream_commit") or "6868817518876de8fd170c6a8354daca273b6191"),
                    h2_trace_id=str(resp.get("trace_id") or ""),
                )
                linked_lesson_id = created_les["id"]

        trial_status = (
            "verified"
            if (resp.get("status") in ("proposed", "kept_base") and eval_res is not None)
            else str(resp.get("status") or "failed")
        )
        trace_blob = {
            "diff": resp.get("diff"),
            "adopted_label": resp.get("adopted_label"),
            "experience": resp.get("experience"),
            "library_read_trace": resp.get("library_read_trace"),
            "probe_records": (resp.get("probe_records") or [])[:20],
            "evaluation": eval_res,
            "evidence_ids": req_ev_ids,
            "evidence_pack": ev_pack,
        }
        _, trial_rec = self.ledger.record_trial(
            job_id=eff_job_id,
            task_family=task_type,
            split="dev",
            seed=int(seed),
            model_version="deterministic_offline_editor",
            upstream_commit=str(resp.get("upstream_commit") or "6868817518876de8fd170c6a8354daca273b6191"),
            base_rev=str(resp.get("base_rev") or "base_v1"),
            candidate_rev=str(resp.get("candidate_rev") or "base_v1"),
            mode=mode,
            k=int(req_msg["k"]),
            trace_id=str(resp.get("trace_id") or eff_job_id),
            trace=trace_blob,
            base_score=eval_res["base_score"] if eval_res else None,
            candidate_score=eval_res["candidate_score"] if eval_res else None,
            cost_usd=float((resp.get("usage") or {}).get("cost_usd") or 0.0),
            latency_ms=float(resp.get("latency_ms") or 0.0),
            status=trial_status,
            failure_reason=str(resp.get("error") or ""),
            execution_kind=str(resp.get("execution_kind") or "real_h2_deterministic_adapter"),
            lesson_id=linked_lesson_id,
        )

        return {
            "ok": resp.get("status") in ("proposed", "kept_base", "demo_only"),
            "status": resp.get("status"),
            "error": resp.get("error", ""),
            "trial": trial_rec,
            "evaluation": eval_res,
            "lesson": self.ledger.get_lesson(linked_lesson_id) if linked_lesson_id else None,
            "worker_response": {
                "trace_id": resp.get("trace_id"),
                "execution_kind": resp.get("execution_kind"),
                "diff": resp.get("diff"),
                "adopted_label": resp.get("adopted_label"),
                "library_read_trace": resp.get("library_read_trace"),
                "usage": resp.get("usage"),
            },
        }

    def approve_lesson(self, *, lesson_id: str, trial_id: str, job_id: Optional[str] = None) -> Dict[str, Any]:
        trial = self.ledger.get_trial(trial_id)
        if not trial:
            return {"ok": False, "error": f"trial_not_found:{trial_id}"}
        eff_job = job_id or trial["job_id"]
        created, adp = self.ledger.adopt_lesson(
            job_id=eff_job,
            lesson_id=lesson_id,
            trial_id=trial_id,
            approved_by="user",
            branch_name="production",
        )
        self.selector.invalidate_cache()
        return {
            "ok": True,
            "idempotent_replay": not created,
            "adoption": adp,
            "lesson": self.ledger.get_lesson(lesson_id),
            "state_pointer": self.ledger.get_state_pointer("production"),
        }

    def revoke_lesson(self, *, lesson_id: str, reason: str = "user_revoked") -> Dict[str, Any]:
        res = self.ledger.revoke_lesson(
            lesson_id=lesson_id,
            reason=reason,
            actor="user",
            branch_name="production",
        )
        self.selector.invalidate_cache()
        return res

    def retrieve_lessons(
        self,
        *,
        query: str,
        scope: str,
        branch: str = "production",
        already_injected_ids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        if not self.cfg.enabled and branch == "production":
            return {
                "status": "module_disabled",
                "lessons": [],
                "lesson_ids": [],
                "evidence_ids": [],
                "evidence_pack": "",
                "pack_chars": 0,
            }
        return self.selector.retrieve(
            query=query,
            scope=scope,
            branch=branch,
            already_injected_ids=already_injected_ids,
        )

    def run_four_arm_eval(self, *, seeds: Sequence[int] = (7, 42, 2024), n_bootstrap: int = 5000) -> Dict[str, Any]:
        rep = run_four_arm_offline_replay(seeds=seeds, n_bootstrap=n_bootstrap)
        self._last_eval_report = rep
        return {"ok": True, "report": rep}
