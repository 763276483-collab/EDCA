import React, { useEffect, useState } from "react";
import {
  ChevronRight,
  GitMerge,
  MessagesSquare,
  RefreshCw,
  Sparkles,
} from "lucide-react";
import { edcaApi } from "../api/edcaClient";

export type SettingsToolKey = "fusion" | "sessions" | "curate" | "recurate";

interface SettingsPageProps {
  onThemeChange: (t: string) => void;
  onOpenTool: (tool: SettingsToolKey) => void;
  fusionSuggestionCount?: number;
  totalMemoriesCount?: number;
}

const ToggleSwitch: React.FC<{
  checked: boolean;
  onChange: (checked: boolean) => void;
  ariaLabel: string;
}> = ({ checked, onChange, ariaLabel }) => (
  <label className="edca-switch">
    <input
      type="checkbox"
      checked={checked}
      aria-label={ariaLabel}
      onChange={(e) => onChange(e.target.checked)}
    />
    <span className="edca-switch-track" />
  </label>
);

export const SettingsPage: React.FC<SettingsPageProps> = ({
  onThemeChange,
  onOpenTool,
  fusionSuggestionCount = 0,
  totalMemoriesCount = 0,
}) => {
  const [st, setSt] = useState<any>(null);
  const [bge, setBge] = useState<any>(null);
  const [uie, setUie] = useState<any>(null);
  const [modelPath, setModelPath] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    edcaApi
      .getSettings()
      .then((r) => {
        setSt(r.settings);
        setBge(r.bge);
        setUie(r.uie);
        setModelPath(r.settings.bge_model_dir || "");
      })
      .catch(() => {});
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
      setNotice(
        p.autostart_enabled
          ? "已开启 Windows 开机静默自启（后台运行）"
          : "已关闭 Windows 开机自启"
      );
    } else {
      setNotice(msg);
    }
  };

  if (!st) {
    return (
      <div className="edca-main" style={{ padding: 28, color: "var(--ink-muted)" }}>
        正在读取本机设置...
      </div>
    );
  }

  return (
    <div className="edca-main">
      <div className="edca-topbar">
        <div>
          <h2 style={{ margin: 0, fontSize: 19, fontWeight: 600 }}>设置与记忆维护</h2>
          <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", marginTop: 3 }}>
            日常记忆读写由已连接的 AI 自动完成；融合、归档查看与离线整理等低频工具均统一收纳在此。
          </div>
        </div>
      </div>

      <div className="timeline-scroll">
        <div className="settings-wrap">
          {/* Section 1: Advanced Memory Maintenance Tools */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">高级记忆维护工具</h3>
                <p className="settings-section-desc">
                  平时新对话会由当前 Agent 在聊天时直接提炼并结构化写入；以下 4 项工具用于合并碎片、核对原始底稿或整理历史旧账。
                </p>
              </div>
              <span className="settings-tool-tag">当前共 {totalMemoriesCount} 条记忆</span>
            </div>

            <div className="settings-tool-grid">
              <button
                type="button"
                className="settings-tool-card"
                onClick={() => onOpenTool("fusion")}
              >
                <div className="settings-tool-top">
                  <span className="settings-tool-name">
                    <span className="settings-tool-icon">
                      <GitMerge size={15} />
                    </span>
                    融合工坊
                  </span>
                  <span className={`settings-tool-tag ${fusionSuggestionCount > 0 ? "accent" : ""}`}>
                    {fusionSuggestionCount > 0 ? `${fusionSuggestionCount} 组可合并` : "合并去重"}
                  </span>
                </div>
                <div className="settings-tool-desc">
                  将分散在不同 AI 客户端中关于同一主题的多条零散记忆，合并成一条带完整原话谱系的综合记忆，减少重复并提升跨端检索精度。
                </div>
                <div className="settings-tool-when">
                  <span>适用时机：同类话题碎片较多、需要整合结论时</span>
                  <ChevronRight size={14} />
                </div>
              </button>

              <button
                type="button"
                className="settings-tool-card"
                onClick={() => onOpenTool("sessions")}
              >
                <div className="settings-tool-top">
                  <span className="settings-tool-name">
                    <span className="settings-tool-icon">
                      <MessagesSquare size={15} />
                    </span>
                    已归档会话（原文底稿）
                  </span>
                  <span className="settings-tool-tag">原话留档</span>
                </div>
                <div className="settings-tool-desc">
                  查看通过 Hook 自动留档或手动导入的原始对话全文（已自动脱敏并过滤内部思考），支持按原话搜索、挑出单句手动存为记忆，或排除/级联删除会话。
                </div>
                <div className="settings-tool-when">
                  <span>适用时机：核对某次完整对话原话，或彻底清理敏感会话</span>
                  <ChevronRight size={14} />
                </div>
              </button>

              <button
                type="button"
                className="settings-tool-card"
                onClick={() => onOpenTool("curate")}
              >
                <div className="settings-tool-top">
                  <span className="settings-tool-name">
                    <span className="settings-tool-icon">
                      <Sparkles size={15} />
                    </span>
                    大模型离线整理
                  </span>
                  <span className="settings-tool-tag">旧账补录</span>
                </div>
                <div className="settings-tool-desc">
                  将过去未接入 EDCA 的旧对话、超长任务中漏记的会话，或外部粘贴的聊天记录（如微信/网页聊天）脱敏打包，交给本机或外部大模型提炼为记忆草稿，经你核对后再入库。
                </div>
                <div className="settings-tool-when">
                  <span>适用时机：日常实时写入无需点此；仅用于补挖旧记录或外部文本</span>
                  <ChevronRight size={14} />
                </div>
              </button>

              <button
                type="button"
                className="settings-tool-card"
                onClick={() => onOpenTool("recurate")}
              >
                <div className="settings-tool-top">
                  <span className="settings-tool-name">
                    <span className="settings-tool-icon">
                      <RefreshCw size={15} />
                    </span>
                    历史记忆批量重整
                  </span>
                  <span className="settings-tool-tag">标签翻新</span>
                </div>
                <div className="settings-tool-desc">
                  针对已经入库的旧记忆，批量重写高质量语义关键词、九大分类和核心实体，清理早期机械分词产生的无意义碎片标签；支持差异预览与一键回滚。
                </div>
                <div className="settings-tool-when">
                  <span>适用时机：导入大批未整理旧记忆，或发现旧条目关键词杂乱时</span>
                  <ChevronRight size={14} />
                </div>
              </button>
            </div>
          </section>

          {/* Section 2: Startup, Background & Appearance */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">启动、后台运行与外观</h3>
                <p className="settings-section-desc">
                  关闭右上角窗口默认仅隐藏界面，本地记忆服务继续在后台响应所有已接入 Agent 的检索与写入。
                </p>
              </div>
            </div>

            <div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">开机静默自启（后台运行）</div>
                  <div className="settings-row-sub">
                    写入当前 Windows 用户启动项，登录系统后静默启动 127.0.0.1 本地记忆服务，不弹黑框或窗口。
                  </div>
                </div>
                <ToggleSwitch
                  checked={!!st.autostart_enabled}
                  ariaLabel="开机静默自启"
                  onChange={(checked) => patch({ autostart_enabled: checked })}
                />
              </div>

              <div className="settings-row">
                <div>
                  <div className="settings-row-title">启动后自动恢复已授权 Agent 连接</div>
                  <div className="settings-row-sub">
                    守护进程启动时自动保持 Antigravity、Codex、Claude Code、DeepSeek Harness、WorkBuddy 等已授权状态。
                  </div>
                </div>
                <ToggleSwitch
                  checked={st.auto_connect_enabled !== false}
                  ariaLabel="启动后自动恢复已授权 Agent 连接"
                  onChange={(checked) =>
                    patch(
                      { auto_connect_enabled: checked },
                      checked ? "已开启自动连接" : "已关闭自动连接"
                    )
                  }
                />
              </div>

              <div className="settings-row">
                <div>
                  <div className="settings-row-title">关闭窗口时保持后台运行</div>
                  <div className="settings-row-sub">
                    点击右上角关闭按钮仅收起界面；如需完全停止后台服务，请使用下方「彻底退出 EDCA 后台服务」。
                  </div>
                </div>
                <ToggleSwitch
                  checked={st.close_to_tray !== false}
                  ariaLabel="关闭窗口时保持后台运行"
                  onChange={(checked) => patch({ close_to_tray: checked })}
                />
              </div>

              <div className="settings-row">
                <div>
                  <div className="settings-row-title">界面外观主题</div>
                  <div className="settings-row-sub">深色模式更适合星海图谱沉浸浏览，浅色模式适合白天阅读。</div>
                </div>
                <select
                  className="space-select"
                  style={{ width: 168, margin: 0, height: 34 }}
                  value={st.theme}
                  onChange={(e) => patch({ theme: e.target.value })}
                >
                  <option value="dark">深色（深空夜墨）</option>
                  <option value="light">浅色（简洁纸白）</option>
                  <option value="system">跟随系统</option>
                </select>
              </div>
            </div>
          </section>

          {/* Section 3: Local Dual Small Models */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">本机双小模型状态（纯离线运行）</h3>
                <p className="settings-section-desc">
                  所有向量计算与实体抽取均在你的电脑本地完成，绝不向外部服务器上传记忆内容。
                </p>
              </div>
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 8, fontSize: 13, color: "var(--ink-secondary)" }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
                <span>语义向量检索模型（BAAI / bge-small-zh-v1.5）</span>
                <span className={bge?.status === "ready" ? "status-pill ok" : "status-pill warn"}>
                  {bge?.status === "ready" ? "已就绪" : bge?.status || "未就绪"} ·{" "}
                  {bge?.retrieval_mode === "hybrid_bge_lexical" ? "语义 + 关键词混合检索" : bge?.retrieval_mode || "纯关键词回退"}
                </span>
              </div>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
                <span>本地实体抽取模型（PaddleNLP UIE-nano · 仅写入期运行）</span>
                <span className={uie?.status === "ready" ? "status-pill ok" : "status-pill warn"}>
                  {uie?.status === "ready" ? "已就绪" : uie?.status || "未就绪"} · 写入调用 {uie?.write_calls ?? 0} 次
                </span>
              </div>
            </div>

            <div style={{ display: "flex", gap: 8 }}>
              <input
                className="search-input"
                style={{ height: 36, flex: 1 }}
                value={modelPath}
                onChange={(e) => setModelPath(e.target.value)}
                placeholder="本地 BGE 模型目录路径..."
              />
              <button
                className="btn btn-primary"
                onClick={() => patch({ bge_model_dir: modelPath }, "已重新加载本地 BGE 模型")}
              >
                重新加载
              </button>
            </div>

            <div className="settings-row" style={{ paddingBottom: 0 }}>
              <div>
                <div className="settings-row-title">实验开关：高相关时返回最多 3 条候选（K3）</div>
                <div className="settings-row-sub">
                  默认单次检索最多返回 2 条精简记忆（256 字符预算内）以节省 Token；开启后在预算允许时可尝试补到 3 条。
                </div>
              </div>
              <ToggleSwitch
                checked={!!st.experimental_k3_enabled}
                ariaLabel="实验开关 K3"
                onChange={(checked) => patch({ experimental_k3_enabled: checked })}
              />
            </div>
          </section>

          {/* Section 4: Data Backup & Process Control */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">数据备份与后台进程控制</h3>
                <p className="settings-section-desc">
                  彻底退出后，EDCA 后台守护进程将完全关闭，各客户端 Hook 会静默放行且不会擅自拉起后台。
                </p>
              </div>
            </div>
            <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
              <button
                className="btn"
                onClick={async () => {
                  const data = await edcaApi.exportData();
                  const a = document.createElement("a");
                  a.href = URL.createObjectURL(
                    new Blob([JSON.stringify(data, null, 2)], { type: "application/json" })
                  );
                  a.download = "edca_backup.json";
                  a.click();
                  setNotice("已导出本机完整备份 JSON");
                }}
              >
                导出本机备份 JSON
              </button>
              <button
                className="btn"
                onClick={async () => {
                  await edcaApi.clearDemo();
                  setNotice("已清空示例沙盒库（不影响真实记忆库）");
                }}
              >
                清空示例沙盒数据
              </button>
              <button
                className="btn btn-danger"
                onClick={async () => {
                  await edcaApi.shutdown();
                  setNotice("后台服务已彻底退出，后续 Hook 将静默放行");
                }}
              >
                彻底退出 EDCA 后台服务
              </button>
            </div>
            {notice && (
              <div style={{ fontSize: 12.5, color: "var(--status-ok)", fontWeight: 500 }}>
                {notice}
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
};
