"""Section 4 Gemini <-> Hydrogen Handoff Protocol, Strict Response Validator,
and Pluggable Subagent Clients (Manual File-Queue / CLI Subprocess / Python Callback).

Isolation invariants:
1. Hydrogen ONLY sees `prompts/EDCA-Hydrogen-Reader.md` + the 5-field request JSON
   (`now`, `recent`, `question`, `records`, `format`).
2. Opaque `request_id` and `short_id -> source_turn_id` mapping NEVER enter the payload sent to Hydrogen!
3. Invalid JSON, Markdown code fences, extra fields, unknown `act`, or fabricated `refs` are
   preserved raw and flagged as parse/validation failures — NEVER retried to fix a bad answer!
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


VALID_ACTS = frozenset({"answer", "clarify", "insufficient", "ordinary"})
REQUIRED_TRACE_KEYS = frozenset({"act", "reply", "refs"})


@dataclass
class SubagentIdentity:
    """Section 0: Records real subagent identity, model version, isolation mode, tool permissions & billing fields."""
    subagent_name: str = "hydrogen"
    underlying_model: str = "unknown"
    model_version: str = "unknown"
    context_isolation_mode: str = "fresh_session_per_request_serial_single_instance"
    tool_permissions: str = "disabled_no_files_no_web_no_tools"
    visible_usage_fields: List[str] = None  # type: ignore
    host_auto_injected_overhead_note: str = "record_if_observable"
    controllable_params: Dict[str, Any] = None  # type: ignore

    def __post_init__(self) -> None:
        if self.visible_usage_fields is None:
            self.visible_usage_fields = ["input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"]
        if self.controllable_params is None:
            self.controllable_params = {"temperature": 0.0, "max_output_tokens": 256}

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def build_hydrogen_request_payload(
    now: str,
    recent_messages: Sequence[Dict[str, str]],
    question: str,
    records_text: str,
    fmt: str = "trace",
) -> Dict[str, Any]:
    """Construct the exact 5-field JSON payload allowed by Section 4.
    Strictly excludes query_id, condition, gold, scores, ranks, or short_id mappings!
    """
    if fmt not in ("trace", "natural"):
        raise ValueError(f"Unsupported format {fmt!r}; must be 'trace' or 'natural'.")
    clean_recent = [
        {"role": str(m["role"]), "content": str(m["content"])}
        for m in recent_messages
    ]
    return {
        "now": now,
        "recent": clean_recent,
        "question": question,
        "records": records_text,
        "format": fmt,
    }


def compute_request_hash(payload: Dict[str, Any], prompt_sha256: str, config_hash: str) -> str:
    blob = json.dumps(
        {"payload": payload, "prompt_sha256": prompt_sha256, "config_hash": config_hash},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def validate_hydrogen_response(
    raw_text: str,
    fmt: str,
    sent_short_ids: Sequence[str],
) -> Dict[str, Any]:
    """Strictly validate Hydrogen's raw output per EDCA-Hydrogen-Reader.md & Section 2.4.
    NEVER mutates or retries invalid outputs!
    """
    raw = raw_text if isinstance(raw_text, str) else ""
    stripped = raw.strip()
    valid_id_set = set(sent_short_ids)

    if fmt == "natural":
        has_text = bool(stripped)
        return {
            "parse_ok": has_text,
            "error": None if has_text else "empty_natural_reply",
            "act": None,
            "reply": stripped,
            "refs": None,
            "invalid_refs": [],
            "raw_text": raw,
        }

    # Trace mode: MUST be a single valid JSON object with exact keys {act, reply, refs} and NO Markdown fences!
    if not stripped:
        return {"parse_ok": False, "error": "empty_response", "act": None, "reply": "", "refs": [], "invalid_refs": [], "raw_text": raw}
    if stripped.startswith("```"):
        return {"parse_ok": False, "error": "forbidden_markdown_code_fence", "act": None, "reply": "", "refs": [], "invalid_refs": [], "raw_text": raw}

    try:
        obj = json.loads(stripped)
    except Exception as exc:
        return {"parse_ok": False, "error": f"invalid_json: {exc}", "act": None, "reply": "", "refs": [], "invalid_refs": [], "raw_text": raw}

    if not isinstance(obj, dict):
        return {"parse_ok": False, "error": "json_root_not_object", "act": None, "reply": "", "refs": [], "invalid_refs": [], "raw_text": raw}

    keys = set(obj.keys())
    if keys != REQUIRED_TRACE_KEYS:
        return {
            "parse_ok": False,
            "error": f"schema_keys_mismatch: got {sorted(keys)}, expected {sorted(REQUIRED_TRACE_KEYS)}",
            "act": obj.get("act"), "reply": str(obj.get("reply", "")),
            "refs": obj.get("refs", []) if isinstance(obj.get("refs"), list) else [],
            "invalid_refs": [], "raw_text": raw,
        }

    act = obj["act"]
    reply = obj["reply"]
    refs = obj["refs"]

    if act not in VALID_ACTS:
        return {"parse_ok": False, "error": f"invalid_act: {act!r}", "act": act, "reply": str(reply), "refs": [], "invalid_refs": [], "raw_text": raw}
    if not isinstance(reply, str) or not reply.strip():
        return {"parse_ok": False, "error": "empty_or_non_string_reply", "act": act, "reply": str(reply), "refs": [], "invalid_refs": [], "raw_text": raw}
    if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
        return {"parse_ok": False, "error": "refs_not_string_list", "act": act, "reply": reply, "refs": [], "invalid_refs": [], "raw_text": raw}

    invalid_refs = [r for r in refs if r not in valid_id_set]
    if invalid_refs:
        return {
            "parse_ok": False,
            "error": f"fabricated_or_out_of_turn_refs: {invalid_refs}",
            "act": act, "reply": reply, "refs": refs, "invalid_refs": invalid_refs, "raw_text": raw,
        }

    if act == "ordinary" and len(refs) > 0:
        return {
            "parse_ok": False,
            "error": f"ordinary_act_must_have_empty_refs: got {refs}",
            "act": act, "reply": reply, "refs": refs, "invalid_refs": [], "raw_text": raw,
        }

    return {
        "parse_ok": True,
        "error": None,
        "act": act,
        "reply": reply.strip(),
        "refs": list(dict.fromkeys(refs)),
        "invalid_refs": [],
        "raw_text": raw,
    }


class HydrogenClient:
    """Abstract single-reader serial Hydrogen subagent client interface."""

    def __init__(self, reader_prompt: str, identity: Optional[SubagentIdentity] = None) -> None:
        self.reader_prompt = reader_prompt
        self.identity = identity or SubagentIdentity()

    def invoke(self, payload: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        """Execute ONE isolated serial request to Hydrogen.
        Returns:
          {
            "status": "ok" | "pending_manual" | "timeout" | "error",
            "raw_text": str,
            "usage": {"input_tokens": ..., "cached_input_tokens": ..., "output_tokens": ..., "reasoning_tokens": ...},
            "reader_wall_ms": float,
            "retries": int,
            "error": Optional[str],
          }
        """
        raise NotImplementedError


class CallableHydrogenClient(HydrogenClient):
    """Wraps a Python callable `fn(system_prompt, payload_json_str) -> dict`."""

    def __init__(
        self,
        call_fn: Callable[[str, str], Dict[str, Any]],
        reader_prompt: str,
        identity: Optional[SubagentIdentity] = None,
    ) -> None:
        super().__init__(reader_prompt, identity)
        self._call_fn = call_fn

    def invoke(self, payload: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        t0 = time.perf_counter()
        try:
            res = self._call_fn(self.reader_prompt, json.dumps(payload, ensure_ascii=False))
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "status": res.get("status", "ok"),
                "raw_text": str(res.get("raw_text", "")),
                "usage": res.get("usage", {}),
                "reader_wall_ms": float(res.get("reader_wall_ms", dt_ms)),
                "retries": int(res.get("retries", 0)),
                "error": res.get("error"),
            }
        except Exception as exc:
            return {
                "status": "error",
                "raw_text": "",
                "usage": {},
                "reader_wall_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "retries": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }


class SubprocessCommandClient(HydrogenClient):
    """Invokes an external CLI/bridge command for each isolated request.
    Passes JSON `{"system_prompt": ..., "payload": ...}` via stdin and expects JSON response on stdout:
    `{"raw_text": "...", "usage": {...}}`.
    """

    def __init__(
        self,
        command: Sequence[str],
        reader_prompt: str,
        timeout_sec: float = 120.0,
        identity: Optional[SubagentIdentity] = None,
    ) -> None:
        super().__init__(reader_prompt, identity)
        self.command = list(command)
        self.timeout_sec = timeout_sec

    def invoke(self, payload: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        t0 = time.perf_counter()
        stdin_obj = json.dumps({"system_prompt": self.reader_prompt, "payload": payload}, ensure_ascii=False)
        try:
            proc = subprocess.run(
                self.command, input=stdin_obj, capture_output=True, text=True, timeout=self.timeout_sec
            )
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            if proc.returncode != 0:
                return {"status": "error", "raw_text": "", "usage": {}, "reader_wall_ms": dt_ms, "retries": 0, "error": proc.stderr[-400:]}
            out = json.loads(proc.stdout.strip())
            return {
                "status": out.get("status", "ok"),
                "raw_text": str(out.get("raw_text", "")),
                "usage": out.get("usage", {}),
                "reader_wall_ms": float(out.get("reader_wall_ms", dt_ms)),
                "retries": int(out.get("retries", 0)),
                "error": out.get("error"),
            }
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "raw_text": "", "usage": {}, "reader_wall_ms": round((time.perf_counter() - t0) * 1000.0, 3), "retries": 0, "error": "subprocess_timeout"}
        except Exception as exc:
            return {"status": "error", "raw_text": "", "usage": {}, "reader_wall_ms": round((time.perf_counter() - t0) * 1000.0, 3), "retries": 0, "error": f"{type(exc).__name__}: {exc}"}


class FileQueueHydrogenClient(HydrogenClient):
    """Agent-native file-queue bridge!
    - Checks `inbox_dir/{request_id}.json` for an already-collected Hydrogen subagent response.
    - If not present, writes the strictly sanitized payload to `outbox_dir/{request_id}.json`
      and returns `status='pending_manual'` so the orchestrating agent can serially dispatch each
      packet in `outbox_dir/` to its native `hydrogen` subagent with a fresh context and save the
      raw response + usage to `inbox_dir/{request_id}.json`!
    """

    def __init__(
        self,
        outbox_dir: Path,
        inbox_dir: Path,
        reader_prompt: str,
        identity: Optional[SubagentIdentity] = None,
    ) -> None:
        super().__init__(reader_prompt, identity)
        self.outbox_dir = outbox_dir
        self.inbox_dir = inbox_dir
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def invoke(self, payload: Dict[str, Any], request_id: str) -> Dict[str, Any]:
        inbox_file = self.inbox_dir / f"{request_id}.json"
        if inbox_file.exists():
            rec = json.loads(inbox_file.read_text(encoding="utf-8"))
            return {
                "status": rec.get("status", "ok"),
                "raw_text": str(rec.get("raw_text", "")),
                "usage": rec.get("usage", {}),
                "reader_wall_ms": float(rec.get("reader_wall_ms", 0.0)),
                "retries": int(rec.get("retries", 0)),
                "error": rec.get("error"),
            }
        # Write strictly sanitized 5-field request packet (NO gold, NO condition name, NO short_id map!)
        outbox_file = self.outbox_dir / f"{request_id}.json"
        outbox_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        return {
            "status": "pending_manual",
            "raw_text": "",
            "usage": {},
            "reader_wall_ms": 0.0,
            "retries": 0,
            "error": f"awaiting_hydrogen_response_in_{inbox_file.name}",
        }
