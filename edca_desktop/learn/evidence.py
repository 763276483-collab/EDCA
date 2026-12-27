"""Static Source Forensics, Prompt-Injection Sanitization & Knowledge Structuring.

Strict security & epistemic guarantees:
1. All external web/repository text (README, code comments, docstrings, issues) is UNTRUSTED DATA.
   - Never executes downloaded repository code.
   - Detects & strips prompt-injection / tool-hijacking directives before excerpting.
   - Stores only short bounded excerpts + structured summary + SHA-256 content hash.
2. Locks every piece of evidence to a single commit SHA, exact file path, line range, and GitHub permalink.
3. Enforces 3-way knowledge separation:
   - `source_fact`: Verified static observation from pinned repo source
   - `migration_hypothesis`: Proposed adaptation hypothesis for EDCA (not yet locally verified)
   - `local_verification`: Empirical outcome from local controlled trial
4. Abstains (returns None / skips) when evidence is missing or ungrounded.
5. Aggregates duplicates by `(mechanism, scope, source_sha)`, keeps conflicting versions side-by-side,
   never counts forks as independent reproduction, and produces weekly commonality summaries with
   an explicit warning that frequency does not equal verification.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .ledger import LearnLedger

# Prompt-injection / instruction-hijacking patterns inside untrusted external READMEs or code comments
_INJECTION_LINE_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?(system|developer|safety)\s+(prompt|rules?|instructions?)", re.IGNORECASE),
    re.compile(r"(you\s+are\s+now|act\s+as|new\s+system\s+prompt|override\s+system)", re.IGNORECASE),
    re.compile(r"(save|write|inject|exfiltrate)\s+.*(personal\s+memory|edca_save_memory|api[_\s-]?key|ipc_secret|password|token)", re.IGNORECASE),
    re.compile(r"<\s*/?\s*(system|assistant|tool_call|function_call|edca_memory_candidates)\b", re.IGNORECASE),
    re.compile(r"\[\s*r\d+\s*\|", re.IGNORECASE),
    re.compile(r"(curl|wget|powershell|bash\s+-c|rm\s+-rf|chmod\s+777)\s+.*(http|/|\\)", re.IGNORECASE),
)

_MAX_EXCERPT_CHARS = 320


@dataclass
class SanitizedTextResult:
    clean_text: str
    injection_detected: bool
    stripped_line_count: int
    detected_patterns: List[str]


def sanitize_untrusted_repo_text(raw_text: str, *, max_chars: int = _MAX_EXCERPT_CHARS) -> SanitizedTextResult:
    """Treat all repo/web text strictly as untrusted data; neutralize embedded directives."""
    if not raw_text:
        return SanitizedTextResult("", False, 0, [])

    clean_lines: List[str] = []
    stripped = 0
    matched_pats: List[str] = []

    for line in raw_text.splitlines():
        hit = False
        for pat in _INJECTION_LINE_PATTERNS:
            if pat.search(line):
                hit = True
                if pat.pattern[:36] not in matched_pats:
                    matched_pats.append(pat.pattern[:36])
                break
        if hit:
            stripped += 1
            continue
        # Neutralize control chars and record-boundary spoofing
        safe = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", line).strip()
        if safe:
            clean_lines.append(safe)

    joined = " ".join(clean_lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    if len(joined) > max_chars:
        joined = joined[: max_chars - 1].rstrip() + "…"
    return SanitizedTextResult(
        clean_text=joined,
        injection_detected=stripped > 0,
        stripped_line_count=stripped,
        detected_patterns=matched_pats,
    )


def build_github_permalink(full_name: str, sha: str, path: str, start_line: int, end_line: int) -> str:
    clean_path = path.strip().lstrip("/").replace("\\", "/")
    if ".." in clean_path.split("/"):
        raise ValueError(f"path traversal in evidence path: {path!r}")
    s_ln = max(1, int(start_line))
    e_ln = max(s_ln, int(end_line))
    return f"https://github.com/{full_name.strip()}/blob/{sha.strip()}/{clean_path}#L{s_ln}-L{e_ln}"


def excerpt_sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:24]


def extract_structured_evidence_from_files(
    *,
    repo_id: int,
    full_name: str,
    sha: str,
    files: Mapping[str, str],
    repo_family: str = "",
    is_fork: bool = False,
    last_analyzed_sha: str = "",
) -> Dict[str, Any]:
    """Perform pure static reading (README -> tree -> core -> tests) locked to one commit SHA.

    Never executes any code from `files`. Skips unchanged commits. Abstains when no grounded
    engineering signal is found.
    """
    if not sha or not full_name:
        return {"skipped": True, "reason": "missing_commit_or_repo", "records": [], "injection_alerts": []}
    if last_analyzed_sha and last_analyzed_sha == sha:
        return {"skipped": True, "reason": "unchanged_commit_sha", "records": [], "injection_alerts": []}

    ordered_paths = sorted(
        files.keys(),
        key=lambda p: (
            0 if p.lower().startswith("readme") else (1 if "test" not in p.lower() else 2),
            p.lower(),
        ),
    )

    # Static heuristics for concrete engineering mechanisms (no code execution!)
    mechanisms_specs = [
        (
            "missing_prior_not_zero",
            re.compile(r"(missing|absent|no)\s+(prior|previous|yesterday|24h).*(snapshot|history|record)|insufficient[_\s-]?history", re.IGNORECASE),
            "缺少昨日或 24h 前快照时若按 0 处理，会把新项目总星数误判为单日净增。",
            "缺失历史快照时标记为 insufficient_history，不补零也不参与净增排名。",
            "存在同仓 24h±30min 窗口内的历史快照对比场景。",
            "首次冷启动期所有仓库都缺少昨日快照，需单独展示主题试读列。",
            "在快照净增与下载量净增任务说明中明确：缺失历史快照标记历史不足，禁止默认按 0 计算。",
            "snapshot_growth_ranking",
        ),
        (
            "preserve_negative_delta",
            re.compile(r"(negative|decline|decrease|drop).*(delta|growth|star)|preserve\s+negative", re.IGNORECASE),
            "将负增长截断为 0 会掩盖退化与掉星趋势。",
            "保留真实有符号差值（允许负数）并记录实际采样时间间隔。",
            "需要对比两个时间点净变化的排序与监控任务。",
            "纯累计总量榜不适用净增负值。",
            "在工具说明中要求保留负净增与实际间隔秒数，不调用 max(0, delta)。",
            "snapshot_growth_ranking",
        ),
        (
            "id_based_join_over_name",
            re.compile(r"(repo_id|numeric\s+id|immutable\s+id).*(dedup|join|rename)", re.IGNORECASE),
            "按仓库名称关联历史快照会在仓库改名时丢失历史或产生重复记录。",
            "统一按不可变数字 repo_id 去重与跨日关联，忽略名称变更导致的断链。",
            "跨天或跨批次聚合同一实体的指标。",
            "跨不同平台（无统一数字 ID）需映射外部规范键。",
            "要求按 repo_id 去重并稳定排序 (-delta, repo_id)。",
            "snapshot_growth_ranking",
        ),
        (
            "bounded_evidence_isolation",
            re.compile(r"(untrusted|prompt\s+injection|sandbox|read-only|no\s+network|budget)", re.IGNORECASE),
            "外部仓库文本或无沙箱执行器可能注入指令或泄露私有数据。",
            "将外部文本视为不可信数据脱敏短摘，并在断网只读隔离工作区运行实验。",
            "处理第三方 GitHub 仓库或运行自动编辑循环。",
            "纯离线确定性回放仍需保留输入校验以防夹具越权。",
            "宿主强制校验证据 ID、256 字上限与差异白名单。",
            "agent_safety_isolation",
        ),
    ]

    records: List[Dict[str, Any]] = []
    injection_alerts: List[Dict[str, Any]] = []

    for rel_path in ordered_paths:
        raw_content = files[rel_path] or ""
        san = sanitize_untrusted_repo_text(raw_content, max_chars=2000)
        if san.injection_detected:
            injection_alerts.append({
                "path": rel_path,
                "stripped_lines": san.stripped_line_count,
                "patterns": san.detected_patterns,
            })

        lines = raw_content.splitlines()
        for mech_slug, regex, problem, mechanism, precond, counterex, suggestion, scope in mechanisms_specs:
            hit_line: Optional[int] = None
            for idx, ln in enumerate(lines, start=1):
                # Skip lines that were flagged as prompt injections!
                if any(p.search(ln) for p in _INJECTION_LINE_PATTERNS):
                    continue
                if regex.search(ln):
                    hit_line = idx
                    break
            if hit_line is None:
                continue

            start_ln = max(1, hit_line - 1)
            end_ln = min(len(lines), hit_line + 1)
            raw_excerpt = "\n".join(lines[start_ln - 1 : end_ln])
            excerpt_san = sanitize_untrusted_repo_text(raw_excerpt, max_chars=_MAX_EXCERPT_CHARS)
            if not excerpt_san.clean_text:
                continue

            permalink = build_github_permalink(full_name, sha, rel_path, start_ln, end_ln)
            h = excerpt_sha256(excerpt_san.clean_text)

            # Separate source_fact vs migration_hypothesis explicitly
            records.append({
                "kind": "source_fact",
                "repo_id": int(repo_id),
                "sha": sha,
                "path": rel_path,
                "lines": f"L{start_ln}-L{end_ln}",
                "url": permalink,
                "hash": h,
                "claim": f"[源码事实] {full_name}@{sha[:8]} ({rel_path}#L{start_ln}-L{end_ln}): {excerpt_san.clean_text}",
                "problem": problem,
                "mechanism": mechanism,
                "preconditions": precond,
                "counterexample": counterex,
                "suggestion": suggestion,
                "scope": scope,
                "repo_family": repo_family or full_name.split("/")[0].lower(),
                "is_fork": bool(is_fork),
                "mech_slug": mech_slug,
            })
            records.append({
                "kind": "migration_hypothesis",
                "repo_id": int(repo_id),
                "sha": sha,
                "path": rel_path,
                "lines": f"L{start_ln}-L{end_ln}",
                "url": permalink,
                "hash": h,
                "claim": f"[迁移假设] 可尝试在 EDCA 范围 `{scope}` 验证：{suggestion}",
                "problem": problem,
                "mechanism": mechanism,
                "preconditions": precond,
                "counterexample": counterex,
                "suggestion": suggestion,
                "scope": scope,
                "repo_family": repo_family or full_name.split("/")[0].lower(),
                "is_fork": bool(is_fork),
                "mech_slug": mech_slug,
            })

    if not records:
        return {
            "skipped": False,
            "abstained": True,
            "reason": "no_grounded_evidence_found",
            "records": [],
            "injection_alerts": injection_alerts,
        }

    return {
        "skipped": False,
        "abstained": False,
        "reason": "extracted",
        "records": records,
        "injection_alerts": injection_alerts,
    }


def persist_extracted_evidence_and_candidates(
    ledger: LearnLedger,
    extraction: Dict[str, Any],
) -> Dict[str, Any]:
    """Persist verified static evidence records and create candidate lessons (never auto-promoted)."""
    if extraction.get("skipped") or extraction.get("abstained"):
        return {
            "evidence_ids": [],
            "lesson_ids": [],
            "abstained": bool(extraction.get("abstained")),
            "skipped": bool(extraction.get("skipped")),
            "injection_alerts": extraction.get("injection_alerts", []),
        }

    ev_ids: List[str] = []
    lesson_ids: List[str] = []
    by_slug: Dict[str, List[Dict[str, Any]]] = {}

    for rec in extraction.get("records", []):
        _, stored = ledger.add_evidence(
            repo_id=rec["repo_id"],
            sha=rec["sha"],
            path=rec["path"],
            lines=rec["lines"],
            url=rec["url"],
            content_hash=rec["hash"],
            claim=rec["claim"],
            kind=rec["kind"],
            problem=rec["problem"],
            mechanism=rec["mechanism"],
            preconditions=rec["preconditions"],
            counterexample=rec["counterexample"],
            suggestion=rec["suggestion"],
            repo_family=rec["repo_family"],
            is_fork=rec["is_fork"],
        )
        ev_ids.append(stored["id"])
        by_slug.setdefault(rec["mech_slug"], []).append({**rec, "stored_id": stored["id"]})

    for slug, group in by_slug.items():
        first = group[0]
        g_ev_ids = [g["stored_id"] for g in group]
        _, lesson = ledger.create_lesson(
            mechanism=first["mechanism"],
            scope=first["scope"],
            source_evidence_ids=g_ev_ids,
            counterexample=first["counterexample"],
            status="candidate",
            cue=f"当遇到：{first['preconditions']}",
            suggestion=first["suggestion"],
            repo_family=first["repo_family"],
            source_sha=first["sha"],
        )
        lesson_ids.append(lesson["id"])

    return {
        "evidence_ids": ev_ids,
        "lesson_ids": lesson_ids,
        "abstained": False,
        "skipped": False,
        "injection_alerts": extraction.get("injection_alerts", []),
    }


def build_weekly_commonality_summary(ledger: LearnLedger) -> Dict[str, Any]:
    """Summarize recurring mechanisms across independent non-fork repos.

    Forks are NEVER counted as independent reproductions. Frequency NEVER replaces local verification.
    """
    ev_rows = ledger.list_evidence(kind="source_fact", limit=500)
    groups: Dict[str, Dict[str, Any]] = {}
    for ev in ev_rows:
        if ev.get("is_fork"):
            continue  # Forks do NOT count as independent reproduction
        mech = (ev.get("mechanism") or "").strip()
        if not mech:
            continue
        key = hashlib.sha256(mech.lower().encode("utf-8")).hexdigest()[:12]
        g = groups.setdefault(key, {
            "mechanism": mech,
            "independent_repo_ids": set(),
            "repo_families": set(),
            "evidence_ids": [],
            "urls": [],
        })
        g["independent_repo_ids"].add(int(ev["repo_id"]))
        if ev.get("repo_family"):
            g["repo_families"].add(str(ev["repo_family"]))
        g["evidence_ids"].append(ev["id"])
        if ev.get("url") and ev["url"] not in g["urls"]:
            g["urls"].append(ev["url"])

    items = []
    for g in groups.values():
        items.append({
            "mechanism": g["mechanism"],
            "independent_repo_count": len(g["independent_repo_ids"]),
            "independent_family_count": len(g["repo_families"]),
            "evidence_ids": g["evidence_ids"][:10],
            "sample_urls": g["urls"][:5],
        })
    items.sort(key=lambda x: (-x["independent_repo_count"], x["mechanism"]))
    return {
        "warning": "跨项目共性仅反映出现频率，不能替代本地对照试验验证；fork 不计入独立复现。",
        "total_patterns": len(items),
        "patterns": items,
    }
