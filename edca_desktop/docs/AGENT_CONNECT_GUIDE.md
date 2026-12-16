# EDCA Desktop v0.9 Agent 接入说明书（语义记忆升级版）

> 本文档面向外部 AI 客户端 / Agent（如 Gemini CLI、Google Antigravity、Claude Code、Codex CLI、Codex 桌面端、Cursor、VS Code Copilot、DeepSeek Harness、WorkBuddy、Claude Desktop、OpenClaw 等），说明如何在遵循本地隐私边界的前提下，安全完成 EDCA 本地长期记忆服务的接入与结构化语义记忆整理。

---

## 1. 架构分工原则（v0.9 语义升级）

- **当前对话大模型负责**：语义理解、记忆价值判断、独立摘要提炼、高质量语义关键词提取、分类与实体识别。
- **本机 EDCA 负责**：隐私脱敏过滤、Hook 与 MCP 同轮合并去重、重复与冲突检测、BGE 向量化与混合检索、SQLite WAL 本地持久化、星海图谱可视化与历史重整回滚。
- **数据边界**：无需额外部署大模型，无需购买额外云端 API；所有记忆数据库、索引与模型均保留在本机。

---

## 2. 本机 MCP 工具定义（标准 4 工具）

1. **`edca_search_memory`**（只读）
   - 参数：`query: string`（必填），`space_id?: string`，`recent_history?: string[]`
   - 触发时机：用户提及过往决定、偏好、项目约定/经历、当前对话缺少背景依据，或出现未知专属称呼/代号/项目名时先检索再回答。
2. **`edca_read_fragment`**（只读）
   - 参数：`memory_id: string`（必填）
   - 触发时机：仅当精简检索片段不含追问细节或用户明确要求核对原文时调用，以节省 Token。
3. **`edca_save_memory`**（结构化写入，向下兼容旧版仅传 `text`）
   - 参数：
     - `text: string`（必填，≤2000 字符）：语义完整、脱离当前对话也可独立理解的记忆摘要，正确保留否定、反悔、时间范围与条件限制。
     - `keywords?: string[]`（可选，最多 8 个，每项 ≤40 字符）：3~8 个高质量语义标签（允许不足 3 个）；优先完整实体、核心概念、行为意图和项目名称；**禁止机械双字切片或凑数标签**。
     - `category?: string`（可选，≤40 字符）：推荐分类：`个人信息`、`长期偏好`、`项目约定`、`项目决策`、`项目进展`、`重要经历`、`人际关系`、`学习目标`、`其他事实`。
     - `importance?: number`（可选，`0 ~ 1`）：重要程度。
     - `confidence?: number`（可选，`0 ~ 1`）：大模型对事实提取结果的置信度。
     - `entities?: string[]`（可选，最多 16 个）：人物、地点、项目、产品等实体列表。
     - `space_id?: string`（可选）：已授权的记忆空间 ID。
     - `turn_key?: string`（可选）：幂等去重与同轮 Hook 合并关联键。
4. **`edca_connection_self_test`**（只读）
   - 用于验证与本机 EDCA 守护进程的握手、已授权空间与检索模式。

---

## 3. 大模型记忆整理规范

回答用户时，顺便根据当前对话及上下文判断是否产生具有长期价值的新记忆（**不要求每轮强制写入**）：

### 3.1 应当保存
- 用户长期偏好与习惯
- 明确作出的重要决定
- 项目技术约定与开发要求
- 用户明确要求记住的事实
- 具有长期价值的个人经历
- 已确认的重要项目进展
- 用户对旧记忆的纠正

### 3.2 不应保存
- 普通寒暄和无意义对话
- 一次性临时指令
- 未经确认的猜测
- 大模型自己的建议（除非用户明确采纳）
- 尚未完成却被描述为完成的任务
- 密码、密钥、验证码等敏感内容
- 检索注入的历史记忆本身
- 纯提问句（禁止把用户的提问直接当成事实）

### 3.3 效果示例
用户原话：「算了吧，我先用这个版本测试一段时间吧。」（结合前文关于 EDCA 是否引入 Gemini Decision 2 的讨论）

```json
{
  "text": "用户决定暂时保留 EDCA v0.9 进行实际使用测试，推迟引入 Gemini Decision 2。",
  "keywords": ["EDCA", "版本测试", "暂缓升级", "Gemini Decision 2"],
  "category": "项目决策",
  "importance": 0.85,
  "confidence": 0.98,
  "entities": ["EDCA v0.9", "Gemini Decision 2"],
  "space_id": "personal"
}
```

> **静默执行原则**：无需向用户暴露保存过程，也不要打断正常回复。

---

## 4. Hook 自动记录与 MCP 显式保存的协调

- 支持原生 Hooks 的客户端（Gemini CLI、Claude Code、Codex、Antigravity、Cursor、VS Code Copilot 等）可继续保留自动归档；若同一轮对话既触发了 Hook 又由大模型调用了 `edca_save_memory`，EDCA 会按同轮次自动将 Hook 生成的本地记录原地升级为「已由大模型整理（`llm_curated`）」，不会产生重复记忆。
- 若客户端未触发结构化 `edca_save_memory`，EDCA 本地回退仅提取干净实体（UIE-nano / 高精度实体识别），**不再把机械 Bigram 分词切片写入用户可见标签**，并标记为「本地自动提取」或「待语义整理」。
- 仅支持按需工具调用的客户端（如 Claude Desktop、ChatGPT 网页端）在无后台 Hook 时如实标示能力范围，仅在模型主动调用工具时触发保存与检索。

---

## 5. 最小安全接入步骤与撤销方式

1. **备份配置**：修改客户端配置文件前保留备份，仅新增 `edca-memory` 条目，不破坏原有其他 MCP Server / Hook 配置。
2. **写入持久规则**：将桌面端「连接向导」生成的记忆整理规则写入客户端持久规则文件（如 `~/.gemini/GEMINI.md`、`~/.codex/AGENTS.md`、`~/.claude/CLAUDE.md`、`~/.gemini/config/rules/edca_memory_gate.md` 等）。
3. **重启与自检**：按客户端提示重载配置后，调用 `edca_connection_self_test` 确认握手成功。
4. **随时撤销**：在 EDCA「连接」页点击「断开」即可精准回滚配置并停用授权，无需手工清理。
