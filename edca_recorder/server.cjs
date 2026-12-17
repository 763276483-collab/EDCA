'use strict';

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const core = require('./core.cjs');

const HOST = '127.0.0.1';
const PORT = Number(process.env.EDCA_RECORDER_PORT || 47920);
const PUBLIC_DIR = path.join(__dirname, 'public');

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
};

const watcher = new core.CodexWatcher(turn => {
  console.log(`[watcher] 已记录 ${turn.id} (${turn.events.map(v => v.op).join(',') || 'no_edca_event'})`);
});

// Start Codex watcher automatically unless disabled


function buildAgentPrompts() {
  const appDir = __dirname;
  const nodeExe = process.execPath;
  const mcpScript = path.join(appDir, 'mcp_server.cjs');
  const cliScript = path.join(appDir, 'recorder.cjs');
  const apiUrl = `http://${HOST}:${PORT}/api/ingest`;

  const mcpPrompt = `请帮我接入本机对话题目记录工具 **EDCA Recorder**（纯本地运行，不上传外网）：

### 1. 本机路径信息
- **MCP 服务名称**：\`edca-recorder\`
- **启动命令**：\`${nodeExe}\`
- **参数**：\`["${mcpScript.replace(/\\/g, '\\\\')}"]\`
- **工作目录**：\`${appDir}\`

### 2. MCP 配置片段（请仅新增 \`edca-recorder\`，不要覆盖已有配置）
\`\`\`json
{
  "mcpServers": {
    "edca-recorder": {
      "command": "${nodeExe.replace(/\\/g, '\\\\')}",
      "args": ["${mcpScript.replace(/\\/g, '\\\\')}"]
    }
  }
}
\`\`\`

### 3. 日常记录规则（请写入你的规则/提示词中）
- 每当一轮实质性对话完成最终回答后，调用 \`recorder_log_turn\` 将本轮题目保存到 EDCA Recorder，用于后续人工标注“是否应检索记忆 / 是否应写入记忆”。
- 必填字段：\`agent\`（你的客户端名称）、\`session\`（当前会话 ID）、\`query\`（本轮用户提问）。
- 可选字段：\`assistant\`（最终公开回复摘要，严禁包含内部思考/thinking）、\`context\`（最近 1~16 轮简短前文）、\`events\`（若本轮调用了 \`edca_search_memory\` / \`edca_save_memory\` / \`edca_read_fragment\` 请按顺序如实附上每次调用的 call_id、time、returned_at、space_id、query 或 text 或 memory_id，以及脱敏后的原始工具返回 output，缺失字段留空，禁止填入思考过程）。
- 隐私红线：不要记录密码、API Key、验证码或内部推理过程。

配置完成后，请调用一次 \`recorder_stats\` 确认连通。`;

  const httpPrompt = `你已获授权连接本机 **EDCA Recorder**（纯本地服务，地址 \`${apiUrl}\`），用于保存我与你之间的对话题目，方便我在桌面前端查看并标注训练集。

### 记录方式（无需配置 MCP，直接调用本地 HTTP 接口即可）
在每轮重要对话结束、准备收尾时，向 \`POST ${apiUrl}\` 发送 UTF-8 JSON（失败时静默跳过，不要影响正常回答）：

\`\`\`json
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
\`\`\`

### 也可使用命令行直接记录（即使前端未打开也能写入）
\`\`\`bash
"${nodeExe}" "${cliScript}" ingest --json "{\\"agent\\":\\"my_agent\\",\\"session\\":\\"s1\\",\\"query\\":\\"用户提问\\"}"
\`\`\`

### 隐私约定
- 仅在用户本机 \`127.0.0.1\` 写入 \`${core.EVENTS_FILE}\`，严禁上传外网。
- 禁止记录密码、Token、API Key 或内部 thinking/reasoning。`;

  const oneLineRule = `【EDCA Recorder 自动记题规则】每当完成一轮实质性对话的最终回复后，请调用本机 MCP 工具 \`recorder_log_turn\`（或 POST \`${apiUrl}\`）记录本轮题目：传入 \`agent\`、\`session\`、\`query\`、\`assistant\`（仅公开回复，禁传 thinking）、最近 16 轮 \`context\` 及本轮实际调用的 EDCA 工具 \`events\`。每项事件按实际顺序提供 op、call_id、time、returned_at、space_id、query 或 text 或 memory_id、脱敏的工具返回 output，缺失字段省略，禁止猜测或补查。不要记录密钥/密码/验证码。`;

  return {
    api_url: apiUrl,
    node_exe: nodeExe,
    mcp_script: mcpScript,
    cli_script: cliScript,
    data_dir: core.DATA_DIR,
    prompts: {
      mcp: mcpPrompt,
      http: httpPrompt,
      rule: oneLineRule,
    },
  };
}

function sendJson(res, status, data) {
  const body = Buffer.from(JSON.stringify(data), 'utf8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': body.length,
    'Cache-Control': 'no-store',
  });
  res.end(body);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', chunk => {
      total += chunk.length;
      if (total > 2 * 1024 * 1024) {
        reject(new Error('请求体过大（超过 2MB）'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8').trim();
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new Error('无效的 JSON 请求体'));
      }
    });
    req.on('error', reject);
  });
}

