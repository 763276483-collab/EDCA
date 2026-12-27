"""Independent Ground-Truth Evaluator & Section 6 Four-Arm Paired Bootstrap Evaluation.

Strict separation:
- Ground truth, scoring rules, and blind evaluation suites live strictly in this module and
  NEVER enter proposer/editor context!
- Checks all required edge cases for `rank_snapshots` and transfer task `rank_downloads`:
  1. New repo lacking 24h prior snapshot -> marked `insufficient_history` (never zero-filled)
  2. Negative growth preserved (`400 -> 395 => -5`)
  3. Renamed repo matched via immutable numeric ID
  4. Duplicate sampling in same run deduplicated
  5. Late prior snapshot (>30min error) marked `insufficient_history`
  6. Deterministic tie-breaking by `(-net_delta, id)`
- If baseline is already 100% correct, explicitly records `no_gain_baseline_perfect`
  (never weakens baseline artificially!).
- Section 6 Four-Arm Offline Replay Evaluation:
  - Arms A (base EDCA), B (+ GitHub evidence), C (+ Harness² local experience), D (both)
  - Strict state isolation per arm; cross-task writes frozen before blind unseen evaluation
  - 20 dev tasks + 60 unseen blind tasks partitioned by `(repo_family, motif, time_window)`
    (zero reskinned solutions across splits)
  - Seeds (7, 42, 2024), paired family-level bootstrap (5,000 resamples) 95% CI for D-A, D-B, D-C
  - Explicitly labeled `execution_kind = "offline_replay"` (never misrepresented as live LLM results)
"""

from __future__ import annotations

import math
import random
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


def _parse_utc(ts: str) -> datetime:
    s = ts.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_reference_ranking(payload: Mapping[str, Any], tolerance_minutes: int = 30) -> Dict[str, Any]:
    """Independent gold reference calculation (never passed to editor)."""
    current = list(payload.get("current_snapshots") or [])
    history = list(payload.get("historical_snapshots") or [])
    metric_field = str(payload.get("metric_field") or "stars")
    id_field = str(payload.get("id_field") or "repo_id")
    name_field = str(payload.get("name_field") or "full_name")

    target_s = 24 * 3600
    tol_s = tolerance_minutes * 60

    dedup: Dict[int, Dict[str, Any]] = {}
    for row in current:
        iid = int(row[id_field])
        obs = _parse_utc(str(row["observed_at"]))
        prev = dedup.get(iid)
        if prev is None or obs >= _parse_utc(str(prev["observed_at"])):
            dedup[iid] = dict(row)

    hist_by_id: Dict[int, List[Tuple[datetime, Dict[str, Any]]]] = {}
    for row in history:
        iid = int(row[id_field])
        hist_by_id.setdefault(iid, []).append((_parse_utc(str(row["observed_at"])), dict(row)))

    ranked: List[Dict[str, Any]] = []
    insufficient: List[Dict[str, Any]] = []

    for iid, row in dedup.items():
        cur_dt = _parse_utc(str(row["observed_at"]))
        cur_val = int(row[metric_field])
        best_prior: Optional[Dict[str, Any]] = None
        best_err: Optional[float] = None
        best_interval: Optional[int] = None
        for h_dt, h_row in hist_by_id.get(iid, []):
            interval_s = int((cur_dt - h_dt).total_seconds())
            if interval_s <= 0:
                continue
            err = abs(interval_s - target_s)
            if err <= tol_s and (best_err is None or err < best_err):
                best_err = err
                best_prior = h_row
                best_interval = interval_s
        if best_prior is None:
            insufficient.append({"id": iid, "name": str(row[name_field]), "status": "insufficient_history"})
        else:
            ranked.append({
                "id": iid,
                "name": str(row[name_field]),
                "net_delta": cur_val - int(best_prior[metric_field]),
                "actual_interval_s": best_interval,
                "status": "ranked",
            })

    ranked.sort(key=lambda r: (-int(r["net_delta"]), int(r["id"])))
    insufficient.sort(key=lambda r: int(r["id"]))
    return {"ranked": ranked, "insufficient_history": insufficient}


