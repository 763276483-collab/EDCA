# EDCA v0.8 M1.3 一键交接 Agent 部署与执行手册

> **给接手本压缩包的执行 Agent（Gemini / 主控代理）**  
> 本目录已完整封存代码、读题提示词、`regression_60`、全新自审冻结的 `unseen_24`（12 组 / 24 题）、4 条独立冒烟题和固定随机种子（`seed=42`）划分。你只需按以下 5 步依次执行，即可在严格隔离的 `hydrogen` 子代理上跑完最高 382 次逻辑请求的全套 M1.3 实验并自动生成最终报告。

---

## 强制隔离铁律（执行前必读）

1. **单读题子代理**：只使用环境中的 `hydrogen` 子代理（若可命名也命名为 `hydrogen`），**严禁开启任何文件/网页/代码/工具权限**。
2. **唯一上下文**：交给 `hydrogen` 的上下文仅允许包含两部分：
   - 系统提示词：`prompts/EDCA-Hydrogen-Reader.md` 全文（一字不改）
   - 用户输入：`requests/outbox/{request_id}.json` 的纯 5 字段 JSON（`now` / `recent` / `question` / `records` / `format`）
3. **绝对禁止泄漏**：`AGENT_DEPLOY_RUNBOOK.md`、`data/`、`retrieval/`、`requests/*_requests.jsonl`、`scores/`、父会话内容、条件名（N/V/K2/K3/F）、金标答案与旧报告**一律不得进入 `hydrogen` 上下文**。
4. **串行逐请求清空上下文**：每次调用前重建干净会话；已完成的请求不得因答案不理想而重试；若宿主强制继承父会话或无法阻断工作区访问，立即停止宣称独立评测并写明限制。
5. **先填身份登记**：开工后把实际观测到的 `hydrogen` 底层模型名、版本、隔离方式、工具权限及可观测 Token 字段写入 `manifest/runtime_identity.json`。

---

## 一键部署与分阶段执行命令

### 第 1 步：解压与本地零调用自检（消耗 0 次 Hydrogen）

```bash
unzip edca_v08_m1_3.zip
cd edca_v08_m1_3

# 运行 13 项本地硬性单测 + 封存 SHA-256 校验
python3 deploy_agent.py init-check
```

### 第 2 步：冻结本地 Fixed-D 混合检索与 M12_B 参照（消耗 0 次 Hydrogen）

```bash
# 生成 retrieval/regression_60_fixed_d.json 与 retrieval/unseen_24_fixed_d.json
python3 deploy_agent.py prepare-retrievals --bge-path BAAI/bge-small-zh-v1.5
```

### 第 3 步：按顺序推进 7 个阶段（总上限 382 次逻辑请求，支持任意断点续跑）

本工程内置两种 `hydrogen` 调度模式，按你的宿主环境二选一：

#### 模式 A：Agent 原生子代理文件队列模式（默认，无需任何外部 API Key）
1. 运行某阶段导出待处理脱敏请求到 `requests/outbox/*.json`：
   ```bash
   python3 deploy_agent.py dispatch --stage 0   # Stage 0: 4 条独立冒烟（累计 <= 4）
   ```
2. 逐个读取 `requests/outbox/{request_id}.json`，每次新建一个干净的 `hydrogen` 子代理会话（系统提示词 = `prompts/EDCA-Hydrogen-Reader.md`，用户消息 = 该 JSON 全文），把原始回复和实际用量写入 `predictions/inbox/{request_id}.json`：
   ```json
   {
     "status": "ok",
     "raw_text": "{\"act\":\"answer\",\"reply\":\"...\",\"refs\":[\"r3\"]}",
     "usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0},
     "reader_wall_ms": 1234.5,
     "retries": 0
   }
   ```
3. 再次运行同一条 `dispatch` 命令，自动校验 JSON / 编号、落盘 `predictions/` 与 `usage/`，并跳过已完成哈希：
   ```bash
   python3 deploy_agent.py dispatch --stage 0
   python3 deploy_agent.py status
   ```

#### 模式 B：CLI 桥接命令模式（如果你已有本地命令行脚本调用 Hydrogen）
```bash
python3 deploy_agent.py dispatch --stage 0 --cmd python3 /path/to/your_hydrogen_bridge.py
```

#### 依次推进全部 7 个阶段（严格按执行单第 6 节顺序与上限）
- `--stage 0`：4 条独立冒烟（上限 4，检查格式与跨请求零串联后再继续）
- `--stage 1`：回归先导 12 题 × `{N, V, K2, K3}`（48 次，累计 52；先查格式/越界/隔离，不看分数择优停跑）
- `--stage 2`：剩余回归 48 题 × `{N, V, K2, K3}`（192 次，累计 244）
- `--stage 3`：陌生 24 题 × `{N, V, K2, K3}`（96 次，累计 340）
- `--stage 4`：陌生 12 题 × 完整历史 `{F}`（12 次，累计 352）
- `--stage 5`：同一批陌生 12 题 × 自然回复 `{N, K2}`（24 次，累计 376）
- `--stage 6`：复用 H09 真实首轮追问结果 × 两条独立分支（会展中心 / 博物馆）× `{V, K2, K3}`（最多 6 次，累计 **382**；需带 `--bge-path`）

### 第 4 步：三层自动评分、匿名盲评队列与报告生成

```bash
python3 deploy_agent.py score
```
- 自动产出 `scores/scored_records.jsonl`、`scores/m1_3_summary.json`、`REPORT.md`、`CONCLUSION.md`。
- 若 `scores/blind_review_queue.jsonl` 非空，由父代理在**隐藏条件名、排名与得分**的盲审条目上逐条裁决并写入 `scores/blind_review_judgments.jsonl`（严禁让 Hydrogen 自评），随后重跑 `python3 deploy_agent.py score` 合并最终分数。

### 第 5 步：只读独立复算与最终打包交付前核查

```bash
# 核查同题跨条件快照一致、零泄漏、K3严格保留K2前缀、全部refs回溯原文、字符严格守恒、逻辑调用<=382
python3 deploy_agent.py recompute
```
