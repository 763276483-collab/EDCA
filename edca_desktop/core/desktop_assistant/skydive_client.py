"""User-scoped Windows Named Pipe & stdio client for edca-skydive-executor.exe.

Manages the isolated Rust execution process:
- Spawns edca-skydive-executor.exe on demand with a per-session random user-scoped pipe name.
- Every request carries session_id, action_id, window_hwnd, frame_id, and expires_at_ms TTL.
- Streams asynchronous HostEvents (F8 push-to-talk, EmergencyStop, UserTakeover, CardAction, BallAction).
- Guarantees clean process termination and resource release on stop/close/disconnect.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .models import anon_id

IS_WINDOWS = sys.platform == "win32"


def find_executor_binary() -> Optional[Path]:
    root = Path(__file__).resolve().parent.parent.parent
    candidates = [
        root / "skydive_executor" / "bin" / "edca-skydive-executor.exe",
        root / "skydive_executor" / "target" / "release" / "edca-skydive-executor.exe",
        root / "skydive_executor" / "target" / "debug" / "edca-skydive-executor.exe",
        root / "edca-skydive-executor.exe",
    ]
    cargo_target = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if cargo_target:
        candidates.insert(1, Path(cargo_target) / "release" / "edca-skydive-executor.exe")
        candidates.insert(2, Path(cargo_target) / "debug" / "edca-skydive-executor.exe")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _now_unix_ms() -> int:
    return int(time.time() * 1000)


class SkydiveExecutorClient:
    """IPC supervisor for the trimmed SayHand Rust executor process."""

    def __init__(
        self,
        *,
        binary_path: Optional[Path] = None,
        sim_mode: bool = False,
        use_named_pipe: bool = True,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._binary_path = Path(binary_path) if binary_path else find_executor_binary()
        self._sim_mode = bool(sim_mode)
        self._use_named_pipe = bool(use_named_pipe and IS_WINDOWS)
        self._on_event = on_event
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        # One outstanding frame per client. Reuse one sleeper for the lifetime
        # of that executor instead of a new Timer for every overlay/voice frame.
        self._watch = threading.Condition(self._lock)
        self._watch_thread: Optional[threading.Thread] = None
        self._deadline = self._wake_at = float("inf")
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._pipe_name: Optional[str] = None
        self._pipe_file: Any = None
        self._event_thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._ready_payload: Dict[str, Any] = {}
        self._running = False
        self._last_error: str = ""
        self._frame_id: int = 0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running and self._proc is not None and self._proc.poll() is None

    @property
    def pipe_name(self) -> Optional[str]:
        return self._pipe_name

    @property
    def binary_available(self) -> bool:
        return self._binary_path is not None and self._binary_path.is_file()

    @property
    def ready_info(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._ready_payload)

    def start(self, timeout_sec: float = 5.0) -> Dict[str, Any]:
        with self._lock:
            if self.running:
                return {"ok": True, "reused": True, **self._ready_payload}
            if not self.binary_available:
                self._last_error = "executor_binary_not_found"
                return {"ok": False, "error": self._last_error}

            self._ready_event.clear()
            self._frame_id = 0
            self._ready_payload = {}
            self._last_error = ""

            cmd = [str(self._binary_path)]
            if self._sim_mode:
                cmd.append("--sim")

            if self._use_named_pipe:
                self._pipe_name = rf"\\.\pipe\edca_skydive_{os.getpid()}_{secrets.token_hex(6)}"
                cmd.extend(["--pipe", self._pipe_name])
            else:
                self._pipe_name = None
                cmd.append("--stdio")

            creationflags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=creationflags,
                )
            except Exception as exc:
                self._last_error = f"spawn_failed:{type(exc).__name__}"
                return {"ok": False, "error": self._last_error}

            # A previous process may have exited just before its event reader
            # observed EOF. Never inherit its deadline or sleeper.
            self._watch_thread = None
            self._deadline = self._wake_at = float("inf")
            self._watch.notify_all()
            self._running = True
            # In --pipe mode, Rust writes HostEvents to stdout; in --stdio mode, HostEvents go to stderr.
            event_stream = self._proc.stdout if self._use_named_pipe else self._proc.stderr
            self._event_thread = threading.Thread(
                target=self._read_events_loop,
                args=(event_stream, self._proc),
                daemon=True,
                name="edca-skydive-events",
            )
            self._event_thread.start()

        # Connect named pipe (retry briefly until Rust CreateNamedPipeW is listening)
        if self._use_named_pipe and self._pipe_name:
            deadline = time.monotonic() + timeout_sec
            connected = False
            while time.monotonic() < deadline:
                if self._proc and self._proc.poll() is not None:
                    break
                try:
                    self._pipe_file = open(self._pipe_name, "r+b", buffering=0)
                    connected = True
                    break
                except OSError:
                    time.sleep(0.025)
            if not connected:
                self.close()
                self._last_error = "named_pipe_connect_timeout"
                return {"ok": False, "error": self._last_error}

        if not self._ready_event.wait(timeout=timeout_sec):
            # Fallback ping verify if Ready event arrived before wait
            ping = self.send_command("init", {"type": "ping"}, ttl_ms=3000)
            if not ping.get("ok"):
                self.close()
                self._last_error = "executor_ready_timeout"
                return {"ok": False, "error": self._last_error}

        if not self.running:
            return {"ok": False, "error": "executor_disconnected"}
        return {"ok": True, "pipe_name": self._pipe_name, "sim_mode": self._sim_mode, **self.ready_info}

    def _read_events_loop(self, stream: Any, proc: subprocess.Popen) -> None:
        if stream is None:
            return
        try:
            for raw_line in iter(stream.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                with self._lock:
                    if proc is not self._proc or not self._running:
                        return
                if ev.get("event") == "ready":
                    with self._lock:
                        self._ready_payload = ev
                    self._ready_event.set()
                if self._on_event is not None:
                    try:
                        self._on_event(ev)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            # Do not let a late EOF from an old executor shut down a replacement.
            with self._lock:
                disconnected = self._proc is proc and self._running
                if disconnected:
                    self._running = False
                    self._ready_event.set()
            if disconnected:
                self.close(_expected=proc)
                if self._on_event is not None:
                    self._on_event({"event": "executor_disconnected"})

    def send_command(
        self,
        session_id: str,
        command: Dict[str, Any],
        *,
        window_hwnd: int = 0,
        frame_id: Optional[int] = None,
        ttl_ms: int = 8000,
        action_id: Optional[str] = None,
        expected_stop_gen: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not self.running:
            return {"ok": False, "error_code": "executor_not_running"}

        aid = action_id or anon_id("act")
        exp = _now_unix_ms() + max(500, int(ttl_ms)) if ttl_ms > 0 else 0
        req = {
            "session_id": str(session_id or ""),
            "action_id": aid,
            "window_hwnd": int(window_hwnd or 0),
            "frame_id": int(self._frame_id if frame_id is None else frame_id),
            "expires_at_ms": exp,
            "command": command,
        }
        if expected_stop_gen is not None:
            req["expected_stop_gen"] = int(expected_stop_gen)
        payload = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")

        proc = self._proc
        stopping = command.get("type") == "stop_all"
        if not self._io_lock.acquire(timeout=0.08 if stopping else max(0.5, ttl_ms / 1000)):
            if stopping and proc is not None:
                self._abort_stuck_process(proc)
            return {"ok": False, "error_code": "ipc_busy"}
        try:
            if proc is None or proc is not self._proc or not self.running:
                return {"ok": False, "error_code": "executor_not_running"}
            if exp and exp <= _now_unix_ms():
                return {"ok": False, "error_code": "expired_request"}
            # TTL alone cannot release a blocking OS pipe read when UIA hangs.
            deadline = 0.5 if stopping else max(2.0, ttl_ms / 1000 + 1.0)
            with self._watch:
                if proc is not self._proc or not self._running:
                    return {"ok": False, "error_code": "executor_not_running"}
                pipe = self._pipe_file
                self._deadline = time.monotonic() + deadline
                if self._watch_thread is None:
                    self._watch_thread = threading.Thread(target=self._watch_io, args=(proc,),
                                                          name="edca-skydive-ipc-watch", daemon=True)
                    try:
                        self._watch_thread.start()
                    except RuntimeError:
                        self._watch_thread = None
                        self._deadline = float("inf")
                        return {"ok": False, "error_code": "ipc_watch_unavailable"}
                elif self._deadline < self._wake_at:
                    # Usually the next deadline is later. Only wake up early
                    # for a shorter one, especially an emergency stop.
                    self._watch.notify_all()
            try:
                if self._use_named_pipe:
                    if pipe is None:
                        return {"ok": False, "error_code": "pipe_not_connected"}
                    pipe.write(payload)
                    pipe.flush()
                    resp_line = self._readline_unbuffered(pipe)
                else:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                    resp_line = proc.stdout.readline()
            except Exception as exc:
                return {"ok": False, "error_code": f"ipc_io_error:{type(exc).__name__}"}
            finally:
                with self._watch:
                    if self._proc is proc:
                        self._deadline = float("inf")
        finally:
            self._io_lock.release()

        if not resp_line:
            return {"ok": False, "error_code": "ipc_disconnected"}
        try:
            resp = json.loads(resp_line.decode("utf-8", errors="replace"))
        except Exception:
            return {"ok": False, "error_code": "ipc_invalid_json"}
        if isinstance(resp, dict) and resp.get("action_id") not in (aid, ""):
            return {"ok": False, "error_code": "ipc_mismatched_response"}
        with self._lock:
            if proc is not self._proc:
                return {"ok": False, "error_code": "executor_disconnected"}
            if isinstance(resp, dict) and isinstance(resp.get("frame_id"), int):
                self._frame_id = max(self._frame_id, int(resp["frame_id"]))
        return resp if isinstance(resp, dict) else {"ok": False, "error_code": "ipc_bad_response"}

    @staticmethod
    def _readline_unbuffered(f: Any) -> bytes:
        # The byte-mode pipe has exactly one response outstanding under _io_lock.
        chunks: List[bytes] = []
        while True:
            b = f.read(65536)
            if not b:
                break
            chunks.append(b)
            if b.endswith(b"\n"):
                break
        return b"".join(chunks)

    def _watch_io(self, proc: subprocess.Popen) -> None:
        # Check and expire under the same lock as completion and rearming.
        # A cancelled timeout can never abort a later request or a replacement.
        with self._watch:
            while self._proc is proc and self._running:
                self._wake_at = self._deadline
                if self._wake_at == float("inf"):
                    self._watch.wait()
                    continue
                remaining = self._wake_at - time.monotonic()
                if remaining > 0:
                    self._watch.wait(min(remaining, threading.TIMEOUT_MAX))
                else:
                    self._deadline = float("inf")
                    self._abort_stuck_process(proc)

    def _abort_stuck_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if self._proc is proc and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def close(self, *, _expected: Optional[subprocess.Popen] = None) -> None:
        proc = None
        pipe_file = None
        with self._lock:
            if _expected is not None and self._proc is not _expected:
                return
            was_running = self._running
            self._running = False
            proc = self._proc
            self._proc = None
            self._deadline = self._wake_at = float("inf")
            self._watch_thread = None
            self._watch.notify_all()
            pipe_file = self._pipe_file
            self._pipe_file = None
            self._pipe_name = None

        if was_running and proc is not None and proc.poll() is None:
            try:
                # Best-effort graceful shutdown envelope
                msg = (json.dumps({
                    "session_id": "",
                    "action_id": anon_id("bye"),
                    "window_hwnd": 0,
                    "frame_id": 0,
                    "expires_at_ms": 0,
                    "command": {"type": "shutdown"},
                }) + "\n").encode("utf-8")
                if pipe_file is not None:
                    pipe_file.write(msg)
                    pipe_file.flush()
                elif proc.stdin is not None:
                    proc.stdin.write(msg)
                    proc.stdin.flush()
            except Exception:
                pass

        if pipe_file is not None:
            try:
                pipe_file.close()
            except Exception:
                pass

        if proc is not None:
            try:
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            # Waiting first avoids closing a BufferedReader locked by the event thread.
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
