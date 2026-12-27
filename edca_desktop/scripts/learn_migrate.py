"""Schema migration & rollback CLI for EDCA Experience Learning isolated SQLite ledger.

Usage:
    python scripts/learn_migrate.py --data-dir D:\\EDCA_Desktop_Data --status
    python scripts/learn_migrate.py --data-dir D:\\EDCA_Desktop_Data --up
    python scripts/learn_migrate.py --data-dir D:\\EDCA_Desktop_Data --down
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_APP_ROOT = Path(__file__).resolve().parent.parent
if str(_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(_APP_ROOT))

from learn.ledger import LearnLedger, SCHEMA_VERSION


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Migrate or rollback EDCA Experience Learning SQLite ledger.")
    parser.add_argument("--data-dir", required=True, help="EDCA data directory (uses <data-dir>/learn/edca_learn.sqlite3)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--up", action="store_true", help="Apply schema migrations up to latest version")
    group.add_argument("--down", action="store_true", help="Rollback v1 experience learning tables")
    group.add_argument("--status", action="store_true", help="Inspect current schema version & table counts")
    args = parser.parse_args(argv)

    db_path = Path(args.data_dir) / "learn" / "edca_learn.sqlite3"
    ledger = LearnLedger(db_path)
    try:
        if args.up:
            v = ledger.migrate_up()
            print(json.dumps({"ok": True, "action": "up", "version": v, "db_path": str(db_path)}, ensure_ascii=False))
            return 0
        if args.down:
            v = ledger.migrate_down()
            print(json.dumps({"ok": True, "action": "down", "version": v, "db_path": str(db_path)}, ensure_ascii=False))
            return 0
        rows = ledger.conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version DESC").fetchall()
        tables = [
            r[0]
            for r in ledger.conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        ]
        print(
            json.dumps(
                {
                    "ok": True,
                    "action": "status",
                    "target_version": SCHEMA_VERSION,
                    "applied": [dict(r) for r in rows],
                    "tables": tables,
                    "db_path": str(db_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        ledger.close()


if __name__ == "__main__":
    raise SystemExit(main())
