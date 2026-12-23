"""Comprehensive Phase 1 re-verification harness (isolated DBs only).

Covers review items 2, 3, and 4:
  A. 110 main queries + 12 independent boundary queries at BOTH:
       - K=2, budget_chars=256
       - K=5, budget_chars=2000
     Tracks actual BGE encode calls, valid vectors scored, skips, empties, fallbacks,
     and checks exact parity on status, memory ID order, records_text, and scores.
  B. Three distinct HTTP workloads on the real DB snapshot (>=30 valid samples each):
       - Warm cache
       - First query immediately after write
       - Sustained deadline-paced 20 writes/sec concurrent read/write
     Plus Hook subprocess E2E with strict exit-code and output validation.
  C. Cold-start & post-write rebuild timings at 355 / 1,000 / 5,000 / 10,000 memories
     checked against BGE gate (480ms), hot timeout (800ms), and Hook HTTP timeout (1500ms),
     plus simulated low-frequency daily write pattern.

NEVER writes to D:\\EDCA_Desktop_Data.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.daemon import EDCACoreApp, run_daemon_server
from core.db import now_iso
from core.mcp_server import LocalDaemonClient
from scripts.benchmark_retrieval import (
    BENCH_QUERIES,
    copy_snapshot_to_data_dir,
    create_synthetic_db,
    load_real_bge,
    percentile,
    summarize,
)

QUERIES_110 = [
    "页声阅读器第一版先做什么？", "之前阅读器原本打算做什么？", "手冲咖啡水温多少度？",
    "埃塞豆咖啡酸涩怎么处理？", "SQLite WAL 模式有什么踩坑经验？", "SQLite 并发写入注意什么？",
    "前端构建工具改用什么？", "为什么不再使用 yarn？", "BGE 模型编码耗时多少？",
    "BGE 向量检索瓶颈在哪里？", "UIE-nano 在什么时候运行？", "EDCA 本地数据保存在哪里？",
    "个人记忆允许上传外网吗？", "数据库备份目录在哪？", "Python 环境路径是什么？",
    "Antigravity 记忆规则怎么定的？", "记忆检索优化的目标是多少？", "Hook 启动耗时多少？",
    "冻结模型权重能不能改？", "暂停记录期间能写入吗？", "私密模式下能检索吗？",
    "之前决定不要引入什么依赖？", "删除记忆后还能被检索吗？", "撤销授权后怎么办？",
    "旧计划和当前有效计划怎么区分？", "项目约定是什么？", "最近在读什么书？",
    "机械键盘用什么轴？", "显示器缩放比例是多少？", "编辑器主题是什么？",
    "每周健身计划怎么安排？", "膝盖不舒服怎么运动？", "码头餐厅吃了什么？",
    "和小许吃饭花了多少钱？", "停车在几楼？", "你好", "您好", "早上好", "晚安",
    "谢谢", "hi", "hello", "什么是事务隔离？", "光速大概是多少？",
    "水的沸点是多少？", "项目二有什么决定？", "测试文本写了什么？", "不要忘记什么约束？",
    "没有向量的记忆能不能召回？", "跨空间隔离怎么验证？", "历史导入幂等吗？",
    "重整任务怎么回滚？", "自动提取会提取纯提问吗？", "助手猜测会变成事实吗？",
    "MCP 搜索会不会被触发器跳过？", "Hook 和 MCP 怎么合并？", "短语 页声",
    "短语 咖啡", "短语 备份", "短语 权限", "短语 性能", "短语 隐私",
    "短语 事务", "短语 缓存", "短语 索引", "短语 模型", "短语 并发",
    "短语 回归", "短语 测试", "短语 目录", "经验 报错 排查", "故障 死锁 解决",
    "架构 选型 方案", "最佳实践 套路", "注意事项", "我上次提到的那个方案",
    "那次改之前的计划", "它后来怎么改的", "那个决定为什么撤销了", "之前那个报错怎么修的",
    "2026年12月当时已知什么？", "按现在知道的情况12月1日发生了什么？",
    "12月20日之前有哪些决定？", "昨天记录了什么？", "今天做了哪些优化？",
    "帮我查一下 memory_index", "查一下 db.py", "查一下 daemon.py",
    "查一下 hook_bridge.py", "查一下 mcp_server.py", "查一下 retrieval_service.py",
    "查一下 semantic.py", "查一下 privacy.py", "查一下 curation.py",
    "查一下 recuration.py", "为什么 P50 延迟高？", "N+1 SQL 查询在哪？",
    "vector_json 反序列化开销", "float32 点积误差大不大", "记忆总数有多少？",
    "有效向量有多少条？", "无向量记忆有多少条？", "演示数据库路径在哪？",
    "远程设备互联怎么工作？", "尾网 Tailscale 端口是什么？", "群聊定时任务怎么调度？",
    "经验复盘怎么触发？", "本地端口是多少？", "认证 token 头叫什么？",
    "数据脱敏覆盖哪些密钥？",
]

BOUNDARY_QUERIES = [
    ("empty_string", "", [], False),
    ("punct_only", "？？？。。。", [], False),
    ("greeting_explicit", "你好", [], True),
    ("greeting_implicit", "你好", [], False),
    ("general_knowledge", "光速大概是多少？", [], False),
    ("bare_topic_implicit", "数据库", [], False),
    ("bare_topic_explicit", "数据库", [], True),
    ("prior_revision", "改之前原本计划怎么处理？", [], False),
    ("historical_known_then", "2026年12月10日当时已知哪些项目约定？", [], False),
    ("retrospective_known_now", "按现在知道的情况，12月10日当时有什么决定？", [], False),
    ("anaphora_with_history", "那次它为什么被否定了？", ["上次聊到 SQLite 方案和性能测试。"], False),
    ("mixed_en_zh_long", "请结合 EDCA Desktop v0.9 的 core/retrieval_service.py、MemoryIndexManager 以及 BGE-small-zh-v1.5 说明当前有哪些已确认的约束与不要引入的依赖？" * 2, [], False),
]


def run_accuracy_profile(
    app: EDCACoreApp,
    spaces: Sequence[str],
    queries: Sequence[Tuple[str, str, List[str], bool]],
    max_k: int,
    budget_chars: int,
    fixed_time: str = "2026-12-23T21:00:00+08:00",
) -> Dict[str, Any]:
    adapter = app.bge_holder.adapter
    counts = {
        "total": len(queries),
        "leg_ok": 0, "leg_skipped": 0, "leg_empty": 0, "leg_budget_blocked": 0, "leg_bge_calls": 0, "leg_valid_vecs": 0, "leg_lex_only": 0,
        "opt_ok": 0, "opt_skipped": 0, "opt_empty": 0, "opt_budget_blocked": 0, "opt_bge_calls": 0, "opt_valid_vecs": 0, "opt_lex_only": 0,
        "status_match": 0, "id_order_match": 0, "text_match": 0, "score_match": 0,
        "max_score_diff": 0.0,
    }
    diffs: List[Dict[str, Any]] = []
    leg_times: List[float] = []
    opt_times: List[float] = []

    for label, q, hist, exp in queries:
        # Legacy
        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "0"
        os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "0"
        bc0 = adapter.query_encode_calls if adapter else 0
        t0 = time.perf_counter()
        leg = app.service().retrieve_k2_pack(
            q, spaces, connection_id="conn_ver", recent_history=hist,
            query_time=fixed_time, max_k=max_k, budget_chars=budget_chars, explicit_search=exp,
        )
        leg_dt = (time.perf_counter() - t0) * 1000.0
        leg_bc = (adapter.query_encode_calls - bc0) if adapter else 0
        counts["leg_bge_calls"] += leg_bc
        counts["leg_valid_vecs"] += int(leg.get("valid_vectors_scored", 0))
        if leg["status"] == "ok":
            counts["leg_ok"] += 1
            leg_times.append(leg_dt)
        elif leg["status"] == "skipped_by_trigger":
            counts["leg_skipped"] += 1
        elif leg["status"] == "empty":
            counts["leg_empty"] += 1
        elif leg["status"] == "budget_blocked":
            counts["leg_budget_blocked"] += 1
        if leg.get("retrieval_mode") == "lexical_only" and leg["status"] == "ok":
            counts["leg_lex_only"] += 1

        # Indexed (Phase 1 candidate)
        os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
        os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
        bc1 = adapter.query_encode_calls if adapter else 0
        t1 = time.perf_counter()
        opt = app.service().retrieve_k2_pack(
            q, spaces, connection_id="conn_ver", recent_history=hist,
            query_time=fixed_time, max_k=max_k, budget_chars=budget_chars, explicit_search=exp,
        )
        opt_dt = (time.perf_counter() - t1) * 1000.0
        opt_bc = (adapter.query_encode_calls - bc1) if adapter else 0
        counts["opt_bge_calls"] += opt_bc
        counts["opt_valid_vecs"] += int(opt.get("valid_vectors_scored", 0))
        if opt["status"] == "ok":
            counts["opt_ok"] += 1
            opt_times.append(opt_dt)
        elif opt["status"] == "skipped_by_trigger":
            counts["opt_skipped"] += 1
        elif opt["status"] == "empty":
            counts["opt_empty"] += 1
        elif opt["status"] == "budget_blocked":
            counts["opt_budget_blocked"] += 1
        if opt.get("retrieval_mode") == "lexical_only" and opt["status"] == "ok":
            counts["opt_lex_only"] += 1

        leg_ids = [it["memory_id"] for it in leg["items"]]
        opt_ids = [it["memory_id"] for it in opt["items"]]
        leg_scores = [it["raw_score"] for it in leg["items"]]
        opt_scores = [it["raw_score"] for it in opt["items"]]

        # Note: records_text embeds a deterministic request_seed based on (query, qtime, all_hits_count).
        sm = leg["status"] == opt["status"]
        im = leg_ids == opt_ids
        tm = leg["records_text"] == opt["records_text"]
        scm = leg_scores == opt_scores
        if sm:
            counts["status_match"] += 1
        if im:
            counts["id_order_match"] += 1
        if tm:
            counts["text_match"] += 1
        if scm:
            counts["score_match"] += 1
        if im:
            for a, b in zip(leg_scores, opt_scores):
                counts["max_score_diff"] = max(counts["max_score_diff"], abs(a - b))
        if not (sm and im and tm and scm):
            diffs.append({
                "label": label, "query": q[:60], "explicit": exp,
                "leg_status": leg["status"], "opt_status": opt["status"],
                "leg_ids": leg_ids, "opt_ids": opt_ids,
                "leg_scores": leg_scores, "opt_scores": opt_scores,
                "text_equal": tm,
                "leg_bge": leg_bc, "opt_bge": opt_bc,
                "leg_vecs": leg.get("valid_vectors_scored"), "opt_vecs": opt.get("valid_vectors_scored"),
            })

    os.environ.pop("EDCA_ENABLE_MEMORY_INDEX", None)
    os.environ.pop("EDCA_ENABLE_EARLY_TRIGGER", None)
    return {
        "max_k": max_k,
        "budget_chars": budget_chars,
        "counts": counts,
        "leg_ok_p50_ms": round(percentile(sorted(leg_times), 50), 3) if leg_times else 0.0,
        "opt_ok_p50_ms": round(percentile(sorted(opt_times), 50), 3) if opt_times else 0.0,
        "diff_count": len(diffs),
        "diffs": diffs[:20],
    }


def _classify_http_retrieve(res: Dict[str, Any]) -> str:
    if res.get("error"):
        if "timeout" in str(res.get("error")).lower():
            return "client_timeout"
        return "other_error"
    st = res.get("status")
    if st == "timeout_busy":
        return "server_timeout_busy"
    if st == "ok":
        if res.get("retrieval_mode") == "hybrid_bge_lexical" and int(res.get("valid_vectors_scored", 0)) > 0:
            return "semantic_ok"
        return "lexical_fallback_ok"
    if st == "empty":
        return "business_empty"
    if st == "budget_blocked":
        return "budget_blocked"
    return "other_error"


def _http_retrieve_ok(client: LocalDaemonClient, spaces: Sequence[str], query: str) -> Tuple[bool, str, float, Dict[str, Any]]:
    t0 = time.perf_counter()
    res = client.call("POST", "/api/agent/retrieve", {
        "connection_id": "conn_ver",
        "agent_type": "gemini_cli",
        "session_id": "sess_ver",
        "spaces": list(spaces),
        "query": query,
        "explicit_search": True,
    })
    dt = (time.perf_counter() - t0) * 1000.0
    cls = _classify_http_retrieve(res)
    ok = cls in ("semantic_ok", "lexical_fallback_ok", "business_empty", "budget_blocked")
    return (ok, cls, dt, res)


def bench_http_workloads(data_dir: Path, bge_holder: Any) -> Dict[str, Any]:
    os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
    os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
    os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
    srv, app, _port = run_daemon_server("127.0.0.1", 0, str(data_dir))
    app.bge_holder = bge_holder
    t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
    t_srv.start()
    try:
        spaces = [s["space_id"] for s in app.main_db.list_spaces() if not s.get("excluded")]
        app.main_db.upsert_connection("conn_ver", "gemini_cli", "Ver", "1.0", "connected", True, spaces)
        client = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=5.0)
        adapter = app.bge_holder.adapter

        # Warmup
        for i in range(5):
            ok, _, _, _ = _http_retrieve_ok(client, spaces, BENCH_QUERIES[i % len(BENCH_QUERIES)])
            assert ok, "Warmup HTTP retrieve failed"

        # B1: Warm cache (>=30 valid samples)
        app.memory_index.reset_stats()
        bc0 = adapter.query_encode_calls if adapter else 0
        lats, errs, timeouts, vecs_total = [], 0, 0, 0
        tw0 = time.perf_counter()
        for i in range(35):
            ok, cls, dt, res = _http_retrieve_ok(client, spaces, BENCH_QUERIES[i % len(BENCH_QUERIES)])
            if ok:
                lats.append(dt)
                vecs_total += int(res.get("valid_vectors_scored", 0))
            else:
                errs += 1
                if "timeout" in cls:
                    timeouts += 1
        wall = max(time.perf_counter() - tw0, 1e-6)
        b1 = {
            **summarize(lats),
            "throughput_qps": round(len(lats) / wall, 2),
            "error_count": errs,
            "timeout_count": timeouts,
            "bge_encode_calls": (adapter.query_encode_calls - bc0) if adapter else 0,
            "valid_vectors_scored_total": vecs_total,
            "index_stats": app.memory_index.stats(),
        }

        # B2: First query immediately after write (30 cycles)
        app.memory_index.reset_stats()
        bc0 = adapter.query_encode_calls if adapter else 0
        lats_fq, errs_fq, to_fq, vecs_fq, bge_skip_fq = [], 0, 0, 0, 0
        tw0 = time.perf_counter()
        for i in range(30):
            wr = client.call("POST", "/api/memories", {
                "space_id": spaces[0],
                "summary": f"首查写测 {i}",
                "text": f"首查测试写入第 {i} 条：验证重建后首查标记 fqmark_{i}。",
            })
            if not wr.get("memory"):
                errs_fq += 1
                continue
            ok, cls, dt, res = _http_retrieve_ok(client, spaces, f"fqmark_{i}")
            if ok:
                lats_fq.append(dt)
                vecs_fq += int(res.get("valid_vectors_scored", 0))
                if not res.get("bge_encoded"):
                    bge_skip_fq += 1
            else:
                errs_fq += 1
                if "timeout" in cls:
                    to_fq += 1
        wall = max(time.perf_counter() - tw0, 1e-6)
        b2 = {
            **summarize(lats_fq),
            "throughput_cycles_per_s": round(len(lats_fq) / wall, 2),
            "error_count": errs_fq,
            "timeout_count": to_fq,
            "bge_encode_calls": (adapter.query_encode_calls - bc0) if adapter else 0,
            "bge_skipped_count": bge_skip_fq,
            "valid_vectors_scored_total": vecs_fq,
            "index_stats": app.memory_index.stats(),
        }

        def _run_sustained_20wps(client_timeout_s: float, min_valid_reads: int = 32) -> Dict[str, Any]:
            app.memory_index.reset_stats()
            bc_start = adapter.query_encode_calls if adapter else 0
            stop_ev = threading.Event()
            done_reads = threading.Event()
            read_lats: List[float] = []
            read_all_lats: List[float] = []
            write_lats: List[float] = []
            breakdown = {
                "semantic_ok": 0,
                "lexical_fallback_ok": 0,
                "business_empty": 0,
                "budget_blocked": 0,
                "server_timeout_busy": 0,
                "client_timeout": 0,
                "other_error": 0,
            }
            write_errs, write_to = 0, 0
            read_vecs, bge_skip_c = 0, 0
            lk = threading.Lock()
            target_wps = 20.0
            min_duration_s = 3.0
            max_duration_s = 30.0
            t_bench0 = time.perf_counter()

            def _reader(tid: int) -> None:
                nonlocal read_vecs, bge_skip_c
                c = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=client_timeout_s)
                idx = tid
                while not stop_ev.is_set():
                    ok, cls, dt, res = _http_retrieve_ok(c, spaces, BENCH_QUERIES[idx % len(BENCH_QUERIES)])
                    idx += 1
                    with lk:
                        breakdown[cls] = breakdown.get(cls, 0) + 1
                        read_all_lats.append(dt)
                        if ok:
                            read_lats.append(dt)
                            read_vecs += int(res.get("valid_vectors_scored", 0))
                            if not res.get("bge_encoded"):
                                bge_skip_c += 1
                            if len(read_lats) >= min_valid_reads:
                                done_reads.set()
                        else:
                            if len(read_lats) >= min_valid_reads:
                                done_reads.set()

            def _paced_writer() -> float:
                nonlocal write_errs, write_to
                c = LocalDaemonClient(data_dir=str(data_dir), timeout_sec=5.0)
                t_start = time.perf_counter()
                w = 0
                while True:
                    elapsed_now = time.perf_counter() - t_start
                    if elapsed_now >= max_duration_s:
                        break
                    if elapsed_now >= min_duration_s and done_reads.is_set():
                        break
                    deadline = t_start + (w + 1) / target_wps
                    t0 = time.perf_counter()
                    r = c.call("POST", "/api/memories", {
                        "space_id": spaces[0],
                        "summary": f"并发稳态写入 {int(client_timeout_s*10)}_{w}",
                        "text": f"稳态 20wps 写入第 {w} 条内容。",
                    })
                    w += 1
                    dt = (time.perf_counter() - t0) * 1000.0
                    with lk:
                        if r.get("memory"):
                            write_lats.append(dt)
                        else:
                            write_errs += 1
                            if "timeout" in str(r.get("error", "")).lower():
                                write_to += 1
                    rem = deadline - time.perf_counter()
                    if rem > 0:
                        time.sleep(rem)
                return time.perf_counter() - t_start

            readers = [threading.Thread(target=_reader, args=(k,)) for k in range(2)]
            for th in readers:
                th.start()
            elapsed_w = _paced_writer()
            stop_ev.set()
            for th in readers:
                th.join(timeout=client_timeout_s + 2.0)

            read_errs = breakdown["server_timeout_busy"] + breakdown["client_timeout"] + breakdown["other_error"]
            read_to = breakdown["server_timeout_busy"] + breakdown["client_timeout"]
            return {
                "client_timeout_sec": client_timeout_s,
                "min_valid_reads_target": min_valid_reads,
                "target_writes_per_s": target_wps,
                "total_wall_s": round(time.perf_counter() - t_bench0, 3),
                "writer_elapsed_s": round(elapsed_w, 3),
                "actual_writes_per_s": round(len(write_lats) / max(elapsed_w, 1e-6), 2),
                "actual_reads_per_s": round(len(read_lats) / max(elapsed_w, 1e-6), 2),
                "reads_valid": summarize(read_lats),
                "reads_all_attempts": summarize(read_all_lats),
                "reads": summarize(read_lats),
                "writes": summarize(write_lats),
                "read_outcome_breakdown": breakdown,
                "read_error_count": read_errs,
                "read_timeout_count": read_to,
                "write_error_count": write_errs,
                "write_timeout_count": write_to,
                "bge_encode_calls": (adapter.query_encode_calls - bc_start) if adapter else 0,
                "bge_skipped_count": bge_skip_c,
                "valid_vectors_scored_total": read_vecs,
                "index_stats": app.memory_index.stats(),
            }

        b3_5s = _run_sustained_20wps(client_timeout_s=5.0, min_valid_reads=32)
        b3_15s = _run_sustained_20wps(client_timeout_s=1.5, min_valid_reads=32)
        b3 = b3_5s

        # B4: Strict Hook subprocess E2E (30 greetings + 30 queries) checking rc==0, valid JSON, non-empty inject
        bridge_cli = str((APP_ROOT / "core" / "bridge_cli.py").resolve())
        hook_cmd = [
            sys.executable, "-X", "utf8", bridge_cli, "hook",
            "--agent", "antigravity", "--connection-id", "conn_ver",
            "--data-dir", str(data_dir), "--event", "PreInvocation",
            "--inject-mode", "auto",
        ]
        # Warmup 2
        for w in range(2):
            p = json.dumps({"conversationId": "hk_w", "invocationNum": 1, "lastUserInput": BENCH_QUERIES[w]}, ensure_ascii=False).encode("utf-8")
            subprocess.run(hook_cmd, input=p, capture_output=True, timeout=10)

        def _bench_hook(is_query: bool) -> Dict[str, Any]:
            hlats, bad_rc, bad_json, empty_inj = [], 0, 0, 0
            for i in range(30):
                txt = BENCH_QUERIES[i % len(BENCH_QUERIES)] if is_query else "你好"
                pl = json.dumps({"conversationId": f"hk_{'q' if is_query else 'g'}_{i}", "invocationNum": 1, "lastUserInput": txt}, ensure_ascii=False).encode("utf-8")
                t0 = time.perf_counter()
                proc = subprocess.run(hook_cmd, input=pl, capture_output=True, timeout=10)
                dt = (time.perf_counter() - t0) * 1000.0
                if proc.returncode != 0:
                    bad_rc += 1
                    continue
                try:
                    obj = json.loads(proc.stdout.decode("utf-8").strip())
                except Exception:
                    bad_json += 1
                    continue
                if is_query and not obj.get("injectSteps"):
                    empty_inj += 1
                hlats.append(dt)
            return {**summarize(hlats), "bad_returncode": bad_rc, "bad_json": bad_json, "empty_inject_count": empty_inj}

        b4_greet = _bench_hook(False)
        b4_query = _bench_hook(True)

        return {
            "warm_cache": b1,
            "first_query_after_write": b2,
            "sustained_20wps": b3,
            "sustained_20wps_5s": b3_5s,
            "sustained_20wps_hook_1500ms": b3_15s,
            "hook_e2e_greeting": b4_greet,
            "hook_e2e_query": b4_query,
        }
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()


def bench_scale_rebuild_and_thresholds(
    label: str,
    data_dir: Path,
    bge_holder: Any,
    rebuild_samples: int = 5,
) -> Dict[str, Any]:
    os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
    os.environ["EDCA_ENABLE_MEMORY_INDEX"] = "1"
    os.environ["EDCA_ENABLE_EARLY_TRIGGER"] = "1"
    app = EDCACoreApp(data_dir=str(data_dir), auto_load_models=False)
    app.bge_holder = bge_holder
    try:
        app.group_chat.shutdown()
        app.experience.shutdown()
    except Exception:
        pass
    try:
        spaces = [s["space_id"] for s in app.main_db.list_spaces() if not s.get("excluded")]
        app.main_db.upsert_connection("conn_ver", "gemini_cli", "Ver", "1.0", "connected", True, spaces)
        timeout_ms = float(app.main_db.get_settings().get("hot_retrieval_timeout_ms", 800))
        bge_gate_ms = timeout_ms * 0.6
        hook_http_timeout_ms = 1500.0
        adapter = app.bge_holder.adapter

        # Cold-start first query (index empty)
        app.memory_index.invalidate_db(app.main_db)
        app.memory_index.reset_stats()
        bc0 = adapter.query_encode_calls if adapter else 0
        t0 = time.perf_counter()
        r_cold = app.service().retrieve_k2_pack(
            BENCH_QUERIES[0], spaces, connection_id="conn_ver", explicit_search=True, record_delivery=False,
        )
        cold_total_ms = (time.perf_counter() - t0) * 1000.0
        cold_info = {
            "total_ms": round(cold_total_ms, 3),
            "index_build_ms": app.memory_index.stats()["last_build_ms"],
            "bge_encode_calls": (adapter.query_encode_calls - bc0) if adapter else 0,
            "bge_encoded": bool(r_cold.get("bge_encoded")),
            "valid_vectors_scored": int(r_cold.get("valid_vectors_scored", 0)),
            "exceeds_bge_gate_480ms": cold_total_ms > bge_gate_ms,
            "exceeds_hot_timeout_800ms": cold_total_ms > timeout_ms,
            "exceeds_hook_http_1500ms": cold_total_ms > hook_http_timeout_ms,
        }

        # Warm steady-state (30 queries)
        warm_lats, warm_vecs, warm_bge_skip = [], 0, 0
        for i in range(30):
            t0 = time.perf_counter()
            r = app.service().retrieve_k2_pack(
                BENCH_QUERIES[i % len(BENCH_QUERIES)], spaces, connection_id="conn_ver", explicit_search=True, record_delivery=False,
            )
            warm_lats.append((time.perf_counter() - t0) * 1000.0)
            warm_vecs += int(r.get("valid_vectors_scored", 0))
            if not r.get("bge_encoded"):
                warm_bge_skip += 1

        # Simulated low-frequency daily writes: 1 write followed by 5 reads, repeated rebuild_samples times.
        first_after_write, subsequent_warm = [], []
        faw_bge_skipped, faw_exceeds_bge_gate, faw_exceeds_hook = 0, 0, 0
        for i in range(rebuild_samples):
            app.main_db.create_memory(spaces[0], f"低频写 {i}", f"低频日常写入 {i}：标记 daily_{i}。")
            t0 = time.perf_counter()
            rf = app.service().retrieve_k2_pack(f"daily_{i}", spaces, connection_id="conn_ver", explicit_search=True, record_delivery=False)
            dt_f = (time.perf_counter() - t0) * 1000.0
            first_after_write.append(dt_f)
            if not rf.get("bge_encoded"):
                faw_bge_skipped += 1
            if dt_f > bge_gate_ms:
                faw_exceeds_bge_gate += 1
            if dt_f > hook_http_timeout_ms:
                faw_exceeds_hook += 1
            for j in range(5):
                t1 = time.perf_counter()
                app.service().retrieve_k2_pack(BENCH_QUERIES[(i + j) % len(BENCH_QUERIES)], spaces, connection_id="conn_ver", explicit_search=True, record_delivery=False)
                subsequent_warm.append((time.perf_counter() - t1) * 1000.0)

        return {
            "scale": label,
            "bge_gate_ms": bge_gate_ms,
            "hot_timeout_ms": timeout_ms,
            "hook_http_timeout_ms": hook_http_timeout_ms,
            "cold_first_query": cold_info,
            "warm_30": {**summarize(warm_lats), "bge_skipped": warm_bge_skip, "valid_vectors_scored_total": warm_vecs},
            "low_freq_daily_write": {
                "first_query_after_write": summarize(first_after_write),
                "faw_bge_skipped": faw_bge_skipped,
                "faw_exceeds_bge_gate": faw_exceeds_bge_gate,
                "faw_exceeds_hook_1500ms": faw_exceeds_hook,
                "subsequent_5_warm_queries": summarize(subsequent_warm),
            },
        }
    finally:
        app.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-db", required=True)
    ap.add_argument("--model-dir", default=str(APP_ROOT / "models" / "bge-small-zh-v1.5"))
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    bge_holder = load_real_bge(args.model_dir)
    print(f"[REVERIFY] bge={bge_holder.status} model={bge_holder.model_dir}", flush=True)
    report: Dict[str, Any] = {
        "timestamp": now_iso(),
        "bge_status": bge_holder.status,
        "bge_model": bge_holder.model_dir,
        "accuracy": {},
        "real_http_workloads": {},
        "scales": {},
    }

    with tempfile.TemporaryDirectory(prefix="edca_rever_") as td:
        base = Path(td)
        real_dir = base / "real"
        copy_snapshot_to_data_dir(Path(args.source_db), real_dir)

        # Part A: Accuracy checks on real snapshot
        print("[REVERIFY] Part A: accuracy checks (110 + 12 boundary)...", flush=True)
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        acc_app = EDCACoreApp(data_dir=str(real_dir), auto_load_models=False)
        acc_app.bge_holder = bge_holder
        try:
            acc_app.group_chat.shutdown()
            acc_app.experience.shutdown()
        except Exception:
            pass
        spaces = [s["space_id"] for s in acc_app.main_db.list_spaces() if not s.get("excluded")]
        acc_app.main_db.upsert_connection("conn_ver", "gemini_cli", "Ver", "1.0", "connected", True, spaces)
        q110_items = [
            (f"q{i:03d}", q, ["上次聊到 SQLite 和性能方案。"] if ("那次" in q or "那个" in q or "它" in q) else [], (i % 5 == 0))
            for i, q in enumerate(QUERIES_110)
        ]
        report["accuracy"]["q110_k2_b256"] = run_accuracy_profile(acc_app, spaces, q110_items, max_k=2, budget_chars=256)
        report["accuracy"]["q110_k5_b2000"] = run_accuracy_profile(acc_app, spaces, q110_items, max_k=5, budget_chars=2000)
        report["accuracy"]["boundary_k2_b256"] = run_accuracy_profile(acc_app, spaces, BOUNDARY_QUERIES, max_k=2, budget_chars=256)
        report["accuracy"]["boundary_k5_b2000"] = run_accuracy_profile(acc_app, spaces, BOUNDARY_QUERIES, max_k=5, budget_chars=2000)
        acc_app.close()
        for k, v in report["accuracy"].items():
            c = v["counts"]
            print(f"  {k}: ok={c['opt_ok']} skip={c['opt_skipped']} empty={c['opt_empty']} bge_calls={c['opt_bge_calls']} vecs={c['opt_valid_vecs']} diffs={v['diff_count']} max_diff={c['max_score_diff']}", flush=True)

        # Part B: Real HTTP / Hook workloads
        print("[REVERIFY] Part B: real HTTP workloads (warm, post-write, paced 20wps, Hook E2E)...", flush=True)
        real_b_dir = base / "real_http"
        copy_snapshot_to_data_dir(Path(args.source_db), real_b_dir)
        report["real_http_workloads"] = bench_http_workloads(real_b_dir, bge_holder)
        w = report["real_http_workloads"]
        print(f"  warm P50={w['warm_cache']['p50_ms']}ms P95={w['warm_cache']['p95_ms']}ms qps={w['warm_cache']['throughput_qps']} errs={w['warm_cache']['error_count']}", flush=True)
        print(f"  first_after_write P50={w['first_query_after_write']['p50_ms']}ms P95={w['first_query_after_write']['p95_ms']}ms builds={w['first_query_after_write']['index_stats']['builds']}", flush=True)
        print(f"  sustained_20wps_5s n_valid={w['sustained_20wps_5s']['reads_valid']['n']} actual_wps={w['sustained_20wps_5s']['actual_writes_per_s']} rps={w['sustained_20wps_5s']['actual_reads_per_s']} read_P50={w['sustained_20wps_5s']['reads']['p50_ms']}ms read_P95={w['sustained_20wps_5s']['reads']['p95_ms']}ms breakdown={w['sustained_20wps_5s']['read_outcome_breakdown']}", flush=True)
        print(f"  sustained_20wps_1.5s n_valid={w['sustained_20wps_hook_1500ms']['reads_valid']['n']} actual_wps={w['sustained_20wps_hook_1500ms']['actual_writes_per_s']} rps={w['sustained_20wps_hook_1500ms']['actual_reads_per_s']} read_P50={w['sustained_20wps_hook_1500ms']['reads']['p50_ms']}ms read_P95={w['sustained_20wps_hook_1500ms']['reads']['p95_ms']}ms breakdown={w['sustained_20wps_hook_1500ms']['read_outcome_breakdown']}", flush=True)
        print(f"  hook_e2e_greet P50={w['hook_e2e_greeting']['p50_ms']}ms bad_rc={w['hook_e2e_greeting']['bad_returncode']} | hook_e2e_query P50={w['hook_e2e_query']['p50_ms']}ms empty_inj={w['hook_e2e_query']['empty_inject_count']}", flush=True)

        # Part C: Cold-start & low-freq daily write across 355 / 1k / 5k / 10k
        for sc in ("real", "1000", "5000", "10000"):
            print(f"[REVERIFY] Part C: scale={sc} rebuild & threshold check...", flush=True)
            sc_dir = base / f"sc_{sc}"
            if sc == "real":
                copy_snapshot_to_data_dir(Path(args.source_db), sc_dir)
                n_reb = 8
            else:
                create_synthetic_db(sc_dir, int(sc), dim=512, seed=42, model_path=str(Path(args.model_dir).resolve()))
                n_reb = 5
            res_sc = bench_scale_rebuild_and_thresholds(sc, sc_dir, bge_holder, rebuild_samples=n_reb)
            report["scales"][sc] = res_sc
            cf = res_sc["cold_first_query"]
            lf = res_sc["low_freq_daily_write"]
            print(
                f"  scale={sc}: cold={cf['total_ms']}ms (build={cf['index_build_ms']}ms, bge={cf['bge_encoded']}, >480={cf['exceeds_bge_gate_480ms']}, >1500={cf['exceeds_hook_http_1500ms']}) | "
                f"faw_P50={lf['first_query_after_write']['p50_ms']}ms faw_bge_skip={lf['faw_bge_skipped']} | warm_sub_P50={lf['subsequent_5_warm_queries']['p50_ms']}ms",
                flush=True,
            )

    out_p = Path(args.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[REVERIFY] Saved to {out_p}", flush=True)


if __name__ == "__main__":
    main()
