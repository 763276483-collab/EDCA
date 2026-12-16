# EDCA Desktop v0.9 语义记忆系统升级报告（更新说明 · 真实测试报告 · 回滚方案）

> 版本：`v0.9.1`（向后兼容 v0.9 / v0.8 数据与旧版 MCP 客户端）  
> 核心目标：将“机械 Bigram 切片生成用户关键词”彻底替换为“已接入的对话大模型负责语义理解与结构化整理，EDCA 负责本地存储、隐私脱敏、去重冲突检测、Hook+MCP 协同、BGE 混合检索与管理”的架构，不引入任何额外本地模型或付费外部 API。

---

## 一、更新说明

### 1. 架构调整与职责分离
- **底层词法分词与用户语义标签彻底解耦**：
  - `edca_v08/edca/tokenizer.py` 中的中文 Bigram 滑动双字切片**仅保留在底层词法检索打分路径**（`core/retrieval_service.py` 的 `retrieve_k2_pack`），不再污染 `memories.keywords`、星海图谱标签或前端展示。
  - 新增 `core/semantic.py`：集中定义推荐的 9 大记忆分类（`个人信息`、`长期偏好`、`项目约定`、`项目决策`、`项目进展`、`重要经历`、`人际关系`、`学习目标`、`其他事实`）、4 种整理状态（`llm_curated` / `local_auto` / `pending_semantic` / `user_confirmed`）、噪声标签黑名单、严格字段校验器（拒绝纯疑问句、越界数值、超长数组、敏感凭据标签）、高精度本地降级实体提取（零 Bigram 切片）以及重复/冲突检测逻辑。

### 2. SQLite 数据模型无损升级与自动备份
- `core/db.py`：
  - **自动迁移前备份**：检测到旧版 SQLite 数据库缺少语义升级列时，在执行 `ALTER TABLE` 之前自动执行 WAL checkpoint 并将数据库完整复制到 `<db_path>.bak.<YYYYMMDD_HHMMSS>`，同时在 `/api/health` 中暴露 `migration_backup_path`。
  - **新增语义字段（全部可空/带安全默认值，兼容旧记录）**：`category`、`importance`、`confidence`、`entities_json`、`curation_status`、`turn_key`、`session_id` 及索引 `idx_mem_turn_key`。
  - **新增历史重整持久化表**：`re_curation_jobs`（任务断点、范围、授权状态）与 `re_curation_snapshots`（逐批完整修改前快照，含原 `vector_json`、`summary`、`keywords`、`category` 等，用于一键回滚）。
  - 新增 `update_memory_metadata()`：支持人工修改标签/分类/重要度/实体，**摘要未变时直接保留原 BGE 向量**，避免无意义的向量重算。

### 3. MCP 写入接口升级与 Hook + MCP 同轮协同
- `core/mcp_server.py`（`core/remote_mcp_server.py` 自动复用）：
  - 扩展 `edca_save_memory` 参数定义，新增可选字段：`keywords`（0~8 个语义标签）、`category`、`importance`（0~1）、`confidence`（0~1）、`entities`（0~16 个实体），保留 `text`、`space_id`、`turn_key` 并完全兼容旧版仅传 `{text}` 的客户端。
  - 后端严格校验类型、范围、长度与未知键；纯疑问句直接以 JSON-RPC `-32602` 拒绝；写入前统一经过 `privacy.py` 敏感信息脱敏。
- `core/retrieval_service.py`：
  - 实现 **Hook 与 MCP 同轮协同去重**：
    - 当 Hook 先自动写入 `local_auto` / `pending_semantic` 草稿，随后同轮 MCP 提交结构化记忆时，**原地升级**该记录为 `llm_curated`（返回 `merged_from_hook: true` 与 `memory_updated`），不产生重复记忆，完整保留原 `source_message_id` 与 `verbatim_quote`。
    - 当 MCP 先写入 `llm_curated` 记忆，随后同轮 Hook 到达时，幂等归档原始消息并跳过重复生成记忆（返回 `skipped_duplicate_hook: true`）。
  - 检索召回 `retrieve_k2_pack` 同时把 `keywords`、`entities`、`category` 纳入词法匹配增强范围。

