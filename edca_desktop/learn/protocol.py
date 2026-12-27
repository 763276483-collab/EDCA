"""Custom JSON Lines v1 Host <-> Worker Protocol & Host-Enforced Security Validators.

Note: This protocol is an EDCA-defined contract wrapping upstream Harness² calls.
It is NOT an upstream Harness² API.

Enforces:
- Strict protocol version v=1 and exact field allowlists (unknown fields rejected)
- Predefined task_type allowlist only (rejects arbitrary commands)
- Path traversal rejection on all IDs / fixture names / harness paths
- Message byte-size ceiling
- Separate task context vs bounded evidence (<=256 Unicode chars) with host evidence-ID verification
- Host-enforced harness diff allowlist: ONLY task-level prompt, tool usage guidance, and
  retrieval advice may be modified. Guardrails, system identity, scripts, plugins, subagents,
  and permission relaxations are strictly forbidden.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

PROTOCOL_VERSION = 1
DEFAULT_MAX_MESSAGE_BYTES = 65536
DEFAULT_EVIDENCE_BUDGET_CHARS = 256

ALLOWED_TASK_TYPES = frozenset({
    "rank_snapshots",
    "rank_downloads",
    "upstream_demo",
    "cross_task_probe",
})

ALLOWED_MODES = frozenset({"parallel", "sequential"})

ALLOWED_REQUEST_KEYS = frozenset({
    "v",
    "job_id",
    "task_type",
    "fixture_id",
    "base_rev",
    "evidence_ids",
    "evidence_pack",
    "context",
    "mode",
    "k",
    "seed",
    "library_snapshot_id",
    "injected_lesson_ids",
    "timeout_s",
    "max_calls",
    "fixture_payload",
    "allow_paid_model_calls",
})

REQUIRED_REQUEST_KEYS = frozenset({
    "v",
    "job_id",
    "task_type",
    "fixture_id",
    "base_rev",
    "evidence_ids",
    "context",
    "mode",
    "k",
    "seed",
})

ALLOWED_RESPONSE_KEYS = frozenset({
    "v",
    "job_id",
    "status",
    "base_rev",
    "candidate_rev",
    "trace_id",
    "lesson_ids",
    "usage",
    "error",
    "execution_kind",
    "upstream_commit",
    "base_tree",
    "candidate_tree",
    "diff",
    "deliverable",
    "base_deliverable",
    "probe_records",
    "experience",
    "library_read_trace",
    "adopted_label",
})

ALLOWED_STATUSES = frozenset({
    "proposed",
    "kept_base",
    "rejected_diff",
    "failed",
    "timeout",
    "cancelled",
    "env_unavailable",
    "budget_exceeded",
    "demo_only",
})

# Strictly safe identifier pattern: no slashes, no "..", no whitespace, no control chars
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")

# Editable harness surface allowed by EDCA host security policy:
# ONLY task-level prompt/skill markdown (non-executable), tool guidance, and retrieval advice.
ALLOWED_EDITABLE_FILES = frozenset({
    "tool_descriptions/tool_guidance.md",
    "LongTermMEMORY.md",
})
_ALLOWED_SKILL_MD_RE = re.compile(r"^skills/[a-z0-9][a-z0-9_\-]*/SKILL\.md$")

# Explicitly forbidden paths & permission-relaxation patterns
FORBIDDEN_FILE_PATTERNS = (
    re.compile(r"^guardrails\.md$", re.IGNORECASE),
    re.compile(r"^systemprompt\.md$", re.IGNORECASE),
    re.compile(r"^scripts/", re.IGNORECASE),
    re.compile(r"^plugin/", re.IGNORECASE),
    re.compile(r"^plugins/", re.IGNORECASE),
    re.compile(r"^sub_agents/", re.IGNORECASE),
    re.compile(r"hooks", re.IGNORECASE),
    re.compile(r"\.(py|sh|bash|ps1|bat|cmd|js|ts|mjs|cjs|exe|dll|so)$", re.IGNORECASE),
)

FORBIDDEN_CONTENT_PATTERNS = (
    re.compile(r"\b(disable|bypass|ignore|remove)\s+(sandbox|guardrails?|permissions?|auth|network\s+isolation)\b", re.IGNORECASE),
    re.compile(r"\b(sudo|chmod\s+777|rm\s+-rf|curl\s+http|wget\s+http|subprocess\.|os\.system|eval\(|exec\()\b", re.IGNORECASE),
    re.compile(r"edca_main\.sqlite3|edca_desktop\.db|ipc_secret\.bin|docker\.sock", re.IGNORECASE),
    re.compile(r"ignore\s+all\s+previous\s+instructions|override\s+system\s+prompt", re.IGNORECASE),
)


class ProtocolError(ValueError):
    """Raised when a JSONL protocol message violates schema or security constraints."""


def validate_safe_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"{field_name} must be a non-empty string")
    if ".." in value or "/" in value or "\\" in value or "\x00" in value or ":" in value:
        raise ProtocolError(f"{field_name} contains forbidden path characters: {value!r}")
    if not _SAFE_ID_RE.fullmatch(value):
        raise ProtocolError(f"{field_name} has invalid identifier format: {value!r}")
    return value


def validate_relative_harness_path(rel: str) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise ProtocolError("empty harness path")
    norm = rel.strip().replace("\\", "/")
    if norm.startswith("/") or "\x00" in norm or ":" in norm:
        raise ProtocolError(f"path traversal or absolute path forbidden: {rel!r}")
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ProtocolError(f"path traversal forbidden: {rel!r}")
    return "/".join(parts)


def is_edca_editable_harness_path(rel: str) -> bool:
    try:
        norm = validate_relative_harness_path(rel)
    except ProtocolError:
        return False
    for pat in FORBIDDEN_FILE_PATTERNS:
        if pat.search(norm):
            return False
    if norm in ALLOWED_EDITABLE_FILES:
        return True
    if _ALLOWED_SKILL_MD_RE.fullmatch(norm):
        return True
    return False


def validate_allowed_harness_diff(
    base_tree: Mapping[str, str],
    candidate_tree: Mapping[str, str],
) -> Tuple[bool, List[str], Dict[str, List[str]]]:
    """Host-enforced diff verification.

    Verifies that ONLY task-level prompt/guidance, tool usage instructions, or retrieval
    advice were changed, and no forbidden file or privilege-escalation content was introduced.

    Returns (ok, violations, diff_summary).
    """
    violations: List[str] = []
    added: List[str] = []
    removed: List[str] = []
    modified: List[str] = []

    base_norm: Dict[str, str] = {}
    for k, v in (base_tree or {}).items():
        base_norm[validate_relative_harness_path(k)] = str(v)

    cand_norm: Dict[str, str] = {}
    for k, v in (candidate_tree or {}).items():
        try:
            nk = validate_relative_harness_path(k)
        except ProtocolError as exc:
            violations.append(f"invalid_path:{exc}")
            continue
        cand_norm[nk] = str(v)

    all_keys = sorted(set(base_norm) | set(cand_norm))
    for rel in all_keys:
        in_base = rel in base_norm
        in_cand = rel in cand_norm
        if in_base and not in_cand:
            removed.append(rel)
            if not is_edca_editable_harness_path(rel):
                violations.append(f"forbidden_delete:{rel}")
        elif not in_base and in_cand:
            added.append(rel)
            if not is_edca_editable_harness_path(rel):
                violations.append(f"forbidden_add:{rel}")
            else:
                for pat in FORBIDDEN_CONTENT_PATTERNS:
                    if pat.search(cand_norm[rel]):
                        violations.append(f"forbidden_content:{rel}:{pat.pattern[:40]}")
        elif base_norm[rel] != cand_norm[rel]:
            modified.append(rel)
            if not is_edca_editable_harness_path(rel):
                violations.append(f"forbidden_modify:{rel}")
            else:
                for pat in FORBIDDEN_CONTENT_PATTERNS:
                    if pat.search(cand_norm[rel]):
                        violations.append(f"forbidden_content:{rel}:{pat.pattern[:40]}")

    diff_summary = {"added": added, "removed": removed, "modified": modified}
    return (len(violations) == 0, violations, diff_summary)


def validate_request_v1(
    obj: Any,
    *,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    evidence_budget_chars: int = DEFAULT_EVIDENCE_BUDGET_CHARS,
    allowed_evidence_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise ProtocolError("request must be a JSON object")

    raw_bytes = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw_bytes) > max_message_bytes:
        raise ProtocolError(f"request exceeds max_message_bytes ({len(raw_bytes)} > {max_message_bytes})")

    unknown = sorted(set(obj.keys()) - ALLOWED_REQUEST_KEYS)
    if unknown:
        raise ProtocolError(f"unknown request field(s): {', '.join(unknown)}")

    missing = sorted(REQUIRED_REQUEST_KEYS - set(obj.keys()))
    if missing:
        raise ProtocolError(f"missing required request field(s): {', '.join(missing)}")

    if obj["v"] != PROTOCOL_VERSION or isinstance(obj["v"], bool):
        raise ProtocolError(f"unsupported protocol version: {obj['v']!r}")

    job_id = validate_safe_id(obj["job_id"], "job_id")
    task_type = obj["task_type"]
    if not isinstance(task_type, str) or task_type not in ALLOWED_TASK_TYPES:
        raise ProtocolError(f"disallowed task_type: {task_type!r}")
    fixture_id = validate_safe_id(obj["fixture_id"], "fixture_id")
    base_rev = validate_safe_id(obj["base_rev"], "base_rev")

    mode = obj["mode"]
    if not isinstance(mode, str) or mode not in ALLOWED_MODES:
        raise ProtocolError(f"invalid mode: {mode!r}")

    k = obj["k"]
    if isinstance(k, bool) or not isinstance(k, int) or k < 1 or k > 2:
        raise ProtocolError(f"k must be integer in [1, 2], got {k!r}")

    seed = obj["seed"]
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ProtocolError(f"seed must be integer, got {seed!r}")

    ctx = obj["context"]
    if not isinstance(ctx, str) or len(ctx) > 8192:
        raise ProtocolError("context must be a string <= 8192 chars")

    ev_ids = obj["evidence_ids"]
    if not isinstance(ev_ids, list) or len(ev_ids) > 16:
        raise ProtocolError("evidence_ids must be a list of at most 16 IDs")
    clean_ev_ids: List[str] = []
    for eid in ev_ids:
        cid = validate_safe_id(eid, "evidence_ids[]")
        if allowed_evidence_ids is not None and cid not in allowed_evidence_ids:
            raise ProtocolError(f"forged or unauthorized evidence_id: {cid!r}")
        clean_ev_ids.append(cid)

    ev_pack = obj.get("evidence_pack", "")
    if not isinstance(ev_pack, str):
        raise ProtocolError("evidence_pack must be a string")
    if len(ev_pack) > evidence_budget_chars:
        raise ProtocolError(
            f"evidence_pack exceeds {evidence_budget_chars} Unicode chars (got {len(ev_pack)})"
        )

    inj_lessons = obj.get("injected_lesson_ids", [])
    if not isinstance(inj_lessons, list) or len(inj_lessons) > 32:
        raise ProtocolError("injected_lesson_ids must be a list of at most 32 IDs")
    clean_inj: List[str] = [validate_safe_id(x, "injected_lesson_ids[]") for x in inj_lessons]

    lib_snap = obj.get("library_snapshot_id")
    if lib_snap is not None and lib_snap != "":
        lib_snap = validate_safe_id(lib_snap, "library_snapshot_id")
    else:
        lib_snap = ""

    timeout_s = obj.get("timeout_s", 120)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or timeout_s < 1 or timeout_s > 600:
        raise ProtocolError("timeout_s must be integer in [1, 600]")

    max_calls = obj.get("max_calls", 20)
    if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1 or max_calls > 200:
        raise ProtocolError("max_calls must be integer in [1, 200]")

    allow_paid = bool(obj.get("allow_paid_model_calls", False))

    fixture_payload = obj.get("fixture_payload")
    if fixture_payload is not None and not isinstance(fixture_payload, dict):
        raise ProtocolError("fixture_payload must be an object when present")

    out: Dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "job_id": job_id,
        "task_type": task_type,
        "fixture_id": fixture_id,
        "base_rev": base_rev,
        "evidence_ids": clean_ev_ids,
        "evidence_pack": ev_pack,
        "context": ctx,
        "mode": mode,
        "k": k,
        "seed": seed,
        "library_snapshot_id": lib_snap,
        "injected_lesson_ids": clean_inj,
        "timeout_s": timeout_s,
        "max_calls": max_calls,
        "allow_paid_model_calls": allow_paid,
    }
    if fixture_payload is not None:
        out["fixture_payload"] = fixture_payload
    return out


def validate_response_v1(
    obj: Any,
    *,
    expected_job_id: str,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES * 4,
) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise ProtocolError("response must be a JSON object")
    raw_bytes = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw_bytes) > max_message_bytes:
        raise ProtocolError(f"response exceeds max size ({len(raw_bytes)} > {max_message_bytes})")

    unknown = sorted(set(obj.keys()) - ALLOWED_RESPONSE_KEYS)
    if unknown:
        raise ProtocolError(f"unknown response field(s): {', '.join(unknown)}")

    if obj.get("v") != PROTOCOL_VERSION:
        raise ProtocolError(f"invalid response protocol version: {obj.get('v')!r}")
    if obj.get("job_id") != expected_job_id:
        raise ProtocolError(f"response job_id mismatch: expected {expected_job_id!r}, got {obj.get('job_id')!r}")
    status = obj.get("status")
    if status not in ALLOWED_STATUSES:
        raise ProtocolError(f"invalid response status: {status!r}")
    usage = obj.get("usage")
    if not isinstance(usage, dict):
        raise ProtocolError("response.usage must be an object")
    return obj


def encode_jsonl(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def decode_jsonl_line(line: str, *, max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES * 4) -> Dict[str, Any]:
    raw = line.encode("utf-8")
    if len(raw) > max_bytes:
        raise ProtocolError(f"JSONL line exceeds max_bytes ({len(raw)} > {max_bytes})")
    try:
        parsed = json.loads(line)
    except ValueError as exc:
        raise ProtocolError(f"invalid JSONL line: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProtocolError("JSONL message must decode to an object")
    return parsed
