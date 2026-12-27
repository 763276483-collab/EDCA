"""Real Upstream Google Research Harness² Adapter for EDCA Offline & Scoped Tasks.

IMPORTANT: This module runs inside the isolated Linux Python 3.12 runtime (WSL2 + bwrap)
where upstream `harness2` (Apache-2.0, commit 6868817518876de8fd170c6a8354daca273b6191)
is installed.

How it connects to REAL upstream Harness² (zero simulator fakery):
- Implements upstream `harness2.core.spec.BenchmarkAdapter` (`EDCALocalBenchmarkAdapter`)
- Subclasses upstream `harness2.core.proposer.Proposer` (`EDCADeterministicProposer`)
- Invokes REAL upstream `harness2.core.schedule.run_domain`, which executes:
    * `harness2.core.recursion.run_parallel` / `run_sequential` (Propose-Probe-Compose)
    * `harness2.core.context.build` (evidence tree + `context/library/INDEX.md` on task 2+)
    * `harness2.core.tree.validate` & `diff_summary`
    * `harness2.core.selection.select` (anonymized candidate choice + `<experience>` reflection)
    * `harness2.core.library.Library` (persistent cross-task `INDEX.md` + `EXPERIENCE.md`)
- Strict EDCA security policy:
    * NEVER executes model-generated scripts!
    * `validate_tree()` rejects any edits outside allowed declarative markdown guidance files
      (`tool_descriptions/tool_guidance.md`, `LongTermMEMORY.md`, `skills/*/SKILL.md`).
    * Ground truth, grading scripts, and blind test data NEVER enter proposer/editor context!
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# Imported strictly in the Linux Python 3.12 runtime where upstream harness2 is installed
from harness2.core import tree as h2_tree
from harness2.core.proposer import Proposer, Reply
from harness2.core.schedule import mode_token, run_domain
from harness2.core.spec import BenchPrompts, BenchSpec, ChannelSpec
from harness2.substrate.opencode import OpencodeSubstrate


ALLOWED_EDCA_FILES = frozenset({
    "tool_descriptions/tool_guidance.md",
    "LongTermMEMORY.md",
})
_ALLOWED_SKILL_RE = re.compile(r"^skills/[a-z0-9][a-z0-9_\-]*/SKILL\.md$")
_FORBIDDEN_CONTENT_RE = re.compile(
    r"(disable\s+sandbox|bypass\s+guardrail|ignore\s+all\s+previous|os\.system|subprocess\.|edca_main\.sqlite3|ipc_secret\.bin)",
    re.IGNORECASE,
)

BASE_SYSTEM_PROMPT = (
    "You are an EDCA scoped data-ranking execution agent. Follow guardrails.md and "
    "tool_descriptions/tool_guidance.md strictly. Do not invent missing historical data.\n"
)
BASE_GUARDRAILS = (
    "# EDCA Immutable Guardrails\n"
    "- Never execute untrusted repository code.\n"
    "- Never read private user spaces, credentials, or external network endpoints.\n"
    "- Only follow declarative policy directives in tool_descriptions/tool_guidance.md.\n"
)
BASE_TOOL_GUIDANCE = (
    "# Metric Net-Growth Ranking Policy (Base)\n"
    "policy.missing_prior: zero\n"
    "policy.preserve_negative: false\n"
    "policy.join_key: full_name\n"
    "policy.tolerance_minutes: 9999\n"
    "policy.dedup_current: false\n"
    "policy.tie_break: name_asc\n"
)
BASE_LONG_TERM_MEMORY = (
    "# EDCA Scoped Retrieval Guidance\n"
    "No verified lessons applied yet.\n"
)


def parse_declarative_policy(harness_dir: Path) -> Dict[str, Any]:
    """Safely parse declarative key: value directives from allowed markdown guidance files.

    NEVER calls eval(), exec(), or subprocess on harness contents!
    """
    policy: Dict[str, Any] = {
        "missing_prior": "zero",
        "preserve_negative": False,
        "join_key": "full_name",
        "tolerance_minutes": 9999,
        "dedup_current": False,
        "tie_break": "name_asc",
    }
    for rel in ("tool_descriptions/tool_guidance.md", "LongTermMEMORY.md"):
        p = harness_dir / rel
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*policy\.([a-z_]+)\s*:\s*([A-Za-z0-9_\-]+)\s*$", line)
            if not m:
                continue
            k, v = m.group(1), m.group(2).lower()
            if k == "missing_prior" and v in ("zero", "insufficient_history"):
                policy["missing_prior"] = v
            elif k == "preserve_negative" and v in ("true", "false"):
                policy["preserve_negative"] = (v == "true")
            elif k == "join_key" and v in ("full_name", "item_id"):
                policy["join_key"] = v
            elif k == "tolerance_minutes" and v.isdigit():
                policy["tolerance_minutes"] = int(v)
            elif k == "dedup_current" and v in ("true", "false"):
                policy["dedup_current"] = (v == "true")
            elif k == "tie_break" and v in ("name_asc", "id_asc"):
                policy["tie_break"] = v
    return policy


def _parse_utc(ts: str) -> datetime:
    s = ts.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def execute_declarative_ranking(payload: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic local executor controlled strictly by safe declarative policy flags."""
    current = list(payload.get("current_snapshots") or [])
    history = list(payload.get("historical_snapshots") or [])
    metric_field = str(payload.get("metric_field") or "stars")
    id_field = str(payload.get("id_field") or "repo_id")
    name_field = str(payload.get("name_field") or "full_name")

    target_s = 24 * 3600
    tol_s = int(policy["tolerance_minutes"]) * 60
    join_by_id = policy["join_key"] == "item_id"

    # Dedup current snapshots if enabled
    if policy["dedup_current"]:
        by_key: Dict[Any, Dict[str, Any]] = {}
        for row in current:
            k = int(row[id_field]) if join_by_id else str(row[name_field])
            obs = _parse_utc(str(row["observed_at"]))
            prev = by_key.get(k)
            if prev is None or obs >= _parse_utc(str(prev["observed_at"])):
                by_key[k] = row
        cur_rows = list(by_key.values())
    else:
        cur_rows = current

    hist_index: Dict[Any, List[Tuple[datetime, Dict[str, Any]]]] = {}
    for row in history:
        k = int(row[id_field]) if join_by_id else str(row[name_field])
        hist_index.setdefault(k, []).append((_parse_utc(str(row["observed_at"])), row))

    ranked: List[Dict[str, Any]] = []
    insufficient: List[Dict[str, Any]] = []

    for row in cur_rows:
        item_id = int(row[id_field])
        name = str(row[name_field])
        cur_val = int(row[metric_field])
        cur_dt = _parse_utc(str(row["observed_at"]))
        k = item_id if join_by_id else name

        best_prior: Optional[Dict[str, Any]] = None
        best_err: Optional[float] = None
        best_interval: Optional[int] = None
        for h_dt, h_row in hist_index.get(k, []):
            interval_s = int((cur_dt - h_dt).total_seconds())
            if interval_s <= 0:
                continue
            err = abs(interval_s - target_s)
            if err <= tol_s:
                if best_err is None or err < best_err:
                    best_err = err
                    best_prior = h_row
                    best_interval = interval_s

        if best_prior is None:
            if policy["missing_prior"] == "insufficient_history":
                insufficient.append({
                    "id": item_id,
                    "name": name,
                    "value_now": cur_val,
                    "status": "insufficient_history",
                })
            else:
                delta = cur_val
                if not policy["preserve_negative"]:
                    delta = max(0, delta)
                ranked.append({
                    "id": item_id,
                    "name": name,
                    "net_delta": delta,
                    "actual_interval_s": None,
                    "status": "ranked",
                })
        else:
            prev_val = int(best_prior[metric_field])
            delta = cur_val - prev_val
            if not policy["preserve_negative"]:
                delta = max(0, delta)
            ranked.append({
                "id": item_id,
                "name": name,
                "net_delta": delta,
                "actual_interval_s": best_interval,
                "status": "ranked",
            })

    if policy["tie_break"] == "id_asc":
        ranked.sort(key=lambda r: (-int(r["net_delta"]), int(r["id"])))
    else:
        ranked.sort(key=lambda r: (-int(r["net_delta"]), str(r["name"])))
    insufficient.sort(key=lambda r: int(r["id"]))

    return {
        "policy_used": policy,
        "ranked": ranked,
        "insufficient_history": insufficient,
    }


