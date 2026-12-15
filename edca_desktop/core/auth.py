"""Per-user secure IPC credential storage (Windows DPAPI / POSIX 0600) & one-time pairing codes."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import os
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(raw: bytes) -> bytes:
    if sys.platform != "win32":
        return raw
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(blob_in), "EDCA_IPC_SECRET", None, None, None, 0x1, ctypes.byref(blob_out)):
        raise OSError("Windows DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(enc: bytes) -> bytes:
    if sys.platform != "win32":
        return enc
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buf = ctypes.create_string_buffer(enc, len(enc))
    blob_in = _DATA_BLOB(len(enc), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
        raise OSError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def read_ipc_secret(secret_file: Path) -> str:
    """Clients must never rotate the running daemon's secret on a read failure."""
    tok = _dpapi_unprotect(secret_file.read_bytes()).decode("utf-8").strip()
    if len(tok) < 32:
        raise ValueError("invalid IPC credential")
    return tok


def load_or_create_ipc_secret(secret_file: Path) -> str:
    if secret_file.exists():
        try:
            return read_ipc_secret(secret_file)
        except Exception:
            pass
    tok = secrets.token_urlsafe(36)
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_bytes(_dpapi_protect(tok.encode("utf-8")))
    if sys.platform != "win32":
        os.chmod(secret_file, 0o600)
    return tok


def verify_token(provided: Optional[str], expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


@dataclass
class PairingRequest:
    code: str
    agent_type: str
    proposed_spaces: Tuple[str, ...]
    created_at: float
    expires_at: float
    consumed: bool = False


class PairingManager:
    def __init__(self, ttl_seconds: int = 600) -> None:
        self.ttl_seconds = ttl_seconds
        self._codes: Dict[str, PairingRequest] = {}

    def issue(self, agent_type: str, proposed_spaces: Tuple[str, ...] = ("personal",)) -> PairingRequest:
        now = time.time()
        code = "edca_pair_" + secrets.token_hex(8)
        req = PairingRequest(code, agent_type, proposed_spaces, now, now + self.ttl_seconds)
        self._codes[code] = req
        return req

    def consume(self, code: str) -> Optional[PairingRequest]:
        req = self._codes.get(code)
        if req is None or req.consumed or time.time() > req.expires_at:
            return None
        req.consumed = True
        return req
