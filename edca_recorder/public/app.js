function renderMemory(turn) {
  const h=escapeHtml, l=turn.label||{}, ids=new Set()
  const options=(map,v)=>Object.entries({'':'未标注',...map}).map(([k,name])=>`<option value="${k}" ${v===k?'selected':''}>${name}</option>`).join('')
  const states={ok:'已捕获',empty:'真实空结果',missing_output:'未见返回',missing_body:'未捕获正文',ambiguous:'批量结果无法对应',error:'工具报错',parse_failed:'无法解析',truncated:'截断或不完整'}
  $('detailEvents').innerHTML=(turn.events||[]).map((e,i)=>{
    const meta=[e.source==='code_hint'?'代码线索':'直接调用',e.time,e.space_id,e.retrieval_mode,e.call_id].filter(Boolean).map(h).join(' · ')
    return `<div class="event-card"><div class="event-head"><b>${h(e.op)}</b><span class="${['ok','empty'].includes(e.status)?'':'traceWarn'}">${h(states[e.status]||'未知')}</span></div>
    <div>${meta}</div>${e.query||e.text||e.error||e.result?`<div class="event-cand">${h([e.query,e.text,e.error,e.result&&JSON.stringify(e.result)].filter(Boolean).join('\n'))}</div>`:''}
    ${(e.items||[]).map((m,j)=>{
      if(m.memory_id)ids.add(m.memory_id)
      const k=i+'.'+j,a=l.annotations?.[k]||{}
      return `<section class="traceRow"><details open><summary>#${m.rank} · 分数 ${h(m.score??'未知')} · ${h(m.memory_id||'缺少记忆 ID')} · ${h(m.category||'未分类')}</summary>
      <div>${h([m.space_id,m.created_at,m.updated_at,m.keywords?.join(' · ')].filter(Boolean).join(' · '))}</div>
      <div class="event-cand">${h([...new Set([m.text,m.verbatim_quote].filter(Boolean))].join('\n'))}</div></details>
      <div data-memory="${k}">相关性 <select>${options({relevant:'相关',irrelevant:'无关',uncertain:'不确定'},a.relevance)}</select>
      关系 <select>${options({duplicate:'重复',supplement:'补充',conflict:'冲突',outdated:'过时',uncertain:'不确定'},a.relation)}</select></div></section>`
    }).join('')}</div>`
  }).join('')||'本轮未观测到记忆调用。'
  $('memoryLabel').innerHTML=`<label>人工决策 <select id="decision">${options({add:'新增',update:'更新',merge:'合并',ignore:'忽略',uncertain:'无法判断'},l.decision)}</select></label>
  <div>${ids.size?'目标记忆 ':''}${[...ids].map(id=>`<label><input type="checkbox" name="target" value="${h(id)}" ${l.target_ids?.includes(id)?'checked':''}>${h(id)}</label>`).join(' ')}</div>
  <input id="feedback" class="input" placeholder="后续验证或纠正依据（可选）" value="${h(l.feedback)}">`
}
function memoryDraft(){
 const annotations={}
 document.querySelectorAll('[data-memory]').forEach(el=>{
   const [r,a]=el.querySelectorAll('select')
   annotations[el.dataset.memory]={relevance:r.value||null,relation:a.value||null}
 })
 return {annotations,decision:$('decision').value||null,feedback:$('feedback').value,
 target_ids:Array.from(document.querySelectorAll('#memoryLabel input:checked'),el=>el.value)}
}

'use strict';

const state = {
  tab: 'turns',
  filter: 'all',
  agent: 'all',
  q: '',
  turns: [],
  selectedId: null,
  draftLabel: { should_search: null, should_save: null, note: '' },
  prompts: null,
};

const $ = id => document.getElementById(id);

