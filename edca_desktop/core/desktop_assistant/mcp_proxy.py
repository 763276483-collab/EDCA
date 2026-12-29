"""Restricted stdio MCP proxy for a Codex app-server child process.

Forwards ONLY the 7 restricted EDCA desktop tools over a user-scoped Windows Named Pipe
to the host EDCA process, which owns validation, authorization, and desktop input.
Never registers raw desktop executors to the model.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Dict, Optional

from .tools import LOCAL_DESKTOP_TOOLS_SCHEMA, LOCAL_TOOL_NAMES


def _error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_resp(req_id: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    is_err = bool(payload.get("error") or payload.get("ok") is False)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": is_err,
        },
    }


def handle_proxy_jsonrpc(msg: Dict[str, Any], forward: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(None, -32600, "Invalid Request")
    if "id" not in msg:
        return None
    req_id = msg.get("id")
    method = msg["method"]
    params = msg.get("params") or {}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "edca-desktop-proxy", "version": "0.1.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": LOCAL_DESKTOP_TOOLS_SCHEMA}}
    if method != "tools/call":
        return _error(req_id, -32601, "Method not found")
    if not isinstance(params, dict):
        return _error(req_id, -32602, "Invalid params")
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in LOCAL_TOOL_NAMES or not isinstance(args, dict):
        return _error(req_id, -32602, "Unknown or forbidden desktop tool")
    spec = next(t for t in LOCAL_DESKTOP_TOOLS_SCHEMA if t["name"] == name)
    allowed_keys = set(spec["inputSchema"].get("properties", {}).keys())
    unknown = set(args.keys()) - allowed_keys
    if unknown:
        return _error(req_id, -32602, f"Unknown argument(s): {', '.join(sorted(unknown))}")
    try:
        res = forward({"tool": name, "arguments": args})
    except Exception:
        return _tool_resp(req_id, {"ok": False, "error": "host_pipe_unreachable"})
    return _tool_resp(req_id, res if isinstance(res, dict) else {"ok": False, "error": "invalid_host_response"})


def _pipe_forward(pipe_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    with open(pipe_name, "r+b", buffering=0) as f:
        f.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        f.flush()
        raw = f.readline()
    return json.loads(raw.decode("utf-8")) if raw else {"ok": False, "error": "empty_pipe_response"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pipe", required=True, help="Host EDCA user-scoped named pipe path")
    args = ap.parse_args()
    forward = lambda p: _pipe_forward(args.pipe, p)
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        req_id = None
        try:
            msg = json.loads(line.decode("utf-8-sig"))
            if isinstance(msg, dict):
                req_id = msg.get("id")
        except (ValueError, UnicodeError):
            resp = _error(None, -32700, "Parse error")
        else:
            resp = handle_proxy_jsonrpc(msg, forward)
        if resp is not None:
            sys.stdout.buffer.write(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
