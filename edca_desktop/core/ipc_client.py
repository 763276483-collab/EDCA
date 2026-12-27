"""Lightweight HTTP/1.1 Keep-Alive local IPC client for EDCA Desktop daemon.

Kept intentionally dependency-free (stdlib only, no core.semantic/numpy imports)
so short-lived Hook CLI processes start as fast as possible.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
from typing import Any, Dict, Optional, Tuple

from .auth import read_ipc_secret
from .paths import resolve_paths


class LocalDaemonClient:
    def __init__(self, data_dir: Optional[str] = None, timeout_sec: float = 0.85) -> None:
        self.paths = resolve_paths(data_dir)
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._ep_cache: Optional[Tuple[int, Dict[str, Any]]] = None
        self._sec_cache: Optional[Tuple[int, str]] = None
        self._conn: Optional[http.client.HTTPConnection] = None
        self._conn_port: int = 0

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
            self._conn_port = 0

    def close(self) -> None:
        with self._lock:
            self._close_conn_locked()

    def call(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        ep = self._endpoint()
        if ep is None:
            return {"ok": False, "error": "edca_core_not_running"}
        port = ep.get("port")
        if ep.get("host") != "127.0.0.1" or type(port) is not int or not 1 <= port <= 65535:
            return {"ok": False, "error": "invalid_local_endpoint"}
        try:
            secret = self._secret()
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": "edca_ipc_unreachable", "type": type(exc).__name__}

        headers = {
            "Content-Type": "application/json",
            "X-EDCA-Token": secret,
            "Connection": "keep-alive",
        }
        with self._lock:
            for attempt in range(2):
                reused = False
                if self._conn is None or self._conn_port != port:
                    self._close_conn_locked()
                    self._conn = http.client.HTTPConnection("127.0.0.1", port, timeout=self.timeout_sec)
                    self._conn_port = port
                else:
                    reused = True
                try:
                    self._conn.request(method, path, data, headers)
                    resp = self._conn.getresponse()
                    raw = resp.read()
                    if (resp.getheader("Connection") or "").lower() == "close" or resp.version < 11:
                        self._close_conn_locked()
                    obj = json.loads(raw.decode("utf-8"))
                    if resp.status >= 300:
                        return {"ok": False, "error": obj.get("reason") or obj.get("error") or f"edca_http_{resp.status}"}
                    return obj
                except TimeoutError:
                    self._close_conn_locked()
                    return {"ok": False, "error": "edca_core_timeout"}
                except (http.client.RemoteDisconnected, http.client.CannotSendRequest, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError) as exc:
                    self._close_conn_locked()
                    if reused and attempt == 0:
                        continue
                    return {"ok": False, "error": "edca_ipc_unreachable", "type": type(exc).__name__}
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    self._close_conn_locked()
                    return {"ok": False, "error": "edca_ipc_unreachable", "type": type(exc).__name__}
        return {"ok": False, "error": "edca_ipc_unreachable"}