### 4. Agent 接入规范同步
- 同步更新 `core/adapters/registry.py`（`EDCA_AGENT_RULE_SNIPPET` 桌面端自动生成的连接提示词与客户端指令模板）、`docs/AGENT_CONNECT_GUIDE.md` 以及 Web 端 `server.ts` 中的提示词模板，统一写入：
  - 应当保存 / 不应保存规则（不把寒暄、临时指令、纯提问、大模型未采纳建议、敏感密钥写入长期记忆）；
  - 9 大推荐分类与高质量语义标签提取规范（保留否定、反悔、时间范围与条件限制，禁止字符切片）；
  - 与自动记录 Hook 的同轮协同约定。

### 5. 历史记忆批量语义重整（可选 · 分批 · 可暂停 · 可回滚）
- 新增后端引擎 `core/recuration.py`、守护进程接口 `core/daemon.py`（`/api/recuration/jobs` 及 `pause` / `resume` / `next-batch` / `preview` / `apply` / `rollback`）、Web 端镜像接口 `server.ts`，以及前端页面 `src/pages/ReCuratePage.tsx`（挂载于顶部「会话整理 → 历史重整」子标签）。
- 隐私与安全护栏：
  - **未明确勾选外部授权时绝不生成外发大模型提示词**（`export_prompt = null`）；
  - 支持按空间与状态（待语义整理与本地自动提取 / 疑似低质量标签 / 全部）分批拉取，支持随时暂停与断点续跑；
  - 提供修改前/后对比预览、重复与冲突提示、`保留原 BGE 向量` / `增量重算向量` 显式标示；
  - 必须显式确认（`confirmed=true`）才落库，落库时保存完整快照并保留原 `memory_id`、`source_message_id`、`recorded_at`、`source_agent` 与版本链，支持按批次一键回滚。

### 6. 星海图谱与前端记忆详情升级
- `src/components/MemoryStarfield.tsx`：节点标签优先展示 `fusion.topic` → `entities[0]` → `keywords[0]` → 摘要片段；悬停卡片展示分类、整理状态、重要度与清晰语义标签。
- `server.ts`：星海图谱关联边仅基于洁净的 `entities` + 语义 `keywords` 与融合谱系构建，彻底消除停用词虚连接。
- `src/App.tsx`：
  - 节点详情页清晰展示分类、整理状态（已由大模型整理 / 本地自动提取 / 待语义整理 / 用户手动确认）、重要度、置信度、核心实体与语义标签；
  - 支持内联**编辑标签**（增删标签、修改分类、重要度与核心实体，通过 `PATCH /api/memories/:id/metadata` 保存并保留原向量）；
  - 记忆索引列表新增**「待整理」**筛选；手动新增记忆弹窗支持可选填写分类与语义标签。

---

## 二、真实测试报告

> **诚实边界声明**：以下所有测试均在当前容器沙盒内针对真实的本地 Python 守护进程、真实 SQLite 数据库、真实 MCP stdio JSON-RPC 子进程、真实 Node.js Express Web 服务及 TypeScript/Vite 构建器执行。**未在外部真实商业客户端（Codex / Claude Code / Gemini CLI / Cursor / ChatGPT 桌面端）中进行真机端到端联调**，此类真机联调需在用户本机环境接入对应客户端后实际验证。

