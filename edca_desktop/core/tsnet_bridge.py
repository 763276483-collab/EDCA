"""Python bridge for the standalone EDCA Windows tsnet helper (Phase 1 prototype).

Security boundaries:
- Never exposes or forwards EDCA's real daemon (127.0.0.1:47821).
- Never passes auth keys via source code or logs.
- Communicates with edca-tsnet.exe strictly over loopback (127.0.0.1) with a per-run random token.
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional


DEFAULT_IPC_PORT = 47831
DEFAULT_PROTO_PORT = 47841
_PID_FILENAME = ".edca-link.pid"


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    _kernel32.OpenProcess.restype = ctypes.c_void_p
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
    _kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _kernel32.TerminateProcess.restype = ctypes.c_int
    _kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    _kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    _kernel32.SetInformationJobObject.restype = ctypes.c_int
    _kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _kernel32.AssignProcessToJobObject.restype = ctypes.c_int


def _close_win_handle(handle: Optional[int]) -> None:
    if os.name == "nt" and handle:
        try:
            _kernel32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            pass


def _assign_windows_kill_on_close_job(proc: subprocess.Popen[str]) -> Optional[int]:
    if os.name != "nt":
        return None
    job = None
    try:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            _close_win_handle(job)
            return None
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle or not _kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(proc_handle)):
            _close_win_handle(job)
            return None
        return int(job)
    except Exception:
        _close_win_handle(job)
        return None


def _cleanup_stale_pid_file(pid_file: Path, binary_path: Path) -> None:
    if not pid_file.is_file():
        return
    try:
        raw = pid_file.read_text(encoding="utf-8").strip()
        pid = int(raw)
    except (OSError, ValueError):
        pid_file.unlink(missing_ok=True)
        return

    if os.name == "nt" and pid > 0 and pid != os.getpid():
        access = _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE | _SYNCHRONIZE
        handle = _kernel32.OpenProcess(access, 0, pid)
        if handle:
            try:
                size = ctypes.c_uint32(1024)
                buf = ctypes.create_unicode_buffer(size.value)
                if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    if Path(buf.value).name.lower() == binary_path.name.lower():
                        _kernel32.TerminateProcess(handle, 1)
                        _kernel32.WaitForSingleObject(handle, 3000)
            except Exception:
                pass
            finally:
                _close_win_handle(handle)
    pid_file.unlink(missing_ok=True)


@dataclass
class TsnetHelperConfig:
    binary_path: Path
    state_dir: Path
    hostname: str = "edca-desktop-proto"
    control_url: str = ""
    ipc_port: int = DEFAULT_IPC_PORT
    proto_port: int = DEFAULT_PROTO_PORT
    mock_mode: bool = False
    ipc_token: str = ""
    link_port: int = 0
    link_key: str = ""


class TsnetHelperClient:
    """Lifecycle and IPC client for the standalone Go edca-tsnet helper."""

    def __init__(self, config: TsnetHelperConfig) -> None:
        self.config = config
        if not self.config.ipc_token:
            self.config.ipc_token = secrets.token_urlsafe(32)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._job_handle: Optional[int] = None
        self._pid_file: Optional[Path] = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.config.ipc_port}"

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def launch(self, wait_timeout: float = 10.0) -> Dict[str, Any]:
        if not self.config.binary_path.exists():
            raise FileNotFoundError(f"tsnet helper binary not found: {self.config.binary_path}")
        if self.is_running():
            return self.status()

        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        pid_file = self.config.state_dir / _PID_FILENAME
        _cleanup_stale_pid_file(pid_file, self.config.binary_path)

        if self.config.ipc_port <= 0:
            self.config.ipc_port = _pick_free_loopback_port()

        cmd = [
            str(self.config.binary_path),
            "--state-dir", str(self.config.state_dir),
            "--hostname", self.config.hostname,
            "--ipc-port", str(self.config.ipc_port),
            "--proto-port", str(self.config.proto_port),
            "--parent-pid", str(os.getpid()),
        ]
        if self.config.control_url:
            cmd.extend(["--control-url", self.config.control_url])
        if self.config.mock_mode:
            cmd.append("--mock-mode")

        env = os.environ.copy()
        for key in ("TS_AUTHKEY", "TS_AUTH_KEY", "TSNET_FORCE_LOGIN"):
            env.pop(key, None)
        env["EDCA_LINK_PORT"] = str(self.config.link_port)
        env["EDCA_LINK_KEY"] = self.config.link_key
        env["EDCA_TSNET_IPC_TOKEN"] = self.config.ipc_token

        creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0
        self._proc = subprocess.Popen(
            cmd,
            env=env,
            # Persistent helpers must not block on an unread pipe or log login URLs.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
        self._job_handle = _assign_windows_kill_on_close_job(self._proc)
        self._pid_file = pid_file
        try:
            pid_file.write_text(str(self._proc.pid), encoding="utf-8")
        except OSError:
            pass

        deadline = time.time() + wait_timeout
        last_err: Optional[Exception] = None
        while time.time() < deadline:
            if not self.is_running():
                code = self._proc.returncode if self._proc else None
                self._clear_runtime_guards()
                raise RuntimeError(f"tsnet helper exited prematurely (exit code {code})")
            try:
                return self.status()
            except Exception as exc:
                last_err = exc
                time.sleep(0.15)
        if self._proc and self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait(timeout=3.0)
        self._clear_runtime_guards()
        raise TimeoutError(f"Timed out waiting for tsnet helper IPC: {last_err}")

    def _clear_runtime_guards(self) -> None:
        proc_pid = self._proc.pid if self._proc else None
        if self._pid_file is not None:
            try:
                if proc_pid is None or not self._pid_file.is_file() or self._pid_file.read_text(encoding="utf-8").strip() == str(proc_pid):
                    self._pid_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._pid_file = None
        if self._job_handle is not None:
            _close_win_handle(self._job_handle)
            self._job_handle = None

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "X-EDCA-Tsnet-Token": self.config.ipc_token,
            "Content-Type": "application/json",
        }
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"tsnet IPC HTTP {exc.code}: {raw}") from exc

    def status(self) -> Dict[str, Any]:
        return self._request("GET", "/v1/status")

    def start_engine(self) -> Dict[str, Any]:
        # A local helper may finish booting while Windows resets its first
        # connection. Check its state before retrying the idempotent start.
        try:
            return self._request("POST", "/v1/start", {})
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            time.sleep(0.15)
            state = self.status()
            if state.get("state") in ("running", "starting", "needs_login"):
                return state
            return self._request("POST", "/v1/start", {})

    def stop_engine(self) -> Dict[str, Any]:
        try:
            return self._request("POST", "/v1/stop", {})
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            time.sleep(0.15)
            state = self.status()
            if state.get("state") in ("stopped", "stopping"):
                return state
            return self._request("POST", "/v1/stop", {})

    def peers(self) -> Dict[str, Any]:
        return self._request("GET", "/v1/peers")

    def ping_peer(self, target_url: str, message: str = "ping from edca-desktop") -> Dict[str, Any]:
        return self._request("POST", "/v1/ping-peer", {"target_url": target_url, "message": message})

    def call_peer(
        self,
        target_host: str,
        target_port: int,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 35.0,
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/v1/call-peer",
            {
                "target_host": target_host,
                "target_port": int(target_port or DEFAULT_PROTO_PORT),
                "method": method,
                "path": path,
                "body": body or {},
            },
            timeout=timeout,
        )

    def shutdown(self) -> None:
        if self.is_running():
            try:
                self._request("POST", "/v1/shutdown", {}, timeout=3.0)
            except Exception:
                pass
            if self._proc:
                try:
                    self._proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=3.0)
        self._clear_runtime_guards()
        self._proc = None
