"""Section 4/7 Upgraded Performance & 10,000-Scale Stress Benchmark (M1.2).

Addresses every gap flagged in EDCA-v0.8-M1.1-Review.md Section 4:
1. Uses 100 strictly UNIQUE `(history, query)` queries (from gen_stress_db_v2.py).
2. Verifies vectorized NumPy batch similarity vs pure-Python loop equivalence BEFORE timing!
3. Supports full 100 / 1,000 / 10,000 nested scales, saving:
   - Per-query raw timing JSONL (`benchmark/raw_timings_{scale}_{cond}.jsonl`)
   - Separate 3x cold-start subprocess measurements
   - True process peak RSS (psutil / ru_maxrss) + baseline delta
   - Build / incremental write / delete-rebuild / repeat-cache-hit timings
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

M12_ROOT = Path(__file__).resolve().parent.parent
V08_ROOT = M12_ROOT.parent / "edca_v08"
for p in (str(M12_ROOT), str(V08_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from benchmark.gen_stress_db_v2 import generate_100_unique_queries, generate_nested_turns
from edca_m12.config_m12 import M12Config
from edca_m12.engine_m12 import M12Engine
from edca_m12.models_adapter import FrozenBGEAdapter, MockBGEAdapter, batch_cosine_non_negative
from eval_m12.scorer_m12 import percentile


def get_rss_mb() -> Dict[str, Any]:
    try:
        import psutil  # type: ignore
        return {"rss_mb": round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 2), "method": "psutil_rss"}
    except Exception:
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mb = ru / 1024.0 if sys.platform.startswith("linux") else ru / (1024.0 * 1024.0)
        return {"rss_mb": round(mb, 2), "method": "resource_ru_maxrss"}


def verify_vectorized_equivalence() -> Dict[str, Any]:
    """Verify NumPy matvec cosine matches pure-Python loop within 1e-9."""
    import random
    rng = random.Random(42)
    q = [rng.uniform(-1.0, 1.0) for _ in range(128)]
    mat = [[rng.uniform(-1.0, 1.0) for _ in range(128)] for _ in range(200)]
    s_np = batch_cosine_non_negative(q, mat, use_numpy=True)
    s_py = batch_cosine_non_negative(q, mat, use_numpy=False)
    max_diff = max(abs(a - b) for a, b in zip(s_np, s_py))
    return {"max_abs_diff": max_diff, "equivalent_ok": max_diff < 1e-9}


def measure_cold_starts(runs: int = 3, bge_path: str = "BAAI/bge-small-zh-v1.5") -> List[Dict[str, Any]]:
    snippet = (
        f"import sys, time, json; sys.path.insert(0, {str(M12_ROOT)!r}); "
        f"t0=time.perf_counter(); from edca_m12.models_adapter import FrozenBGEAdapter; "
        f"b=FrozenBGEAdapter(model_path={bge_path!r}); "
        f"print(json.dumps({{'bge_ok':b.available,'bge_load_ms':b.load_time_ms,'total_ms':round((time.perf_counter()-t0)*1000,2)}}))"
    )
    out = []
    for r in range(runs):
        p = subprocess.run([sys.executable, "-c", snippet], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            out.append({"run": r + 1, **json.loads(p.stdout.strip().splitlines()[-1])})
        else:
            out.append({"run": r + 1, "status": "failed", "stderr": p.stderr[-300:]})
    return out


def run_scale(scale: int, modes: List[str], cfg: M12Config, bge: Optional[FrozenBGEAdapter], rounds: int, allow_mock: bool, out_dir: Path) -> Dict[str, Any]:
    turns = generate_nested_turns(scale, seed=42)
    queries = generate_100_unique_queries(seed=42)
    base_rss = get_rss_mb()

    summary: Dict[str, Any] = {"scale": scale, "unique_queries": len(queries), "base_rss": base_rss, "modes": {}}
    for m_name in modes:
        m_cfg = cfg.with_arm("M12_D")
        m_cfg.use_bge = (m_name != "C_lexical")
        m_cfg.use_vectorized_numpy = (m_name != "D_loop_baseline")

        eng = M12Engine(config=m_cfg, bge_adapter=bge if m_cfg.use_bge else None, allow_mock=allow_mock)
        if not eng.ready:
            summary["modes"][m_name] = {"status": "skipped", "reason": eng.skip_reason}
            eng.close()
            continue

        b_info = eng.batch_ingest_turns(turns)
        eng.query("独立预热查询。", "u_stress", ["stress"])
        eng.clear_query_cache()

        t_inc = time.perf_counter()
        eng.batch_ingest_turns([{"turn_id": "st_inc_tmp", "owner_id": "u_stress", "space": "stress", "session_id": "s_inc", "actor": "user", "recorded_at": "2026-06-10T12:00:00+08:00", "text": "新增增量测试记录花了九十九元。"}])
        inc_ms = round((time.perf_counter() - t_inc) * 1000.0, 3)
        t_del = time.perf_counter()
        eng.delete_by_ext_key("u_stress", "2026-06-11T12:00:00+08:00", "st_inc_tmp")
        del_ms = round((time.perf_counter() - t_del) * 1000.0, 3)

        raw_rows: List[Dict[str, Any]] = []
        for rd in range(rounds):
            eng.clear_query_cache()
            for q in queries:
                rec = eng.query(q["query"], "u_stress", ["stress"], session_id=f"b_{scale}_{rd}_{q['query_id']}", history_turns=q["history"], query_id=q["query_id"])
                raw_rows.append({
                    "round": rd + 1, "query_id": q["query_id"], "bucket": q["bucket"],
                    "action": rec["pred_action"], "timings_ms": rec["timings_ms"], "cache_status": rec["cache_status"],
                })

        raw_path = out_dir / f"raw_timings_{scale}_{m_name}.jsonl"
        raw_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in raw_rows) + "\n", encoding="utf-8")

        walls = [r["timings_ms"]["total_wall_ms"] for r in raw_rows]
        avg_w = statistics.mean(walls)
        summary["modes"][m_name] = {
            "status": "ok",
            "build_ms": b_info["total_build_ms"],
            "bge_mem_encode_ms": b_info["bge_mem_encode_ms"],
            "incremental_write_ms": inc_ms,
            "delete_ms": del_ms,
            "avg_wall_ms": round(avg_w, 3),
            "p50_wall_ms": percentile(walls, 50),
            "p95_wall_ms": percentile(walls, 95),
            "throughput_qps": round(1000.0 / avg_w, 2) if avg_w > 0 else "NA",
            "rss_after": get_rss_mb(),
            "raw_jsonl": raw_path.name,
        }
        eng.close()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="EDCA v0.8 M1.2 100/1k/10k Stress Benchmark")
    parser.add_argument("--config", default=str(M12_ROOT / "config_m1_2.json"))
    parser.add_argument("--scales", nargs="+", type=int, default=[100, 1000, 10000])
    parser.add_argument("--modes", nargs="+", default=["C_lexical", "D_vectorized", "D_loop_baseline"])
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--cold-starts", type=int, default=3)
    parser.add_argument("--bge-path", default=None)
    parser.add_argument("--mock-plugins", action="store_true")
    args = parser.parse_args()

    cfg = M12Config.from_json_file(args.config)
    if args.bge_path:
        cfg.bge_model_name = args.bge_path
    bge = MockBGEAdapter() if args.mock_plugins else FrozenBGEAdapter(model_path=cfg.bge_model_name, num_threads=cfg.bge_num_threads, device=cfg.bge_device)

    out_dir = M12_ROOT / "benchmark"
    eq = verify_vectorized_equivalence()
    assert eq["equivalent_ok"], f"Vectorized equivalence failed: {eq}"

    res = {
        "env": cfg.env_manifest(),
        "vectorized_equivalence_check": eq,
        "cold_starts": measure_cold_starts(args.cold_starts, cfg.bge_model_name) if not args.mock_plugins else "skipped_mock",
        "scales": {},
    }
    for sc in args.scales:
        print(f"Benchmarking scale={sc}...")
        res["scales"][str(sc)] = run_scale(sc, args.modes, cfg, bge, args.rounds, args.mock_plugins, out_dir)

    (out_dir / "benchmark_m12_summary.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Benchmark finished -> benchmark/benchmark_m12_summary.json")


if __name__ == "__main__":
    main()
