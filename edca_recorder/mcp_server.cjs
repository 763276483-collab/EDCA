'use strict';

const core = require('./core.cjs');

const SERVER_INFO = {
  name: 'edca-recorder',
  version: '0.2.0',
};

const TOOLS = [
  {
    name: 'recorder_log_turn',
    description:
      '将当前一轮对话题目记录到本机 EDCA Recorder（用于后续人工标注是否需要检索/写入记忆，严禁包含思考过程或敏感凭据）。',
    inputSchema: {
      type: 'object',
      properties: {
        agent: {
          type: 'string',
          description: '来源 Agent 名称，例如 antigravity / claude_code / cursor / codex / deepseek_harness / workbuddy',
        },
        session: {
          type: 'string',
          description: '当前会话或对话标识（用于训练时按 session 划分，防止数据泄露）',
        },
        query: {
          type: 'string',
          description: '本轮用户输入的原始问题（将自动做基础敏感信息脱敏）',
        },
        assistant: {
          type: 'string',
          description: '可选：本轮最终公开回复摘要（切勿传入 thinking/reasoning）',
        },
        context: {
          type: 'array',
          description: '可选：最近 1~16 轮前文上下文',
          items: {
            type: 'object',
            properties: {
              user: { type: 'string' },
              assistant: { type: 'string' },
            },
          },
        },
        prediction:{type:'object',description:'仅原始预测，不填人工结论'},
        events: {
          type: 'array',
          description: '可选：本轮实际调用过的 EDCA 记忆工具记录',
          items: {
            type: 'object',
            properties: {
              op: { type: 'string', enum: ['search_memory', 'save_memory', 'read_fragment'] },
              source: { type: 'string', enum: ['direct', 'code_hint'] },
              candidate_output_seen: { type: 'boolean' },
              candidates: { anyOf:[{type:'string'},{type:'array',items:{type:'object'}}] },
              ...Object.fromEntries(['query','text','space_id','memory_id','call_id','time','returned_at','error','retrieval_mode','status'].map(k=>[k,{type:'string'}])),
              truncated:{type:'boolean'},output:{description:'EDCA 实际返回的 JSON 对象或序列化内容',anyOf:[{type:'object'},{type:'string'}]},
            },
            required: ['op'],
          },
        },
      },
      required: ['query'],
    },
  },
  {
    name: 'recorder_list_turns',
    description: '查看本机 EDCA Recorder 最近保存的对话题目与标注状态。',
    inputSchema: {
      type: 'object',
      properties: {
        filter: {
          type: 'string',
          enum: ['all', 'unlabeled', 'labeled', 'skipped'],
          description: '按状态筛选，默认 all',
        },
        limit: {
          type: 'integer',
          description: '最多返回条数，默认 20',
        },
      },
    },
  },
  {
    name: 'recorder_stats',
    description: '获取本机 EDCA Recorder 的统计数量与本地数据文件路径。',
    inputSchema: {
      type: 'object',
      properties: {},
    },
  },
];

function sendMessage(msg) {
  const payload = JSON.stringify(msg) + '\n';
  process.stdout.write(Buffer.from(payload, 'utf8'));
}

function sendResult(id, result) {
  sendMessage({ jsonrpc: '2.0', id, result });
}

function sendError(id, code, message) {
  sendMessage({ jsonrpc: '2.0', id, error: { code, message } });
}

function handleRequest(req) {
  const { id, method, params = {} } = req;

  if (method === 'notifications/initialized' || method === 'initialized') {
    return;
  }

  if (method === 'initialize') {
    sendResult(id, {
      protocolVersion: params.protocolVersion || '2024-11-05',
      capabilities: { tools: {} },
      serverInfo: SERVER_INFO,
    });
    return;
  }

  if (method === 'ping') {
    sendResult(id, {});
    return;
  }

  if (method === 'tools/list') {
    sendResult(id, { tools: TOOLS });
    return;
  }

  if (method === 'tools/call') {
    const name = params.name;
    const args = params.arguments || {};
    try {
      if (name === 'recorder_log_turn') {
        const res = core.ingestTurn(args);
        sendResult(id, {
          content: [
            {
              type: 'text',
              text: JSON.stringify(
                {
                  ok: true,
                  id: res.turn.id,
                  duplicate: res.duplicate,
                  agent: res.turn.agent,
                  saved_to: core.EVENTS_FILE,
                },
                null,
                2
              ),
            },
          ],
        });
        return;
      }

      if (name === 'recorder_list_turns') {
        const rows = core.listTurns({
          filter: args.filter || 'all',
          limit: Math.min(100, Number(args.limit) || 20),
        });
        sendResult(id, {
          content: [
            {
              type: 'text',
              text: JSON.stringify(
                rows.map(r => ({
                  id: r.id,
                  agent: r.agent,
                  time: r.time,
                  query: r.query,
                  status: r.status,
                  events: (r.events || []).map(e => e.op),
                  label: r.label,
                })),
                null,
                2
              ),
            },
          ],
        });
        return;
      }

      if (name === 'recorder_stats') {
        sendResult(id, {
          content: [{ type: 'text', text: JSON.stringify(core.getStats(), null, 2) }],
        });
        return;
      }

      sendError(id, -32601, `Unknown tool: ${name}`);
    } catch (err) {
      sendResult(id, {
        isError: true,
        content: [{ type: 'text', text: `Error: ${err.message || err}` }],
      });
    }
    return;
  }

  if (id !== undefined && id !== null) {
    sendError(id, -32601, `Method not found: ${method}`);
  }
}

let buffer = Buffer.alloc(0);

process.stdin.on('data', chunk => {
  buffer = Buffer.concat([buffer, chunk]);
  while (true) {
    // Support both newline-delimited JSON and LSP-style Content-Length headers
    const strStart = buffer.subarray(0, Math.min(buffer.length, 32)).toString('utf8');
    if (strStart.startsWith('Content-Length:')) {
      const sepIdx = buffer.indexOf('\r\n\r\n');
      if (sepIdx === -1) break;
      const header = buffer.subarray(0, sepIdx).toString('utf8');
      const match = /Content-Length:\s*(\d+)/i.exec(header);
      if (!match) {
        buffer = buffer.subarray(sepIdx + 4);
        continue;
      }
      const len = parseInt(match[1], 10);
      const bodyStart = sepIdx + 4;
      if (buffer.length < bodyStart + len) break;
      const bodyStr = buffer.subarray(bodyStart, bodyStart + len).toString('utf8');
      buffer = buffer.subarray(bodyStart + len);
      try {
        handleRequest(JSON.parse(bodyStr));
      } catch (err) {
        sendError(null, -32700, `Parse error: ${err.message}`);
      }
    } else {
      const nlIdx = buffer.indexOf(10);
      if (nlIdx === -1) break;
      const line = buffer.subarray(0, nlIdx).toString('utf8').trim();
      buffer = buffer.subarray(nlIdx + 1);
      if (!line) continue;
      try {
        handleRequest(JSON.parse(line));
      } catch (err) {
        sendError(null, -32700, `Parse error: ${err.message}`);
      }
    }
  }
});

process.stdin.on('end', () => process.exit(0));
