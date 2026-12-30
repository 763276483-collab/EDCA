"""Lightweight HTTP/1.1 Keep-Alive local IPC client for EDCA Desktop daemon.

Kept intentionally dependency-free (stdlib only, no core.semantic/numpy imports)
so short-lived Hook CLI processes start as fast as possible.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from .auth import read_ipc_secret
from .paths import resolve_paths


# The daemon closes idle HTTP/1.1 connections after 30 seconds. Leave a margin
# for scheduling delays, and never replay an ingest or other mutation.
_MAX_IDLE_SEC = 25.0
_READ_POSTS = {"/api/agent/retrieve", "/api/agent/fragment", "/api/agent/handshake"}


class LocalDaemonClient:
    def __init__(self, data_dir: Optional[str] = None, timeout_sec: float = 0.85) -> None:
        self.paths = resolve_paths(data_dir)
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._ep_cache: Optional[Tuple[int, Dict[str, Any]]] = None
        self._sec_cache: Optional[Tuple[int, str]] = None
        self._conn: Optional[http.client.HTTPConnection] = None
        self._conn_endpoint: Optional[Tuple[int, Any, Any]] = None
        self._last_response_at: Optional[float] = None

    def _endpoint(self) -> Optional[Dict[str, Any]]:
        p = self.paths.runtime_port_file
        try:
            st = os.stat(p)
        except OSError:
            self._ep_cache = None
            return None
        mtime_ns = int(st.st_mtime_ns)
        if self._ep_cache is not None and self._ep_cache[0] == mtime_ns:
            return self._ep_cache[1]
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            self._ep_cache = (mtime_ns, obj)
            return obj
        except Exception:
            self._ep_cache = None
            return None

    def _secret(self) -> str:
        p = self.paths.secret_file
        try:
            mtime_ns = int(os.stat(p).st_mtime_ns)
            if self._sec_cache is not None and self._sec_cache[0] == mtime_ns:
                return self._sec_cache[1]
            sec = read_ipc_secret(p)
            self._sec_cache = (mtime_ns, sec)
            return sec
        except OSError:
            self._sec_cache = None
            return read_ipc_secret(p)

    def _close_conn_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
            self._conn_endpoint = None
            self._last_response_at = None

    def close(self) -> None:
        with self._lock:
            self._close_conn_locked()

    def call(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        safe_read = method == "GET" or (method == "POST" and path in _READ_POSTS)
        # A budgeted MCP busy retry already consumed the second attempt.
        busy_retry = path == "/api/agent/retrieve" and "remaining_budget_ms" in (payload or {})
        with self._lock:
            for attempt in (1, 2):
                try:
                    result = self._request_locked(method, path, payload)
                except TimeoutError:
                    self._close_conn_locked()
                    result = {"ok": False, "error": "edca_core_timeout"}
                except (ConnectionError, http.client.CannotSendRequest, http.client.BadStatusLine,
                        http.client.IncompleteRead) as exc:
                    # ConnectionError includes Windows WSAECONNABORTED on a
                    # half-closed socket, as well as BrokenPipe/RemoteDisconnected.
                    reused = self._last_response_at is not None
                    self._close_conn_locked()
                    if safe_read and reused and not busy_retry and attempt == 1:
                        continue
                    result = {"ok": False, "error": "edca_ipc_unreachable",
                              "type": type(exc).__name__, "retryable": safe_read}
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    self._close_conn_locked()
                    result = {"ok": False, "error": "edca_ipc_unreachable", "type": type(exc).__name__}
                if attempt > 1 and path == "/api/agent/retrieve":
                    result["ipc_attempts"] = attempt
                return result

    def _request_locked(self, method: str, path: str, payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        ep = self._endpoint()
        if ep is None:
            self._close_conn_locked()
            return {"ok": False, "error": "edca_core_not_running"}
        port = ep.get("port")
        if ep.get("host") != "127.0.0.1" or type(port) is not int or not 1 <= port <= 65535:
            self._close_conn_locked()
            return {"ok": False, "error": "invalid_local_endpoint"}

        endpoint = (port, ep.get("pid"), ep.get("started_at"))
        if (self._conn_endpoint != endpoint or self._last_response_at is None
                or time.monotonic() - self._last_response_at >= _MAX_IDLE_SEC):
            self._close_conn_locked()
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "Content-Type": "application/json",
            "X-EDCA-Token": self._secret(),
            "Connection": "keep-alive",
            "X-EDCA-Idle-Aware": "1",
        }
        if self._conn is None:
            self._conn = http.client.HTTPConnection("127.0.0.1", port, timeout=self.timeout_sec)
            self._conn_endpoint = endpoint
        self._conn.request(method, path, data, headers)
        resp = self._conn.getresponse()
        raw = resp.read()
        if (resp.getheader("Connection") or "").lower() == "close" or resp.version < 11:
            self._close_conn_locked()
        else:
            self._last_response_at = time.monotonic()
        obj = json.loads(raw.decode("utf-8"))
        if resp.status >= 300:
            return {"ok": False, "error": obj.get("reason") or obj.get("error") or f"edca_http_{resp.status}"}
        return obj
