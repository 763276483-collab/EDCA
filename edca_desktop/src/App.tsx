import React, { useEffect, useMemo, useState } from "react";
import { edcaApi, initEndpoint, MemoryItem } from "./api/edcaClient";
import { ConnectionsPage } from "./pages/ConnectionsPage";
import { SessionsPage } from "./pages/SessionsPage";
import { SettingsPage } from "./pages/SettingsPage";
import { WelcomeView } from "./pages/WelcomeView";
import { CuratorPage } from "./pages/CuratorPage";
import { BookOpen, MessagesSquare, Sparkles, Plug, Settings } from "lucide-react";

const navigation = [
  ["memories", "记忆", BookOpen], ["sessions", "会话", MessagesSquare], ["curate", "整理", Sparkles],
  ["connections", "连接", Plug], ["settings", "设置", Settings],
] as const;
type NavKey = typeof navigation[number][0];

function groupMemoriesByDate(items: MemoryItem[]): Array<{ label: string; items: MemoryItem[] }> {
  const today = new Date().toISOString().slice(0, 10);
  const yest = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  const map = new Map<string, MemoryItem[]>();
  for (const it of items) {
    const d = (it.recorded_at || "").slice(0, 10);
    const label = d === today ? "今天" : d === yest ? "昨天" : d.slice(0, 7) || "更早";
    if (!map.has(label)) map.set(label, []);
    map.get(label)!.push(it);
  }
  return Array.from(map.entries()).map(([label, list]) => ({ label, items: list }));
}

