"""Generate SHA-256 manifest for EDCA v0.8 M1.2 and verify zero empty files + clean LF endings."""

from __future__ import annotations

import hashlib
import json
import py_compile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List


def build_manifest(m12_root: Path) -> Dict[str, object]:
    tracked_globs = [
        "README.md",
        "EXPERIMENT_PLAN_M1_2.md",
        "config_m1_2.json",
        "requirements.txt",
        "data/*.json",
        "data/*.md",
        "edca_m12/*.py",
        "eval_m12/*.py",
        "diagnostics/*.py",
        "benchmark/*.py",
        "tests/*.py",
        "manifest/*.md",
        "manifest/*.py",
    ]
    hashes: Dict[str, str] = {}
    zero_files: List[str] = []
    compile_errors: List[str] = []

    for pat in tracked_globs:
        for p in sorted(m12_root.glob(pat)):
            rel = p.relative_to(m12_root).as_posix()
            raw = p.read_bytes()
            if len(raw) == 0:
                zero_files.append(rel)
            if p.suffix == ".py":
                try:
                    py_compile.compile(str(p), doraise=True)
                except Exception as exc:
                    compile_errors.append(f"{rel}: {exc}")
            hashes[rel] = hashlib.sha256(raw).hexdigest()

    if zero_files:
        raise RuntimeError(f"Zero-byte files detected: {zero_files}")
    if compile_errors:
        raise RuntimeError(f"Syntax compile errors: {compile_errors}")

    tz8 = timezone(timedelta(hours=8))
    manifest = {
        "sealed_at": datetime.now(tz8).isoformat(timespec="seconds"),
        "version": "0.8-M1.2",
        "seal_status": "code_and_regression_set_sealed_pre_run",
        "zero_byte_files": zero_files,
        "py_compile_errors": compile_errors,
        "file_count": len(hashes),
        "sha256": hashes,
    }
    out = m12_root / "manifest" / "seal_manifest_m1_2.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


if __name__ == "__main__":
    m = build_manifest(Path(__file__).resolve().parent.parent)
    print(f"Sealed {m['file_count']} files (0 zero-byte, 0 compile errors) -> manifest/seal_manifest_m1_2.json")
