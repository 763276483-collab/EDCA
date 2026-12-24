"""EDCA Desktop v0.9 Native Agent Hook Bridge (Gemini CLI / Antigravity / Codex / Claude Code / etc.)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional

_APP_ROOT = str(Path(__file__).resolve().parent.parent)
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from core.mcp_server import LocalDaemonClient
from core.privacy import is_curation_exchange

_USER_REQ_INNER_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_SKIP_TERMINATION_REASONS = {
    "ERROR",
    "USER_CANCELED",
    "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS",
    "MAX_TOKEN_BUDGET_EXCEEDED",
    "TERMINAL_CUSTOM_HOOK",
    "cancelled",
    "error",
    "aborted",
}


_MAX_TRANSCRIPT_BYTES = 512 * 1024
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def _clean_user_input(raw: str) -> str:
    if not raw:
        return ""
    m = _USER_REQ_INNER_RE.search(raw)
    return (m.group(1) if m else raw).strip()


def _sha256_hex(text: str, length: int = 20) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _normalize_id_token(raw: Any) -> Optional[str]:
    """Normalize an explicit/event/ordinal identifier; rejects None, bool, and blank strings."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str):
        val = raw.strip()
        return val if val else None
    return None


def _namespaced_key(prefix: str, ns: str, val: str) -> str:
    if len(val) <= 96 and _SAFE_ID_RE.match(val):
        return f"{prefix}_{ns}_{val}"
    return f"{prefix}_{ns}_{_sha256_hex(val, 24)}"


def _compute_transcript_anchor(
    transcript_path: str,
    session_id: str,
    role: str,
    text: str,
) -> Optional[str]:
    """Compute a deterministic O(1)-bounded turn key anchored to exact byte offsets.

    Uses `(file_inode:first_line_sha256, raw_byte_offset, text_sha256)` computed from:
      - first line (<= 512 bytes) + `st_ino` for rotation/truncation detection, and
      - strictly bounded tail read (<= _MAX_TRANSCRIPT_BYTES = 512 KB) in binary mode
        so UTF-8 multibyte chars and partial lines never corrupt byte offsets.

    For user turns, anchors to `prev_visible_end` (the byte offset where the previous
    visible U or final A step ended), which is identical BEFORE and AFTER the current
    turn is flushed, invariant to appended tool calls and tail-window movement, and
    unique across periodic A/B or back-to-back identical turns even past 512 KB.
    Returns None when empty, missing, unreadable, or first non-truncated turn (so
    empty -> first flush -> replay converges via server `context_chain`).
    """
    if not transcript_path:
        return None
    p = Path(transcript_path)
    if not p.exists() or not p.is_file():
        return None
    events: list[tuple[str, str, int, int]] = []
    try:
        with p.open("rb") as f:
            st = os.fstat(f.fileno())
            size = int(st.st_size)
            if size <= 0:
                return None
            first_line = f.readline(512).rstrip(b"\r\n")
            if not first_line:
                return None
            file_fp = f"{int(getattr(st, 'st_ino', 0))}:{hashlib.sha256(first_line).hexdigest()[:12]}"
            truncated = size > _MAX_TRANSCRIPT_BYTES
            if truncated:
                seek_pos = size - _MAX_TRANSCRIPT_BYTES
                f.seek(max(0, seek_pos - 1))
                prev_b = f.read(1)
                if prev_b == b"\n":
                    cur_offset = seek_pos
                else:
                    skipped = f.readline()
                    cur_offset = seek_pos + len(skipped)
            else:
                f.seek(0)
                cur_offset = 0

            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                line_start = cur_offset
                cur_offset += len(raw_line)
                line_end = cur_offset
                s = raw_line.decode("utf-8", errors="ignore").strip()
                if not s or not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                step_type = obj.get("type")
                if step_type == "USER_INPUT":
                    raw_c = obj.get("content")
                    if isinstance(raw_c, str):
                        events.append(("U", _clean_user_input(raw_c), line_start, line_end))
                elif step_type == "PLANNER_RESPONSE":
                    if obj.get("tool_calls"):
                        continue
                    raw_c = obj.get("content")
                    if isinstance(raw_c, str) and raw_c.strip():
                        events.append(("A", raw_c.strip(), line_start, line_end))
                else:
                    r_raw = str(obj.get("role") or "").strip().lower()
                    raw_c = obj.get("content") if "content" in obj else obj.get("text")
                    if r_raw in ("user", "human") and isinstance(raw_c, str):
                        events.append(("U", _clean_user_input(raw_c), line_start, line_end))
                    elif r_raw in ("assistant", "model") and isinstance(raw_c, str) and raw_c.strip() and not obj.get("tool_calls"):
                        events.append(("A", raw_c.strip(), line_start, line_end))
    except Exception:
        return None

    if not events:
        return None

    text_hash = _sha256_hex(text, 24)
    if role == "user":
        last_u_idx = max((i for i, (k, _c, _st, _en) in enumerate(events) if k == "U"), default=-1)
        cur_u_flushed = False
        if last_u_idx >= 0 and events[last_u_idx][1] == text:
            has_final_reply_after = any(k == "A" for k, _c, _st, _en in events[last_u_idx + 1 :])
            if not has_final_reply_after:
                cur_u_flushed = True
                prior = events[:last_u_idx]
            else:
                prior = events
        else:
            prior = events
        if not prior:
            if not truncated:
                # Match empty/missing transcript consistently via server context_chain so
                # empty -> first-write flush -> replay never creates duplicate ctx_ + trp_.
                return None
            # Truncated tail with no prior visible U/A (e.g. >512KB TOOL prefix before Round 1):
            # anchor to this flushed USER_INPUT's exact byte_start (trp0_ reconciles onto ctx_).
            if cur_u_flushed and last_u_idx >= 0:
                cur_u_start = events[last_u_idx][2]
                return "trp0_" + _sha256_hex(f"{session_id}|{file_fp}|user|cur0:{cur_u_start}|{text_hash}", 20)
            return None
        # Anchor to prior[-1].byte_start (immune to trailing LF/CRLF added to the prior line later).
        prev_visible_start = prior[-1][2]
        return "trp_" + _sha256_hex(f"{session_id}|{file_fp}|user|pend:{prev_visible_start}|{text_hash}", 20)

    # role == "assistant": anchor to exact byte_start of preceding USER_INPUT + full reply hash
    last_u_idx = max((i for i, (k, _c, _st, _en) in enumerate(events) if k == "U"), default=-1)
    if last_u_idx >= 0:
        u_ev = events[last_u_idx]
        prefix = "trp1_" if (not truncated and last_u_idx == 0) else "trp_"
        return prefix + _sha256_hex(f"{session_id}|{file_fp}|assistant|u:{u_ev[2]}|{text_hash}", 20)
    return None


