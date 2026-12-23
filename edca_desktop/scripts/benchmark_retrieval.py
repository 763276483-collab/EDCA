"""Reproducible EDCA Desktop v0.9 retrieval performance benchmark.

Runs strictly against isolated temporary databases (and an optional read-only
snapshot copy of the production database). NEVER writes to D:\\EDCA_Desktop_Data.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

import numpy as np

from core.daemon import EDCACoreApp, run_daemon_server
from core.db import DesktopDB, now_iso
from core.mcp_server import LocalDaemonClient, handle_jsonrpc_message
from core.retrieval_service import RetrievalAndMemoryService, SharedBGEHolder

_RELEASE_ROOT = APP_ROOT.parent
for _sub in ("edca_v08_m1_3", "edca_v08_m1_2", "edca_v08"):
    _p = _RELEASE_ROOT / _sub
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from edca.tokenizer import tokenize_terms
from edca_m12.models_adapter import FrozenBGEAdapter, batch_cosine_non_negative


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_rss_mb() -> float:
    if os.name == "nt":
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = k32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / (1024 * 1024), 3)
    return 0.0


def percentile(sorted_vals: Sequence[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def summarize(samples_ms: List[float], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    s = sorted(samples_ms)
    out: Dict[str, Any] = {
        "n": len(s),
        "p50_ms": round(percentile(s, 50), 3),
        "p95_ms": round(percentile(s, 95), 3),
        "p99_ms": round(percentile(s, 99), 3),
        "min_ms": round(s[0], 3) if s else 0.0,
        "max_ms": round(s[-1], 3) if s else 0.0,
        "mean_ms": round(statistics.mean(s), 3) if s else 0.0,
    }
    if extra:
        out.update(extra)
    return out


class SQLCounter:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.count = 0

    def _cb(self, _sql: str) -> None:
        self.count += 1

    def __enter__(self) -> "SQLCounter":
        self.count = 0
        self.conn.set_trace_callback(self._cb)
        return self

    def __exit__(self, *_args: Any) -> None:
        self.conn.set_trace_callback(None)


def measure(
    fn: Callable[[int], Any],
    warmup: int = 5,
    iters: int = 30,
    sql_conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    for i in range(warmup):
        fn(i)
    samples: List[float] = []
    sql_counts: List[int] = []
    rss_before = get_rss_mb()
    cpu_before = time.process_time()
    wall_before = time.perf_counter()
    for i in range(iters):
        if sql_conn is not None:
            with SQLCounter(sql_conn) as sc:
                t0 = time.perf_counter()
                fn(i)
                dt = (time.perf_counter() - t0) * 1000.0
            sql_counts.append(sc.count)
        else:
            t0 = time.perf_counter()
            fn(i)
            dt = (time.perf_counter() - t0) * 1000.0
        samples.append(dt)
        if i in (0, 9, 19, 29) and dt > 100:
            print(f"      iter {i+1}/{iters}: {dt:.1f}ms", flush=True)
    wall_s = max(time.perf_counter() - wall_before, 1e-6)
    cpu_s = time.process_time() - cpu_before
    rss_after = get_rss_mb()
    extra: Dict[str, Any] = {
        "cpu_ms_total": round(cpu_s * 1000.0, 2),
        "cpu_pct_1core": round((cpu_s / wall_s) * 100.0, 1),
        "rss_delta_mb": round(rss_after - rss_before, 3),
        "rss_after_mb": rss_after,
    }
    if sql_counts:
        extra["sql_count_avg"] = round(statistics.mean(sql_counts), 2)
        extra["sql_count_max"] = max(sql_counts)
    return summarize(samples, extra)


SAMPLE_TOPICS = [
    ("页声阅读器", "项目决策", "咱们把阅读器项目叫作页声，第一版先做好横屏双页排版与翻页手感。", ["页声", "横屏双页", "阅读器"], ["页声阅读器"]),
    ("EDCA记忆系统", "项目约定", "EDCA本地记忆统一保存在 D 盘目录，禁止上传任何个人记忆或数据库到外网。", ["EDCA", "本地隐私", "SQLite"], ["EDCA"]),
    ("手冲咖啡", "长期偏好", "周六用中浅烘埃塞豆手冲咖啡，水温拉到九十三度才压住酸涩。", ["手冲咖啡", "埃塞豆", "九十三度"], ["埃塞豆"]),
    ("数据库选型", "项目经验", "SQLite WAL 模式下并发写入需要合理管理事务边界，避免长事务阻塞读连接，踩坑后改用短事务。", ["SQLite", "WAL", "并发写入", "踩坑"], ["SQLite"]),
    ("前端构建", "项目决策", "我们决定把前端构建工具切换为 pnpm，并且不再使用 yarn。", ["pnpm", "前端构建", "yarn"], ["pnpm"]),
    ("模型推理", "项目经验", "BGE-small-zh-v1.5 在 CPU 上编码单条短查询约 10ms，瓶颈在反复反序列化 vector_json。", ["BGE", "CPU推理", "vector_json"], ["BGE-small-zh-v1.5"]),
    ("出行记录", "重要经历", "五月六日在码头餐厅和小许吃金枪鱼，实付八十元，停车场在地下二层。", ["码头餐厅", "金枪鱼", "八十元"], ["小许", "码头餐厅"]),
    ("健身计划", "学习目标", "每周二四六晚上做核心训练和慢跑五公里，膝盖不舒服时改为椭圆机。", ["核心训练", "慢跑", "椭圆机"], ["椭圆机"]),
    ("书单笔记", "其他事实", "最近在读《设计数据密集型应用》，重点看了复制、分区和事务隔离章节。", ["DDIA", "分布式系统", "事务隔离"], ["设计数据密集型应用"]),
    ("键鼠配置", "长期偏好", "写代码喜欢茶轴机械键盘，显示器缩放固定为 125%，编辑器用深色主题。", ["茶轴", "显示器缩放", "深色主题"], ["机械键盘"]),
]

BENCH_QUERIES = [
    "页声阅读器第一版先做什么？",
    "手冲咖啡水温多少度？",
    "SQLite WAL 模式有什么踩坑经验？",
    "前端构建工具后来改用什么了？",
    "码头餐厅和小许吃了什么花了多少钱？",
    "BGE 模型推理性能瓶颈在哪里？",
    "我每周健身计划怎么安排的？",
    "最近在读什么数据库书籍？",
    "机械键盘用什么轴体？",
    "EDCA 数据保存在哪里有什么隐私约定？",
    "之前阅读器原本打算先做什么？",
    "项目日志条目 420 耗时多久？",
    "数据库迁移备份怎么处理？",
    "写代码时显示器缩放多少？",
    "为什么不再使用 yarn 了？",
]

GREETING_QUERIES = ["你好", "您好", "早上好", "谢谢", "hi", "晚安"]


def copy_snapshot_to_data_dir(src_db: Path, target_data_dir: Path) -> Path:
    db_dir = target_data_dir / "data"
    db_dir.mkdir(parents=True, exist_ok=True)
    (target_data_dir / "config").mkdir(parents=True, exist_ok=True)
    dst_db = db_dir / "edca_main.sqlite3"
    src = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dst_db))
    src.backup(dst)
    dst.close()
    src.close()
    return dst_db


def create_synthetic_db(target_data_dir: Path, count: int, dim: int = 512, seed: int = 42, model_path: str = "D:\\EDCA_Desktop_Release\\edca_desktop\\models\\bge-small-zh-v1.5") -> Path:
    rng = random.Random(seed)
    np_rng = np.random.default_rng(seed)
    db_dir = target_data_dir / "data"
    db_dir.mkdir(parents=True, exist_ok=True)
    (target_data_dir / "config").mkdir(parents=True, exist_ok=True)
    dst_db = db_dir / "edca_main.sqlite3"
    if dst_db.exists():
        dst_db.unlink()
    db = DesktopDB(dst_db)
    db.create_space("项目二", kind="project", description="隔离测试项目空间", space_id="proj_bench_2")
    ts = now_iso()
    rows = []
    # Pre-generate normalized random vectors in chunks for fast seeding
    vecs = np_rng.standard_normal((count, dim), dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    vecs = vecs / norms

    for i in range(count):
        base_idx = i % len(SAMPLE_TOPICS)
        topic, cat, tpl, kws, ents = SAMPLE_TOPICS[base_idx]
        mid = f"mem_syn_{i:05d}"
        sp = "personal" if (i % 5 != 0) else "proj_bench_2"
        status = "superseded" if (i % 50 == 17) else "active"
        has_vec = (i % 10 != 9)
        if i < len(SAMPLE_TOPICS):
            summary = f"{topic}记录"
            quote = tpl
        else:
            summary = f"项目日志条目 {i} · {topic}"
            quote = f"第 {i} 次记录：{tpl} 补充编号 #{i}，耗时 {10 + (i % 50)} 分钟。"
        day = 1 + (i % 28)
        month = 1 + ((i // 28) % 12)
        rec_at = f"2026-{month:02d}-{day:02d}T10:{i % 60:02d}:00+08:00"
        v_json = json.dumps([round(float(x), 6) for x in vecs[i]]) if has_vec else None
        v_mod = model_path if has_vec else None
        rows.append((
            mid, "local_user", sp, None, "benchmark_seed", "user", "fact", "actual",
            summary, quote, 0, len(quote), json.dumps(kws, ensure_ascii=False),
            rec_at, rec_at, None, None, status, 0, v_json, v_mod, None,
            None, cat, 0.7, 0.85, json.dumps(ents, ensure_ascii=False), "local_auto", None, f"syn_s_{i % 20}",
        ))
    db.conn.executemany(
        """
        INSERT INTO memories (
            memory_id, owner_id, space_id, source_message_id, source_agent, speaker,
            kind, modality, summary, verbatim_quote, span_start, span_end, keywords_json,
            recorded_at, effective_at, valid_to, supersedes_id, status, pinned,
            vector_json, vector_model, deleted_at,
            curation_json, category, importance, confidence, entities_json, curation_status, turn_key, session_id
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    db.conn.commit()
    db.upsert_connection(
        "conn_bench", "gemini_cli", "Bench Gemini", "1.0", "connected", True,
        ["personal", "proj_bench_2"],
    )
    db.close()
    return dst_db


def load_real_bge(model_dir: str) -> SharedBGEHolder:
    holder = SharedBGEHolder()
    if model_dir and Path(model_dir).exists():
        ad = FrozenBGEAdapter(model_path=str(Path(model_dir).resolve()), device="cpu", local_files_only=True)
        if ad.available:
            holder.adapter = ad
            holder.model_dir = str(Path(model_dir).resolve())
            holder.status = "ready"
            holder.error = None
    return holder


def bench_scale(
    label: str,
    data_dir: Path,
    bge_holder: SharedBGEHolder,
    iters: int,
    warmup: int,
    include_e2e: bool = False,
) -> Dict[str, Any]:
    os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
    # Ensure bench connection exists in isolated DB
    db = DesktopDB(data_dir / "data" / "edca_main.sqlite3")
    spaces = [s["space_id"] for s in db.list_spaces() if not s.get("excluded")]
    db.upsert_connection("conn_bench", "gemini_cli", "Bench Gemini", "1.0", "connected", True, spaces)
    mem_count = db.conn.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL").fetchone()[0]
    vec_count = db.conn.execute("SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL AND vector_json IS NOT NULL").fetchone()[0]
    db.close()

    # Check if MemoryIndexManager exists (post-Phase-1)
    has_index_mod = False
    try:
        from core.memory_index import MemoryIndexManager  # type: ignore
        has_index_mod = True
    except ImportError:
        MemoryIndexManager = None  # type: ignore

    app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
    app.bge_holder = bge_holder
    # Stop background scheduler threads during single-threaded microbenchmarks so
    # sqlite3 set_trace_callback never races with the group_chat poller on baseline.
    try:
        app.group_chat.shutdown()
    except Exception:
        pass
    try:
        app.experience.shutdown()
    except Exception:
        pass

    # 1. Pure DB read benchmark
    print("  [step] db_read_full...", flush=True)
    db_read_full = measure(
        lambda _i: [app.main_db.list_memories(space_id=sp, include_superseded=True) for sp in spaces],
        warmup=min(3, warmup),
        iters=min(30, iters),
        sql_conn=app.main_db.conn,
    )
    print(f"    db_read_full P50={db_read_full['p50_ms']}ms SQL={db_read_full.get('sql_count_avg')}", flush=True)
    db_read_light = None
    if hasattr(app.main_db, "list_memories_for_index"):
        db_read_light = measure(
            lambda _i: [app.main_db.list_memories_for_index(space_id=sp, include_superseded=True) for sp in spaces],
            warmup=min(3, warmup),
            iters=iters,
            sql_conn=app.main_db.conn,
        )
        print(f"    db_read_light P50={db_read_light['p50_ms']}ms SQL={db_read_light.get('sql_count_avg')}", flush=True)

    # 2. Vector similarity calculation benchmark (baseline float64 vs pre-normalized float32)
    print("  [step] vec_sim...", flush=True)
    sample_vecs = []
    for sp in spaces:
        for m in app.main_db.list_memories(space_id=sp, include_superseded=True):
            if m.get("_vector"):
                sample_vecs.append(m["_vector"])
    vec_f64 = None
    vec_f32_prenorm = None
    if sample_vecs and bge_holder.status == "ready" and bge_holder.adapter is not None:
        qv = bge_holder.adapter.encode_queries([BENCH_QUERIES[0]])[0][0]
        vec_f64 = measure(
            lambda _i: batch_cosine_non_negative(qv, sample_vecs, use_numpy=True),
            warmup=warmup,
            iters=iters,
        )
        mat = np.asarray(sample_vecs, dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        mat = np.ascontiguousarray(np.where(norms > 1e-12, mat / np.where(norms > 1e-12, norms, 1.0), 0.0), dtype=np.float32)
        q32 = np.asarray(qv, dtype=np.float32)
        q32 = q32 / max(float(np.linalg.norm(q32)), 1e-12)
        vec_f32_prenorm = measure(
            lambda _i: np.maximum(0.0, mat @ q32),
            warmup=warmup,
            iters=iters,
        )
        print(f"    vec_f64 P50={vec_f64['p50_ms']}ms | vec_f32 P50={vec_f32_prenorm['p50_ms']}ms", flush=True)

    # 3. BGE query encoding benchmark (once per run to avoid repeating unnecessarily at synthetic scales)
    bge_encode = None
    if label == "real" and bge_holder.status == "ready" and bge_holder.adapter is not None:
        print("  [step] bge_encode...", flush=True)
        bge_encode = measure(
            lambda i: bge_holder.adapter.encode_queries([BENCH_QUERIES[i % len(BENCH_QUERIES)]]),
            warmup=warmup,
            iters=iters,
        )
        print(f"    bge_encode P50={bge_encode['p50_ms']}ms", flush=True)

    # 4. Pure lexical retrieval (BGE unloaded)
    print("  [step] lexical_retrieval...", flush=True)
    lex_only_bge = SharedBGEHolder()
    svc_lex = RetrievalAndMemoryService(
        app.main_db,
        lex_only_bge,
        app.uie_holder,
        **({"memory_index": getattr(app, "memory_index", None)} if has_index_mod else {}),
    )
    lex_res = measure(
        lambda i: svc_lex.retrieve_k2_pack(
            BENCH_QUERIES[i % len(BENCH_QUERIES)],
            spaces,
            connection_id="conn_bench",
            agent_type="gemini_cli",
            record_delivery=False,
        ),
        warmup=warmup,
        iters=iters,
        sql_conn=app.main_db.conn,
    )
    print(f"    lexical P50={lex_res['p50_ms']}ms SQL={lex_res.get('sql_count_avg')}", flush=True)

    # 5. Index cold build time (if present)
    index_cold_ms = None
    index_stats_after = None
    if has_index_mod and hasattr(app, "memory_index"):
        app.memory_index.invalidate_db(app.main_db)
        if hasattr(app.memory_index, "reset_stats"):
            app.memory_index.reset_stats()
        t_c0 = time.perf_counter()
        for sp in spaces:
            app.memory_index.get_snapshot(app.main_db, sp)
        index_cold_ms = round((time.perf_counter() - t_c0) * 1000.0, 3)

    # 6. Full retrieval service (real BGE hybrid)
    print("  [step] full_hot_retrieval...", flush=True)
    bge_used = 0
    total_calls = 0

    def _run_full(i: int) -> Dict[str, Any]:
        nonlocal bge_used, total_calls
        r = app.service().retrieve_k2_pack(
            BENCH_QUERIES[i % len(BENCH_QUERIES)],
            spaces,
            connection_id="conn_bench",
            agent_type="gemini_cli",
            record_delivery=False,
        )
        total_calls += 1
        if r.get("retrieval_mode") == "hybrid_bge_lexical":
            bge_used += 1
        return r

    # Reset index stats right before measured hot loop (warmup populates index)
    for w in range(warmup):
        app.service().retrieve_k2_pack(
            BENCH_QUERIES[w % len(BENCH_QUERIES)],
            spaces,
            connection_id="conn_bench",
            agent_type="gemini_cli",
            record_delivery=False,
        )
    if has_index_mod and hasattr(app, "memory_index") and hasattr(app.memory_index, "reset_stats"):
        app.memory_index.reset_stats()

    full_hot = measure(
        _run_full,
        warmup=0,
        iters=iters,
        sql_conn=app.main_db.conn,
    )
    full_hot["bge_ratio"] = round(bge_used / max(total_calls, 1), 3)
    if has_index_mod and hasattr(app, "memory_index") and hasattr(app.memory_index, "stats"):
        index_stats_after = app.memory_index.stats()
    print(f"    full_hot P50={full_hot['p50_ms']}ms P95={full_hot['p95_ms']}ms SQL={full_hot.get('sql_count_avg')}", flush=True)

    # 7. Greeting early-exit ("你好" etc., explicit_search=False)
    print("  [step] greeting_trigger_skip...", flush=True)
    greet_res = measure(
        lambda i: app.service().retrieve_k2_pack(
            GREETING_QUERIES[i % len(GREETING_QUERIES)],
            spaces,
            connection_id="conn_bench",
            agent_type="gemini_cli",
            record_delivery=False,
            explicit_search=False,
        ),
        warmup=warmup,
        iters=iters,
        sql_conn=app.main_db.conn,
    )
    print(f"    greeting P50={greet_res['p50_ms']}ms SQL={greet_res.get('sql_count_avg')}", flush=True)

    result: Dict[str, Any] = {
        "scale": label,
        "memories": mem_count,
        "vectors": vec_count,
        "spaces": spaces,
        "db_read_full": db_read_full,
        "db_read_light": db_read_light,
        "vec_f64_raw": vec_f64,
        "vec_f32_prenorm": vec_f32_prenorm,
        "bge_encode_query": bge_encode,
        "lexical_retrieval": lex_res,
        "index_cold_build_ms": index_cold_ms,
        "index_stats": index_stats_after,
        "full_hot_retrieval": full_hot,
        "greeting_trigger_skip": greet_res,
    }
    app.close()

    # 8. Optional E2E HTTP / Hook / MCP / Auto-extract / Concurrent benchmarks (for real scale)
    if include_e2e:
        srv, e2e_app, _port = run_daemon_server("127.0.0.1", 0, str(data_dir))
        e2e_app.bge_holder = bge_holder
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            client = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=5.0)
            print("  [step] http_retrieve...", flush=True)
            result["http_retrieve"] = measure(
                lambda i: client.call("POST", "/api/agent/retrieve", {
                    "connection_id": "conn_bench",
                    "agent_type": "gemini_cli",
                    "spaces": spaces,
                    "query": BENCH_QUERIES[i % len(BENCH_QUERIES)],
                }),
                warmup=warmup,
                iters=iters,
            )
            print(f"    http_retrieve P50={result['http_retrieve']['p50_ms']}ms", flush=True)
            print("  [step] mcp_search...", flush=True)
            result["mcp_search"] = measure(
                lambda i: handle_jsonrpc_message(
                    {
                        "jsonrpc": "2.0",
                        "id": i + 1,
                        "method": "tools/call",
                        "params": {
                            "name": "edca_search_memory",
                            "arguments": {"query": BENCH_QUERIES[i % len(BENCH_QUERIES)]},
                        },
                    },
                    "conn_bench",
                    "gemini_cli",
                    client,
                ),
                warmup=warmup,
                iters=iters,
            )
            print(f"    mcp_search P50={result['mcp_search']['p50_ms']}ms", flush=True)
            # Python Hook cold start (empty/minimal skipped payload)
            print("  [step] python_hook_cold_start...", flush=True)
            bridge_cli = str((APP_ROOT / "core" / "bridge_cli.py").resolve())
            hook_cmd = [
                sys.executable, "-X", "utf8", bridge_cli, "hook",
                "--agent", "antigravity", "--connection-id", "conn_bench",
                "--data-dir", str(data_dir), "--event", "PreInvocation",
                "--inject-mode", "auto",
            ]
            empty_payload = json.dumps({"is_subagent": True}).encode("utf-8")
            result["python_hook_cold_start"] = measure(
                lambda _i: subprocess.run(hook_cmd, input=empty_payload, capture_output=True, timeout=10),
                warmup=2,
                iters=min(30, max(10, iters)),
            )
            print(f"    hook_cold P50={result['python_hook_cold_start']['p50_ms']}ms", flush=True)
            # Python Hook end-to-end (greeting / ordinary prompt)
            def _hook_e2e(i: int) -> None:
                p = json.dumps({
                    "conversationId": "bench_conv",
                    "invocationNum": 1,
                    "lastUserInput": f"你好，测试 {i}",
                }, ensure_ascii=False).encode("utf-8")
                subprocess.run(hook_cmd, input=p, capture_output=True, timeout=10)

            def _hook_e2e_query(i: int) -> None:
                p = json.dumps({
                    "conversationId": "bench_conv_q",
                    "invocationNum": 1,
                    "lastUserInput": BENCH_QUERIES[i % len(BENCH_QUERIES)],
                }, ensure_ascii=False).encode("utf-8")
                subprocess.run(hook_cmd, input=p, capture_output=True, timeout=10)

            print("  [step] hook_e2e_greeting...", flush=True)
            result["hook_e2e_greeting"] = measure(_hook_e2e, warmup=2, iters=min(30, max(10, iters)))
            print(f"    hook_e2e_greeting P50={result['hook_e2e_greeting']['p50_ms']}ms", flush=True)
            print("  [step] hook_e2e_query...", flush=True)
            result["hook_e2e_query"] = measure(_hook_e2e_query, warmup=2, iters=min(30, max(10, iters)))
            print(f"    hook_e2e_query P50={result['hook_e2e_query']['p50_ms']}ms", flush=True)

            # Auto-extract ingest response time (with BGE, UIE unloaded)
            print("  [step] ingest_auto_extract_bge_only...", flush=True)
            result["ingest_auto_extract_bge_only"] = measure(
                lambda i: client.call("POST", "/api/agent/ingest", {
                    "connection_id": "conn_bench",
                    "agent_type": "gemini_cli",
                    "session_id": "bench_ing_s",
                    "space_id": spaces[0],
                    "turn_key": f"bench_ing_tk_{i}_{time.time_ns()}",
                    "role": "user",
                    "text": f"我决定把测试模块 {i} 改为本地缓存模式，耗时 {20 + i} 分钟。",
                    "source_channel": "hook",
                }),
                warmup=2,
                iters=min(30, iters),
            )
            print(f"    ingest P50={result['ingest_auto_extract_bge_only']['p50_ms']}ms", flush=True)

            # Concurrent read/write benchmark (4 reader threads + 1 writer thread)
            print("  [step] concurrent_rw...", flush=True)
            stop_flag = threading.Event()
            read_lats: List[float] = []
            write_lats: List[float] = []
            errors: List[str] = []
            lat_lock = threading.Lock()

            def _reader(tid: int) -> None:
                c = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=5.0)
                idx = tid
                while not stop_flag.is_set():
                    t0 = time.perf_counter()
                    r = c.call("POST", "/api/agent/retrieve", {
                        "connection_id": "conn_bench",
                        "agent_type": "gemini_cli",
                        "spaces": spaces,
                        "query": BENCH_QUERIES[idx % len(BENCH_QUERIES)],
                    })
                    dt = (time.perf_counter() - t0) * 1000.0
                    idx += 1
                    with lat_lock:
                        if r.get("error"):
                            errors.append(str(r.get("error")))
                        else:
                            read_lats.append(dt)

            def _writer() -> None:
                c = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=5.0)
                for w in range(10):
                    if stop_flag.is_set():
                        break
                    t0 = time.perf_counter()
                    r = c.call("POST", "/api/memories", {
                        "space_id": spaces[0],
                        "summary": f"并发写入摘要 {w}",
                        "text": f"并发测试决定启用参数 {w}。",
                    })
                    dt = (time.perf_counter() - t0) * 1000.0
                    with lat_lock:
                        if r.get("error"):
                            errors.append(str(r.get("error")))
                        else:
                            write_lats.append(dt)
                    time.sleep(0.05)

            threads = [threading.Thread(target=_reader, args=(k,)) for k in range(4)]
            wt = threading.Thread(target=_writer)
            for th in threads:
                th.start()
            wt.start()
            wt.join(timeout=15.0)
            stop_flag.set()
            for th in threads:
                th.join(timeout=5.0)
            result["concurrent_rw"] = {
                "reads": summarize(read_lats),
                "writes": summarize(write_lats),
                "error_count": len(errors),
                "errors_sample": errors[:5],
            }
        finally:
            srv.shutdown()
            srv.server_close()
            e2e_app.close()

    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-db", required=True, help="Path to isolated snapshot copy of edca_main.sqlite3")
    ap.add_argument("--model-dir", default=str(APP_ROOT / "models" / "bge-small-zh-v1.5"))
    ap.add_argument("--scales", default="real,1000,5000,10000")
    ap.add_argument("--iters", type=int, default=30)
    ap.add_argument("--warmup", type=int, default=5)
    ap.add_argument("--disable-index", action="store_true", help="Force legacy baseline retrieval path")
    ap.add_argument("--disable-early-trigger", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--label", default="run")
    args = ap.parse_args()

    if args.disable_index:
        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
    else:
        os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
    if args.disable_early_trigger:
        os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "0"
    else:
        os.environ.pop("EDCA_ENABLE_EARLY_TRIGGER", None)

    bge_holder = load_real_bge(args.model_dir)
    print(f"[BENCH] label={args.label} | bge={bge_holder.status} | model={bge_holder.model_dir}", flush=True)

    scales = [s.strip() for s in args.scales.split(",") if s.strip()]
    results: Dict[str, Any] = {
        "label": args.label,
        "timestamp": now_iso(),
        "bge_status": bge_holder.status,
        "bge_load_ms": bge_holder.adapter.load_time_ms if bge_holder.adapter else None,
        "env": {
            "EDCA_ENABLE_MEMORY_INDEX": os.environ.get("EDCA_ENABLE_MEMORY_INDEX", "default"),
            "EDCA_ENABLE_EARLY_TRIGGER": os.environ.get("EDCA_ENABLE_EARLY_TRIGGER", "default"),
            "numpy": np.__version__,
            "sqlite": sqlite3.sqlite_version,
            "python": sys.version.split()[0],
        },
        "scales": {},
    }

    with tempfile.TemporaryDirectory(prefix="edca_bench_") as td:
        base_tmp = Path(td)
        for sc in scales:
            sc_dir = base_tmp / f"scale_{sc}"
            if sc == "real":
                copy_snapshot_to_data_dir(Path(args.source_db), sc_dir)
                include_e2e = True
            else:
                create_synthetic_db(sc_dir, int(sc), dim=512, seed=42, model_path=str(Path(args.model_dir).resolve()))
                include_e2e = False
            print(f"[BENCH] Running scale={sc} (iters={args.iters}, e2e={include_e2e})...", flush=True)
            res = bench_scale(sc, sc_dir, bge_holder, iters=args.iters, warmup=args.warmup, include_e2e=include_e2e)
            results["scales"][sc] = res
            hot = res["full_hot_retrieval"]
            gr = res["greeting_trigger_skip"]
            print(
                f"  -> mem={res['memories']} vec={res['vectors']} | "
                f"hot P50={hot['p50_ms']}ms P95={hot['p95_ms']}ms SQL={hot.get('sql_count_avg')} | "
                f"greet P50={gr['p50_ms']}ms | cold_idx={res['index_cold_build_ms']}ms",
                flush=True,
            )

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[BENCH] Saved report to {out_p}", flush=True)
    else:
        print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