function showToast(msg, duration = 2600) {
  const el = $('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add('hidden'), duration);
}

async function api(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function formatTime(t) {
  if (!t) return '-';
  const d = new Date(t);
  if (Number.isNaN(d.getTime())) return String(t);
  return d.toLocaleString('zh-CN', { hour12: false });
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function renderStats(stats) {
  if (!stats) return;
  if(stats.trace){
    const {searches,captured,empty,counts:c}=stats.trace
    const pct=(a,b)=>b?Math.round(a*100/b)+'%':'—'
    $('traceStats').textContent='正文捕获 '+captured+'/'+(searches-empty)+'（'+pct(captured,searches-empty)+'，排除空结果 '+empty+'） · 标注率 '+pct(stats.labeled,stats.total-stats.skipped)+' · 可导出  检索 '+c.search_decision+' / 关系 '+c.memory_relevance+' / 决策 '+c.memory_decision+' / 反馈 '+c.memory_feedback+' / 轨迹 '+c.full_trace
  }
  $('statTotal').textContent = stats.total;
  $('statUnlabeled').textContent = stats.unlabeled;
  $('statLabeled').textContent = stats.labeled;
  $('statSkipped').textContent = stats.skipped;
  $('statExported').textContent = stats.exported_count;
  $('navTotalBadge').textContent = stats.total;

  // Populate agent dropdown
  const select = $('agentFilter');
  const current = select.value;
  const agents = Object.keys(stats.agents || {}).sort();
  select.innerHTML = '<option value="all">全部 Agent</option>' +
    agents.map(a => `<option value="${escapeHtml(a)}">${escapeHtml(a)} (${stats.agents[a]})</option>`).join('');
  if (agents.includes(current)) {
    select.value = current;
  }
}

function renderWatcher(watcher) {
  if (!watcher) return;
  const dot = $('watcherDot');
  const text = $('watcherText');
  if (watcher.running) {
    dot.classList.add('running');
    text.textContent = `Codex 监听中 (${watcher.watched_files})`;
  } else {
    dot.classList.remove('running');
    text.textContent = 'Codex 监听已暂停';
  }
}

function renderAutostart(autostart) {
  if (!autostart) return;
  const btn = $('autostartToggleBtn');
  const dot = $('autostartDot');
  const text = $('autostartText');
  if (!autostart.supported) {
    btn.classList.add('hidden');
    return;
  }
  btn.classList.remove('hidden');
  if (autostart.enabled) {
    dot.classList.add('running');
    text.textContent = '开机自启: 开';
  } else {
    dot.classList.remove('running');
    text.textContent = '开机自启: 关';
  }
}

function formatStatusChip(turn) {
  if (turn.status === 'skipped') {
    return '<span class="status-chip status-skipped">已排除</span>';
  }
  if (turn.status === 'labeled' && turn.label) {
    const s = turn.label.should_search === null ? '?' : turn.label.should_search;
    const w = turn.label.should_save === null ? '?' : turn.label.should_save;
    return `<span class="status-chip status-labeled">查:${s} 存:${w}</span>`;
  }
  return '<span class="status-chip status-unlabeled">待审核</span>';
}

function renderTurnList() {
  const listEl = $('turnList');
  if (!state.turns.length) {
    listEl.innerHTML = '<div class="empty-state">暂无符合条件的题目。<br/>可以开启 Codex 监听，或点击顶部「接入其他 Agent」复制提示词。</div>';
    return;
  }

  listEl.innerHTML = state.turns
    .map(t => {
      const active = t.id === state.selectedId ? 'active' : '';
      const evTags = (t.events || []).map(e => `<span class="mini-tag">${escapeHtml(e.op)}</span>`).join('');
      return `
        <div class="turn-item ${active}" data-id="${escapeHtml(t.id)}">
          <div class="turn-item-top">
            <span class="agent-badge">${escapeHtml(t.agent || 'codex')}</span>
            <span class="turn-time">${escapeHtml(formatTime(t.time))}</span>
          </div>
          <div class="turn-query">${escapeHtml(t.query)}</div>
          <div class="turn-item-bottom">
            <div class="mini-tags">${evTags || '<span class="mini-tag">无 EDCA 调用</span>'}</div>
            ${formatStatusChip(t)}
          </div>
        </div>
      `;
    })
    .join('');

  listEl.querySelectorAll('.turn-item').forEach(el => {
    el.addEventListener('click', () => selectTurn(el.dataset.id));
  });
}

function renderTriButtons() {
  document.querySelectorAll('.tri-buttons').forEach(group => {
    const field = group.dataset.field;
    const val = state.draftLabel[field];
    const strVal = val === null || val === undefined ? 'null' : String(val);
    group.querySelectorAll('.tri-btn').forEach(btn => {
      btn.classList.remove('active-1', 'active-0', 'active-null');
      if (btn.dataset.val === strVal) {
        btn.classList.add(`active-${strVal}`);
      }
    });
  });
}

function selectTurn(id) {
  state.selectedId = id;
  renderTurnList();
  const turn = state.turns.find(t => t.id === id);
  if (!turn) {
    $('emptyDetail').classList.remove('hidden');
    $('detailContent').classList.add('hidden');
    return;
  }

  $('emptyDetail').classList.add('hidden');
  $('detailContent').classList.remove('hidden');

  $('detailAgent').textContent = turn.agent || 'codex';
  $('detailTime').textContent = formatTime(turn.time);
  $('detailId').textContent = turn.id;
  $('detailSession').textContent = `会话: ${turn.session || '-'}`;
  $('detailQuery').textContent = turn.query || '';

  if (turn.assistant) {
    $('assistantBlock').classList.remove('hidden');
    $('detailAssistant').textContent = turn.assistant;
  } else {
    $('assistantBlock').classList.add('hidden');
  }

  const ctx = turn.context || [];
  if (ctx.length) {
    $('ctxTitle').textContent = '前文 · '+ctx.length+' / 16 轮 · '+ctx.reduce((n,c)=>n+c.user.length+c.assistant.length,0)+' / 12000 字符';
    $('contextBlock').classList.remove('hidden');
    $('detailContext').innerHTML = ctx
      .map(
        (c, idx) => `
        <div class="ctx-item">
          <div><span class="ctx-role">前文 #${idx + 1} 用户</span>${escapeHtml(c.user)}</div>
          ${c.assistant ? `<div style="margin-top:4px;"><span class="ctx-role">助手</span>${escapeHtml(c.assistant)}</div>` : ''}
        </div>
      `
      )
      .join('');
    $('detailContext').scrollTop=$('detailContext').scrollHeight;
  } else {
    $('contextBlock').classList.add('hidden');
  }

  renderMemory(turn);
  state.draftLabel = {
    should_search: turn.label && !turn.label.skip ? turn.label.should_search : null,
    should_save: turn.label && !turn.label.skip ? turn.label.should_save : null,
    note: turn.label?.note || '',
  };
  $('labelNoteInput').value = state.draftLabel.note;
  renderTriButtons();
}

async function refreshTurns(keepSelection = true) {
  const params = new URLSearchParams({
    filter: state.filter,
    agent: state.agent,
    q: state.q,
  });
  const data = await api(`/api/turns?${params.toString()}`);
  state.turns = data.turns || [];
  renderStats(data.stats);
  renderTurnList();

  if (keepSelection && state.selectedId && state.turns.some(t => t.id === state.selectedId)) {
    // keep current selection
  } else if (state.turns.length && !state.selectedId) {
    selectTurn(state.turns[0].id);
  } else if (!state.turns.length) {
    state.selectedId = null;
    $('emptyDetail').classList.remove('hidden');
    $('detailContent').classList.add('hidden');
  }
}

async function refreshStatus() {
  const data = await api('/api/status');
  renderStats(data.stats);
  renderWatcher(data.watcher);
  renderAutostart(data.autostart);
}

async function loadPrompts() {
  const data = await api('/api/prompts');
  state.prompts = data.prompts;
  $('envApiUrl').textContent = data.api_url;
  $('envMcpScript').textContent = data.mcp_script;
  $('envDataDir').textContent = data.data_dir;
  $('promptMcp').textContent = data.prompts.mcp;
  $('promptHttp').textContent = data.prompts.http;
  $('promptRule').textContent = data.prompts.rule;
}

async function saveCurrentLabel(goNext = false, skip = false) {
  if (!state.selectedId) return;
  const currentIdx = state.turns.findIndex(t => t.id === state.selectedId);
  const body = skip
    ? { id: state.selectedId, skip: true, note: $('labelNoteInput').value.trim() }
    : {
        id: state.selectedId,
        ...memoryDraft(),skip: false,
        should_search: state.draftLabel.should_search,
        should_save: state.draftLabel.should_save,
        note: $('labelNoteInput').value.trim(),
      };

  await api('/api/labels', { method: 'POST', body: JSON.stringify(body) });
  showToast(skip ? '已排除该样本' : '标注已保存');
  await refreshTurns(true);

  if (goNext && state.turns.length) {
    const nextUnlabeled = state.turns.find((t, idx) => idx > currentIdx && t.status === 'unlabeled') ||
      state.turns.find(t => t.status === 'unlabeled') ||
      state.turns[Math.min(currentIdx + 1, state.turns.length - 1)];
    if (nextUnlabeled) selectTurn(nextUnlabeled.id);
  } else if (state.selectedId && state.turns.some(t => t.id === state.selectedId)) {
    selectTurn(state.selectedId);
  }
}

function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll('.nav-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  $('viewTurns').classList.toggle('hidden', tab !== 'turns');
  $('viewConnect').classList.toggle('hidden', tab !== 'connect');
  if (tab === 'connect' && !state.prompts) {
    loadPrompts().catch(err => showToast(err.message));
  }
}

async function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  ta.remove();
}

function bindEvents() {
  // Tabs
  document.querySelectorAll('.nav-tab').forEach(btn => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });
  $('emptyGoConnectBtn').addEventListener('click', () => switchTab('connect'));

  // Filters
  $('statusFilterGroup').querySelectorAll('.filter-pill').forEach(btn => {
    btn.addEventListener('click', () => {
      $('statusFilterGroup').querySelectorAll('.filter-pill').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.filter = btn.dataset.filter;
      state.selectedId = null;
      refreshTurns(false).catch(e => showToast(e.message));
    });
  });

  $('agentFilter').addEventListener('change', e => {
    state.agent = e.target.value;
    state.selectedId = null;
    refreshTurns(false).catch(err => showToast(err.message));
  });

  let searchTimer;
  $('searchInput').addEventListener('input', e => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.q = e.target.value.trim();
      refreshTurns(true).catch(err => showToast(err.message));
    }, 200);
  });

  // Tri-state buttons
  document.querySelectorAll('.tri-buttons').forEach(group => {
    const field = group.dataset.field;
    group.querySelectorAll('.tri-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        const v = btn.dataset.val;
        state.draftLabel[field] = v === 'null' ? null : Number(v);
        renderTriButtons();
      });
    });
  });

  $('saveLabelBtn').addEventListener('click', () => saveCurrentLabel(false, false).catch(e => showToast(e.message)));
  $('saveAndNextBtn').addEventListener('click', () => saveCurrentLabel(true, false).catch(e => showToast(e.message)));
  $('skipTurnBtn').addEventListener('click', () => saveCurrentLabel(true, true).catch(e => showToast(e.message)));

  $('deleteTurnBtn').addEventListener('click', async () => {
    if (!state.selectedId) return;
    if (!confirm('确定从本地题库彻底删除这道题目吗？')) return;
    try {
      await api(`/api/turns/${encodeURIComponent(state.selectedId)}`, { method: 'DELETE' });
      state.selectedId = null;
      showToast('已删除');
      await refreshTurns(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Watcher toggle
  $('watcherToggleBtn').addEventListener('click', async () => {
    try {
      const res = await api('/api/watcher/toggle', { method: 'POST' });
      renderWatcher(res.watcher);
      showToast(res.watcher.running ? '已开启 Codex 自动监听' : '已暂停 Codex 自动监听');
    } catch (err) {
      showToast(err.message);
    }
  });

  // Autostart toggle
  $('autostartToggleBtn').addEventListener('click', async () => {
    try {
      const res = await api('/api/autostart', { method: 'POST', body: JSON.stringify({}) });
      renderAutostart(res.autostart);
      showToast(res.autostart.enabled ? '已开启开机静默自启（无黑框后台待命）' : '已关闭开机自启');
    } catch (err) {
      showToast(err.message);
    }
  });

  // Export
  $('exportBtn').addEventListener('click', async () => {
    try {
      const res = await api('/api/export', { method: 'POST' });
      renderStats(res.stats);
      showToast(`已导出 5 份分项文件及 ${res.count} 条兼容样本到 ${res.file}`, 4000);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Copy prompt buttons
  document.querySelectorAll('.copy-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const key = btn.dataset.prompt;
      if (!state.prompts || !state.prompts[key]) return;
      try {
        await copyText(state.prompts[key]);
        showToast('提示词已复制到剪贴板，可直接发送给你的 Agent');
      } catch {
        showToast('复制失败，请手动选中复制');
      }
    });
  });

  // Send test ingest
  $('sendTestIngestBtn').addEventListener('click', async () => {
    try {
      const res = await api('/api/ingest', {
        method: 'POST',
        body: JSON.stringify({
          agent: 'test_agent',
          session: 'demo_session',
          query: '我上次把阅读器项目叫什么名字来着？',
          assistant: '你上次把阅读器项目定名为页声。',
          context: [{ user: '今天聊聊阅读器的新版本', assistant: '好，你想先看哪部分？' }],
          events: [{ op: 'search_memory', source: 'direct', candidate_output_seen: true, candidates: '阅读器项目叫页声' }],
        }),
      });
      showToast(`测试题目已写入 (${res.id})，正在跳转查看`);
      switchTab('turns');
      await refreshTurns(false);
      selectTurn(res.id);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Manual add modal
  const openModal = () => {
    $('addModal').classList.remove('hidden');
    $('newQuery').focus();
  };
  const closeModal = () => $('addModal').classList.add('hidden');
  $('addTurnBtn').addEventListener('click', openModal);
  $('emptyAddBtn').addEventListener('click', openModal);
  $('closeAddModalBtn').addEventListener('click', closeModal);
  $('cancelAddModalBtn').addEventListener('click', closeModal);

  $('submitAddTurnBtn').addEventListener('click', async () => {
    const query = $('newQuery').value.trim();
    if (!query) return showToast('请填写用户提问（Query）');
    try {
      const res = await api('/api/ingest', {
        method: 'POST',
        body: JSON.stringify({
          agent: $('newAgent').value.trim() || 'manual',
          session: $('newSession').value.trim() || `manual_${Date.now()}`,
          query,
          assistant: $('newAssistant').value.trim(),
        }),
      });
      $('newQuery').value = '';
      $('newAssistant').value = '';
      closeModal();
      showToast('已保存到题目库');
      switchTab('turns');
      await refreshTurns(false);
      selectTurn(res.id);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Theme toggle
  const savedTheme = localStorage.getItem('edca_recorder_theme') || 'light';
  document.documentElement.setAttribute('data-theme', savedTheme);
  $('themeToggleBtn').addEventListener('click', () => {
    const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('edca_recorder_theme', next);
  });
}

async function init() {
  bindEvents();
  try {
    await Promise.all([refreshStatus(), refreshTurns(false), loadPrompts()]);
  } catch (err) {
    showToast(`初始化失败: ${err.message}`);
  }
  setInterval(() => {
    refreshStatus().catch(() => {});
    if (state.tab === 'turns') {
      refreshTurns(true).catch(() => {});
    }
  }, 5000);
}

init();
