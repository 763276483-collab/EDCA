"""Command-line entry point for EDCA v0.8 (ingest / correct / delete / query / trace / export / replay)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from edca.config import EDCAConfig
from edca.engine import EDCAEngine


def main() -> None:
    parser = argparse.ArgumentParser(description="EDCA v0.8 Local Long-Term Memory CLI")
    parser.add_argument("--db", default="edca_local.db", help="SQLite DB path (default: edca_local.db)")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest", help="Ingest a turn")
    p_ing.add_argument("--owner", default="u1")
    p_ing.add_argument("--space", default="lab")
    p_ing.add_argument("--session", default="s1")
    p_ing.add_argument("--actor", default="user")
    p_ing.add_argument("--time", required=True, help="ISO 8601 timestamp with timezone")
    p_ing.add_argument("--text", required=True)
    p_ing.add_argument("--ext-key", default=None)

    p_cor = sub.add_parser("correct", help="Record a versioned correction")
    p_cor.add_argument("--owner", default="u1")
    p_cor.add_argument("--space", default="lab")
    p_cor.add_argument("--session", default="s_corr")
    p_cor.add_argument("--time", required=True)
    p_cor.add_argument("--text", required=True)

    p_del = sub.add_parser("delete", help="Cascade delete a turn and all derived artifacts")
    p_del.add_argument("--owner", default="u1")
    p_del.add_argument("--time", required=True)
    p_del.add_argument("--turn-id", default=None)
    p_del.add_argument("--ext-key", default=None)

    p_q = sub.add_parser("query", help="Run read_memory decision pipeline")
    p_q.add_argument("--owner", default="u1")
    p_q.add_argument("--space", default="lab")
    p_q.add_argument("--session", default="s1")
    p_q.add_argument("--time", default="2026-06-01T23:59:59+08:00")
    p_q.add_argument("--as-of", default=None)
    p_q.add_argument("--history", nargs="*", default=[])
    p_q.add_argument("--text", required=True)
    p_q.add_argument("--budget", type=int, default=None)

    p_exp = sub.add_parser("export", help="Export scoped memory store")
    p_exp.add_argument("--owner", default="u1")
    p_exp.add_argument("--space", default="lab")
    p_exp.add_argument("--as-of", default=None)

    sub.add_parser("replay", help="Run full 28-query offline replay & ablation suite")

    args = parser.parse_args()
    cfg_path = Path(args.config)
    cfg = EDCAConfig.from_json_file(cfg_path) if cfg_path.exists() else EDCAConfig()

    if args.cmd == "replay":
        from eval.run_eval import run_all_evaluations
        summary = run_all_evaluations(Path(__file__).resolve().parent)
        print(json.dumps(summary["conditions"]["C_lexical_rules_verify_B256"]["overall"], ensure_ascii=False, indent=2))
        return

    eng = EDCAEngine(db_path=args.db, config=cfg)
    try:
        if args.cmd == "ingest":
            res = eng.ingest(args.owner, args.space, args.session, args.actor, args.text, args.time, ext_key=args.ext_key)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.cmd == "correct":
            res = eng.correct(args.owner, args.space, args.session, args.text, args.time)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.cmd == "delete":
            res = eng.delete(args.owner, args.time, turn_id=args.turn_id, ext_key=args.ext_key)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.cmd == "query":
            dec = eng.read_memory(args.text, args.owner, [args.space], args.session, args.history, args.time, args.as_of, args.budget)
            print(json.dumps(dec.to_trace_dict(), ensure_ascii=False, indent=2))
        elif args.cmd == "export":
            print(json.dumps(eng.export(args.owner, [args.space], as_of=args.as_of), ensure_ascii=False, indent=2))
    finally:
        eng.close()


if __name__ == "__main__":
    main()
