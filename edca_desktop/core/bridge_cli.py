"""Unified CLI & PyInstaller-ready entrypoint (`edca-bridge.exe` / `core/bridge_cli.py`).

Safe to invoke by absolute path from any working directory without PYTHONPATH.
"""

from __future__ import annotations

import sys
from pathlib import Path

_APP_ROOT = str(Path(__file__).resolve().parent.parent)
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: edca-bridge <daemon|mcp|hook> [args...]")
        raise SystemExit(1)
    cmd = sys.argv.pop(1)
    if cmd == "daemon":
        from core.daemon import main as m
        m()
    elif cmd == "mcp":
        from core.mcp_server import main as m
        m()
    elif cmd == "hook":
        from core.hook_bridge import main as m
        m()
    else:
        raise SystemExit(f"Unknown subcommand: {cmd}")


if __name__ == "__main__":
    main()
