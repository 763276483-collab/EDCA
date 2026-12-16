"""EDCA Desktop v0.9 Native Agent Hook Bridge (Gemini CLI / Antigravity / Codex / Claude Code / etc.)."""

from __future__ import annotations

import argparse
import hashlib
import json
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


def _clean_user_input(raw: str) -> str:
    if not raw:
        return ""
    m = _USER_REQ_INNER_RE.search(raw)
    return (m.group(1) if m else raw).strip()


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
    if not hs.get("ok"):
        return {}
    allowed = hs.get("allowed_spaces", [])
    target_space = space_id or hook_payload.get("space_id") or hook_payload.get("spaceId") or (allowed[0] if allowed else "personal")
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
        turn_key = str(
            hook_payload.get("turn_id")
            or hook_payload.get("turnId")
            or hook_payload.get("user_turn_id")
            or hashlib.sha256(f"{session_id}|user|{user_text}".encode("utf-8")).hexdigest()[:16]
        )

        # STEP 1: Retrieve from PRIOR snapshot BEFORE archiving the current prompt!
        context_block = ""
        invocation_num = hook_payload.get("invocationNum")
        allow_inject = inject_mode == "auto" and (invocation_num is None or invocation_num == 1)
        if allow_inject:
            ret = client.call("POST", "/api/agent/retrieve", {
                "connection_id": connection_id,
                "agent_type": agent,
                "session_id": session_id,
                "spaces": [target_space] if target_space in allowed else allowed,
                "query": user_text,
                "recent_history": hook_payload.get("recent_history", []),
            })
            if ret.get("status") == "ok" and ret.get("records_text"):
                context_block = f"{ret['boundary_notice']}\n<edca_memory_candidates>\n{ret['records_text']}\n</edca_memory_candidates>"

        # STEP 2: Archive current user prompt idempotently AFTER retrieval
        src_path = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or hook_payload.get("source_file_path") or "").strip() or None
        client.call("POST", "/api/agent/ingest", {
            "connection_id": connection_id,
            "agent_type": agent,
            "session_id": session_id,
            "space_id": target_space,
            "turn_key": turn_key,
            "role": "user",
            "text": user_text,
            "source_channel": "hook",
            "source_file_path": src_path,
        })
        if not context_block:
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
        turn_key = str(
            hook_payload.get("turn_id")
            or hook_payload.get("turnId")
            or hook_payload.get("user_turn_id")
            or hashlib.sha256(f"{session_id}|assistant|{final_reply[:128]}".encode("utf-8")).hexdigest()[:16]
        )
        src_path = str(hook_payload.get("transcriptPath") or hook_payload.get("transcript_path") or hook_payload.get("source_file_path") or "").strip() or None
        client.call("POST", "/api/agent/ingest", {
            "connection_id": connection_id,
            "agent_type": agent,
            "session_id": session_id,
            "space_id": target_space,
            "turn_key": turn_key,
            "role": "assistant",
            "text": final_reply,
            "source_channel": "hook",
            "source_file_path": src_path,
        })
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
