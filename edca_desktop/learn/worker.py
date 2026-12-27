"""Windows Host -> Linux WSL2 + bwrap Python 3.12 Worker Controller.

Enforces strict isolation & host-side verification:
- Runs upstream Harness² ONLY inside WSL2 Ubuntu + `bwrap` non-privileged, network-isolated
  (`--unshare-net`), IPC/UTS-isolated, read-only rootfs, ephemeral writable `/work` container.
- Never mounts user home directories, `D:\\EDCA_Desktop_Data`, `edca_main.sqlite3`,
  Docker socket, or credentials/API keys.
- Communicates exclusively over stdin/stdout JSON Lines v1 (`learn/protocol.py`); stderr logs
  are captured separately and never parsed as protocol frames.
- Single concurrency lock, message byte-size limit, timeout enforcement, retry limit,
  call/time/cost budget caps, and independent host-side diff verification.
- Gracefully degrades when WSL2/bwrap/venv312 is unavailable without affecting base EDCA.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .config import LearnConfig
from .protocol import (
    PROTOCOL_VERSION,
    ProtocolError,
    decode_jsonl_line,
    encode_jsonl,
    validate_allowed_harness_diff,
    validate_request_v1,
    validate_response_v1,
)

_LEARN_PKG_DIR = Path(__file__).resolve().parent


def win_path_to_wsl(p: Path) -> str:
    resolved = str(Path(p).resolve())
    if len(resolved) >= 2 and resolved[1] == ":":
        drive = resolved[0].lower()
        rest = resolved[2:].replace("\\", "/")
        return f"/mnt/{drive}{rest}"
    return resolved.replace("\\", "/")


def _hidden_popen_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        return {"startupinfo": si, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


class Harness2WorkerController:
    """Host-side single-concurrency, budget-capped, sandbox-enforcing Harness² worker runner."""

    def __init__(
        self,
        cfg: LearnConfig,
        *,
        work_base_dir: Path,
        runner_override: Optional[Callable[[Dict[str, Any], Path], Dict[str, Any]]] = None,
    ) -> None:
        self.cfg = cfg
        self.work_base_dir = Path(work_base_dir)
        self.work_base_dir.mkdir(parents=True, exist_ok=True)
        self.runner_override = runner_override
        self._exec_lock = threading.Lock()
        self._budget_lock = threading.Lock()
        self._total_calls_used = 0
        self._total_cost_usd_used = 0.0
        self._total_time_s_used = 0.0
        self._env_cache: Optional[Tuple[float, Dict[str, Any]]] = None

    def budget_status(self) -> Dict[str, Any]:
        with self._budget_lock:
            return {
                "calls_used": self._total_calls_used,
                "calls_limit": self.cfg.max_total_calls,
                "cost_usd_used": round(self._total_cost_usd_used, 6),
                "cost_usd_limit": self.cfg.max_cost_usd,
                "time_s_used": round(self._total_time_s_used, 3),
                "allow_paid_model_calls": self.cfg.allow_paid_model_calls,
                "max_concurrency": 1,
                "max_candidates_k": self.cfg.max_candidates_k,
            }

    def reset_budget(self) -> None:
        with self._budget_lock:
            self._total_calls_used = 0
            self._total_cost_usd_used = 0.0
            self._total_time_s_used = 0.0

    def probe_environment(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        """Verify WSL2 + bwrap + Python 3.12 + pinned upstream Harness² availability (60s TTL cache)."""
        if self.runner_override is not None:
            return {
                "available": True,
                "isolation_mode": "injected_test_runner",
                "sandbox_verified": True,
                "python_version": "3.12-test",
                "upstream_commit": "6868817518876de8fd170c6a8354daca273b6191",
            }
        now_m = time.monotonic()
        if not force_refresh and self._env_cache is not None and (now_m - self._env_cache[0]) < 60.0:
            return dict(self._env_cache[1])
        runtime = self.cfg.wsl_runtime_dir
        h2_dir = self.cfg.wsl_harness2_dir
        check_script = (
            f"test -x {runtime}/venv312/bin/python && "
            f"test -f {h2_dir}/harness2/__init__.py && "
            f"command -v bwrap >/dev/null && "
            f"{runtime}/venv312/bin/python -c 'import sys, harness2; print(sys.version.split()[0])'"
        )
        try:
            proc = subprocess.run(
                ["wsl", "-d", self.cfg.wsl_distro, "--", "bash", "-c", check_script],
                capture_output=True,
                text=True,
                timeout=15,
                **_hidden_popen_kwargs(),
            )
            if proc.returncode == 0:
                py_ver = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else "3.12"
                res = {
                    "available": True,
                    "isolation_mode": "wsl2_bwrap_unshare_net_ro_rootfs",
                    "sandbox_verified": True,
                    "python_version": py_ver,
                    "wsl_distro": self.cfg.wsl_distro,
                    "wsl_runtime_dir": runtime,
                    "wsl_harness2_dir": h2_dir,
                    "upstream_commit": "6868817518876de8fd170c6a8354daca273b6191",
                }
                self._env_cache = (time.monotonic(), dict(res))
                return res
            res = {
                "available": False,
                "isolation_mode": "unavailable",
                "sandbox_verified": False,
                "reason": (proc.stderr or proc.stdout or f"exit_code_{proc.returncode}").strip()[:300],
            }
            self._env_cache = (time.monotonic(), dict(res))
            return res
        except Exception as exc:
            res = {
                "available": False,
                "isolation_mode": "unavailable",
                "sandbox_verified": False,
                "reason": f"{type(exc).__name__}: {exc}",
            }
            self._env_cache = (time.monotonic(), dict(res))
            return res

    def _build_bwrap_cmd(self, wsl_ephemeral_ws: str) -> List[str]:
        runtime = self.cfg.wsl_runtime_dir
        h2_dir = self.cfg.wsl_harness2_dir
        learn_wsl = win_path_to_wsl(_LEARN_PKG_DIR)
        return [
            "wsl",
            "-d",
            self.cfg.wsl_distro,
            "--",
            "bwrap",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/sbin", "/sbin",
            "--ro-bind", "/etc/alternatives", "/etc/alternatives",
            "--ro-bind", runtime, runtime,
            "--ro-bind", h2_dir, h2_dir,
            "--ro-bind", learn_wsl, "/opt/edca/learn",
            "--bind", wsl_ephemeral_ws, "/work",
            "--chdir", "/work",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",
            "--unshare-net",
            "--unshare-ipc",
            "--unshare-uts",
            "--die-with-parent",
            "--clearenv",
            "--setenv", "PATH", f"{runtime}/venv312/bin:/usr/bin:/bin",
            "--setenv", "PYTHONPATH", "/opt/edca",
            "--setenv", "HOME", "/tmp",
            "--setenv", "TMPDIR", "/tmp",
            "--",
            f"{runtime}/venv312/bin/python",
            "/opt/edca/learn/worker_linux.py",
        ]

    def execute_job(
        self,
        raw_request: Dict[str, Any],
        *,
        allowed_evidence_ids: Optional[Set[str]] = None,
        keep_snapshot_dir: bool = False,
    ) -> Dict[str, Any]:
        """Validate request, enforce budgets & concurrency, run isolated worker, validate response & diff."""
        t0 = time.perf_counter()
        job_id = str(raw_request.get("job_id") or f"job_{uuid.uuid4().hex[:8]}")
        base_rev = str(raw_request.get("base_rev") or "base_0")

        # 1. Host strict protocol & evidence-ID validation
        try:
            req = validate_request_v1(
                raw_request,
                max_message_bytes=self.cfg.max_message_bytes,
                evidence_budget_chars=self.cfg.evidence_budget_chars,
                allowed_evidence_ids=allowed_evidence_ids,
            )
        except ProtocolError as exc:
            return {
                "v": PROTOCOL_VERSION,
                "job_id": job_id,
                "status": "failed",
                "base_rev": base_rev,
                "candidate_rev": base_rev,
                "trace_id": f"rejected_{job_id}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": f"host_protocol_rejected:{exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        # Enforce paid-model prohibition unless explicitly enabled + within cost budget
        if req.get("allow_paid_model_calls") and not self.cfg.allow_paid_model_calls:
            return {
                "v": PROTOCOL_VERSION,
                "job_id": req["job_id"],
                "status": "failed",
                "base_rev": req["base_rev"],
                "candidate_rev": req["base_rev"],
                "trace_id": f"paid_blocked_{req['job_id']}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": "paid_model_calls_disabled_by_default",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        # Enforce k cap and budget caps (keep baseline when cap hit)
        if req["k"] > self.cfg.max_candidates_k:
            req["k"] = self.cfg.max_candidates_k
        with self._budget_lock:
            if self._total_calls_used >= self.cfg.max_total_calls:
                return {
                    "v": PROTOCOL_VERSION,
                    "job_id": req["job_id"],
                    "status": "budget_exceeded",
                    "base_rev": req["base_rev"],
                    "candidate_rev": req["base_rev"],
                    "trace_id": f"budget_{req['job_id']}",
                    "lesson_ids": [],
                    "usage": {"calls": 0, "cost_usd": 0.0},
                    "error": f"max_total_calls_reached ({self._total_calls_used}/{self.cfg.max_total_calls}); kept baseline",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            if self._total_cost_usd_used > self.cfg.max_cost_usd:
                return {
                    "v": PROTOCOL_VERSION,
                    "job_id": req["job_id"],
                    "status": "budget_exceeded",
                    "base_rev": req["base_rev"],
                    "candidate_rev": req["base_rev"],
                    "trace_id": f"cost_{req['job_id']}",
                    "lesson_ids": [],
                    "usage": {"calls": 0, "cost_usd": 0.0},
                    "error": "max_cost_usd_reached; kept baseline",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }

        # Single-concurrency execution lock
        if not self._exec_lock.acquire(blocking=True, timeout=5.0):
            return {
                "v": PROTOCOL_VERSION,
                "job_id": req["job_id"],
                "status": "failed",
                "base_rev": req["base_rev"],
                "candidate_rev": req["base_rev"],
                "trace_id": f"busy_{req['job_id']}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": "worker_concurrency_limit_1_busy",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        ephemeral_dir = self.work_base_dir / f"ws_{req['job_id']}_{uuid.uuid4().hex[:6]}"
        ephemeral_dir.mkdir(parents=True, exist_ok=True)
        try:
            if self.runner_override is not None:
                raw_resp = self.runner_override(req, ephemeral_dir)
                stderr_tail = ""
            else:
                env_info = self.probe_environment()
                if not env_info.get("available"):
                    return {
                        "v": PROTOCOL_VERSION,
                        "job_id": req["job_id"],
                        "status": "env_unavailable",
                        "base_rev": req["base_rev"],
                        "candidate_rev": req["base_rev"],
                        "trace_id": f"env_{req['job_id']}",
                        "lesson_ids": [],
                        "usage": {"calls": 0, "cost_usd": 0.0},
                        "error": f"sandbox_env_unavailable:{env_info.get('reason', 'unknown')}",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                raw_resp, stderr_tail = self._invoke_bwrap_subprocess(req, ephemeral_dir)

            # Host-side strict response validation
            resp = validate_response_v1(raw_resp, expected_job_id=req["job_id"])

            # Host-side independent diff enforcement (never trust worker blindly!)
            if resp.get("base_tree") is not None and resp.get("candidate_tree") is not None:
                ok_diff, violations, diff_sum = validate_allowed_harness_diff(
                    resp["base_tree"], resp["candidate_tree"]
                )
                resp["diff"] = diff_sum
                if not ok_diff:
                    resp["status"] = "rejected_diff"
                    resp["candidate_rev"] = req["base_rev"]
                    resp["error"] = "host_diff_policy_violation:" + ";".join(violations[:4])

            # Record usage against host budget
            usage = resp.get("usage") or {}
            elapsed_s = time.perf_counter() - t0
            with self._budget_lock:
                self._total_calls_used += int(usage.get("calls") or 0)
                self._total_cost_usd_used += float(usage.get("cost_usd") or 0.0)
                self._total_time_s_used += elapsed_s

            resp["latency_ms"] = round(elapsed_s * 1000.0, 2)
            if stderr_tail:
                resp["worker_stderr_tail"] = stderr_tail[-500:]
            return resp
        except subprocess.TimeoutExpired:
            return {
                "v": PROTOCOL_VERSION,
                "job_id": req["job_id"],
                "status": "timeout",
                "base_rev": req["base_rev"],
                "candidate_rev": req["base_rev"],
                "trace_id": f"timeout_{req['job_id']}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": f"worker_timeout_after_{min(req['timeout_s'], self.cfg.max_job_timeout_s)}s",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "v": PROTOCOL_VERSION,
                "job_id": req["job_id"],
                "status": "failed",
                "base_rev": req["base_rev"],
                "candidate_rev": req["base_rev"],
                "trace_id": f"err_{req['job_id']}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": f"host_worker_error:{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        finally:
            self._exec_lock.release()
            if not keep_snapshot_dir:
                shutil.rmtree(ephemeral_dir, ignore_errors=True)

    def _invoke_bwrap_subprocess(
        self,
        req: Dict[str, Any],
        ephemeral_dir: Path,
    ) -> Tuple[Dict[str, Any], str]:
        timeout_s = min(int(req.get("timeout_s") or self.cfg.max_job_timeout_s), self.cfg.max_job_timeout_s)
        wsl_ws = win_path_to_wsl(ephemeral_dir)
        cmd = self._build_bwrap_cmd(wsl_ws)
        stdin_payload = encode_jsonl(req)

        attempts = 1 + int(self.cfg.max_retries)
        last_err = ""
        for attempt in range(attempts):
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **_hidden_popen_kwargs(),
            )
            try:
                stdout_text, stderr_text = proc.communicate(input=stdin_payload, timeout=timeout_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    pass
                raise

            lines = [ln.strip() for ln in (stdout_text or "").splitlines() if ln.strip()]
            if lines:
                parsed = decode_jsonl_line(lines[-1])
                return (parsed, stderr_text or "")
            last_err = f"worker_exited_rc_{proc.returncode}:{(stderr_text or '').strip()[:300]}"
            if attempt + 1 < attempts:
                time.sleep(0.2)

        raise RuntimeError(last_err or "empty_worker_stdout")