def resolve_turn_key(
    session_id: str,
    role: str,
    text: str,
    hook_payload: Dict[str, Any],
) -> tuple[str, str]:
    """Resolve (turn_key, turn_key_source) in strict trust order.

    Priority:
      1. explicit: turn_id / turnId / user_turn_id / userTurnId (raw string preserved)
      2. event_id: trusted event / prompt / request / response / message IDs
      3. turn_ordinal: turn_index / turn_number ONLY
         (deliberately EXCLUDES invocationNum, stepIndex, stepId, round_index, and
         tool-call ordinals which are not guaranteed unique across turns)
      4. transcript_anchor: prior visible entries in readable transcriptPath (no thinking/tool_calls)
      5. history_anchor: explicit non-empty recent_history context provided in payload
      6. context_chain: returns ("", "context_chain") so DesktopDB chains deterministically
         against the latest persisted row inside BEGIN IMMEDIATE.
    """
    # 1. Explicit turnId (preserved verbatim for backward compatibility & Hook<->MCP merge)
    for field in ("turn_id", "turnId", "user_turn_id", "userTurnId"):
        val = _normalize_id_token(hook_payload.get(field))
        if val is not None:
            return (val, "explicit")

    # 2. Trusted event / request / message IDs (role-specific first)
    if role == "user":
        id_fields = (
            ("user_message_id", "umsg"),
            ("userMessageId", "umsg"),
            ("prompt_id", "pr"),
            ("promptId", "pr"),
            ("event_id", "evt"),
            ("eventId", "evt"),
            ("request_id", "req"),
            ("requestId", "req"),
            ("message_id", "msg"),
            ("messageId", "msg"),
        )
    else:
        id_fields = (
            ("assistant_message_id", "amsg"),
            ("assistantMessageId", "amsg"),
            ("response_id", "resp"),
            ("responseId", "resp"),
            ("event_id", "evt"),
            ("eventId", "evt"),
            ("request_id", "req"),
            ("requestId", "req"),
            ("message_id", "msg"),
            ("messageId", "msg"),
        )
    for field, ns in id_fields:
        val = _normalize_id_token(hook_payload.get(field))
        if val is not None:
            return (_namespaced_key("ev", ns, val), "event_id")

    # 3. Trusted cross-turn ordinals only (0 allowed, bool rejected).
    # Resetting/local fields (invocationNum, stepIndex, stepId, round_index, etc.) are ignored.
    for field, ns in (
        ("turn_index", "tidx"),
        ("turnIndex", "tidx"),
        ("turn_number", "tnum"),
        ("turnNumber", "tnum"),
    ):
        raw_ord = hook_payload.get(field)
        val = _normalize_id_token(raw_ord)
        if val is not None:
            return (_namespaced_key("ord", ns, val), "turn_ordinal")

    # 4. Transcript anchor (when transcriptPath exists and has parsed steps)
    tpath = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or "").strip()
    if tpath:
        tr_key = _compute_transcript_anchor(tpath, session_id, role, text)
        if tr_key is not None:
            return (tr_key, "transcript_anchor")

    # 5. Explicit non-empty recent_history context anchor
    rh = hook_payload.get("recent_history")
    if isinstance(rh, list) and rh:
        canon_items = []
        for item in rh:
            if isinstance(item, str) and item.strip():
                canon_items.append(item.strip())
            elif isinstance(item, dict) and item:
                canon_items.append(json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        if canon_items:
            rh_blob = json.dumps(canon_items, ensure_ascii=False, separators=(",", ":"))
            return ("rh_" + _sha256_hex(f"{session_id}|{role}|{rh_blob}|{_sha256_hex(text, 24)}", 20), "history_anchor")

    # 6. Server-side deterministic persisted context chain (handles A/B/A & interleaved turns)
    return ("", "context_chain")


def resolve_event_key(
    session_id: str,
    role: str,
    text: str,
    hook_payload: Dict[str, Any],
    *,
    turn_key: str = "",
    turn_key_source: str = "",
) -> tuple[str, str]:
    """Resolve (event_key, event_key_source) independently of turn_key.

    Prefers host-provided stable event/message IDs (namespaced by ID type) so
    multiple distinct events inside one turn NEVER collide or drop messages.
    Falls back to turn ordinal, transcript anchor, history anchor, explicit
    turn_key fallback, and finally server-side context_chain.
    """
    if role == "user":
        id_fields = (
            ("user_message_id", "umsg"),
            ("userMessageId", "umsg"),
            ("prompt_id", "pr"),
            ("promptId", "pr"),
            ("event_id", "evt"),
            ("eventId", "evt"),
            ("request_id", "req"),
            ("requestId", "req"),
            ("message_id", "msg"),
            ("messageId", "msg"),
        )
    else:
        id_fields = (
            ("assistant_message_id", "amsg"),
            ("assistantMessageId", "amsg"),
            ("response_id", "resp"),
            ("responseId", "resp"),
            ("event_id", "evt"),
            ("eventId", "evt"),
            ("request_id", "req"),
            ("requestId", "req"),
            ("message_id", "msg"),
            ("messageId", "msg"),
        )
    for field, ns in id_fields:
        val = _normalize_id_token(hook_payload.get(field))
        if val is not None:
            return (_namespaced_key("ev", ns, val), "event_id")

    for field, ns in (
        ("turn_index", "tidx"),
        ("turnIndex", "tidx"),
        ("turn_number", "tnum"),
        ("turnNumber", "tnum"),
    ):
        val = _normalize_id_token(hook_payload.get(field))
        if val is not None:
            return (_namespaced_key("ord", ns, val), "turn_ordinal")

    tpath = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or "").strip()
    if tpath:
        tr_key = _compute_transcript_anchor(tpath, session_id, role, text)
        if tr_key is not None:
            return (tr_key, "transcript_anchor")

    if turn_key and turn_key_source == "history_anchor":
        return (turn_key, "history_anchor")

    if turn_key:
        if turn_key_source == "explicit":
            return (_namespaced_key("tk", "exp", turn_key), "turn_fallback")
        return (turn_key, turn_key_source or "turn_fallback")

    return ("", "context_chain")


