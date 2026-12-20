"""Windows Credential Manager secret storage (zero plaintext fallback).

Uses Win32 CredWriteW / CredReadW / CredDeleteW via ctypes so API keys never
enter SQLite settings, JSON config files, frontend responses, logs, or source.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from typing import Any, Dict, Optional

MINIMAX_CRED_TARGET = "EDCA_Desktop/Voice/MiniMax_API_Key"
MINIMAX_GROUP_CRED_TARGET = "EDCA_Desktop/Voice/MiniMax_Group_Id"

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_CRED_PERSIST_ENTERPRISE = 3


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wt.DWORD),
        ("Type", wt.DWORD),
        ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR),
        ("LastWritten", wt.FILETIME),
        ("CredentialBlobSize", wt.DWORD),
        ("CredentialBlob", ctypes.POINTER(wt.BYTE)),
        ("Persist", wt.DWORD),
        ("AttributeCount", wt.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wt.LPWSTR),
        ("UserName", wt.LPWSTR),
    ]


def _is_windows() -> bool:
    return os.name == "nt"


def set_secret(target: str, secret: str, username: str = "edca_voice") -> Dict[str, Any]:
    val = (secret or "").strip()
    if not val:
        return {"ok": False, "error": "密钥不能为空。"}
    if not _is_windows():
        return {"ok": False, "error": "当前系统不是 Windows，不支持 Windows 凭据管理器。"}
    try:
        blob = val.encode("utf-16-le")
        buf = (wt.BYTE * len(blob)).from_buffer_copy(blob)
        cred = _CREDENTIALW()
        cred.Flags = 0
        cred.Type = _CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = "EDCA Desktop Voice Assistant API credential"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(wt.BYTE))
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = username

        advapi32 = ctypes.windll.advapi32
        advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wt.DWORD]
        advapi32.CredWriteW.restype = wt.BOOL
        ok = advapi32.CredWriteW(ctypes.byref(cred), 0)
        if not ok:
            err = ctypes.get_last_error() or advapi32.GetLastError()
            return {"ok": False, "error": f"写入 Windows 凭据管理器失败（错误码 {err}）。"}
        return {"ok": True, "storage": "windows_credential_manager"}
    except Exception as exc:
        return {"ok": False, "error": f"凭据写入异常：{type(exc).__name__}"}


def get_secret(target: str) -> Optional[str]:
    if not _is_windows():
        return None
    try:
        advapi32 = ctypes.windll.advapi32
        advapi32.CredReadW.argtypes = [
            wt.LPCWSTR,
            wt.DWORD,
            wt.DWORD,
            ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
        ]
        advapi32.CredReadW.restype = wt.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]
        advapi32.CredFree.restype = None

        pcred = ctypes.POINTER(_CREDENTIALW)()
        if not advapi32.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
            return None
        try:
            cred = pcred.contents
            size = int(cred.CredentialBlobSize)
            if size <= 0 or not cred.CredentialBlob:
                return None
            raw = ctypes.string_at(cred.CredentialBlob, size)
            return raw.decode("utf-16-le").strip() or None
        finally:
            advapi32.CredFree(pcred)
    except Exception:
        return None


def delete_secret(target: str) -> Dict[str, Any]:
    if not _is_windows():
        return {"ok": False, "error": "当前系统不是 Windows。"}
    try:
        advapi32 = ctypes.windll.advapi32
        advapi32.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
        advapi32.CredDeleteW.restype = wt.BOOL
        ok = advapi32.CredDeleteW(target, _CRED_TYPE_GENERIC, 0)
        # Treat ERROR_NOT_FOUND (1168) as idempotent success
        if not ok:
            code = ctypes.windll.kernel32.GetLastError()
            if code != 1168:
                return {"ok": False, "error": f"删除凭据失败（错误码 {code}）。"}
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": f"删除凭据异常：{type(exc).__name__}"}


def secret_status(target: str) -> Dict[str, Any]:
    val = get_secret(target)
    if not val:
        return {"configured": False, "hint": "", "storage": "windows_credential_manager" if _is_windows() else "unsupported"}
    if len(val) <= 8:
        hint = "****"
    else:
        hint = f"{val[:3]}...{val[-4:]}"
    return {"configured": True, "hint": hint, "storage": "windows_credential_manager"}