### 1. Python 核心与 MCP 自动化测试全量结果
- 执行命令：`python3 -m unittest discover -s edca_desktop/tests -p "test_*.py" -v`
- 执行结果：**共运行 29 项测试，28 项通过（OK），1 项跳过（Skipped），0 项失败**。
  - 新增 `tests/test_semantic_upgrade.py`（5 项全部通过）：
    1. `test_01_structured_mcp_save_validation_and_search`：验证升级版 MCP `edca_save_memory` 写入结构化记忆（含 Gemini Decision 2 暂缓升级案例）、拒绝超界 `importance=1.5` / 超量 `keywords`（9 个）/ 纯疑问句 / 未知字段（均返回 JSON-RPC `-32602`），以及通过语义标签 `暂缓升级` 成功检索。
    2. `test_02_legacy_mcp_compat_and_zero_bigram_pollution`：验证旧版仅传 `{text}` 兼容写入、自动脱敏 API Key、且 `keywords` 中零 Bigram 噪声碎片（如 `算了`、`先用`、`这个`、`不是`）。
    3. `test_03_hook_and_mcp_same_turn_coordination_both_orders`：验证 Hook→MCP 原地升级（`merged_from_hook=True`，仅 1 条记忆）、MCP→Hook 跳过重复（`skipped_duplicate_hook=True`）以及助手建议不自动提升为用户事实。
    4. `test_04_automatic_backup_before_legacy_schema_migration`：验证打开旧版 SQLite 数据库时自动生成 `*.bak.<timestamp>` 备份并无损完成列迁移。
    5. `test_05_manual_tag_edit_and_historical_recuration_lifecycle_with_rollback`：验证 `PATCH /api/memories/<id>/metadata` 人工改标签不破坏原向量，以及历史重整完整生命周期（创建任务 → 未授权屏蔽外发提示词 → 暂停拦截 → 恢复 → 预览变更与向量保留标示 → 未确认拒绝应用 → 确认应用保留原 `memory_id`/`recorded_at`/`source_agent`/向量 → 一键回滚完整恢复）。
  - 原有回归套件（`test_antigravity_mcp_and_hooks.py`、`test_curation.py`、`test_desktop_core.py`、`test_remote_mcp_chatgpt.py`）：23 项通过，1 项跳过。
  - 跳过项说明：`test_05_local_bge_and_uie_integration_and_ui_serving` 因当前沙盒 Python 环境未安装 ONNX/sentence-transformers/PaddleNLP 运行时包而自动跳过（`bge=unavailable, uie=unavailable`）。
  - 性能基准（`test_04_hot_retrieval_1000_items_latency`）：1,000 条记忆词法热检索 20 次平均耗时 ~71.5ms，P50 ~57.4ms，P95 ~127.9ms。

### 2. 前端编译、类型检查与 Web 后端实时接口验证
- **TypeScript 类型检查（`tsc --noEmit -p edca_desktop/tsconfig.json`）**：通过（0 errors）。
- **Vite 生产构建（`npm run build`）**：通过。
- **Web 后端实时 HTTP 冒烟验证（`http://127.0.0.1:3000`）**：
  - `GET /api/memories/graph`：返回 27 个节点与 37 条关联边，所有节点均包含语义元数据字段，所有关联边 `shared_terms` 零 Bigram 停用词污染。
  - `PATCH /api/memories/<id>/metadata`：人工增删标签并切换分类后立即更新为 `user_confirmed`，可正常回写。
  - `/api/recuration/jobs` 全链路（创建 → 未授权屏蔽提示词 → 授权拉取 → 变更预览 `preserve_existing` → 确认应用 → 一键回滚）：全部返回预期状态与数量。

---

## 三、回滚方案

### 1. 历史记忆批量重整回滚（秒级、无需停服）
- **界面操作**：进入「会话整理 → 历史重整」，选择对应重整任务，点击顶部「回滚最近批次」或在「已提交批次快照」列表中点击任意批次旁的「回滚」按钮。
- **接口操作**：调用 `POST /api/recuration/jobs/<job_id>/rollback`（可选传 `{"batch_index": N}` 指定回滚某批）。系统将从 `re_curation_snapshots` 完整恢复该批次记忆的修改前 `summary`、`keywords`、`category`、`importance`、`confidence`、`entities`、`curation_status` 与 `vector_json`。

### 2. SQLite 数据库 schema 迁移前备份恢复
- 首次启动升级版守护进程迁移旧库时，EDCA 已自动在同一数据目录下生成备份文件：
  `<EDCA_DATA_DIR>/edca_main.db.bak.<YYYYMMDD_HHMMSS>`（可通过 `GET /api/health` 查看 `migration_backup_path`）。
- 如需彻底回退数据库：
  1. 退出 EDCA Desktop 后台服务（确保无进程占用 SQLite WAL 文件）。
  2. 将当前的 `edca_main.db`、`edca_main.db-wal`、`edca_main.db-shm` 移至临时归档目录。
  3. 将 `edca_main.db.bak.<时间戳>` 复制并重命名为 `edca_main.db`。
  4. 启动旧版本 EDCA Desktop 即可恢复升级前完整状态。

### 3. 代码与客户端配置回退
- 本次新增的 `edca_save_memory` 字段均为可选，与旧版客户端完全兼容。如需回退代码，使用 `git checkout` / `git revert` 回退本次升级提交并重新执行 `npm run build` 即可；各 Agent 客户端中的规则提示词可在「连接」页重新复制旧版模板或手动移除相关指令段落。