def _log_hook_ingest_issue(agent: str, event_name: str, connection_id: str, res: Any) -> None:
    """Emit metadata-only diagnostic to stderr when ingest fails or is not archived (never logs text)."""
    try:
        if not isinstance(res, dict):
            sys.stderr.write(f"[edca-hook] ingest_invalid_response agent={agent} event={event_name} conn={connection_id}\n")
            return
        if res.get("error") or res.get("accepted") is False:
            reason = res.get("reason") or res.get("error") or res.get("extraction_status") or "unknown"
            retryable = bool(res.get("retryable", False))
            archived = bool(res.get("message_archived", False))
            sys.stderr.write(
                f"[edca-hook] ingest_issue agent={agent} event={event_name} conn={connection_id} "
                f"reason={reason} archived={archived} retryable={retryable}\n"
            )
    except Exception:
        pass


def _extract_antigravity_public_reply(transcript_path: str) -> str:
    """Read ONLY the last final public PLANNER_RESPONSE content after the last USER_INPUT.

    Strictly ignores `thinking` / internal reasoning and intermediate tool-calling steps.
    """
    if not transcript_path:
        return ""
    p = Path(transcript_path)
    if not p.exists() or not p.is_file():
        return ""
    try:
        # Read tail up to 512 KB to stay fast on long conversations
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 512 * 1024:
                f.seek(size - 512 * 1024)
                f.readline()  # discard partial first line
            raw_lines = f.read().decode("utf-8", errors="ignore").splitlines()
    except Exception:
        return ""

    last_public_reply = ""
    for line in raw_lines:
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        step_type = obj.get("type")
        if step_type == "USER_INPUT":
            # Reset so we only capture a reply produced AFTER the latest user input
            last_public_reply = ""
        elif step_type == "PLANNER_RESPONSE":
            # Never capture intermediate tool-call turns or internal thinking
            if obj.get("tool_calls"):
                continue
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                last_public_reply = content.strip()
    return last_public_reply