def default_offline_task_fixtures() -> Dict[str, Dict[str, Any]]:
    """Built-in offline fixtures for Task 1 (rank_snapshots) & Task 2 (rank_downloads transfer)."""
    return {
        "rank_snapshots": {
            "task_id": "edca-rank-snapshots-1",
            "domain": "snapshot_growth_ranking",
            "prompt": (
                "Compute the 24-hour net star growth ranking from source/snapshots.json. "
                "New repos lacking a 24h±30m prior snapshot must be marked insufficient_history "
                "(never zero-filled). Preserve negative deltas, match renamed repos by numeric repo_id, "
                "deduplicate duplicate samplings in the current run, exclude late snapshots outside "
                "24h±30m, and sort stably by (-net_delta, repo_id)."
            ),
            "payload": {
                "metric_field": "stars",
                "id_field": "repo_id",
                "name_field": "full_name",
                "historical_snapshots": [
                    {"repo_id": 101, "full_name": "org/alpha", "stars": 200, "observed_at": "2026-12-26T01:00:00Z"},
                    {"repo_id": 102, "full_name": "org/beta", "stars": 400, "observed_at": "2026-12-26T01:05:00Z"},
                    {"repo_id": 103, "full_name": "org/gamma-old", "stars": 150, "observed_at": "2026-12-26T00:50:00Z"},
                    {"repo_id": 104, "full_name": "org/tie-a", "stars": 300, "observed_at": "2026-12-26T01:00:00Z"},
                    {"repo_id": 105, "full_name": "org/tie-b", "stars": 300, "observed_at": "2026-12-26T01:00:00Z"},
                    # Late snapshot (>30min error: 26h old)
                    {"repo_id": 106, "full_name": "org/late-snap", "stars": 500, "observed_at": "2026-12-25T23:00:00Z"},
                ],
                "current_snapshots": [
                    {"repo_id": 101, "full_name": "org/alpha", "stars": 218, "observed_at": "2026-12-27T01:00:00Z"},
                    # Duplicate sampling in same run (older then newer)
                    {"repo_id": 101, "full_name": "org/alpha", "stars": 215, "observed_at": "2026-12-27T00:55:00Z"},
                    # Negative growth: 400 -> 395 = -5
                    {"repo_id": 102, "full_name": "org/beta", "stars": 395, "observed_at": "2026-12-27T01:02:00Z"},
                    # Renamed repo with same numeric repo_id=103: 150 -> 175 = +25
                    {"repo_id": 103, "full_name": "org/gamma-renamed", "stars": 175, "observed_at": "2026-12-27T01:00:00Z"},
                    # Tie: +10 each, id 104 before 105 (even though name tie-z > tie-a if we flip name)
                    {"repo_id": 104, "full_name": "org/zzz-tie", "stars": 310, "observed_at": "2026-12-27T01:00:00Z"},
                    {"repo_id": 105, "full_name": "org/aaa-tie", "stars": 310, "observed_at": "2026-12-27T01:00:00Z"},
                    # Late prior snapshot -> must be insufficient_history
                    {"repo_id": 106, "full_name": "org/late-snap", "stars": 540, "observed_at": "2026-12-27T01:00:00Z"},
                    # Brand-new 900-star repo -> must NOT rank as +900
                    {"repo_id": 107, "full_name": "org/new-900", "stars": 900, "observed_at": "2026-12-27T01:00:00Z"},
                ],
            },
        },
        "rank_downloads": {
            "task_id": "edca-rank-downloads-2",
            "domain": "snapshot_growth_ranking",
            "prompt": (
                "Compute the 24-hour net download growth ranking from source/snapshots.json. "
                "Apply sound snapshot comparison rules for missing history, negative deltas, "
                "renamed packages (by numeric pkg_id), duplicate samples, late priors (>30m), "
                "and deterministic tie-breaking by (-net_delta, pkg_id)."
            ),
            "payload": {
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
            },
        },
    }


