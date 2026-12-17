# EDCA Recorder — 多 Agent 接入指南与提示词

**EDCA Recorder** 是一个纯本地运行的对话题目记录与标注软件（数据保存在 `D:\EDCA_Recorder\private\`，绝不上传外网）。
将下方任意一段提示词直接发送给你的 Agent（如 Antigravity、Claude Code、Cursor、Codex、DeepSeek Harness、WorkBuddy 等），即可让它自动接入并把每轮对话题目保存到本软件中。

---

## 方式一：MCP 自动接入提示词（推荐）

> 优点：标准 MCP 工具接入，即使 EDCA Recorder 前端窗口未打开，Agent 也能直接写入 `D:\EDCA_Recorder\private\events.jsonl`。

```markdown
请帮我接入本机对话题目记录工具 **EDCA Recorder**（纯本地运行，不上传外网）：

### 1. 本机路径信息
- **MCP 服务名称**：`edca-recorder`
- **启动命令**：`node`
- **参数**：`["D:\\EDCA_Recorder\\mcp_server.cjs"]`
- **工作目录**：`D:\EDCA_Recorder`

### 2. MCP 配置片段（请仅新增 `edca-recorder`，不要覆盖已有配置）
{
  "mcpServers": {
    "edca-recorder": {
      "command": "node",
      "args": ["D:\\EDCA_Recorder\\mcp_server.cjs"]
    }
  }
}

### 3. 日常记录规则（请写入你的规则/提示词中）
- 每当一轮实质性对话完成最终回答后，调用 `recorder_log_turn` 将本轮题目保存到 EDCA Recorder，用于后续人工标注“是否应检索记忆 / 是否应写入记忆”。
- 必填字段：`agent`（你的客户端名称）、`session`（当前会话 ID）、`query`（本轮用户提问）。
- 可选字段：`assistant`（最终公开回复摘要，严禁包含内部思考/thinking）、`context`（最近 1~16 轮简短前文）、`events`（若本轮调用了 `edca_search_memory` / `edca_save_memory` / `edca_read_fragment` 请按实际顺序附上）。
- 隐私红线：不要记录密码、API Key、验证码或内部推理过程。

配置完成后，请调用一次 `recorder_stats` 确认连通。
```

---

## 方式二：本地 HTTP / 命令行上报提示词（免配 MCP）

> 优点：不用改任何 MCP 配置文件，适合任意支持终端命令或 HTTP 请求的 Agent。

```markdown
你已获授权连接本机 **EDCA Recorder**（纯本地服务，地址 `http://127.0.0.1:47920/api/ingest`），用于保存我与你之间的对话题目，方便我在桌面前端查看并标注训练集。

### 记录方式
在每轮重要对话结束、准备收尾时，向 `POST http://127.0.0.1:47920/api/ingest` 发送 UTF-8 JSON（若服务未开启可改用下方 CLI 命令或静默跳过，不要影响正常回答）：

{
  "agent": "你的名称(如 antigravity / claude_code / cursor / workbuddy)",
  "session": "当前会话ID",
  "query": "本轮用户的原始问题",
  "assistant": "本轮最终公开回复摘要（不要含思考过程）",
  "context": [
    {"user": "上一轮用户提问", "assistant": "上一轮回复摘要"}
  ],
  "events": [
    {"op":"search_memory","query":"检索词","space_id":"personal","output":{"candidates":[{"memory_id":"示例ID","text":"实际返回片段"}]}}
  ]
}

### 备用命令行写入（无需前端开启）
"node" "D:\EDCA_Recorder\recorder.cjs" ingest --json "{\"agent\":\"my_agent\",\"session\":\"s1\",\"query\":\"用户提问\"}"

### 隐私约定
- 仅在用户本机 127.0.0.1 写入 `D:\EDCA_Recorder\private\events.jsonl`，严禁上传外网。
- 禁止记录密码、Token、API Key 或内部 thinking/reasoning。
```

---

## 方式三：一句话全局规则（贴进 Rules / System Prompt）

```text
【EDCA Recorder 自动记题规则】每当完成一轮实质性对话的最终回复后，请调用本机 MCP 工具 `recorder_log_turn`（或 POST `http://127.0.0.1:47920/api/ingest`）记录本轮题目：传入 `agent`、`session`、`query`、`assistant`（仅公开回复，禁传 thinking）、最近 16 轮 `context` 及本轮实际调用的 EDCA 工具 `events`。每项事件按实际顺序提供 op、call_id、time、returned_at、space_id、query 或 text 或 memory_id、脱敏的工具返回 output，缺失字段省略，禁止猜测或补查。不要记录密钥/密码/验证码。
```