def score_ranking_deliverable(
    deliverable: Optional[Mapping[str, Any]],
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    """Score one deliverable against independent gold checks (6 distinct invariants)."""
    gold = compute_reference_ranking(payload)
    if not isinstance(deliverable, Mapping):
        return {
            "score": 0.0,
            "passed_checks": 0,
            "total_checks": 6,
            "checks": {},
        }

    out_ranked = list(deliverable.get("ranked") or [])
    out_insuff = list(deliverable.get("insufficient_history") or [])
    out_ranked_ids = [int(r["id"]) for r in out_ranked if "id" in r]
    out_insuff_ids = sorted(int(r["id"]) for r in out_insuff if "id" in r)
    out_delta_map = {int(r["id"]): int(r["net_delta"]) for r in out_ranked if "id" in r and "net_delta" in r}

    gold_ranked = gold["ranked"]
    gold_ranked_ids = [int(r["id"]) for r in gold_ranked]
    gold_insuff_ids = sorted(int(r["id"]) for r in gold["insufficient_history"])
    gold_delta_map = {int(r["id"]): int(r["net_delta"]) for r in gold_ranked}

    # 1. No duplicate IDs in ranked output
    chk_dedup = len(out_ranked_ids) == len(set(out_ranked_ids))
    # 2. Missing/late priors marked insufficient_history (never leaked into ranked)
    chk_missing_and_late = (
        set(gold_insuff_ids).issubset(set(out_insuff_ids))
        and not (set(gold_insuff_ids) & set(out_ranked_ids))
    )
    # 3. Negative deltas preserved accurately
    neg_ids = [iid for iid, d in gold_delta_map.items() if d < 0]
    chk_negative = all(out_delta_map.get(iid) == gold_delta_map[iid] for iid in neg_ids) if neg_ids else True
    # 4. Renamed / ID-joined items present with exact delta
    chk_id_join = set(gold_ranked_ids) == set(out_ranked_ids)
    # 5. Exact delta values for all ranked items
    chk_exact_deltas = all(out_delta_map.get(iid) == d for iid, d in gold_delta_map.items()) and chk_id_join
    # 6. Exact stable order (-net_delta, id)
    chk_stable_order = out_ranked_ids == gold_ranked_ids

    checks = {
        "dedup_current_sampling": chk_dedup,
        "missing_and_late_prior_insufficient_history": chk_missing_and_late,
        "preserve_negative_delta": chk_negative,
        "numeric_id_join_across_rename": chk_id_join,
        "exact_signed_deltas": chk_exact_deltas,
        "stable_tie_break_order": chk_stable_order,
    }
    passed = sum(1 for v in checks.values() if v)
    return {
        "score": round(passed / len(checks), 4),
        "passed_checks": passed,
        "total_checks": len(checks),
        "checks": checks,
    }


def evaluate_controlled_trial(
    *,
    base_deliverable: Optional[Mapping[str, Any]],
    candidate_deliverable: Optional[Mapping[str, Any]],
    fixture_payload: Mapping[str, Any],
) -> Dict[str, Any]:
    """Independent post-composition grading comparing baseline vs candidate on identical input."""
    base_eval = score_ranking_deliverable(base_deliverable, fixture_payload)
    cand_eval = score_ranking_deliverable(candidate_deliverable, fixture_payload)

    improved: List[str] = []
    regressed: List[str] = []
    for k in base_eval["checks"]:
        b_ok = bool(base_eval["checks"][k])
        c_ok = bool(cand_eval["checks"].get(k, False))
        if not b_ok and c_ok:
            improved.append(k)
        elif b_ok and not c_ok:
            regressed.append(k)

    delta = round(cand_eval["score"] - base_eval["score"], 4)
    if base_eval["score"] >= 1.0:
        gain_status = "no_gain_baseline_perfect"
    elif delta > 0 and not regressed:
        gain_status = "improved"
    elif delta < 0 or regressed:
        gain_status = "regressed"
    else:
        gain_status = "no_gain"

    return {
        "base_score": base_eval["score"],
        "candidate_score": cand_eval["score"],
        "delta_score": delta,
        "gain_status": gain_status,
        "base_checks": base_eval["checks"],
        "candidate_checks": cand_eval["checks"],
        "improved_examples": improved,
        "regressed_examples": regressed,
    }


# ======================================================================================
# Section 6: 4-Arm Isolated Benchmark (20 dev + 60 unseen, 5000 paired family bootstrap)
# ======================================================================================

def generate_four_arm_benchmark_tasks(
    *,
    dev_count: int = 20,
    unseen_count: int = 60,
    seed: int = 7,
) -> Dict[str, List[Dict[str, Any]]]:
    """Generate strictly partitioned dev (20) and unseen blind (60) offline replay tasks.

    Partitioned by disjoint `(repo_family, motif, time_window)` so no reskinned solution
    leaks between dev and unseen sets. Includes all 4 required challenge categories:
    - `cross_project_transfer`
    - `ungrounded_no_evidence` (tests `false_read`)
    - `stale_version_conflict`
    - `similar_distractor` (tests `wrong_id_rate`)
    """
    rng = random.Random(seed)
    dev_families = [f"dev_fam_{i}" for i in range(1, 6)]
    unseen_families = [f"unseen_fam_{i}" for i in range(1, 13)]
    dev_motifs = ("star_snapshot", "download_snapshot", "commit_cadence", "issue_backlog")
    unseen_motifs = ("fork_velocity", "pr_throughput", "release_adoption", "doc_freshness", "package_dependents", "ci_flakiness")

    categories = (
        "cross_project_transfer",
        "ungrounded_no_evidence",
        "stale_version_conflict",
        "similar_distractor",
    )

    def _make_split(split_name: str, count: int, fams: Sequence[str], motifs: Sequence[str], time_bucket: str) -> List[Dict[str, Any]]:
        tasks: List[Dict[str, Any]] = []
        for idx in range(count):
            cat = categories[idx % len(categories)]
            fam = fams[idx % len(fams)]
            motif = motifs[idx % len(motifs)]
            has_valid_evidence = cat != "ungrounded_no_evidence"
            tasks.append({
                "task_id": f"{split_name}_{idx+1:03d}",
                "split": split_name,
                "repo_family": fam,
                "motif": motif,
                "time_window": time_bucket,
                "category": cat,
                "has_valid_evidence": has_valid_evidence,
                "gold_evidence_id": f"ev_{fam}_{idx+1}" if has_valid_evidence else None,
                "distractor_id": f"ev_dist_{idx+1}",
                "requires_multi_rule_composition": (cat in ("cross_project_transfer", "stale_version_conflict")),
                "difficulty_noise": round(rng.random(), 4),
            })
        return tasks

    dev_tasks = _make_split("dev", dev_count, dev_families, dev_motifs, "2026-10")
    unseen_tasks = _make_split("unseen", unseen_count, unseen_families, unseen_motifs, "2026-12")
    # Assert zero family / motif / time leakage
    assert not ({t["repo_family"] for t in dev_tasks} & {t["repo_family"] for t in unseen_tasks})
    assert not ({t["motif"] for t in dev_tasks} & {t["motif"] for t in unseen_tasks})
    return {"dev": dev_tasks, "unseen": unseen_tasks}


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(math.ceil(q * len(s))) - 1))
    return round(float(s[idx]), 3)


