'use strict';

const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');

const trace = require('./trace.cjs');
const APP_DIR = __dirname;
const DATA_DIR = process.env.EDCA_RECORDER_DATA_DIR || path.join(APP_DIR, 'private');
const EVENTS_FILE = path.join(DATA_DIR, 'events.jsonl');
const LABELS_FILE = path.join(DATA_DIR, 'labels.jsonl');
const TRAIN_FILE = path.join(DATA_DIR, 'train.jsonl');
const AUTOSTART_REG_KEY = 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run';
const AUTOSTART_REG_NAME = 'EDCARecorder';

function getCodexSessionsRoot() {
  const home = process.env.USERPROFILE || process.env.HOME || os.homedir();
  return path.join(home, '.codex', 'sessions');
}

function hash(s) {
  return crypto.createHash('sha256').update(String(s)).digest('hex').slice(0, 20);
}

function clean(s, maxLen = 1800) {
  if (s === null || s === undefined) return '';
  return trace.redact(String(s))
    .replace(/<environment_context>[\s\S]*?<\/environment_context>|<in-app-browser-context[\s\S]*?<\/in-app-browser-context>/gi, '')
    .replace(/(?:sk-|ghp_|github_pat_)[\w-]{8,}|[\w.+-]+@[\w.-]+\.\w+|1[3-9]\d{9}|(?:password|密码|token|api[_ -]?key|密钥|bearer)\s*[:=： ]+\S+/gi, '[隐藏]')
    .trim()
    .slice(0, maxLen);
}

function ensureDataDir() {
  fs.mkdirSync(DATA_DIR, { recursive: true });
}

function readJsonl(file) {
  if (!fs.existsSync(file)) return [];
  const raw = fs.readFileSync(file, 'utf8');
  const out = [];
  for (const line of raw.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      out.push(JSON.parse(trimmed));
    } catch {
      // ignore corrupted line
    }
  }
  return out;
}

function appendJsonl(file, obj) {
  ensureDataDir();
  fs.appendFileSync(file, JSON.stringify(obj) + '\n', 'utf8');
}

function writeJsonlAtomic(file, rows) {
  ensureDataDir();
  const tmp = file + '.tmp.' + process.pid + '.' + Date.now();
  const content = rows.map(r => JSON.stringify(r) + '\n').join('');
  fs.writeFileSync(tmp, content, 'utf8');
  fs.renameSync(tmp, file);
}

function normalizeContext(ctx) {
  if (!Array.isArray(ctx)) return [];
  const pairs = ctx
    .map(item => {
      if (!item || typeof item !== 'object') return null;
      const user = clean(item.user || '', 1800);
      const assistant = clean(item.assistant || '', 1000);
      if (!user && !assistant) return null;
      return { user, assistant };
    })
    .filter(Boolean).slice(-16);
  let budget = 12000;
  const recent = [];
  for(const pair of pairs.reverse()){
    budget -= pair.user.length + pair.assistant.length;
    if(budget < 0) break;
    recent.unshift(pair);
  }
  return recent;
}

function buildTurn(payload) {
  const query = clean(payload.query || '', 1800);
  if (!query) {
    throw new Error('query 不能为空');
  }
  const agent = clean(payload.agent || 'external_agent', 48) || 'external_agent';
  const session = clean(payload.session || `${agent}_default`, 80) || `${agent}_default`;
  const time = payload.time ? clean(payload.time,64) : new Date().toISOString();
  const context = normalizeContext(payload.context);
  const events = Array.isArray(payload.events)?payload.events.map(trace.event).filter(Boolean):[];
  const assistant = payload.assistant ? clean(payload.assistant, 800) : '';
  const id = payload.id ? clean(payload.id,40) : hash(`${agent}|${session}|${time}|${query}`);

  const turn = {
    schema_version:2, prediction:trace.safe(payload.prediction??null),
    id,
    agent,
    session,
    time,
    context,
    query,
    events,
    should_search: null,
    should_save: null,
  };
  if (assistant) {
    turn.assistant = assistant;
  }
  return turn;
}

function ingestTurn(payload) {
  const turn = buildTurn(payload);
  const existing = readJsonl(EVENTS_FILE);
  if (existing.some(t => t.id === turn.id)) {
    return { ok: true, duplicate: true, turn };
  }
  appendJsonl(EVENTS_FILE, turn);
  return { ok: true, duplicate: false, turn };
}

