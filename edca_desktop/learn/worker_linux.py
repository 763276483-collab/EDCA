"""Isolated Linux Python 3.12 Worker Entrypoint (JSON Lines v1 on stdin/stdout, logs on stderr).

Designed to run strictly inside a non-privileged, network-isolated, read-only rootfs `bwrap`
sandbox under WSL2 Ubuntu with Python 3.12 and pinned upstream `harness2`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sys
import traceback
from pathlib import Path
from typing import Any, Dict

# Ensure EDCA learn package is importable inside sandbox (/opt/edca_learn or sibling parent)
_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))

from learn.protocol import (
    PROTOCOL_VERSION,
    ProtocolError,
    decode_jsonl_line,
    encode_jsonl,
    validate_allowed_harness_diff,
    validate_request_v1,
)


def _log(msg: str) -> None:
    sys.stderr.write(f"[edca-h2-worker] {msg}\n")
    sys.stderr.flush()


def handle_request_obj(req_obj: Dict[str, Any], work_root: Path) -> Dict[str, Any]:
    req = validate_request_v1(req_obj)
    job_id = req["job_id"]
    task_type = req["task_type"]
    base_rev = req["base_rev"]

    if req.get("allow_paid_model_calls"):
        # Worker is strictly offline & air-gapped; live model calls must go through host allowlist proxy
        return {
            "v": PROTOCOL_VERSION,
            "job_id": job_id,
            "status": "failed",
            "base_rev": base_rev,
            "candidate_rev": base_rev,
            "trace_id": f"err_{job_id}",
            "lesson_ids": [],
            "usage": {"calls": 0, "cost_usd": 0.0},
            "error": "worker_is_offline_sandboxed_direct_paid_calls_forbidden",
            "execution_kind": "real_h2_deterministic_adapter",
        }

    if task_type == "upstream_demo":
        from harness2.cli.demo import main as h2_demo_main

        demo_out = work_root / "upstream_demo"
        demo_out.mkdir(parents=True, exist_ok=True)
        with contextlib.redirect_stdout(sys.stderr):
            rc = h2_demo_main(["--output", str(demo_out), "--k", str(req["k"]), "--mode", req["mode"]])
        demo_json = json.loads((demo_out / "demo.json").read_text(encoding="utf-8"))
        trace_id = "demo_" + hashlib.sha256((demo_out / "demo.json").read_bytes()).hexdigest()[:12]
        return {
            "v": PROTOCOL_VERSION,
            "job_id": job_id,
            "status": "demo_only" if rc == 0 else "failed",
            "base_rev": base_rev,
            "candidate_rev": f"demo_k{req['k']}",
            "trace_id": trace_id,
            "lesson_ids": [],
            "usage": {
                "calls": int(demo_json.get("editor_calls", 0)),
                "executions": int(demo_json.get("execution_count", 0)),
                "cost_usd": 0.0,
            },
            "execution_kind": "upstream_demo",
            "upstream_commit": "6868817518876de8fd170c6a8354daca273b6191",
            "error": "" if rc == 0 else "upstream_demo_failed",
        }

    from learn.h2_adapter import run_edca_upstream_harness2

    with contextlib.redirect_stdout(sys.stderr):
        res = run_edca_upstream_harness2(
            work_dir=work_root / job_id,
            task_type=task_type,
            mode=req["mode"],
            k=req["k"],
            seed=req["seed"],
            context_text=req["context"],
            evidence_pack=req.get("evidence_pack", ""),
            fixture_payload=req.get("fixture_payload"),
        )

    # Worker-side defense-in-depth diff check (host ALSO independently re-verifies!)
    ok_diff, violations, diff_sum = validate_allowed_harness_diff(
        res.get("base_tree") or {},
        res.get("candidate_tree") or {},
    )
    status = res["status"]
    err_msg = ""
    if not ok_diff:
        status = "rejected_diff"
        err_msg = "diff_policy_violation:" + ";".join(violations[:4])

    return {
        "v": PROTOCOL_VERSION,
        "job_id": job_id,
        "status": status,
        "base_rev": base_rev,
        "candidate_rev": res["candidate_rev"] if ok_diff else base_rev,
        "trace_id": res["trace_id"],
        "lesson_ids": [],
        "usage": res["usage"],
        "error": err_msg,
        "execution_kind": res["execution_kind"],
        "upstream_commit": res["upstream_commit"],
        "base_tree": res["base_tree"],
        "candidate_tree": res["candidate_tree"],
        "diff": diff_sum,
        "deliverable": res["deliverable"],
        "base_deliverable": res["base_deliverable"],
        "probe_records": res["probe_records"],
        "experience": res["experience"],
        "library_read_trace": res["library_read_trace"],
        "adopted_label": res["adopted_label"],
    }


def main() -> int:
    # Run scratch files on native Linux tmpfs inside the bwrap sandbox for fast I/O & auto-cleanup
    work_root = Path("/tmp/edca_h2_work") if Path("/tmp").is_dir() else (Path("/work") if Path("/work").is_dir() else Path.cwd() / "work")
    work_root.mkdir(parents=True, exist_ok=True)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        job_id = "unknown"
        base_rev = "unknown"
        try:
            obj = decode_jsonl_line(line)
            job_id = str(obj.get("job_id") or "unknown")
            base_rev = str(obj.get("base_rev") or "unknown")
            resp = handle_request_obj(obj, work_root)
        except ProtocolError as exc:
            _log(f"protocol_error: {exc}")
            resp = {
                "v": PROTOCOL_VERSION,
                "job_id": job_id,
                "status": "failed",
                "base_rev": base_rev,
                "candidate_rev": base_rev,
                "trace_id": f"proto_err_{job_id}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": f"protocol_error:{exc}",
            }
        except Exception as exc:
            _log(f"worker_exception: {exc}\n{traceback.format_exc()}")
            resp = {
                "v": PROTOCOL_VERSION,
                "job_id": job_id,
                "status": "failed",
                "base_rev": base_rev,
                "candidate_rev": base_rev,
                "trace_id": f"exc_{job_id}",
                "lesson_ids": [],
                "usage": {"calls": 0, "cost_usd": 0.0},
                "error": f"{type(exc).__name__}: {exc}",
            }
        sys.stdout.write(encode_jsonl(resp))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
