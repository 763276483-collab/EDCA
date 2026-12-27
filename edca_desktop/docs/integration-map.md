# EDCA Desktop × Google Research Harness² 集成映射与 P0 实测记录

> 记录日期：2026-12-27｜代码仓库：`D:\EDCA_Desktop_Release`（主应用目录：`D:\EDCA_Desktop_Release\edca_desktop`）
> 运行数据目录：`D:\EDCA_Desktop_Data`｜Windows 运行时：`D:\edca_v08_venv`（Python 3.9.13）
> Linux 隔离工作运行时：WSL2 `Ubuntu` + `bwrap` + `/mnt/d/EDCA_Harness2_Runtime/venv312`（Python 3.12.16）

---

## 一、EDCA Desktop 真实目录与核心入口映射

| 维度 | 真实路径 | 核心符号 / 接口 | 现状说明 |
| :--- | :--- | :--- | :--- |
| **主工程根目录** | `D:\EDCA_Desktop_Release\edca_desktop` | `core/`, `learn/`, `src/`, `tests/`, `scripts/` | 位于 git 仓库 `D:\EDCA_Desktop_Release` 的 `main` 分支 |
| **本地守护进程与 HTTP API** | `core/daemon.py` | `EDCACoreApp`, `handle_request()`, `run_daemon_server()` | 仅监听 `127.0.0.1:47821`，强制校验 `X-EDCA-Token` |
| **后台任务调度** | `core/daemon.py` / `core/experience_service.py` / `learn/scheduler.py` | `_start_recovery_scheduler()`, `ExperienceService`, `LearnScheduler` | 经验学习默认关闭（`enabled: false`），开启后由 `LearnScheduler` 按本地 `09:00`（内部 UTC）触发 |
| **桌面 UI 入口** | `src/App.tsx`, `src/api/edcaClient.ts`, `src/pages/LearnPage.tsx`, `src/pages/SettingsPage.tsx` | `TOP_NAV`, `edcaApi`, `LearnPage`, `SettingsPage` | React 18 + TypeScript + Vite，编译至 `dist/`，由守护进程托管 |
| **个人记忆库与空间隔离** | `core/db.py`, `core/paths.py`, `core/mcp_server.py` | `DesktopDB`, `spaces`, `memories`, `connections.allowed_spaces`, `scope_permission_epochs` | 个人库位于 `D:\EDCA_Desktop_Data\data\edca_main.sqlite3`（或活跃数据目录）；经验学习使用**完全独立的 SQLite WAL 库** `<data_dir>/learn/edca_learn.sqlite3`，禁止默认写回 `personal` 空间 |
| **混合检索与 256 字证据包** | `core/retrieval_service.py`, `edca_v08_m1_3/edca_m13/packer.py`, `edca_v08_m1_2/edca_m12/models_adapter.py` | `RetrievalAndMemoryService.retrieve_k2_pack()`, `SharedBGEHolder`, `SharedUIEHolder`, `evaluate_common_trigger()`, `pack_candidates_shared_prefix(budget_chars=256)` | 复用离线 `BAAI/bge-small-zh-v1.5`（512 维，权重位于 `models/bge-small-zh-v1.5`，未改权重）、写入期 `uie-nano`、原文定位、版本链 `supersedes_id`、空候选机制与 256 Unicode 字符上限 |
| **测试入口** | `tests/test_desktop_core.py`, `tests/test_experience_service.py`, `tests/test_learn_module.py` | `python -m unittest discover -s tests -v` | 改造前基线 `test_desktop_core` + `test_experience_service` 11/11 通过（11.87s） |

### 1.1 关于 9 参数 LR 与编码器版本的如实核查（缺口说明）

1. **BGE 语义编码器（已存在且就绪）**：
   - 位置：`D:\EDCA_Desktop_Release\edca_desktop\models\bge-small-zh-v1.5`（`BAAI/bge-small-zh-v1.5`，512 维，`local_files_only=True`）。
   - 封装：`edca_v08_m1_2/edca_m12/models_adapter.py::FrozenBGEAdapter` 与 `core/retrieval_service.py::SharedBGEHolder`，权重冻结未改。
2. **9 参数逻辑回归门控（缺口如实记录）**：
   - 历史归档中存在旧版 v0.7 权重文件 `D:\EDCA_Memory\weights\head_M9_LR8_g192_seed7.npz`。
   - **当前 EDCA Desktop v0.9（`edca_desktop`）线上检索链路并未加载该 9 参数 LR**；当前线上实际使用 M1.3 K2 固定混合排序（`0.65 * semantic + 0.35 * lexical`）+ `evaluate_common_trigger()`。
   - **处理方式**：绝不替换或伪造线上 LR 能力。在 `learn/selector.py` 中保留只读适配接口 `LRGateAdapter`（可按配置检测旧 `.npz` 文件存在性，默认报告 `absent_v09_gap_uses_m13_k2_hybrid`），并在不修改任何现有权重的前提下运行。