function getLatestLabelsMap() {
  const map = new Map();
  for (const row of readJsonl(LABELS_FILE)) {
    if (row && row.id) {
      map.set(row.id, row);
    }
  }
  return map;
}

function saveLabel(body) {
  const {id,should_search,should_save,skip,note} = body;
  if (!id || typeof id !== 'string') {
    throw new Error('id 不能为空');
  }
  const turns = readJsonl(EVENTS_FILE);
  if (!turns.some(t => t.id === id)) {
    throw new Error(`未找到题目: ${id}`);
  }
  const parseTri = v => {
    if (v === 1 || v === '1' || v === true) return 1;
    if (v === 0 || v === '0' || v === false) return 0;
    return null;
  };
  const previous=getLatestLabelsMap().get(id)||{};
  const record = {
    schema_version:2,
    ...trace.label(turns.find(t=>t.id===id),{...previous,...body}),
    id,
    updated_at: new Date().toISOString(),
  };
  if (skip) {
    record.skip = true;
  } else {
    record.skip = false;
    record.should_search = parseTri(should_search===undefined?previous.should_search:should_search);
    record.should_save = parseTri(should_save===undefined?previous.should_save:should_save);
  }
  if (note !== undefined && note !== null && String(note).trim() !== '') {
    record.note = clean(note, 400);
  }
  if(note===undefined && previous.note)record.note=previous.note;
  appendJsonl(LABELS_FILE, record);
  return record;
}

function deleteTurn(id) {
  if (!id) throw new Error('id 不能为空');
  const turns = readJsonl(EVENTS_FILE);
  const keptTurns = turns.filter(t => t.id !== id);
  if (keptTurns.length === turns.length) {
    return { deleted: false };
  }
  writeJsonlAtomic(EVENTS_FILE, keptTurns);
  const labels = readJsonl(LABELS_FILE).filter(l => l.id !== id);
  writeJsonlAtomic(LABELS_FILE, labels);
  return { deleted: true };
}

function listTurns(options = {}) {
  const { filter = 'all', agent = 'all', q = '', limit = 500 } = options;
  const turns = readJsonl(EVENTS_FILE);
  const labelMap = getLatestLabelsMap();
  const keyword = String(q || '').trim().toLowerCase();

  const merged = turns.map(t => {
    const label = labelMap.get(t.id) || null;
    const isSkipped = Boolean(label && label.skip);
    const hasLabel=trace.labeled(label);
    const status = isSkipped ? 'skipped' : hasLabel ? 'labeled' : 'unlabeled';
    return {
      ...trace.safe(trace.normalize(t)),
      agent: t.agent || 'codex',
      label: label
        ? {
            ...label,
            should_search: label.should_search ?? null,
            should_save: label.should_save ?? null,
            skip: Boolean(label.skip),
            note: label.note || '',
            updated_at: label.updated_at || null,
          }
        : null,
      status,
    };
  });

  // Sort newest first
  merged.sort((a, b) => String(b.time || '').localeCompare(String(a.time || '')));

  const filtered = merged.filter(item => {
    if (filter !== 'all' && item.status !== filter) return false;
    if (agent !== 'all' && item.agent !== agent) return false;
    if (keyword) {
      const hay = [
        item.id,
        item.agent,
        item.session,
        item.query,
        item.assistant || '',
        item.label?.note || '',
        ...(item.context || []).map(c => `${c.user} ${c.assistant}`),
        ...(item.events || []).map(e => `${e.op} ${e.candidates || ''}`),
      ]
        .join(' ')
        .toLowerCase();
      if (!hay.includes(keyword)) return false;
    }
    return true;
  });

  return filtered.slice(0, Math.max(1, Number(limit) || 500));
}

function getStats() {
  const turns = readJsonl(EVENTS_FILE);
  const labelMap = getLatestLabelsMap();
  let labeled = 0;
  let skipped = 0;
  let unlabeled = 0;
  const agents = {};

  for (const t of turns) {
    const ag = t.agent || 'codex';
    agents[ag] = (agents[ag] || 0) + 1;
    const l = labelMap.get(t.id);
    if (l && l.skip) {
      skipped++;
    } else if (trace.labeled(l)) {
      labeled++;
    } else {
      unlabeled++;
    }
  }

  let exportedCount = 0;
  if (fs.existsSync(TRAIN_FILE)) {
    exportedCount = readJsonl(TRAIN_FILE).length;
  }

  return {
    trace:trace.datasets(turns,labelMap).stats,
    total: turns.length,
    unlabeled,
    labeled,
    skipped,
    exported_count: exportedCount,
    agents,
    data_dir: DATA_DIR,
    events_file: EVENTS_FILE,
    labels_file: LABELS_FILE,
    train_file: TRAIN_FILE,
  };
}

