"""Platform-aware separated directories for EDCA Desktop v0.9 (never hardcodes dev drive letters)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class EDCAPaths:
    root_data_dir: Path
    config_dir: Path
    db_dir: Path
    models_dir: Path
    backups_dir: Path
    logs_dir: Path
    main_db_path: Path
    demo_db_path: Path
    lock_file: Path
    runtime_port_file: Path
    secret_file: Path


def resolve_paths(override_data_dir: Optional[str | Path] = None) -> EDCAPaths:
    if override_data_dir is not None:
        base = Path(override_data_dir).expanduser().resolve()
    elif os.environ.get("EDCA_DATA_DIR"):
        base = Path(os.environ["EDCA_DATA_DIR"]).expanduser().resolve()
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        base = Path(local_app) / "EDCA"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "EDCA"
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        base = Path(xdg) / "edca"

    config_dir, db_dir, models_dir, backups_dir, logs_dir = (
        base / "config", base / "data", base / "models", base / "backups", base / "logs"
    )
    for d in (base, config_dir, db_dir, models_dir, backups_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    return EDCAPaths(
        root_data_dir=base, config_dir=config_dir, db_dir=db_dir,
        models_dir=models_dir, backups_dir=backups_dir, logs_dir=logs_dir,
        main_db_path=db_dir / "edca_main.sqlite3", demo_db_path=db_dir / "edca_demo.sqlite3",
        lock_file=base / "edca_core.lock", runtime_port_file=base / "runtime_endpoint.json",
        secret_file=config_dir / "ipc_secret.bin",
    )