3. **EDCA Media 采集器核查**：
   - 经核查本机目录与 EDCA 记忆（`mem_98b12cf69df841`），EDCA Media 尚处于方案阶段、未建立工程代码，因此按规范在 `learn/collector.py` 实现独立的 Python + SQLite GitHub 采集器与 24h 净增榜。

---

## 二、上游 Google Research Harness² 锁定信息与源码符号映射

- **上游仓库**：`https://github.com/google-research/harness2`
- **本地固定检出路径**：`D:\EDCA_Desktop_Release\edca_desktop\third_party\harness2`
- **锁定 Commit SHA**：`6868817518876de8fd170c6a8354daca273b6191`
  - Commit 标题：`fix(jobbench): note in the trajectory when a rollout exits non-zero (#122)`
- **许可证**：`Apache-2.0`（完整保留 `third_party/harness2/LICENSE` 及 `third_party/harness2/dependencies/README.md` 第三方声明）
- **依赖锁定文件**：`learn/upstream_lock.txt`（由 `uv pip freeze` 导出，Python 3.12.16）
- **上游补丁数**：`0`（无需改动上游源码；EDCA 通过实现上游 `BenchmarkAdapter` 协议与继承 `Proposer` 直接调用上游真实递归核心对象）
- **上游测试结果**：在 WSL2 Ubuntu Python 3.12.16 环境执行 `pytest -q`：**`70 passed, 73 subtests passed`**（耗时 139.97s，0 失败）

### 2.1 上游真实文件与符号映射（区分上游原语 vs EDCA 新增契约）

| 角色 | 上游文件路径 | 真实符号 | EDCA 适配方式 |
| :--- | :--- | :--- | :--- |
| **Benchmark 适配协议** | `harness2/core/spec.py` | `BenchmarkAdapter`, `BenchSpec`, `BenchPrompts`, `ChannelSpec`, `RunView` | `learn/h2_adapter.py::EDCALocalBenchmarkAdapter` 实现该协议 |
| **任务内递归（Propose–Probe–Compose）** | `harness2/core/recursion.py` | `run_parallel()`, `run_sequential()`, `_run_stage()`, `_accept_tree()`, `ModeResult` | 由上游 `run_domain()` 真实调用 |
| **跨任务调度驱动** | `harness2/core/schedule.py` | `run_domain()`, `mode_token()`, `Namespace`, `TaskResult` | `learn/h2_adapter.py::run_edca_upstream_harness2()` 直接调用 |
| **候选匿名筛选与经验反思** | `harness2/core/selection.py` | `select()`, `Selection`, `selection_pool()`, `assign_ids()` | 上游自动匿名化候选并产出 `<experience>`（`cue/lesson/evidence/confidence`） |
| **跨任务持久化改进状态库** | `harness2/core/library.py` | `Library` (`add()`, `context_dir()`, `rebuild_index()`, `retain()`, `forget()`) | 在工作区内生成真实 `INDEX.md` 与 `harnesses/<task>/EXPERIENCE.md` |
| **可编辑 Harness 表面与差异** | `harness2/core/tree.py` | `SurfaceSpec`, `read_tree()`, `write_tree()`, `validate()`, `diff_summary()` | EDCA 进一步叠加白名单校验（仅允许修改任务/工具/检索说明） |
| **证据树构建** | `harness2/core/context.py` | `build()`, `mission()`, `assert_tree_has_no_grader_verdicts()` | 将 `context/task.md`、`context/source/`、`context/library/` 传递给编辑器，绝不传入标准答案 |
| **编辑器基类** | `harness2/core/proposer.py` | `Proposer`, `Reply`, `ProposerError` | `learn/h2_adapter.py::EDCADeterministicProposer` 子类化（离线确定性编辑器，无需模型密钥） |
| **执行器 Substrate** | `harness2/substrate/opencode.py`, `harness2/substrate/codex.py` | `OpencodeSubstrate`, `OPENCODE_SURFACE`, `CodexSubstrate` | 官方执行器为 OpenCode / Codex；EDCA 不推定 Gemini/DeepSeek API 可直接替代，默认禁用付费模型调用 |
| **官方离线演示** | `harness2/demo.py`, `harness2/cli/demo.py` | `DemoAdapter`, `DemoProposer`, `main()` | 仅作 P0 基准验证（标注为 `upstream_demo` / `demo_only`） |

