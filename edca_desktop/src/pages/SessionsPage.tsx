import React, { useEffect, useState } from "react";
import { edcaApi } from "../api/edcaClient";

export const SessionsPage: React.FC<{ space: string; onCurate: (space: string, id?: string) => void }> = ({ space, onCurate }) => {
  const [sessions, setSessions] = useState<any[]>([]);
  const [activeSess, setActiveSess] = useState<string | null>(null);
  const [messages, setMessages] = useState<any[]>([]);
  const [q, setQ] = useState("");
  const load = async () => setSessions((await edcaApi.listSessions(q, space)).sessions);
  useEffect(() => { load().catch(() => {}); }, [q, space]);
  const current = sessions.find(s => s.session_id === activeSess);
  return (
    <div className="edca-main">
      <div className="edca-topbar"><div className="search-row">
        <input className="search-input" value={q} onChange={(e) => setQ(e.target.value)} placeholder="按原话关键词搜索已归档的原始对话底稿..." />
        <button className="btn btn-primary" onClick={() => current && !current.excluded ? onCurate(current.space_id, activeSess!) : onCurate(space)}>大模型离线整理{current && !current.excluded ? "此会话" : ""}</button>
      </div></div>
      <div style={{ display: "grid", gridTemplateColumns: "320px 1fr", flex: 1, overflow: "hidden" }}>
        <div style={{ borderRight: "1px solid var(--border-hairline)", overflowY: "auto", padding: 12 }}>
          {sessions.length === 0 ? <div style={{ padding: 20, color: "var(--ink-muted)" }}>暂无已归档会话。</div> : sessions.map((s) => (
            <div key={s.session_id} className={`memory-row ${activeSess === s.session_id ? "selected" : ""}`} onClick={async () => { setActiveSess(s.session_id); setMessages((await edcaApi.getSessionMessages(s.session_id)).messages); }}>
              <div style={{ fontWeight: 600 }}>{s.excluded ? "已排除 · " : ""}{s.title}</div>
              <div className="memory-meta"><span>{s.agent_type}</span><span className="mono">{s.updated_at.slice(0, 16).replace("T", " ")}</span></div>
            </div>
          ))}
        </div>
        <div style={{ overflowY: "auto", padding: 20, display: "flex", flexDirection: "column", gap: 12 }}>
          {activeSess && (
            <div style={{ display: "flex", gap: 8, paddingBottom: 12, borderBottom: "1px solid var(--border-hairline)" }}>
              <button className="btn" onClick={async () => { await edcaApi.excludeSession(activeSess, true); await load(); }}>排除本次会话</button>
              <button className="btn btn-danger" onClick={async () => { await edcaApi.deleteSession(activeSess); setActiveSess(null); setMessages([]); await load(); }}>删除会话及关联记忆</button>
            </div>
          )}
          {messages.map((m) => (
            <div key={m.message_id} style={{ alignSelf: m.role === "user" ? "flex-end" : "flex-start", maxWidth: "78%", background: m.role === "user" ? "var(--bg-selected)" : "var(--bg-app)", padding: "10px 14px", borderRadius: 12 }}>
              <div style={{ fontSize: 12, color: "var(--ink-muted)", marginBottom: 4 }}>{m.role === "user" ? "你" : m.agent_type} · <span className="mono">{m.recorded_at.slice(11, 19)}</span></div>
              <div>{m.text}</div>
              <button className="btn" style={{ height: 26, fontSize: 12, marginTop: 6 }} onClick={() => edcaApi.addMemory(m.space_id, m.text)}>存为一条记忆</button>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};