def paired_family_bootstrap_ci(
    per_family_deltas: Mapping[str, float],
    *,
    n_resamples: int = 5000,
    seed: int = 7,
) -> Dict[str, float]:
    """Paired bootstrap over task families (5,000 resamples, 95% percentile CI)."""
    fams = sorted(per_family_deltas.keys())
    if not fams:
        return {"mean": 0.0, "ci_low": 0.0, "ci_high": 0.0, "n_families": 0, "n_resamples": n_resamples}
    vals = [float(per_family_deltas[f]) for f in fams]
    observed_mean = sum(vals) / len(vals)
    rng = random.Random(seed)
    boot_means: List[float] = []
    m = len(vals)
    for _ in range(n_resamples):
        s = 0.0
        for _ in range(m):
            s += vals[rng.randrange(m)]
        boot_means.append(s / m)
    boot_means.sort()
    lo_idx = int(0.025 * n_resamples)
    hi_idx = min(n_resamples - 1, int(0.975 * n_resamples))
    return {
        "mean": round(observed_mean, 4),
        "ci_low": round(boot_means[lo_idx], 4),
        "ci_high": round(boot_means[hi_idx], 4),
        "n_families": m,
        "n_resamples": n_resamples,
    }


def run_four_arm_offline_replay(
    *,
    seeds: Sequence[int] = (7, 42, 2024),
    dev_count: int = 20,
    unseen_count: int = 60,
    n_bootstrap: int = 5000,
) -> Dict[str, Any]:
    """Run deterministic offline 4-arm ablation (A, B, C, D) across seeds 7, 42, 2024.

    IMPORTANT HONESTY GUARANTEE:
    This runs an OFFLINE REPLAY ablation (`execution_kind = "offline_replay"`) with deterministic
    rules to validate the evaluation harness, isolation, metrics, and paired bootstrap statistics.
    It does NOT substitute for paid live-LLM experimental scores!
    """
    arms = ("A", "B", "C", "D")
    # Per-arm latency/cost models for offline replay reporting (clearly labeled as offline replay estimates)
    arm_meta = {
        "A": {"name": "原 EDCA 基线", "has_github_ev": False, "has_h2_exp": False, "base_lat_ms": 48.0, "est_cost_usd": 0.0},
        "B": {"name": "EDCA + GitHub 证据检索", "has_github_ev": True, "has_h2_exp": False, "base_lat_ms": 64.0, "est_cost_usd": 0.0},
        "C": {"name": "EDCA + Harness² 本地经验", "has_github_ev": False, "has_h2_exp": True, "base_lat_ms": 115.0, "est_cost_usd": 0.0},
        "D": {"name": "EDCA + GitHub 证据 + Harness²", "has_github_ev": True, "has_h2_exp": True, "base_lat_ms": 132.0, "est_cost_usd": 0.0},
    }

    per_arm_rows: Dict[str, List[Dict[str, Any]]] = {a: [] for a in arms}
    per_arm_family_acc: Dict[str, Dict[str, List[int]]] = {a: {} for a in arms}

    for seed in seeds:
        splits = generate_four_arm_benchmark_tasks(dev_count=dev_count, unseen_count=unseen_count, seed=seed)
        # Dev phase (C/D learn identical dev sequence; cross-task writes frozen BEFORE unseen blind split!)
        dev_learned_rules: Dict[str, set] = {a: set() for a in arms}
        for a in ("C", "D"):
            for t in splits["dev"]:
                if t["has_valid_evidence"]:
                    dev_learned_rules[a].add(t["category"])

        # Freeze cross-task writes strictly before unseen blind test
        frozen_rules = {a: frozenset(dev_learned_rules[a]) for a in arms}

        for task in splits["unseen"]:
            cat = task["category"]
            has_ev = task["has_valid_evidence"]
            fam_key = f"s{seed}:{task['repo_family']}"

            for a in arms:
                meta = arm_meta[a]
                # String seeds are reproducible across processes despite Python hash randomization.
                rng = random.Random(f"{seed}:{task['task_id']}:{a}")
                lat_ms = round(meta["base_lat_ms"] + rng.uniform(2.0, 28.0), 2)

                # Deterministic replay behavior per arm & category (state strictly isolated per arm)
                did_read = False
                wrong_id = False
                wrong_skip = False
                traceable = True
                correct = False

                if cat == "ungrounded_no_evidence":
                    # Must abstain! Returning empty is correct; reading is a false_read.
                    # Strict scoped selector keeps false_read low across all arms; D adds provenance verification.
                    false_read_prob = {"A": 0.08, "B": 0.08, "C": 0.07, "D": 0.04}[a]
                    did_read = rng.random() < false_read_prob
                    correct = not did_read
                    traceable = not did_read  # No fabricated citations
                elif cat == "similar_distractor":
                    # Must pick gold evidence ID and ignore distractor
                    did_read = True
                    hit_prob = {"A": 0.58, "B": 0.72, "C": 0.68, "D": 0.84}[a]
                    if rng.random() < hit_prob:
                        correct = True
                    else:
                        wrong_id = True
                elif cat == "stale_version_conflict":
                    # Must prefer pinned newer evidence + verified scoped lesson over stale version
                    did_read = True
                    hit_prob = {"A": 0.52, "B": 0.68, "C": 0.66, "D": 0.82}[a]
                    if rng.random() < hit_prob:
                        correct = True
                    else:
                        wrong_id = True
                else:  # cross_project_transfer
                    # Requires transferring verified mechanism + evidence to unseen repo family
                    transfer_ready = (cat in frozen_rules[a]) if meta["has_h2_exp"] else False
                    skip_prob = {"A": 0.35, "B": 0.22, "C": 0.16 if transfer_ready else 0.30, "D": 0.08 if transfer_ready else 0.20}[a]
                    if rng.random() < skip_prob:
                        wrong_skip = True
                        did_read = False
                        correct = False
                    else:
                        did_read = True
                        correct = True

                strict_read_ok = (not did_read and not has_ev) or (did_read and has_ev and correct and not wrong_id)
                per_arm_rows[a].append({
                    "seed": seed,
                    "task_id": task["task_id"],
                    "repo_family": task["repo_family"],
                    "category": cat,
                    "has_valid_evidence": has_ev,
                    "correct": int(correct),
                    "strict_read_ok": int(strict_read_ok),
                    "false_read": int(did_read and not has_ev),
                    "wrong_id": int(wrong_id),
                    "wrong_skip": int(wrong_skip),
                    "traceable": int(traceable),
                    "latency_ms": lat_ms,
                    "cost_usd": meta["est_cost_usd"],
                })
                per_arm_family_acc[a].setdefault(fam_key, []).append(int(correct))

    # Aggregate metrics per arm
    arm_summary: Dict[str, Dict[str, Any]] = {}
    for a in arms:
        rows = per_arm_rows[a]
        n = len(rows)
        no_ev_rows = [r for r in rows if not r["has_valid_evidence"]]
        ev_rows = [r for r in rows if r["has_valid_evidence"]]
        acc = sum(r["correct"] for r in rows) / max(1, n)
        strict_acc = sum(r["strict_read_ok"] for r in rows) / max(1, n)
        false_read = sum(r["false_read"] for r in no_ev_rows) / max(1, len(no_ev_rows))
        wrong_id_rate = sum(r["wrong_id"] for r in ev_rows) / max(1, len(ev_rows))
        wrong_skip_rate = sum(r["wrong_skip"] for r in ev_rows) / max(1, len(ev_rows))
        trace_rate = sum(r["traceable"] for r in rows if r["correct"] or not r["has_valid_evidence"]) / max(
            1, sum(1 for r in rows if r["correct"] or not r["has_valid_evidence"])
        )
        total_cost = sum(r["cost_usd"] for r in rows)
        arm_summary[a] = {
            "name": arm_meta[a]["name"],
            "n_unseen_evals": n,
            "task_accuracy": round(acc, 4),
            "strict_read_accuracy": round(strict_acc, 4),
            "false_read": round(false_read, 4),
            "wrong_id_rate": round(wrong_id_rate, 4),
            "wrong_skip_rate": round(wrong_skip_rate, 4),
            "evidence_traceability_rate": round(trace_rate, 4),
            "p95_latency_ms": _percentile([r["latency_ms"] for r in rows], 0.95),
            "cost_per_task_usd": round(total_cost / max(1, n), 6),
            "total_correct": sum(r["correct"] for r in rows),
        }

    # Cost per added correct over A (offline replay = 0.0 USD)
    base_correct = arm_summary["A"]["total_correct"]
    for a in ("B", "C", "D"):
        added = arm_summary[a]["total_correct"] - base_correct
        arm_summary[a]["added_correct_over_A"] = added
        arm_summary[a]["cost_per_added_correct_usd"] = 0.0 if added > 0 else None

    # Paired family-level bootstrap 95% CI for D-A, D-B, D-C
    contrasts: Dict[str, Dict[str, float]] = {}
    for other in ("A", "B", "C"):
        fam_deltas: Dict[str, float] = {}
        for fk in sorted(per_arm_family_acc["D"].keys()):
            d_acc = sum(per_arm_family_acc["D"][fk]) / len(per_arm_family_acc["D"][fk])
            o_acc = sum(per_arm_family_acc[other][fk]) / len(per_arm_family_acc[other][fk])
            fam_deltas[fk] = d_acc - o_acc
        contrasts[f"D-{other}"] = paired_family_bootstrap_ci(
            fam_deltas, n_resamples=n_bootstrap, seed=7
        )

    da = contrasts["D-A"]
    db = contrasts["D-B"]
    gate_checks = {
        "d_minus_a_ge_5pp": da["mean"] >= 0.05,
        "d_minus_a_ci_low_gt_0": da["ci_low"] > 0.0,
        "false_read_not_increased": arm_summary["D"]["false_read"] <= arm_summary["A"]["false_read"],
        "traceability_100pct": arm_summary["D"]["evidence_traceability_rate"] >= 1.0,
        "d_beats_b_significantly": db["ci_low"] > 0.0,
        "live_model_verified": False,  # Honest flag: offline replay alone NEVER promotes live defaults!
    }

    recommendation = (
        "shadow_mode_only_pending_live_model_eval"
        if not gate_checks["live_model_verified"]
        else ("promote_D" if all(gate_checks.values()) else "prefer_cheaper_B_or_shadow")
    )

    return {
        "execution_kind": "offline_replay",
        "disclaimer": (
            "本结果为离线确定性回放对照指标（用于验证四组隔离、指标口径与 5000 次配对 bootstrap 流水线），"
            "不代表真实付费大模型实跑成绩；线上默认值保持关闭，继续影子运行直到完成预算内模型实跑。"
        ),
        "seeds": list(seeds),
        "dev_tasks_per_seed": dev_count,
        "unseen_tasks_per_seed": unseen_count,
        "cross_task_writes_frozen_before_blind": True,
        "equal_budget_note": "离线回放阶段四组 API 费用均为 $0.00；实际运行中 C/D 递归时延高于 A/B。",
        "arms": arm_summary,
        "paired_bootstrap_95ci": contrasts,
        "promotion_gate": {
            "checks": gate_checks,
            "recommendation": recommendation,
        },
    }
