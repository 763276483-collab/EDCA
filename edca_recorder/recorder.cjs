'use strict';

const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

let core;
try {
  core = require('./core.cjs');
} catch {
  core = require(path.join('D:\\EDCA_Recorder', 'core.cjs'));
}

// Respect __dirname/private when copied to temp dirs (e.g. smoke.cjs)
const localDir = path.join(__dirname, 'private');
const localDb = path.join(localDir, 'events.jsonl');
const localLabels = path.join(localDir, 'labels.jsonl');
const localTrain = path.join(localDir, 'train.jsonl');
const isStandaloneCopy = path.resolve(__dirname) !== path.resolve(core.APP_DIR);

function readLocal(file) {
  return core.readJsonl(file);
}

function appendLocal(file, obj) {
  fs.mkdirSync(localDir, { recursive: true });
  fs.appendFileSync(file, JSON.stringify(obj) + '\n', 'utf8');
}

function test() {
  const data = [];
  let i = 0;
  const add = (type, o = {}) => data.push(JSON.stringify({ timestamp: String(++i), payload: { type, ...o } }));
  const msg = (role, text) => add('message', { role, phase: 'final_answer', content: [{ type: 'input_text', text }] });
  msg('user', '我叫什么');
  add('custom_tool_call', { input: 'await tools.mcp__edca_memory__edca_search_memory({})', call_id: 'a' });
  add('custom_tool_call_output', { call_id: 'a', output: '<edca_memory_candidates>小白</edca_memory_candidates>' });
  msg('assistant', '小白');
  msg('user', '请记住我喜欢猫');
  add('function_call', { name: 'edca_save_memory', call_id: 'b' });
  msg('assistant', '好');
  msg('user', '密码:abcd');
  add('reasoning', { text: 'hidden' });
  msg('assistant', '好');
  msg('user', '未完成');

  const out = [];
  core.parseCodexLines(data, 'test', t => out.push(t));
  assert.equal(out.length, 3);
  assert.equal(out[0].events[0].candidates, '小白');
  assert.equal(out[1].events[0].op, 'save_memory');
  assert.equal(out[2].should_search, null);
  assert.equal(out[2].context.length, 2);
  assert.equal(out[2].query, '[隐藏]');
  assert(!JSON.stringify(out).includes('hidden'));
  console.log('PASS');
}

async function review() {
  const io = require('node:readline/promises').createInterface({ input: process.stdin, output: process.stdout });
  const done = new Set(readLocal(localLabels).map(l => l.id));
  try {
    for (const t of readLocal(localDb)) {
      if (done.has(t.id)) continue;
      console.log(JSON.stringify(t, null, 2));
      const a = (await io.question('应检索 应保存 (如 1 0，? 未知，s 排除，q 退出) > ')).trim();
      if (a === 'q') break;
      if (a === 's') appendLocal(localLabels, { id: t.id, skip: true, updated_at: new Date().toISOString() });
      else if (/^[01?] [01?]$/.test(a) && a !== '? ?') {
        appendLocal(localLabels, {
          id: t.id,
          should_search: a[0] === '?' ? null : +a[0],
          should_save: a[2] === '?' ? null : +a[2],
          skip: false,
          updated_at: new Date().toISOString(),
        });
      }
    }
  } finally {
    io.close();
  }
}

function watch() {
  if (!isStandaloneCopy) {
    const watcher = new core.CodexWatcher(t => {
      console.log('已记录', t.id, t.events.map(v => v.op));
    });
    watcher.start();if(!watcher.running){console.error(watcher.lastError);return}
    console.log('仅监听启动后本机 Codex 新对话轮次。Ctrl+C 停止。');
    return;
  }

  // Standalone temp-copy watch mode (for smoke.cjs)
  const root = core.getCodexSessionsRoot();
  const seen = new Set(readLocal(localDb).map(t => t.id));
  const states = new Map();
  function tick(initial = false) {
    if (!fs.existsSync(root)) return;
    for (const n of fs.readdirSync(root, { recursive: true })) {
      if (!/^20\d\d[\\/]\d\d[\\/]\d\d[\\/]rollout-.*\.jsonl$/.test(n)) continue;
      const file = path.join(root, n);
      const size = fs.statSync(file).size;
      if (initial) {
        states.set(n, { offset: size, lines: [], tail: Buffer.alloc(0) });
        continue;
      }
      const s = states.get(n) || { offset: 0, lines: [], tail: Buffer.alloc(0) };
      if (size <= s.offset) continue;
      const fd = fs.openSync(file, 'r');
      const buf = Buffer.alloc(Math.min(size - s.offset, 4 * 1024 * 1024));
      let count;
      try {
        count = fs.readSync(fd, buf, 0, buf.length, s.offset);
      } finally {
        fs.closeSync(fd);
      }
      s.offset += count;
      states.set(n, s);
      const bytes = Buffer.concat([s.tail, buf.subarray(0, count)]);
      const end = bytes.lastIndexOf(10) + 1;
      s.tail = Buffer.from(bytes.subarray(end));
      if (!end) continue;
      for (const line of bytes.subarray(0, end).toString('utf8').split('\n')) {
        if (!line) continue;
        let x;
        try {
          x = JSON.parse(line).payload;
        } catch {
          continue;
        }
        if (!x) continue;
        if (core.keep(s,x,line)) {
            s.lines.push(line);
        }
      }
      s.lines = s.lines.slice(-120);
      core.parseCodexLines(s.lines, core.hash(n), t => {
        if (!seen.has(t.id)) {
          appendLocal(localDb, t);
          seen.add(t.id);
          console.log('已记录', t.id, t.events.map(v => v.op));
        }
      });
    }
  }
  tick(true);
  console.log('仅监听启动后本机 Codex 新对话轮次。Ctrl+C 停止。');
  setInterval(tick, 3000);
}

function exportCmd() {
  if (!isStandaloneCopy) {
    const res = core.exportTrain();
    console.log(res.count);
    return;
  }
  const map = new Map(readLocal(localLabels).map(l => [l.id, l]));
  const rows = [];
  for (const t of readLocal(localDb)) {
    const l = map.get(t.id);
    if (l && !l.skip) {
      const {id,agent,session,time,query,context}=t; const input={id,agent,session,time,query,context};
      rows.push(JSON.stringify({ ...input, should_save:l.should_save,should_search:l.should_search }));
    }
  }
  fs.mkdirSync(localDir, { recursive: true });
  fs.writeFileSync(localTrain, rows.map(r => r + '\n').join(''), 'utf8');
  console.log(rows.length);
}

function ingestCmd() {
  const args = process.argv.slice(3);
  let jsonStr = '';
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--json' && args[i + 1]) {
      jsonStr = args[i + 1];
      i++;
    }
  }
  if (!jsonStr) {
    // fallback read stdin
    jsonStr = fs.readFileSync(0, 'utf8').trim();
  }
  if (!jsonStr) {
    console.error('请提供 --json 参数或通过 stdin 传入 JSON');
    process.exit(1);
  }
  const payload = JSON.parse(jsonStr);
  const res = core.ingestTurn(payload);
  console.log(JSON.stringify({ ok: true, id: res.turn.id, duplicate: res.duplicate }));
}

switch (process.argv[2]) {
  case 'test':
    test();
    break;
  case 'watch':
    watch();
    break;
  case 'review':
    review();
    break;
  case 'export':
    exportCmd();
    break;
  case 'ingest':
    ingestCmd();
    break;
  default:
    console.log('node recorder.cjs test|watch|review|export|ingest');
}