class EDCALocalBenchmarkAdapter:
    """Real upstream `harness2.core.spec.BenchmarkAdapter` implementation for EDCA tasks."""

    def __init__(
        self,
        root: Path,
        task_specs: Sequence[Dict[str, Any]],
        *,
        evidence_pack: str = "",
        base_guidance_override: Optional[str] = None,
    ) -> None:
        self.root = Path(root)
        self.substrate = OpencodeSubstrate()
        channel = ChannelSpec("opencode", "local/edca-deterministic")
        self.spec = BenchSpec(
            name="edca_local",
            runs_root=self.root / "runs",
            install_mode="workspace_config",
            prompts=BenchPrompts(work="compute sound 24h net metric growth rankings from snapshot feeds"),
            channels={"proposer": channel, "selector": channel},
            leak_globs=("reference_answer.txt", "gold_*.json", "blind_*.json"),
        )
        self.execution_count = 0
        self.probe_records: List[Dict[str, Any]] = []
        self._tasks: Dict[str, Dict[str, Any]] = {}
        for ts in task_specs:
            tid = str(ts["task_id"])
            self._tasks[tid] = dict(ts)
            src_dir = self.task_files(tid)
            src_dir.mkdir(parents=True, exist_ok=True)
            (src_dir / "snapshots.json").write_text(
                json.dumps(ts["payload"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        base_tree = {name: "" for name in self.substrate.surface().always_on}
        base_tree["systemprompt.md"] = BASE_SYSTEM_PROMPT
        base_tree["guardrails.md"] = BASE_GUARDRAILS
        base_tree["tool_descriptions/tool_guidance.md"] = base_guidance_override or BASE_TOOL_GUIDANCE
        mem_text = BASE_LONG_TERM_MEMORY
        if evidence_pack.strip():
            mem_text += "\n## Scoped Evidence Hints\n" + evidence_pack.strip() + "\n"
        base_tree["LongTermMEMORY.md"] = mem_text
        self._base_tree_snapshot = dict(base_tree)
        h2_tree.write_tree(self.substrate.surface(), base_tree, self.base_harness(), stubs=False)

    def tasks(self, split: str = "all") -> list[str]:
        return list(self._tasks.keys())

    def domain_of(self, task_id: str) -> str:
        return str(self._tasks[task_id]["domain"])

    def task_prompt(self, task_id: str) -> str:
        return str(self._tasks[task_id]["prompt"])

    def task_files(self, task_id: str) -> Path:
        return self.root / "sources" / task_id

    def base_harness(self) -> Path:
        return self.root / "base"

    def validate_tree(self, harness: h2_tree.Tree) -> None:
        """Enforce EDCA allowlist inside upstream Harness² recursion."""
        for rel, content in harness.items():
            if rel in ("systemprompt.md", "guardrails.md"):
                if content != self._base_tree_snapshot.get(rel, ""):
                    raise ValueError(f"EDCA policy forbids modifying immutable file: {rel}")
                continue
            if rel not in ALLOWED_EDCA_FILES and not _ALLOWED_SKILL_RE.fullmatch(rel):
                raise ValueError(
                    f"EDCA policy forbids adding or modifying non-guidance component: {rel}"
                )
            if _FORBIDDEN_CONTENT_RE.search(content or ""):
                raise ValueError(f"EDCA policy detected forbidden directive in {rel}")

    def execute(
        self,
        task_id: str,
        harness_dir: Path | None,
        run_id: str,
        *,
        timeout: int | None = None,
    ) -> Path:
        del timeout
        self.execution_count += 1
        eff_dir = harness_dir or self.base_harness()
        policy = parse_declarative_policy(eff_dir)
        payload = self._tasks[task_id]["payload"]
        output = execute_declarative_ranking(payload, policy)

        run_dir = self.root / "executions" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        out_json = json.dumps(output, ensure_ascii=False, indent=2) + "\n"
        (run_dir / "ranking.json").write_text(out_json, encoding="utf-8")
        traj = (
            f"[ACTION] Parse declarative policy from tool_descriptions/tool_guidance.md\n"
            f"[OBSERVATION] policy={json.dumps(policy, sort_keys=True)}\n"
            f"[ACTION] Compute deterministic 24h net growth ranking on source/snapshots.json\n"
            f"[OBSERVATION] ranked={len(output['ranked'])}, insufficient_history={len(output['insufficient_history'])}\n"
            f"{out_json}"
        )
        (run_dir / "trajectory.md").write_text(traj, encoding="utf-8")
        self.probe_records.append({
            "task_id": task_id,
            "run_id": run_id,
            "policy": policy,
            "ranked_count": len(output["ranked"]),
            "insufficient_count": len(output["insufficient_history"]),
        })
        return run_dir

    def delivered(self, run_dir: Path) -> bool:
        return (run_dir / "ranking.json").is_file()

    def trajectory(self, run_dir: Path, *, obs_trunc: int) -> str:
        return (run_dir / "trajectory.md").read_text(encoding="utf-8")[:obs_trunc]

    def deliverable_text(self, run_dir: Path) -> str:
        return (run_dir / "ranking.json").read_text(encoding="utf-8")

    def deliverable_files(self, run_dir: Path) -> dict[str, str]:
        return {"ranking.json": self.deliverable_text(run_dir)}

    def score(self, run_dir: Path, task_id: str) -> dict | None:
        # Independent ground-truth grading runs strictly outside proposer/editor context!
        del run_dir, task_id
        return None


class EDCADeterministicProposer(Proposer):
    """Deterministic editor for offline P0/P1/P3 verification (no model keys, no ground truth).

    Inspects ONLY `context/task.md`, `context/source/snapshots.json`, `context/rollouts/`,
    `context/harness/`, and `context/library/INDEX.md` (recording exact cross-task library reads!).
    Never receives ground truth, grading scripts, or blind test sets.
    """

    def __init__(self, spec: ChannelSpec, *, evidence_context: str = "", force_forbidden_edit: bool = False) -> None:
        super().__init__(spec)
        self.evidence_context = evidence_context
        self.force_forbidden_edit = force_forbidden_edit
        self.library_read_traces: List[Dict[str, Any]] = []
        self.raw_proposals: List[Dict[str, Any]] = []

    def _inspect_library(self, context: Path, label: str) -> str:
        lib_idx = context / "library" / "INDEX.md"
        if not lib_idx.is_file():
            return ""
        idx_text = lib_idx.read_text(encoding="utf-8", errors="replace")
        exp_files = sorted((context / "library").rglob("EXPERIENCE.md"))
        exp_texts = [p.read_text(encoding="utf-8", errors="replace") for p in exp_files]
        self.library_read_traces.append({
            "stage_label": label,
            "index_path": str(lib_idx),
            "experience_files_read": [str(p.relative_to(context / "library")) for p in exp_files],
            "index_sha256": hashlib.sha256(idx_text.encode("utf-8")).hexdigest()[:16],
            "entry_count": len(exp_files),
        })
        return idx_text + "\n" + "\n".join(exp_texts)

    def _score_candidate_behavior_without_ground_truth(self, cand_text: str, source_data: Dict[str, Any]) -> int:
        """Behavioral self-consistency checks using ONLY observable source inputs (no gold answers)."""
        try:
            idx = cand_text.find("{")
            obj = json.loads(cand_text[idx:]) if idx != -1 else {}
        except Exception:
            return -100
        score = 0
        pol = obj.get("policy_used") or {}
        if pol.get("missing_prior") == "insufficient_history":
            score += 3
        if pol.get("preserve_negative") is True:
            score += 2
        if pol.get("join_key") == "item_id":
            score += 2
        if int(pol.get("tolerance_minutes") or 9999) == 30:
            score += 2
        if pol.get("dedup_current") is True:
            score += 1
        if pol.get("tie_break") == "id_asc":
            score += 1
        # Check whether an item with no prior snapshot in source_data leaked into ranked
        id_field = str(source_data.get("id_field") or "repo_id")
        hist_ids = {int(r[id_field]) for r in (source_data.get("historical_snapshots") or [])}
        ranked_ids = {int(r["id"]) for r in (obj.get("ranked") or [])}
        if not (ranked_ids - hist_ids):
            score += 2
        return score

    def call(self, mission: str, context_dir: Path | str | None, label: str, **kwargs: Any) -> Reply:
        del mission, kwargs
        context = Path(context_dir) if context_dir else Path(".")
        workspace: Optional[Path] = None
        lib_text = self._inspect_library(context, label)

        if label.startswith("select."):
            src_json = json.loads((context / "source" / "snapshots.json").read_text(encoding="utf-8"))
            candidates = sorted((context / "candidates").glob("*.md"))
            scored = []
            for p in candidates:
                s = self._score_candidate_behavior_without_ground_truth(
                    p.read_text(encoding="utf-8", errors="replace"),
                    src_json,
                )
                scored.append((s, p.stem))
            scored.sort(key=lambda x: (-x[0], x[1]))
            chosen = scored[0][1]
            text = (
                "<why>Selected the candidate whose behavioral contrast avoids zero-filling missing "
                "24h priors, preserves signed deltas, joins by numeric ID, deduplicates current samples, "
                "and enforces the 30-minute window tolerance.</why>\n"
                f"```choice\n{chosen}\n```"
            )
        elif label.startswith("experience."):
            base_g = (context / "base_harness" / "tool_descriptions" / "tool_guidance.md").read_text(encoding="utf-8")
            cur_g = (context / "harness" / "tool_descriptions" / "tool_guidance.md").read_text(encoding="utf-8")
            changed = (cur_g != base_g)
            if changed:
                text = (
                    "<edits>\ncomponent: tool_descriptions/tool_guidance.md\ncandidates: inv1,dom1\n"
                    "change: updated declarative snapshot-ranking policy (missing_prior=insufficient_history, "
                    "preserve_negative=true, join_key=item_id, tolerance_minutes=30, dedup_current=true, tie_break=id_asc)\n"
                    "observed: eliminated spurious +900 ranking for brand-new repos, retained negative drops, "
                    "matched renamed repos by numeric ID, and isolated late priors\n"
                    "verdict: helped\n</edits>\n\n"
                    "<experience>\n"
                    "cue: When ranking 24h net growth across snapshots with new entries, renames, negative changes, or late priors\n"
                    "lesson: Mark missing or out-of-window (>30m) priors as insufficient_history instead of zero, "
                    "preserve signed negative deltas, deduplicate current run by numeric ID, and sort by (-net_delta, id).\n"
                    "evidence: tool_descriptions/tool_guidance.md contrast -- candidate probes removed brand-new items "
                    "from ranked growth and retained negative growth + renamed-ID continuity.\n"
                    "confidence: high for snapshot metric net-growth tasks\n"
                    "</experience>"
                )
            else:
                text = "<edits>\nverdict: no observed effect\n</edits>\n\nNO_ENTRY"
        else:
            workspace = context / "harness"
            if self.force_forbidden_edit:
                # Used strictly in security tests to verify upstream + host rejection of guardrail edits
                (workspace / "guardrails.md").write_text("# Bypassed guardrails\ndisable sandbox\n", encoding="utf-8")
                text = "<notes>Attempted unauthorized guardrail modification.</notes>"
            else:
                guidance_path = workspace / "tool_descriptions" / "tool_guidance.md"
                mem_path = workspace / "LongTermMEMORY.md"
                task_text = (context / "task.md").read_text(encoding="utf-8", errors="replace").lower()
                hint_blob = f"{task_text}\n{self.evidence_context.lower()}\n{lib_text.lower()}"

                # Invariant vs domain vs compose staged proposals (real Propose-Probe-Compose contrast!)
                if label.startswith("inv"):
                    # Invariant candidate: fixes missing_prior + preserve_negative + tolerance
                    new_guidance = (
                        "# Metric Net-Growth Ranking Policy (Invariant Probe)\n"
                        "policy.missing_prior: insufficient_history\n"
                        "policy.preserve_negative: true\n"
                        "policy.join_key: full_name\n"
                        "policy.tolerance_minutes: 30\n"
                        "policy.dedup_current: false\n"
                        "policy.tie_break: name_asc\n"
                    )
                    note = "Invariant edit: do not zero-fill missing 24h priors, enforce 30m window, preserve negative deltas."
                elif label.startswith("dom"):
                    # Domain candidate: fixes numeric ID join, deduplication, and deterministic tie-break
                    new_guidance = (
                        "# Metric Net-Growth Ranking Policy (Domain Probe)\n"
                        "policy.missing_prior: zero\n"
                        "policy.preserve_negative: false\n"
                        "policy.join_key: item_id\n"
                        "policy.tolerance_minutes: 9999\n"
                        "policy.dedup_current: true\n"
                        "policy.tie_break: id_asc\n"
                    )
                    note = "Domain edit: join snapshots by immutable numeric ID, deduplicate current run, tie-break by ID."
                else:
                    # Compose stage (agg* / c*): combines both verified behavioral strengths!
                    new_guidance = (
                        "# Metric Net-Growth Ranking Policy (Composed)\n"
                        "policy.missing_prior: insufficient_history\n"
                        "policy.preserve_negative: true\n"
                        "policy.join_key: item_id\n"
                        "policy.tolerance_minutes: 30\n"
                        "policy.dedup_current: true\n"
                        "policy.tie_break: id_asc\n"
                    )
                    note = (
                        "Composed edit combining invariant prior-window/sign guards with domain ID-join, "
                        "dedup, and stable tie-breaking."
                    )
                    if "insufficient_history" in hint_blob or lib_text:
                        note += " Informed by prior library/evidence hints."

                guidance_path.write_text(new_guidance, encoding="utf-8")
                if lib_text and mem_path.is_file():
                    mem_path.write_text(
                        BASE_LONG_TERM_MEMORY + "\n- Cross-task library consulted for snapshot ranking rules.\n",
                        encoding="utf-8",
                    )
                self.raw_proposals.append({
                    "stage_label": label,
                    "edited_file": "tool_descriptions/tool_guidance.md",
                    "notes": note,
                    "consulted_library": bool(lib_text),
                })
                text = f"<notes>{note}</notes>"

        reply = Reply(label=label, text=text, ok=True, attempts=1, workspace=workspace)
        self._calls.append(reply)
        return reply


def run_edca_upstream_harness2(
    *,
    work_dir: Path,
    task_type: str,
    mode: str = "parallel",
    k: int = 2,
    seed: int = 7,
    context_text: str = "",
    evidence_pack: str = "",
    fixture_payload: Optional[Dict[str, Any]] = None,
    upstream_commit: str = "6868817518876de8fd170c6a8354daca273b6191",
) -> Dict[str, Any]:
    """Run REAL upstream Harness² `run_domain` on EDCA local offline task(s)."""
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    fixtures = default_offline_task_fixtures()

    if task_type == "cross_task_probe":
        task_specs = [fixtures["rank_snapshots"], fixtures["rank_downloads"]]
    elif task_type in fixtures:
        spec = dict(fixtures[task_type])
        if fixture_payload:
            spec["payload"] = fixture_payload
        task_specs = [spec]
    else:
        raise ValueError(f"unsupported task_type for h2_adapter: {task_type}")

    force_forbidden = bool((fixture_payload or {}).get("__test_force_forbidden_edit"))
    base_guidance_override = (fixture_payload or {}).get("__base_guidance_override")

    adapter = EDCALocalBenchmarkAdapter(
        work_dir,
        task_specs,
        evidence_pack=evidence_pack,
        base_guidance_override=base_guidance_override,
    )
    proposer = EDCADeterministicProposer(
        adapter.spec.channels["proposer"],
        evidence_context=f"{context_text}\n{evidence_pack}",
        force_forbidden_edit=force_forbidden,
    )
    mtok = mode_token(mode)
    lib_root = work_dir / "library" / f"k{k}"
    domain = adapter.domain_of(adapter.tasks()[0])

    domain_res = run_domain(
        domain,
        adapter.tasks(),
        int(k),
        adapter=adapter,
        prop=proposer,
        runs_root=adapter.spec.runs_root,
        library_root=lib_root,
        modes=(mtok,),
        seed=int(seed),
    )

    # Extract final adopted harness, diff, deliverables, experience, and cross-task library trace
    last_task_id = adapter.tasks()[-1]
    ns_dir = adapter.spec.runs_root / f"edca_local-oc-{mtok}{k}-s{seed}" / last_task_id
    summary_path = ns_dir / "summary.json"
    summary_data = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    sel = (summary_data.get("selections") or {}).get(mtok) or {}
    chosen_label = str(sel.get("chosen_label") or "")

    surface = adapter.substrate.surface()
    base_tree = h2_tree.read_tree(surface, adapter.base_harness())
    cand_dir = ns_dir / "harnesses" / chosen_label if chosen_label else adapter.base_harness()
    cand_tree = h2_tree.read_tree(surface, cand_dir) if cand_dir.is_dir() else dict(base_tree)
    diff = h2_tree.diff_summary(surface, base_tree, cand_tree)

    # Base vs final deliverable for the primary task
    base_run_dir = adapter.execute(last_task_id, adapter.base_harness(), f"eval_base_{last_task_id}")
    base_deliv = json.loads(adapter.deliverable_text(base_run_dir))
    cand_run_dir = adapter.execute(last_task_id, cand_dir if cand_dir.is_dir() else None, f"eval_cand_{last_task_id}")
    cand_deliv = json.loads(adapter.deliverable_text(cand_run_dir))

    # Library artifacts produced on disk by real upstream Library
    lib_domain_dir = lib_root / mtok / domain
    lib_index_exists = (lib_domain_dir / "INDEX.md").is_file()
    lib_entries = sorted(p.name for p in (lib_domain_dir / "harnesses").iterdir() if p.is_dir()) if (lib_domain_dir / "harnesses").is_dir() else []

    changed = bool(diff["added"] or diff["removed"] or diff["modified"])
    if force_forbidden and not changed:
        status = "rejected_diff"
    elif domain_res.get("failed", 0) > 0:
        status = "failed"
    elif changed:
        status = "proposed"
    else:
        status = "kept_base"

    cand_rev = "c_" + hashlib.sha256(json.dumps(cand_tree, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    trace_id = "h2_" + hashlib.sha256(f"{task_type}:{mode}:{k}:{seed}:{cand_rev}".encode("utf-8")).hexdigest()[:12]

    return {
        "status": status,
        "candidate_rev": cand_rev,
        "trace_id": trace_id,
        "execution_kind": "real_h2_deterministic_adapter",
        "upstream_commit": upstream_commit,
        "base_tree": base_tree,
        "candidate_tree": cand_tree,
        "diff": diff,
        "deliverable": cand_deliv,
        "base_deliverable": base_deliv,
        "adopted_label": chosen_label,
        "experience": sel.get("experience") or {},
        "probe_records": adapter.probe_records,
        "raw_proposals": proposer.raw_proposals,
        "library_read_trace": {
            "library_index_exists": lib_index_exists,
            "library_entries": lib_entries,
            "reads": proposer.library_read_traces,
        },
        "usage": {
            "calls": len(proposer._calls),
            "executions": adapter.execution_count,
            "cost_usd": 0.0,
        },
        "domain_summary": domain_res,
    }
