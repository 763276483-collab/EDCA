import React from "react";

export const WelcomeView: React.FC<{ onConnectFirst: () => void; onTryDemo: () => void }> = ({ onConnectFirst, onTryDemo }) => (
  <div style={{ display: "flex", alignItems: "center", justifyContent: "center", height: "100vh", padding: 32 }}>
    <div style={{ maxWidth: 520, width: "100%", background: "var(--bg-paper)", border: "1px solid var(--border-hairline)", borderRadius: 16, padding: 36 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 20 }}>
        <svg viewBox="0 0 64 64" width="44" height="44" fill="none" aria-hidden="true">
          <rect x="15" y="10" width="38" height="44" rx="8" fill="#E9E5F8" stroke="#6951C7" strokeWidth="2.5" />
          <rect x="10" y="15" width="38" height="41" rx="8" fill="#FFFFFF" stroke="#202333" strokeWidth="2.5" />
          <circle cx="48" cy="14" r="5.5" fill="#B7A7FF" stroke="#6951C7" strokeWidth="2" />
          <path d="M21 36 H37 C37 30.5 33.4 27 28.8 27 C23.8 27 20.5 30.8 20.5 36 C20.5 41.3 24 45 29.4 45 C32.6 45 35 43.8 36.4 42.1" stroke="#6951C7" strokeWidth="3.6" strokeLinecap="round" />
        </svg>
        <div><div style={{ fontSize: 18, fontWeight: 700 }}>EDCA</div><div style={{ fontSize: 12, color: "var(--ink-muted)" }}>本地长期记忆笔记本 · v0.9</div></div>
      </div>
      <h1 style={{ fontSize: 24, fontWeight: 600, margin: "0 0 12px" }}>让不同的 AI 助手接着上次聊</h1>
      <p style={{ color: "var(--ink-secondary)", fontSize: 14, lineHeight: 1.75, margin: "0 0 24px" }}>
        你只需继续留在习惯的 AI 客户端里自然对话。EDCA 会在本机安静地整理关键决定与项目线索，在你授权的共同空间里为下一次提问提供可核对的原话依据。
      </p>
      <div style={{ display: "flex", gap: 12, marginBottom: 20 }}>
        <button className="btn btn-primary" style={{ flex: 1, height: 42 }} onClick={onConnectFirst}>连接第一个 Agent</button>
        <button className="btn" style={{ flex: 1, height: 42 }} onClick={onTryDemo}>先体验示例</button>
      </div>
      <div style={{ fontSize: 12, color: "var(--ink-muted)", borderTop: "1px solid var(--border-hairline)", paddingTop: 14, lineHeight: 1.7 }}>
        • 示例数据独立存放，可一键清空，绝不混入你的真实记忆。<br />
        • 默认未授权任何客户端；托盘随时可见，一键暂停、私密模式与彻底退出均即时生效。
      </div>
    </div>
  </div>
);