export const App: React.FC = () => {
  const [nav, setNav] = useState<NavKey>("memories");
  const [initialSession, setInitialSession] = useState<string>();
  const [showWelcome, setShowWelcome] = useState(false);
  const [health, setHealth] = useState<any>(null);
  const [spaces, setSpaces] = useState<Array<{ space_id: string; name: string }>>([{ space_id: "personal", name: "个人" }]);
  const [activeSpace, setActiveSpace] = useState("all");
  const [tab, setTab] = useState<"all" | "pinned" | "pending_confirm">("all");
  const [query, setQuery] = useState("");
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [selected, setSelected] = useState<MemoryItem | null>(null);
  const [showWhy, setShowWhy] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [adding, setAdding] = useState(false);
  const [newMemText, setNewMemText] = useState("");
  const [revising, setRevising] = useState(false);
  const [reviseText, setReviseText] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<MemoryItem | null>(null);

  const applyTheme = (t: string) => {
    const dark = window.matchMedia?.("(prefers-color-scheme: dark)").matches;
    document.documentElement.setAttribute("data-theme", t === "system" ? (dark ? "dark" : "light") : t);
  };

  const refreshAll = async () => {
    const [h, sp, st] = await Promise.all([edcaApi.health(), edcaApi.listSpaces(), edcaApi.getSettings()]);
    setHealth(h); setSpaces(sp.spaces); applyTheme(st.settings.theme || "system");
    if (!st.settings.onboarding_completed && h.active_db_mode === "main") setShowWelcome(true);
    const mRes = await edcaApi.listMemories({ space: activeSpace, tab, q: query });
    setMemories(mRes.memories);
  };

  useEffect(() => { initEndpoint().then(refreshAll).catch(() => {}); }, []);
  useEffect(() => { edcaApi.listMemories({ space: activeSpace, tab, q: query }).then((r) => setMemories(r.memories)).catch(() => {}); }, [activeSpace, tab, query]);
  const groups = useMemo(() => groupMemoriesByDate(memories), [memories]);

  if (showWelcome) {
    return (
      <WelcomeView
        onConnectFirst={async () => { await edcaApi.patchSettings({ onboarding_completed: true }); setShowWelcome(false); setNav("connections"); }}
        onTryDemo={async () => { await edcaApi.enterDemo(); setShowWelcome(false); await refreshAll(); }}
      />
    );
  }

  return (
    <div className={`edca-shell ${nav !== "memories" || !selected ? "detail-closed" : ""}`}>
      <aside className="edca-nav" aria-label="主导航">
        <div className="edca-brand">
          <img src="/icon.svg" alt="EDCA" width={28} height={28} style={{ borderRadius: 6, flexShrink: 0 }} />
          <span className="edca-brand-name nav-label">EDCA</span>
          {health?.active_db_mode === "demo" && <span className="status-pill warn nav-label">示例</span>}
        </div>
        <select className="space-select nav-label" value={activeSpace} onChange={(e) => { setSelected(null); setActiveSpace(e.target.value); }} aria-label="切换空间" disabled={nav === "curate"}>
          <option value="all">全部空间</option>
          {spaces.map((s) => <option key={s.space_id} value={s.space_id}>{s.name}</option>)}
        </select>
        {navigation.map(([k, lbl, Icon]) => (
          <button key={k} title={lbl} aria-label={lbl} className={`nav-item ${nav === k ? "active" : ""}`} onClick={() => {
            if (nav === k) return;
            setInitialSession(undefined); setNav(k); setSelected(null); setDeleteTarget(null);
            if (k === "memories") void refreshAll();
          }}><Icon size={17} /><span className="nav-label">{lbl}</span></button>
        ))}
        <div className="nav-footer">
          <span className={`status-pill ${health?.private_mode ? "err" : health?.is_paused ? "warn" : "ok"}`}>{health?.private_mode ? "私密模式" : health?.is_paused ? "已暂停" : "正在记录"}</span>
          <button className="btn" onClick={async () => { await edcaApi.setPause(health?.is_paused ? "resume" : "manual"); await refreshAll(); }}>{health?.is_paused ? "恢复记录" : "暂停记录"}</button>
        </div>
      </aside>

      {nav === "memories" && (
        <main className="edca-main">
          <div className="edca-topbar">
            <div style={{ fontSize: 13, fontWeight: 500, color: "var(--ink-secondary)", letterSpacing: "0.02em" }}>
              EDCA — 记忆属于你，无论你选择哪一个 AI
            </div>
            <div className="search-row">
              <input className="search-input" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="搜一句话、一个人，或一段模糊的印象" />
              <button className="btn btn-primary" onClick={() => setAdding(true)}>＋ 添加记忆</button>
            </div>
            <div className="filter-row">
              <div className="tab-group">
                <button className={`tab-btn ${tab === "all" ? "active" : ""}`} onClick={() => setTab("all")}>全部</button>
                <button className={`tab-btn ${tab === "pinned" ? "active" : ""}`} onClick={() => setTab("pinned")}>已固定</button>
                <button className={`tab-btn ${tab === "pending_confirm" ? "active" : ""}`} onClick={() => setTab("pending_confirm")}>待确认</button>
              </div>
              {health?.active_db_mode === "demo" && <button className="btn" onClick={async () => { await edcaApi.clearDemo(); await refreshAll(); }}>退出并清空示例</button>}
            </div>
          </div>
          {adding && (
            <div style={{ padding: "12px 24px", borderBottom: "1px solid var(--border-hairline)", background: "var(--bg-app)" }}>
              <textarea rows={2} value={newMemText} onChange={(e) => setNewMemText(e.target.value)} placeholder="记下一条决定、偏好或项目结论..." style={{ width: "100%", padding: 10, borderRadius: 8, border: "1px solid var(--border-hairline)" }} />
              <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
                <button className="btn btn-primary" onClick={async () => { if (!newMemText.trim()) return; await edcaApi.addMemory(activeSpace === "all" ? "personal" : activeSpace, newMemText.trim()); setNewMemText(""); setAdding(false); await refreshAll(); }}>保存</button>
                <button className="btn" onClick={() => setAdding(false)}>取消</button>
              </div>
            </div>
          )}
          <div className="timeline-scroll">
            {memories.length === 0 ? (
              <div style={{ padding: "48px 16px", textAlign: "center", color: "var(--ink-muted)" }}>{query ? "没有找到匹配的记忆" : "这里还很安静，连接第一个 Agent 后授权记忆会自动出现在这里。"}</div>
            ) : groups.map((g) => (
              <section key={g.label}>
                <div className="timeline-group-title">{g.label}</div>
                {g.items.map((m) => (
                  <article key={m.memory_id} className={`memory-row ${selected?.memory_id === m.memory_id ? "selected" : ""}`} onClick={() => { setSelected(m); setShowWhy(false); setShowAdvanced(false); setRevising(false); }}>
                    <div className="memory-summary">{m.pinned ? "★ " : ""}{m.summary}</div>
                    <div className="memory-quote-preview">{m.verbatim_quote}</div>
                    <div className="memory-meta">
                      <span>{m.source_agent}</span><span>·</span>
                      <span>{spaces.find((s) => s.space_id === m.space_id)?.name || m.space_id}</span><span>·</span>
                      {m.curation && <span className="cap-chip">{m.curation.topic} · {m.curation.status}</span>}
                      <span className="mono">{m.recorded_at.slice(0, 16).replace("T", " ")}</span>
                      {m.deliveries.length > 0 && <span>· 已提供给 {m.deliveries.length} 次对话</span>}
                    </div>
                  </article>
                ))}
              </section>
            ))}
          </div>
          <footer className="status-bar">
            <span>检索模式：{health?.bge?.retrieval_mode === "hybrid_bge_lexical" ? "混合（词面 + BGE）" : "词面模式"}</span>
            <span className="mono">共 {memories.length} 条 · EDCA v0.9</span>
          </footer>
        </main>
      )}
      {nav === "sessions" && <SessionsPage key={activeSpace} space={activeSpace} onCurate={(space, id) => {
        setActiveSpace(space); setInitialSession(id); setNav("curate");
      }} />}
      {nav === "curate" && <CuratorPage key={health?.active_db_mode} initialSession={initialSession} activeSpace={activeSpace}
        paused={!!(health?.is_paused || health?.private_mode)} spaces={spaces} onSaved={space => {
          setSelected(null); setActiveSpace(space); setTab("all"); setQuery(""); setInitialSession(undefined);
        }} onOpen={() => { setNav("memories"); void refreshAll(); }} />}
      {nav === "connections" && <ConnectionsPage />}
      {nav === "settings" && <SettingsPage onThemeChange={applyTheme} />}

      {nav === "memories" && selected && (
        <aside className="edca-detail">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <strong>原话与出处</strong>
            <button className="btn" style={{ height: 28, padding: "0 8px" }} onClick={() => setSelected(null)}>收起</button>
          </div>
          {selected.curation ? <div className="curation-origin">
            <strong>{selected.summary}</strong>
            <div>{selected.curation.topic} · {selected.curation.kind} · {selected.curation.status}</div>
            <div>适用场景　{selected.curation.use_when}</div>
            <div className="cap-grid">{selected.curation.tags.map(t => <span className="cap-chip" key={t}>{t}</span>)}</div>
            {selected.curation.evidence.map((e, i) => <div className="quote-highlight-box" key={i}>
              <div className="mono">{e.agent} · {e.role || "未知角色"} · {e.recorded_at?.slice(0, 10)} {e.message_id}</div>
              <span className="quote-mark">{e.quote}</span>
            </div>)}
          </div> : <div className="quote-highlight-box"><span className="quote-mark">{selected.verbatim_quote}</span></div>}
          <div style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
            <div>来源：{selected.source_agent}</div>
            <div>记入时间：<span className="mono">{selected.recorded_at}</span></div>
            <div>生效时间：<span className="mono">{selected.curation ? selected.curation.effective_at || "未注明" : selected.effective_at}</span></div>
          </div>
          {selected.previous_version && (
            <div className="disclosure-card">
              <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>此前计划 / 旧版本</div>
              <div style={{ fontSize: 13, color: "var(--ink-secondary)", textDecoration: "line-through" }}>{selected.previous_version.summary}</div>
            </div>
          )}
          <div style={{ display: "flex", gap: 8 }}>
            <button className="btn" onClick={async () => { await edcaApi.pinMemory(selected.memory_id, !selected.pinned, selected.status === "pending_confirm"); await refreshAll(); }}>{selected.pinned ? "取消固定" : "固定"}</button>
            <button className="btn" onClick={() => { setRevising(true); setReviseText(selected.curation ? selected.summary : selected.verbatim_quote); }}>修正</button>
            <button className="btn btn-danger" onClick={() => setDeleteTarget(selected)}>删除</button>
          </div>
          {revising && (
            <div className="disclosure-card">
              <textarea rows={3} value={reviseText} onChange={(e) => setReviseText(e.target.value)} style={{ width: "100%", padding: 8, borderRadius: 6 }} />
              <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
                <button className="btn btn-primary" onClick={async () => { await edcaApi.reviseMemory(selected.memory_id, reviseText); setRevising(false); await refreshAll(); }}>保存新版本</button>
                <button className="btn" onClick={() => setRevising(false)}>取消</button>
              </div>
            </div>
          )}
          {deleteTarget && (
            <div className="disclosure-card" style={{ borderColor: "var(--status-err)" }}>
              <strong style={{ color: "var(--status-err)" }}>确认删除方式</strong>
              <div>同时删除原文会移除引用这些消息的其他记忆。仅移除记忆会保留消息并阻止再次提炼。</div>
              <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
                <button className="btn" onClick={async () => { await edcaApi.deleteMemory(deleteTarget.memory_id, "memory_only"); setDeleteTarget(null); setSelected(null); await refreshAll(); }}>仅移除整理出的记忆（并阻止再生成）</button>
                <button className="btn btn-danger" onClick={async () => { await edcaApi.deleteMemory(deleteTarget.memory_id, "memory_and_source"); setDeleteTarget(null); setSelected(null); await refreshAll(); }}>同时删除原始消息并禁止再生成</button>
                <button className="btn" onClick={() => setDeleteTarget(null)}>取消</button>
              </div>
            </div>
          )}
          <div className="disclosure-card">
            <button className="btn" style={{ width: "100%", justifyContent: "space-between" }} onClick={() => setShowWhy(!showWhy)}><span>为什么想起它</span><span>{showWhy ? "收起" : "展开"}</span></button>
            {showWhy && (
              <div style={{ marginTop: 10, fontSize: 12, display: "flex", flexDirection: "column", gap: 6 }}>
                {selected.deliveries.map((d) => (
                  <div key={d.delivery_id} style={{ background: "var(--bg-app)", padding: 8, borderRadius: 6 }}>
                    <div><strong>{d.agent_type}</strong> · 已提供给 Agent · <span className="mono">{d.delivered_at.slice(5, 16)}</span></div>
                    <div style={{ color: "var(--ink-secondary)" }}>问题：{d.query_preview}</div>
                  </div>
                ))}
                <button className="btn" style={{ height: 26, fontSize: 12 }} onClick={() => setShowAdvanced(!showAdvanced)}>{showAdvanced ? "隐藏高级详情" : "高级详情（检索分数）"}</button>
                {showAdvanced && <div className="mono" style={{ color: "var(--ink-muted)" }}>原始相关性得分：{selected.raw_score ?? "N/A"}（非事实置信度）</div>}
              </div>
            )}
          </div>
        </aside>
      )}
    </div>
  );
};
