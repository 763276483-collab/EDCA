'use strict';

const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');

async function waitForHealth(port, timeoutMs = 6000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/api/health`);
      if (res.ok) return;
    } catch {
      // retry
    }
    await new Promise(r => setTimeout(r, 150));
  }
  throw new Error('Server did not start in time');
}

async function testHttpServer(tmpDir) {
  const port = 47991;
  const child = spawn(process.execPath, [path.join(__dirname, 'server.cjs')], {
    env: {
      ...process.env,
      EDCA_RECORDER_PORT: String(port),
      EDCA_RECORDER_DATA_DIR: tmpDir,
      EDCA_RECORDER_NO_WATCH: '1',
    },
    windowsHide: true,
  });
  let stderr = '';
  child.stderr.on('data', d => (stderr += d.toString('utf8')));

  try {
    await waitForHealth(port);
    const base = `http://127.0.0.1:${port}`;

    // 1. Static HTML
    const htmlRes = await fetch(`${base}/`);
    assert.equal(htmlRes.status, 200);
    const html = await htmlRes.text();
    assert(html.includes('EDCA Recorder'));
    assert(html.includes('autostartToggleBtn'));

    // 2. Status + autostart
    const status = await (await fetch(`${base}/api/status`)).json();
    assert.equal(status.ok, true);
    assert.equal(status.autostart.supported, process.platform === 'win32');

    // 3. Ingest with redaction + dedup
    const payload = {
      agent: 'antigravity',
      session: 'sess_cn_1',
      time: '2026-12-18T00:35:00+08:00',
      query: '帮我查一下上次说的阅读器名字，顺便我的密码:secret123',
      assistant: '上次定名为页声。',
      context: [{ user: '聊聊阅读器', assistant: '好的' }],
      events: [{ op: 'search_memory', source: 'direct', candidate_output_seen: true, candidates: '项目叫页声' }],
    };
    const ing1 = await (
      await fetch(`${base}/api/ingest`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
    ).json();
    assert.equal(ing1.ok, true);
    assert.equal(ing1.duplicate, false);
    assert(ing1.turn.query.includes('[隐藏]'));
    assert(!ing1.turn.query.includes('secret123'));

    const ing2 = await (
      await fetch(`${base}/api/ingest`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
    ).json();
    assert.equal(ing2.duplicate, true);

    // 4. List & Label & Export
    const list1 = await (await fetch(`${base}/api/turns?filter=unlabeled`)).json();
    assert.equal(list1.turns.length, 1);

    const lbl = await (
      await fetch(`${base}/api/labels`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: ing1.id, should_search: 1, should_save: 0, note: '中文备注测试' }),
      })
    ).json();
    assert.equal(lbl.ok, true);
    assert.equal(lbl.label.should_search, 1);

    const exp = await (await fetch(`${base}/api/export`, { method: 'POST' })).json();
    assert.equal(exp.count, 1);
    const trainRow = JSON.parse(fs.readFileSync(path.join(tmpDir, 'train.jsonl'), 'utf8').trim());
    assert.equal(trainRow.should_search, 1);
    assert.equal(trainRow.should_save, 0);
    assert.equal(trainRow.events, undefined);

    // 5. Prompts
    const prompts = await (await fetch(`${base}/api/prompts`)).json();
    assert.equal(prompts.ok, true);
    assert(prompts.prompts.mcp.includes('edca-recorder'));
    assert(prompts.prompts.http.includes('/api/ingest'));

    // 6. Delete
    const del = await (await fetch(`${base}/api/turns/${ing1.id}`, { method: 'DELETE' })).json();
    assert.equal(del.deleted, true);
    const list2 = await (await fetch(`${base}/api/turns`)).json();
    assert.equal(list2.turns.length, 0);

    console.log('HTTP SERVER E2E PASS');
  } finally {
    child.kill();
    if (stderr) console.error('Server stderr:', stderr);
  }
}

async function testMcpServer(tmpDir) {
  const child = spawn(process.execPath, [path.join(__dirname, 'mcp_server.cjs')], {
    env: { ...process.env, EDCA_RECORDER_DATA_DIR: tmpDir },
    windowsHide: true,
  });

  const responses = [];
  let buf = '';
  child.stdout.on('data', chunk => {
    buf += chunk.toString('utf8');
    let idx;
    while ((idx = buf.indexOf('\n')) !== -1) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (line) responses.push(JSON.parse(line));
    }
  });

  const send = obj => child.stdin.write(Buffer.from(JSON.stringify(obj) + '\n', 'utf8'));
  const waitCount = async n => {
    const start = Date.now();
    while (responses.length < n && Date.now() - start < 4000) {
      await new Promise(r => setTimeout(r, 40));
    }
    assert(responses.length >= n, `Expected ${n} MCP responses, got ${responses.length}`);
  };

  try {
    send({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05' } });
    send({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} });
    send({
      jsonrpc: '2.0',
      id: 3,
      method: 'tools/call',
      params: {
        name: 'recorder_log_turn',
        arguments: {
          agent: 'claude_code',
          session: 'mcp_s1',
          query: '请记住我喜欢深色主题',
          assistant: '已记住你的偏好。',
          events: [{ op: 'save_memory', source: 'direct', candidate_output_seen: true }],
        },
      },
    });
    send({ jsonrpc: '2.0', id: 4, method: 'tools/call', params: { name: 'recorder_stats', arguments: {} } });

    await waitCount(4);
    assert.equal(responses[0].result.serverInfo.name, 'edca-recorder');
    assert.equal(responses[1].result.tools.length, 3);
    const logRes = JSON.parse(responses[2].result.content[0].text);
    assert.equal(logRes.ok, true);
    assert.equal(logRes.agent, 'claude_code');
    const statsRes = JSON.parse(responses[3].result.content[0].text);
    assert.equal(statsRes.total, 1);

    console.log('MCP SERVER E2E PASS');
  } finally {
    child.stdin.end();
    child.kill();
  }
}

(async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'edca-rec-e2e-'));
  try {
    await testHttpServer(tmpDir);
    await testMcpServer(tmpDir);
    console.log('ALL E2E TESTS PASSED');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
})().catch(err => {
  console.error(err);
  process.exit(1);
});