function exportTrain() {
  const labelMap = getLatestLabelsMap();
  const rows = [];
  for (const t of readJsonl(EVENTS_FILE)) {
    const l = labelMap.get(t.id);
    if (!l || l.skip) continue;
    if (l.should_search == null && l.should_save == null) continue;
    const {id,agent,session,time,context,query}=t;
    const input={id,agent,session,time,context,query};
    rows.push({
      ...input,
      should_search: l.should_search ?? null,
      should_save: l.should_save ?? null,
    });
  }
  writeJsonlAtomic(TRAIN_FILE, rows.map(r=>trace.safe(r)));
  const {out}=trace.datasets(readJsonl(EVENTS_FILE),labelMap);
  for(const [name,data] of Object.entries(out))writeJsonlAtomic(path.join(DATA_DIR,name+'.jsonl'),data.map(r=>trace.safe(r)));
  return { count: rows.length, file: TRAIN_FILE };
}

function parseCodexLines(lines, sid, emit) {
  let turn = null;
  let history = [];
  let pending = new Map(), order=0;

  for (const line of lines) {
    order++;
    let e;
    try {
      e = JSON.parse(line);
    } catch {
      turn = null;
      history = [];
      continue;
    }
    const x = e.payload || {};
    if (x.type === 'task_started') {
      turn = null;
      continue;
    }
    if (x.type === 'message' && ['user', 'assistant'].includes(x.role)) {
      const msg = clean(
        (x.content || [])
          .filter(c => ['input_text', 'output_text', 'text'].includes(c.type))
          .map(c => c.text)
          .join('\n')
      );
      if (x.role === 'user' && msg) {
        pending.clear();
        turn = {
          schema_version:2,
          id: hash(sid + e.timestamp + msg),
          agent: 'codex',
          session: sid,
          time: e.timestamp,
          context: normalizeContext(history),
          query: msg,
          events: [],
          should_search: null,
          should_save: null,
        };
      } else if (x.role === 'assistant' && x.phase === 'final_answer' && turn) {
        turn.assistant = msg.slice(0, 1000);
        emit(turn);
        history.push({ user: turn.query, assistant: msg.slice(0, 1000) });
        turn = null;
      }
      continue;
    }
    if (!turn) continue;
    if (x.type === 'task_complete' || x.type === 'turn_aborted') {
      turn = null;
      continue;
    }
    if (['function_call', 'custom_tool_call'].includes(x.type)) {
      const calls=trace.calls(x,e.timestamp);
      calls.forEach(ev=>{ev.start_order=order;turn.events.push(ev)});
      if(calls.length&&x.call_id)pending.set(x.call_id,calls);
    } else if (['function_call_output','custom_tool_call_output'].includes(x.type)&&pending.has(x.call_id)) {
      const calls=pending.get(x.call_id);
      trace.complete(calls,x.output,e.timestamp);
      calls.forEach(ev=>ev.end_order=order);
      pending.delete(x.call_id);
    }
  }
}

class CodexWatcher {
  constructor(onTurn) {
    this.onTurn = onTurn || (() => {});
    this.timer = null;
    this.running = false;
    this.states = new Map();
    this.seen = new Set();
    this.root = getCodexSessionsRoot();
    this.lastError = null;
    this.lastTick = null;
  }

  start() {
    if (this.running) return;
    this.root = getCodexSessionsRoot();
    ensureDataDir();
    this.lock = path.join(DATA_DIR,'watch.pid');
    try {
      if(fs.existsSync(this.lock)){
        const pid=Number(fs.readFileSync(this.lock,'utf8'));
        try {process.kill(pid,0)} catch(err){
          if(err.code==='ESRCH') fs.unlinkSync(this.lock);
          else throw err;
        }
      }
      fs.writeFileSync(this.lock,String(process.pid),{flag:'wx'});
    } catch(err){
      this.lastError='监听器已占用或无写入权限 '+err.code;
      return;
    }
    this.seen = new Set(readJsonl(EVENTS_FILE).map(t => t.id));
    this.states.clear();
    this.running = true;
    this.tick(true);
    this.timer = setInterval(() => this.tick(false), 3000);
  }

