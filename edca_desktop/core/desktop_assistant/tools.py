"""Restricted EDCA desktop tool schemas and plain-text sanitization."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from .models import VALID_INTENTS

# Control chars except newline/tab are stripped; overlay messages are single-block plain text.
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_OVERLAY_MSG_LEN = 300
_MAX_NOTE_TEXT_LEN = 500
_MAX_ID_LEN = 96
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")


def sanitize_overlay_text(raw: Any) -> Tuple[str, str]:
    """Return (clean_text, error_code). Never executes commands or links."""
    if not isinstance(raw, str):
        return ("", "invalid_text_type")
    cleaned = _CTRL_RE.sub("", raw).strip()
    if not cleaned:
        return ("", "empty_text")
    if len(cleaned) > _MAX_OVERLAY_MSG_LEN:
        cleaned = cleaned[:_MAX_OVERLAY_MSG_LEN]
    return (cleaned, "")


def validate_id(raw: Any, field_name: str) -> Tuple[str, str]:
    if not isinstance(raw, str):
        return ("", f"invalid_{field_name}")
    s = raw.strip()
    if not _ID_RE.match(s):
        return ("", f"invalid_{field_name}")
    return (s, "")


def validate_note_text(raw: Any) -> Tuple[str, str]:
    """Validate text for fill_blank_note (no control chars, bounded length)."""
    if not isinstance(raw, str):
        return ("", "invalid_text_type")
    # Disallow CR/LF/TAB to prevent implicit Enter/send/focus jump in note control.
    if "\r" in raw or "\n" in raw or "\t" in raw:
        return ("", "control_char_forbidden")
    if _CTRL_RE.search(raw):
        return ("", "control_char_forbidden")
    cleaned = raw.strip()
    if not cleaned:
        return ("", "empty_text")
    if len(cleaned) > _MAX_NOTE_TEXT_LEN:
        return ("", "text_too_long")
    return (cleaned, "")


LOCAL_DESKTOP_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "desktop_status",
        "description": "查询桌面龙龙模块的开关、能力与会话状态（不返回本机路径或窗口标题）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "overlay_message",
        "description": "向桌面龙龙悬浮小窗投递一条纯文本提示（限长、去重、限频，不能执行命令、链接或批准动作）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
                "text": {"type": "string", "minLength": 1, "maxLength": _MAX_OVERLAY_MSG_LEN},
            },
            "required": ["message_id", "text"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "desktop_observe",
        "description": "仅本机可用：观察已选定白名单窗口的必要控件角色，返回临时 observation_id 和 element_id（排除密码和无关内容）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
            },
            "required": ["target_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "desktop_point",
        "description": "仅本机可用：在目标控件上绘制点击穿透的紫色指示框与指针，不改变焦点或系统鼠标。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "observation_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
                "element_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
            },
            "required": ["observation_id", "element_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "desktop_propose",
        "description": "提交一次性受限操作提案（首版仅支持 fill_blank_note），必须由本机用户预览并确认后才由宿主执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
                "observation_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
                "element_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
                "intent": {"type": "string", "enum": list(VALID_INTENTS)},
                "text": {"type": "string", "minLength": 1, "maxLength": _MAX_NOTE_TEXT_LEN},
            },
            "required": ["request_id", "observation_id", "element_id", "intent", "text"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "desktop_result",
        "description": "查询操作提案状态（等待确认/已验证/已暂停/失败/结果未知），不泄露输入原文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
            },
            "required": ["request_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "desktop_stop",
        "description": "立即停止指定桌面助手会话并撤销未决授权（重复调用安全，不能远程恢复）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "minLength": 1, "maxLength": _MAX_ID_LEN},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
]

LOCAL_TOOL_NAMES = frozenset(t["name"] for t in LOCAL_DESKTOP_TOOLS_SCHEMA)


def get_remote_desktop_tools_schema(*, allow_propose: bool = False) -> List[Dict[str, Any]]:
    """Strict remote-safe subset (ChatGPT Web experiment).

    NEVER exposes desktop_observe, desktop_point, screen content, or input text results.
    """
    allowed = {"desktop_status", "overlay_message", "desktop_stop"}
    if allow_propose:
        allowed.add("desktop_propose")
    return [t for t in LOCAL_DESKTOP_TOOLS_SCHEMA if t["name"] in allowed]
