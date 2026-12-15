"""SHA-256 Sealing & Verification Script for EDCA v0.8 M1.3 (zero-byte & py_compile checked)."""

from __future__ import annotations

import argparse
import hashlib
import json
import py_compile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List


TRACKED_GLOBS = [
    "README.md",
    "AGENT_DEPLOY_RUNBOOK.md",
    "config_m1_3.json",
    "requirements.txt",
    "deploy_agent.py",
    "prompts/*.md",
    "data/*.json",
    "data/*.md",
    "edca_m13/*.py",
    "scores/*.py",
    "recompute/*.py",
    "scripts/*.py",
    "tests/*.py",
    "manifest/*.py",
]


def collect_hashes(m13_root: Path) -> Dict[str, str]:
    hashes: Dict[str, str] = {}
    zeros: List[str] = []
    compile_errs: List[str] = []
    for pat in TRACKED_GLOBS:
        for p in sorted(m13_root.glob(pat)):
            rel = p.relative_to(m13_root).as_posix()
            raw = p.read_bytes()
            if len(raw) == 0:
                zeros.append(rel)
            if p.suffix == ".py":
                try:
                    py_compile.compile(str(p), doraise=True)
                except Exception as exc:
                    compile_errs.append(f"{rel}: {exc}")
            hashes[rel] = hashlib.sha256(raw).hexdigest()
    if zeros:
        raise RuntimeError(f"Zero-byte files detected: {zeros}")
    if compile_errs:
        raise RuntimeError(f"Python syntax compile errors: {compile_errs}")
    return hashes


def seal(m13_root: Path) -> Dict[str, object]:
    hashes = collect_hashes(m13_root)
    tz8 = timezone(timedelta(hours=8))
    manifest = {
        "sealed_at": datetime.now(tz8).isoformat(timespec="seconds"),
        "version": "0.8-M1.3",
        "seal_status": "initial_frozen_pre_hydrogen_run",
        "reader_prompt_sha256": hashes.get("prompts/EDCA-Hydrogen-Reader.md", ""),
        "file_count": len(hashes),
        "zero_byte_files": 0,
        "py_compile_errors": 0,
        "hydrogen_runtime_identity": {
            "status": "to_be_filled_by_deploying_agent",
            "subagent_name": "hydrogen",
            "underlying_model": "unknown_until_runtime",
            "isolation_mode": "serial_single_instance_fresh_context_per_request",
        },
        "sha256": hashes,
    }
    out = m13_root / "manifest" / "seal_manifest_m1_3.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


def verify(m13_root: Path) -> None:
    mpath = m13_root / "manifest" / "seal_manifest_m1_3.json"
    expected = json.loads(mpath.read_text(encoding="utf-8"))["sha256"]
    actual = collect_hashes(m13_root)
    mismatches = [k for k, v in expected.items() if actual.get(k) != v]
    if mismatches:
        raise SystemExit(f"Manifest SHA-256 verification FAILED on: {mismatches}")
    print(f"Manifest SHA-256 verification PASSED ({len(expected)} files exact match, 0 zero-byte, 0 syntax errors).")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    root = Path(__file__).resolve().parent.parent
    if args.verify:
        verify(root)
    else:
        m = seal(root)
        print(f"Sealed {m['file_count']} files -> manifest/seal_manifest_m1_3.json")
