import React, { useEffect, useState } from "react";
import { edcaApi } from "../api/edcaClient";

export const SettingsPage: React.FC<{ onThemeChange: (t: string) => void }> = ({ onThemeChange }) => {
  const [st, setSt] = useState<any>(null);
  const [bge, setBge] = useState<any>(null);
  const [uie, setUie] = useState<any>(null);
  const [modelPath, setModelPath] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    edcaApi.getSettings().then((r) => {
      setSt(r.settings);
      setBge(r.bge);
      setUie(r.uie);
      setModelPath(r.settings.bge_model_dir || "");
    }).catch(() => {});
  }, []);

  const patch = async (p: Record<string, unknown>, msg = "设置已保存") => {
    const r = await edcaApi.patchSettings(p);
    setSt(r.settings);
    setBge(r.bge);
    setUie(r.uie);
    if (typeof p.theme === "string") onThemeChange(p.theme);
    if (r.autostart?.error) {
      setNotice(`开机自启设置失败：${r.autostart.error}`);
    } else if ("autostart_enabled" in p) {
      setNotice(p.autostart_enabled ? "已开启 Windows 开机静默自启（后台运行）" : "已关闭 Windows 开机自启");
    } else {
      setNotice(msg);
    }
  };

  if (!st) return <div className="edca-main" style={{ padding: 24 }}>正在读取设置...</div>;

  return (
    <div className="edca-main">
      <div className="edca-topbar">
        <div>
          <h2 style={{ margin: 0, fontSize: 18 }}>设置</h2>
          <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>
            关闭右上角窗口不会中断后台记忆服务；如需完全停止后台服务，请点击下方「彻底退出 EDCA」。
          </div>
        </div>
      </div>
      <div className="timeline-scroll" style={{ maxWidth: 720, display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="disclosure-card">
          <strong>启动、后台运行与自动连接</strong>
          <div style={{ display: "flex", flexDirection: "column", gap: 12, marginTop: 12 }}>
            <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
              <div>
                <div>登录 Windows 后自动启动（静默后台运行）</div>
                <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>写入当前用户启动项，开机自动拉起本地 127.0.0.1 记忆服务，不弹窗打扰。</div>
              </div>
              <input type="checkbox" checked={!!st.autostart_enabled} onChange={(e) => patch({ autostart_enabled: e.target.checked })} />
            </label>

            <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
              <div>
                <div>启动后自动连接全部已授权 Agent</div>
                <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>守护进程启动时自动恢复 Antigravity / Codex / DeepSeek Harness / WorkBuddy 等已授权连接。</div>
              </div>
              <input type="checkbox" checked={st.auto_connect_enabled !== false} onChange={(e) => patch({ auto_connect_enabled: e.target.checked }, e.target.checked ? "已开启自动连接" : "已关闭自动连接")} />
            </label>

            <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
              <div>
                <div>点击右上角关闭按钮时保持后台运行</div>
                <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>关闭本界面窗口仅隐藏界面，本地记忆服务继续在后台响应各 Agent 的 MCP 与 Hook 请求。</div>
              </div>
              <input type="checkbox" checked={st.close_to_tray !== false} onChange={(e) => patch({ close_to_tray: e.target.checked })} />
            </label>

            <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
              <span>外观主题</span>
              <select className="space-select" style={{ width: 160, margin: 0 }} value={st.theme} onChange={(e) => patch({ theme: e.target.value })}>
                <option value="system">跟随系统</option>
                <option value="light">浅色（暖纸）</option>
                <option value="dark">深色（夜墨）</option>
              </select>
            </label>
          </div>
        </div>

        <div className="disclosure-card">
          <strong>本地双小模型状态（纯离线运行）</strong>
          <div style={{ display: "flex", flexDirection: "column", gap: 6, fontSize: 13, color: "var(--ink-secondary)", marginTop: 8 }}>
            <div>
              语义检索（BGE-small-zh-v1.5）：
              <span className={bge?.status === "ready" ? "status-pill ok" : "status-pill warn"} style={{ marginLeft: 6 }}>
                {bge?.status || "unknown"} · {bge?.retrieval_mode || "lexical_only"}
              </span>
            </div>
            <div>
              实体抽取（PaddleNLP UIE-nano，仅写入期）：
              <span className={uie?.status === "ready" ? "status-pill ok" : "status-pill warn"} style={{ marginLeft: 6 }}>
                {uie?.status || "unknown"} · 写入调用 {uie?.write_calls ?? 0} / 查询调用 {uie?.query_calls ?? 0}
              </span>
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
            <input className="search-input" style={{ height: 36 }} value={modelPath} onChange={(e) => setModelPath(e.target.value)} placeholder="本地 BGE 模型目录..." />
            <button className="btn btn-primary" onClick={() => patch({ bge_model_dir: modelPath }, "已重新加载 BGE 模型")}>重新加载</button>
          </div>
          <label style={{ display: "flex", justifyContent: "space-between", marginTop: 10, fontSize: 13 }}>
            <span>实验开关：允许在 256 字符内尝试第 3 条候选（K3）</span>
            <input type="checkbox" checked={!!st.experimental_k3_enabled} onChange={(e) => patch({ experimental_k3_enabled: e.target.checked })} />
          </label>
        </div>

        <div className="disclosure-card">
          <strong>数据备份与后台进程控制</strong>
          <div style={{ display: "flex", gap: 8, marginTop: 10, flexWrap: "wrap" }}>
            <button className="btn" onClick={async () => { const data = await edcaApi.exportData(); const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" })); a.download = "edca_backup.json"; a.click(); }}>导出本机备份 JSON</button>
            <button className="btn" onClick={async () => { await edcaApi.clearDemo(); setNotice("已清空示例沙盒库"); }}>清空示例数据</button>
            <button className="btn btn-danger" onClick={async () => { await edcaApi.shutdown(); setNotice("后台服务已彻底退出，后续 Hook 将静默放行"); }}>彻底退出 EDCA 后台服务</button>
          </div>
          {notice && <div style={{ marginTop: 10, fontSize: 12, color: "var(--status-ok)" }}>{notice}</div>}
        </div>
      </div>
    </div>
  );
};