def process_hook_event(
    agent: str, event_name: str, connection_id: str, hook_payload: Dict[str, Any],
    client: LocalDaemonClient, space_id: Optional[str] = None, inject_mode: str = "auto",
) -> Dict[str, Any]:
    if not isinstance(hook_payload, dict):
        return {}
    if hook_payload.get("is_subagent") or hook_payload.get("isSubagent"):
        return {}
    term_reason = hook_payload.get("terminationReason") or hook_payload.get("stop_reason") or ""
    if term_reason in _SKIP_TERMINATION_REASONS or bool(hook_payload.get("error")):
        return {}

    hs = client.call("POST", "/api/agent/handshake", {"connection_id": connection_id})
    if not isinstance(hs, dict) or hs.get("ok") is not True:
        return {}
    explicit_space = space_id or hook_payload.get("space_id") or hook_payload.get("spaceId")
    allowed = hs.get("allowed_spaces", [])
    if explicit_space and explicit_space not in allowed:
        return {}
    target_space = explicit_space or (allowed[0] if allowed else "")
    if not target_space or target_space not in allowed:
        return {}
    session_id = str(
        hook_payload.get("session_id")
        or hook_payload.get("sessionId")
        or hook_payload.get("conversation_id")
        or hook_payload.get("conversationId")
        or f"{agent}_sess"
    )

    if event_name in ("BeforeAgent", "UserPromptSubmit", "PreInvocation", "beforeSubmitPrompt", "before_turn"):
        raw_user = str(
            hook_payload.get("prompt")
            or hook_payload.get("user_prompt")
            or hook_payload.get("lastUserInput")
            or hook_payload.get("text")
            or ""
        )
        user_text = _clean_user_input(raw_user)
        if not user_text or is_curation_exchange(user_text):
            return {}
        turn_key, turn_key_source = resolve_turn_key(session_id, "user", user_text, hook_payload)
        event_key, event_key_source = resolve_event_key(
            session_id, "user", user_text, hook_payload,
            turn_key=turn_key, turn_key_source=turn_key_source,
        )

        # STEP 1: Retrieve from PRIOR snapshot BEFORE archiving the current prompt!
        # Defer delivery recording until final post-ingest pre-return verification passes.
        context_block = ""
        ret: Dict[str, Any] = {}
        invocation_num = hook_payload.get("invocationNum")
        allow_inject = inject_mode == "auto" and (invocation_num is None or invocation_num == 1)
        if allow_inject:
            ret = client.call("POST", "/api/agent/retrieve", {
                "connection_id": connection_id,
                "agent_type": agent,
                "session_id": session_id,
                "spaces": [target_space],
                "query": user_text,
                "recent_history": hook_payload.get("recent_history", []),
                "explicit_search": False,
                "auto_inject": True,
                "source_channel": "hook",
                "record_delivery": False,
            })
            if isinstance(ret, dict) and ret.get("status") == "ok" and ret.get("records_text"):
                context_block = f"{ret['boundary_notice']}\n<edca_memory_candidates>\n{ret['records_text']}\n</edca_memory_candidates>"

        # STEP 2: Archive current user prompt idempotently AFTER retrieval (never replayed)
        src_path = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or hook_payload.get("source_file_path") or "").strip() or None
        ingest_res = client.call("POST", "/api/agent/ingest", {
            "connection_id": connection_id,
            "agent_type": agent,
            "session_id": session_id,
            "space_id": target_space,
            "turn_key": turn_key,
            "turn_key_source": turn_key_source,
            "event_key": event_key,
            "event_key_source": event_key_source,
            "role": "user",
            "text": user_text,
            "source_channel": "hook",
            "source_file_path": src_path,
        })
        _log_hook_ingest_issue(agent, event_name, connection_id, ingest_res)
        if not context_block:
            return {}

        # STEP 3: Re-verify live privacy, session exclusion, auto_inject, space & memory versions
        # immediately before returning injected context. Skip injection if verification fails or errors.
        ver = client.call("POST", "/api/agent/verify-injection", {
            "connection_id": connection_id,
            "agent_type": agent,
            "space_id": target_space,
            "session_id": session_id,
            "query": user_text,
            "memory_sigs": ret.get("memory_sigs") or {},
            "delivered_items": ret.get("items") or [],
            "record_delivery": True,
            "require_auto_inject": True,
        })
        if not isinstance(ver, dict) or ver.get("ok") is not True or ver.get("error"):
            return {}

        if agent == "antigravity":
            return {"injectSteps": [{"systemMessage": {"systemMessage": context_block}}]}
        if agent == "gemini_cli":
            return {"hookSpecificOutput": {"hookEventName": "BeforeAgent", "additionalContext": context_block}}
        if agent in ("claude_code", "codex_cli", "codex_desktop", "vscode_copilot"):
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context_block}}
        return {"additionalContext": context_block}

    if event_name in ("AfterAgent", "Stop", "stop", "after_turn"):
        final_reply = str(
            hook_payload.get("final_response")
            or hook_payload.get("last_assistant_message")
            or hook_payload.get("assistant_response")
            or hook_payload.get("response")
            or ""
        ).strip()
        if not final_reply and agent == "antigravity":
            tpath = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or "")
            final_reply = _extract_antigravity_public_reply(tpath)
        if not final_reply or is_curation_exchange(final_reply):
            return {}
        turn_key, turn_key_source = resolve_turn_key(session_id, "assistant", final_reply, hook_payload)
        event_key, event_key_source = resolve_event_key(
            session_id, "assistant", final_reply, hook_payload,
            turn_key=turn_key, turn_key_source=turn_key_source,
        )
        src_path = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or hook_payload.get("source_file_path") or "").strip() or None
        ingest_res = client.call("POST", "/api/agent/ingest", {
            "connection_id": connection_id,
            "agent_type": agent,
            "session_id": session_id,
            "space_id": target_space,
            "turn_key": turn_key,
            "turn_key_source": turn_key_source,
            "event_key": event_key,
            "event_key_source": event_key_source,
            "role": "assistant",
            "text": final_reply,
            "source_channel": "hook",
            "source_file_path": src_path,
        })
        _log_hook_ingest_issue(agent, event_name, connection_id, ingest_res)
        return {}
    return {}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", "--agent-type", dest="agent", required=True)
    ap.add_argument("--event", required=True)
    ap.add_argument("--connection-id", required=True)
    ap.add_argument("--space-id", default=None)
    ap.add_argument("--inject-mode", default="auto", choices=["auto", "on_demand"])
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args()
    out: Dict[str, Any] = {}
    try:
        raw_bytes = sys.stdin.buffer.read()
        raw_in = raw_bytes.decode("utf-8-sig", errors="replace").strip() if raw_bytes else ""
        payload = json.loads(raw_in) if raw_in else {}
        out = process_hook_event(
            args.agent,
            args.event,
            args.connection_id,
            payload,
            LocalDaemonClient(args.data_dir, 1.5),
            args.space_id,
            args.inject_mode,
        )
    except Exception:
        out = {}
    frame = json.dumps(out, ensure_ascii=False).encode("utf-8") + b"\n"
    sys.stdout.buffer.write(frame)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