function serveStatic(reqPath, res) {
  let cleanPath = reqPath === '/' ? '/index.html' : reqPath;
  cleanPath = path.normalize(cleanPath).replace(/^(\.\.[\/\\])+/, '');
  const fullPath = path.join(PUBLIC_DIR, cleanPath);
  if (!fullPath.startsWith(PUBLIC_DIR) || !fs.existsSync(fullPath) || fs.statSync(fullPath).isDirectory()) {
    res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('Not Found');
    return;
  }
  const ext = path.extname(fullPath).toLowerCase();
  const content = fs.readFileSync(fullPath);
  res.writeHead(200, {
    'Content-Type': MIME_TYPES[ext] || 'application/octet-stream',
    'Content-Length': content.length,
    'Cache-Control': 'no-cache',
  });
  res.end(content);
}

const server = http.createServer(async (req, res) => {
  const urlObj = new URL(req.url, `http://${HOST}:${PORT}`);
  const pathname = urlObj.pathname;
  const method = req.method || 'GET';

  // Allow localhost CORS for local web agents / tools
  const origin = req.headers.origin || '';
  if (/^https?:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(origin)) {
    res.setHeader('Access-Control-Allow-Origin', origin);
    res.setHeader('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS');
    res.setHeader('Access-Control-Allow-Headers', 'Content-Type');
  }
  if (method === 'OPTIONS') {
    res.writeHead(204);
    res.end();
    return;
  }

  try {
    if (pathname === '/api/health' && method === 'GET') {
      return sendJson(res, 200, { ok: true, service: 'edca-recorder', schema_version:2, context_limit:16, port: PORT });
    }

    if (pathname === '/api/status' && method === 'GET') {
      return sendJson(res, 200, {
        ok: true,
        host: HOST,
        port: PORT,
        stats: core.getStats(),
        watcher: watcher.status(),
        autostart: core.getAutostartStatus(),
      });
    }

    if (pathname === '/api/autostart' && method === 'POST') {
      const body = await readJsonBody(req);
      const current = core.getAutostartStatus();
      const target = typeof body.enabled === 'boolean' ? body.enabled : !current.enabled;
      const autostart = core.setAutostart(target);
      return sendJson(res, 200, { ok: true, autostart });
    }

    if (pathname === '/api/turns' && method === 'GET') {
      const filter = urlObj.searchParams.get('filter') || 'all';
      const agent = urlObj.searchParams.get('agent') || 'all';
      const q = urlObj.searchParams.get('q') || '';
      const limit = Number(urlObj.searchParams.get('limit') || 500);
      const turns = core.listTurns({ filter, agent, q, limit });
      return sendJson(res, 200, { ok: true, turns, stats: core.getStats() });
    }

    if (pathname === '/api/ingest' && method === 'POST') {
      const body = await readJsonBody(req);
      const result = core.ingestTurn(body);
      return sendJson(res, result.duplicate ? 200 : 201, {
        ok: true,
        id: result.turn.id,
        duplicate: result.duplicate,
        turn: result.turn,
      });
    }

    if (pathname === '/api/labels' && method === 'POST') {
      const body = await readJsonBody(req);
      const record = core.saveLabel(body);
      return sendJson(res, 200, { ok: true, label: record, stats: core.getStats() });
    }

    if (pathname.startsWith('/api/turns/') && method === 'DELETE') {
      const id = decodeURIComponent(pathname.slice('/api/turns/'.length));
      const result = core.deleteTurn(id);
      return sendJson(res, result.deleted ? 200 : 404, { ok: result.deleted, ...result, stats: core.getStats() });
    }

    if (pathname === '/api/export' && method === 'POST') {
      const result = core.exportTrain();
      return sendJson(res, 200, { ok: true, ...result, stats: core.getStats() });
    }

    if (pathname === '/api/watcher/toggle' && method === 'POST') {
      if (watcher.running) {
        watcher.stop();
      } else {
        watcher.start();
      }
      return sendJson(res, 200, { ok: true, watcher: watcher.status() });
    }

    if (pathname === '/api/prompts' && method === 'GET') {
      return sendJson(res, 200, { ok: true, ...buildAgentPrompts() });
    }

    if (pathname.startsWith('/api/')) {
      return sendJson(res, 404, { ok: false, error: 'Unknown API route' });
    }

    return serveStatic(pathname, res);
  } catch (err) {
    return sendJson(res, 400, { ok: false, error: String(err.message || err) });
  }
});

server.on('error', err => {
  if (err && err.code === 'EADDRINUSE') {
    // Another EDCA Recorder instance is already serving on this port
    watcher.stop();
    process.exit(0);
  }
  console.error('EDCA Recorder 启动失败:', err);
  process.exit(1);
});

server.listen(PORT, HOST, () => {
  if(process.env.EDCA_RECORDER_NO_WATCH!=='1') watcher.start();
  console.log(`EDCA Recorder 已启动: http://${HOST}:${PORT}`);
  console.log(`数据目录: ${core.DATA_DIR}`);
});

function shutdown() {
  watcher.stop();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 1000).unref();
}

process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