> **契约边界说明**：`learn/protocol.py` 中的 JSON Lines v1 协议（`task_type`、`evidence_ids`、`evidence_pack`、`validate_allowed_harness_diff`）以及 `/api/learn/*` 路由属于 **EDCA 新增契约**，并非上游 Harness² 原生 API。

---

## 三、P0 实测证据（官方 Demo + 自有离线任务真实接线 + 隔离边界）

### 3.1 官方无密钥 Demo（`execution_kind = "upstream_demo"`）

- 命令：`harness2-demo --output learn/artifacts/p0_upstream_demo --k 2`
- 结果：`Local demo: 2 tasks completed; 0 failed.`（`execution_count = 28`, `editor_calls = 32`，`ledger-2` 运行前 `library_entries_before = {"agg": 1, "seq": 1}`）
- 原始产物 SHA-256：
  - `learn/artifacts/p0_upstream_demo/demo.json`: `ae26f2fd3fd8aa79e90662e560dae575b745b8d0563bb5ff042f32089f7c4da3`
  - `learn/artifacts/p0_upstream_demo/library/k2/agg/accounting/INDEX.md`: `067bdd6f7bfab4d38df4fdbc969278d23a2677a242957c6d5ee3b4e961dbd06c`
  - `learn/artifacts/p0_upstream_demo/library/k2/agg/accounting/harnesses/ledger-1/EXPERIENCE.md`: `a340662a6e953d94e41536335b7beb950c84e83a836c114a3b92c281a40effa6`

### 3.2 EDCA 自有离线任务接入上游真实循环（`execution_kind = "real_h2_deterministic_adapter"`）

- 调用链路：Windows Python 3.9（`learn/worker.py::Harness2WorkerController`）→ `wsl -d Ubuntu -- bwrap` → Linux Python 3.12.16（`learn/worker_linux.py`）→ `learn/h2_adapter.py::run_edca_upstream_harness2()` → 上游 `harness2.core.schedule.run_domain()`
- 任务序列：`cross_task_probe`（Task 1 `edca-rank-snapshots-1` → Task 2 `edca-rank-downloads-2`，`mode=parallel, k=2, seed=7`）
- 实测结果（产物：`learn/artifacts/p0_edca_cross_task/response.json`，SHA-256：`9ce32f746143f5a7b87afb86b01d2021b6ea61c1291e8401ec5617b9ba2717dc`）：
  - `status`: `proposed`｜`adopted_label`: `agg1`｜端到端耗时：`2346.9 ms`｜付费调用：`0`（`$0.00`）
  - 变更差异（经宿主白名单独立复核）：仅修改 `['LongTermMEMORY.md', 'tool_descriptions/tool_guidance.md']`，未触碰 `guardrails.md` / `systemprompt.md` / `scripts/` / `plugin/`
  - 跨任务库读取痕迹：`library_index_exists = true`，`library_entries = ["edca-rank-downloads-2", "edca-rank-snapshots-1"]`；Task 2 全部 6 个阶段（`inv1/dom1/inv2/dom2/agg1/agg2`）均读取了 `harnesses/edca-rank-snapshots-1/EXPERIENCE.md`（`index_sha256 = 788441a4aa4befb7`）
  - 基线 vs 候选输出（Task 2 下载量净增）：
    - 基线错误输出：`[(206, 5000), (203, 590), (201, 120), (205, 50), (204, 50), (202, 0)]`
    - 候选正确输出：`[(201, 120), (203, 90), (204, 50), (205, 50), (202, -40)]`，`insufficient_history = [206]`

### 3.3 运行环境隔离实测边界

WSL 本身不充当隔离边界；工作进程强制运行于 `bwrap` 隔离沙箱内：
- **非特权执行**：`uid = 1000`
- **网络完全隔离**：`--unshare-net`，容器内连宿主本地代理 `127.0.0.1:7890` 均被拒绝（实测 `ConnectionRefusedError`）
- **只读根与代码挂载**：`--ro-bind` 挂载系统库、Python 3.12 运行时、上游 Harness² 与 `learn/`（实测写入报错 `OSError`）
- **禁止挂载敏感目录**：未挂载 `/mnt/c`（用户目录）、未挂载 `/mnt/d/EDCA_Desktop_Data`（EDCA 主库与密钥）、无 Docker socket、无 API 凭据（`--clearenv`），实测 `os.path.exists("/mnt/d/EDCA_Desktop_Data") == False` 且 `os.path.exists("/mnt/c") == False`
- **可丢弃临时工作区**：`--tmpfs /tmp` 与每次作业独立 ephemeral 目录，作业完成后自动清理
- **模型策略**：默认 `allow_paid_model_calls = False`，禁止运行上游默认的联网 OpenCode / 无沙箱 Codex 配置