  stop() {
    if(this.running && fs.existsSync(this.lock) && fs.readFileSync(this.lock,'utf8')===String(process.pid)) fs.unlinkSync(this.lock);
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    this.running = false;
  }

  tick(initial = false) {
    if(!initial && fs.existsSync(path.join(DATA_DIR,'stop.flag'))){
      fs.unlinkSync(path.join(DATA_DIR,'stop.flag'));
      this.stop();return;
    }
    this.lastTick = new Date().toISOString();
    if (!fs.existsSync(this.root)) {
      this.lastError = null;
      return;
    }
    try {
      const entries = fs.readdirSync(this.root, { recursive: true });
      for (const n of entries) {
        if (!/^20\d\d[\\/]\d\d[\\/]\d\d[\\/]rollout-.*\.jsonl$/.test(n)) continue;
        const file = path.join(this.root, n);
        let size;
        try {
          size = fs.statSync(file).size;
        } catch {
          continue;
        }
        if (initial) {
          this.states.set(n, { offset: size, lines: [], tail: Buffer.alloc(0) });
          continue;
        }
        const s = this.states.get(n) || { offset: 0, lines: [], tail: Buffer.alloc(0) };
        if (size <= s.offset) continue;
        const fd = fs.openSync(file, 'r');
        const buf = Buffer.alloc(Math.min(size - s.offset, 4 * 1024 * 1024));
        let count = 0;
        try {
          count = fs.readSync(fd, buf, 0, buf.length, s.offset);
        } finally {
          fs.closeSync(fd);
        }
        s.offset += count;
        this.states.set(n, s);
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
          if (trace.keep(s,x,line)) {
            s.lines.push(line);
          }
        }
        s.lines = s.lines.slice(-600);
        parseCodexLines(s.lines, hash(n), t => {
          if (!this.seen.has(t.id)) {
            appendJsonl(EVENTS_FILE, t);
            this.seen.add(t.id);
            this.onTurn(t);
          }
        });
      }
      this.lastError = null;
    } catch (err) {
      this.lastError = String(err.message || err);
    }
  }

  status() {
    return {
      running: this.running,
      codex_root: this.root,
      codex_root_exists: fs.existsSync(this.root),
      watched_files: this.states.size,
      last_tick: this.lastTick,
      last_error: this.lastError,
    };
  }
}

function getAutostartCommand() {
  const bgVbs = path.join(APP_DIR, 'scripts', 'launch_bg.vbs');
  return `wscript.exe //B //Nologo "${bgVbs}"`;
}

function getAutostartStatus() {
  if (process.platform !== 'win32') {
    return { supported: false, enabled: false, command: '' };
  }
  try {
    const out = execFileSync('reg.exe', ['query', AUTOSTART_REG_KEY, '/v', AUTOSTART_REG_NAME], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });
    const enabled = out.includes(AUTOSTART_REG_NAME);
    return { supported: true, enabled, command: getAutostartCommand() };
  } catch {
    return { supported: true, enabled: false, command: getAutostartCommand() };
  }
}

function setAutostart(enabled) {
  if (process.platform !== 'win32') {
    throw new Error('当前系统不支持 Windows 注册表开机自启');
  }
  if (enabled) {
    execFileSync(
      'reg.exe',
      ['add', AUTOSTART_REG_KEY, '/v', AUTOSTART_REG_NAME, '/t', 'REG_SZ', '/d', getAutostartCommand(), '/f'],
      { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true }
    );
  } else {
    try {
      execFileSync('reg.exe', ['delete', AUTOSTART_REG_KEY, '/v', AUTOSTART_REG_NAME, '/f'], {
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      });
    } catch {
      // already absent
    }
  }
  return getAutostartStatus();
}

module.exports = {
  keep:trace.keep,
  APP_DIR,
  DATA_DIR,
  EVENTS_FILE,
  LABELS_FILE,
  TRAIN_FILE,
  getCodexSessionsRoot,
  hash,
  clean,
  readJsonl,
  appendJsonl,
  buildTurn,
  ingestTurn,
  saveLabel,
  deleteTurn,
  listTurns,
  getStats,
  exportTrain,
  parseCodexLines,
  CodexWatcher,
  getAutostartStatus,
  setAutostart,
};
