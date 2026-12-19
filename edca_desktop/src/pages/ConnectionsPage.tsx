import React, { useEffect, useState } from "react";
import { AgentCatalogSpec, ConnectionRecord, edcaApi } from "../api/edcaClient";

interface HistoryScanResult {
  agent_type: string;
  checked_paths: string[];
  matched_files: string[];
  file_count: number;
  total_turns_found: number;
  extractable_memories_estimate: number;
  sample_items: Array<{
    turn_key: string;
    source_name: string;
    role: string;
    text: string;
    recorded_at: string;
    will_extract_memory: boolean;
    extract_kind?: string | null;
  }>;
  sync_prompt: string;
  elapsed_ms: number;
}

export const ConnectionsPage: React.FC = () => {
  const [catalog, setCatalog] = useState<AgentCatalogSpec[]>([]);
  const [connections, setConnections] = useState<ConnectionRecord[]>([]);
  const [spaces, setSpaces] = useState<Array<{ space_id: string; name: string }>>([]);
  const [selected, setSelected] = useState<AgentCatalogSpec | null>(null);
  const [wizardMode, setWizardMode] = useState<"copy" | "auto">("copy");
  const [chosenSpaces, setChosenSpaces] = useState<string[]>(["personal"]);
  const [copyPrompt, setCopyPrompt] = useState("");
  const [loadingPrompt, setLoadingPrompt] = useState(false);
  const [copied, setCopied] = useState(false);
  const [statusMsg, setStatusMsg] = useState("");

  // Past memory import state
  const [historyAgent, setHistoryAgent] = useState<AgentCatalogSpec | null>(null);
  const [historySpace, setHistorySpace] = useState<string>("personal");
  const [customPath, setCustomPath] = useState<string>("");
  const [scanningHistory, setScanningHistory] = useState(false);
  const [importingHistory, setImportingHistory] = useState(false);
  const [scanResult, setScanResult] = useState<HistoryScanResult | null>(null);
  const [historyMsg, setHistoryMsg] = useState<string>("");
  const [copiedSyncPrompt, setCopiedSyncPrompt] = useState(false);
  const [bulkImporting, setBulkImporting] = useState(false);
  const [bulkMsg, setBulkMsg] = useState<string>("");

  // Auto-scan & One-Click Connect state
  const [scanMap, setScanMap] = useState<Record<string, any>>({});
  const [scanningLocal, setScanningLocal] = useState(false);
  const [connectingAgent, setConnectingAgent] = useState<string | null>(null);
  const [connectingAll, setConnectingAll] = useState(false);
  const [autoMsg, setAutoMsg] = useState<{ kind: "ok" | "warn" | "err"; text: string } | null>(null);
  const [autoSummary, setAutoSummary] = useState<{ detected: number; ready: number; connected: number } | null>(null);

  // Remote Streamable HTTP MCP (ChatGPT) state
  const [remoteStatus, setRemoteStatus] = useState<any>(null);
  const [publicUrlInput, setPublicUrlInput] = useState<string>("");
  const [remoteBusy, setRemoteBusy] = useState(false);
  const [remoteNotice, setRemoteNotice] = useState<string>("");

  const runLocalScan = async (silent = false) => {
    setScanningLocal(true);
    if (!silent) setAutoMsg(null);
    try {
      const res = await edcaApi.scanLocalAgents();
      const map: Record<string, any> = {};
      for (const a of res.agents || []) map[a.agent_type] = a;
      setScanMap(map);
      setAutoSummary({
        detected: res.detected_count,
        ready: res.auto_ready_count,
        connected: res.connected_count,
      });
      if (!silent) {
        setAutoMsg({
          kind: "ok",
          text: `扫描完成：本机检测到 ${res.detected_count} 个 Agent，其中 ${res.auto_ready_count} 个尚未接入，可点击「一键连接」。`,
        });
      }
    } catch (err) {
      if (!silent) {
        setAutoMsg({ kind: "err", text: `扫描失败：${String(err)}` });
      }
    } finally {
      setScanningLocal(false);
    }
  };

  const reload = async () => {
    const [catRes, spRes, rmRes] = await Promise.all([
      edcaApi.catalog(),
      edcaApi.listSpaces(),
      edcaApi.remoteMcpStatus().catch(() => null),
    ]);
    setCatalog(catRes.catalog);
    setConnections(catRes.connections);
    setSpaces(spRes.spaces);
    if (rmRes) {
      setRemoteStatus(rmRes);
      if (!publicUrlInput && rmRes.public_base_url) {
        setPublicUrlInput(rmRes.public_base_url);
      }
    }
    await runLocalScan(true);
  };

  const handleOneClickConnect = async (spec: AgentCatalogSpec) => {
    setConnectingAgent(spec.agent_type);
    setAutoMsg(null);
    try {
      const res = await edcaApi.oneClickConnect({
        agent_type: spec.agent_type,
        allowed_spaces: ["personal"],
        write_rules: true,
      });
      if (res.ok) {
        const cfgPath = res.config_patch?.target_path || "";
        const ruleNote = res.rule_patch?.written
          ? `，并已同步写入记忆规则`
          : res.rule_patch?.skipped
          ? `（已保留现有规则未覆盖）`
          : "";
        const manualNote = res.config_patch?.note ? ` ${res.config_patch.note}` : "";
        setAutoMsg({
          kind: "ok",
          text: `已一键连接 ${spec.display_name}！写入配置：${cfgPath}${ruleNote}（原配置已自动备份）。${manualNote} ${res.restart_required || ""}`,
        });
        await reload();
      } else {
        setAutoMsg({ kind: "warn", text: res.error || "该客户端暂不支持一键接入，请点击「提示词」手动配置。" });
      }
    } catch (err) {
      setAutoMsg({ kind: "err", text: `一键连接 ${spec.display_name} 失败：${String(err)}` });
    } finally {
      setConnectingAgent(null);
    }
  };

  const handleConnectAllDetected = async () => {
    setConnectingAll(true);
    setAutoMsg(null);
    try {
      const res = await edcaApi.connectAllDetected({ allowed_spaces: ["personal"], write_rules: true });
      const names = (res.results || [])
        .filter((r: any) => r.ok)
        .map((r: any) => r.display_name)
        .join("、");
      setAutoMsg({
        kind: res.connected > 0 ? "ok" : "warn",
        text:
          res.attempted === 0
            ? "当前没有需要新接入的本机 Agent。"
            : `一键连接完成：成功 ${res.connected} / ${res.attempted} 个（${names || "无"}）。原配置均已自动备份，重启对应客户端即可生效。`,
      });
      await reload();
    } catch (err) {
      setAutoMsg({ kind: "err", text: `批量一键连接失败：${String(err)}` });
    } finally {
      setConnectingAll(false);
    }
  };

  useEffect(() => {
    reload().catch(() => {});
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setSelected(null);
        setHistoryAgent(null);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const connByType = new Map(connections.map((c) => [c.agent_type, c]));
  const connectedCount = connections.filter((c) => c.authorized && c.status === "connected").length;

  const copyTextToClipboard = async (text: string): Promise<boolean> => {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      return true;
    } catch {
      return false;
    }
  };

  const refreshPairingPrompt = async (spec: AgentCatalogSpec, spList: string[]) => {
    setLoadingPrompt(true);
    setCopied(false);
    try {
      const pr = await edcaApi.pairingPrompt({
        agent_type: spec.agent_type,
        connection_id: `conn_${spec.agent_type}`,
        allowed_spaces: spList.length ? spList : ["personal"],
      });
      setCopyPrompt(pr.copy_prompt);
    } catch (err) {
      setCopyPrompt(`生成连接提示词失败：${String(err)}`);
    } finally {
      setLoadingPrompt(false);
    }
  };

  const openWizard = async (spec: AgentCatalogSpec) => {
    setHistoryAgent(null);
    setSelected(spec);
    setWizardMode("copy");
    setCopyPrompt("");
    setStatusMsg("");
    setCopied(false);
    const existing = connByType.get(spec.agent_type);
    const spList = existing && existing.allowed_spaces.length ? existing.allowed_spaces : ["personal"];
    setChosenSpaces(spList);
    await refreshPairingPrompt(spec, spList);
  };

  const runHistoryScan = async (spec: AgentCatalogSpec, pathOverride?: string) => {
    setScanningHistory(true);
    setHistoryMsg("");
    setCopiedSyncPrompt(false);
    try {
      const res = await edcaApi.scanAgentHistory({
        agent_type: spec.agent_type,
        custom_path: (pathOverride !== undefined ? pathOverride : customPath).trim() || undefined,
      });
      setScanResult(res);
    } catch (err) {
      setHistoryMsg(`扫描失败：${String(err)}`);
    } finally {
      setScanningHistory(false);
    }
  };

  const openHistoryModal = async (spec: AgentCatalogSpec) => {
    setSelected(null);
    setHistoryAgent(spec);
    setCustomPath("");
    setScanResult(null);
    setHistoryMsg("");
    setCopiedSyncPrompt(false);
    const existing = connByType.get(spec.agent_type);
    setHistorySpace(existing && existing.allowed_spaces.length ? existing.allowed_spaces[0] : "personal");
    await runHistoryScan(spec, "");
  };

  const handleImportHistory = async (archiveOnly = false) => {
    if (!historyAgent) return;
    setImportingHistory(true);
    setHistoryMsg("");
    try {
      const existing = connByType.get(historyAgent.agent_type);
      const res = await edcaApi.importAgentHistory({
        agent_type: historyAgent.agent_type,
        connection_id: existing?.connection_id || `conn_${historyAgent.agent_type}`,
        space_id: historySpace || "personal",
        custom_path: customPath.trim() || undefined,
        only_extractable: !archiveOnly, archive_only: archiveOnly,
      });
      setHistoryMsg(archiveOnly ?
        `已归档 ${res.imported_turns} 条消息，跳过 ${res.skipped_existing} 条重复记录，${res.blocked_count} 条受权限限制。没有生成长期记忆。请到「整理」选择会话。` :
        `导入完成：扫描 ${res.file_count} 个文件，新增 ${res.created_memories} 条长期记忆（导入 ${res.imported_turns} 条记录，自动跳过 ${res.skipped_existing} 条重复记录，耗时 ${res.elapsed_ms} ms）。可前往左侧「记忆」页查看。`
      );
      await reload();
    } catch (err) {
      setHistoryMsg(`导入失败：${String(err)}`);
    } finally {
      setImportingHistory(false);
    }
  };

  const handleBulkImportAll = async () => {
    setBulkImporting(true);
    setBulkMsg("");
    try {
      const res = await edcaApi.importAllConnectedHistory();
      setBulkMsg(
        `已完成 ${res.connected_agents} 个已连接 Agent 的以往记忆读取：共扫描 ${res.total_files} 个本地文件，新增 ${res.total_created_memories} 条长期记忆，跳过 ${res.total_skipped_existing} 条重复记录。`
      );
      await reload();
    } catch (err) {
      setBulkMsg(`批量读取失败：${String(err)}`);
    } finally {
      setBulkImporting(false);
    }
  };

  const toggleSpace = async (spaceId: string, checked: boolean) => {
    const next = checked
      ? Array.from(new Set([...chosenSpaces, spaceId]))
      : chosenSpaces.filter((x) => x !== spaceId);
    const safeNext = next.length ? next : ["personal"];
    setChosenSpaces(safeNext);
    if (selected) {
      await refreshPairingPrompt(selected, safeNext);
    }
  };

  const handleCopyPrompt = async () => {
    if (!copyPrompt) return;
    const ok = await copyTextToClipboard(copyPrompt);
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), 2500);
    } else {
      setStatusMsg("请手动全选下方文本框内容复制");
    }
  };

  const capLabels: Array<[string, string]> = [
    ["search_memory", "可查记忆"],
    ["explicit_save", "可主动保存"],
    ["auto_record_user", "自动记用户"],
    ["auto_record_assistant", "自动记回复"],
    ["auto_inject_context", "自动供上下文"],
  ];

  const readyCount = autoSummary?.ready ?? catalog.filter((s) => {
    const sc = scanMap[s.agent_type];
    return sc?.detected && sc?.auto_connect_supported && !sc?.is_connected;
  }).length;

  const sortedCatalog = [...catalog].sort((a, b) => {
    const rank = (spec: AgentCatalogSpec) => {
      const conn = connByType.get(spec.agent_type);
      const isConn = conn?.status === "connected" && conn?.authorized;
      const sc = scanMap[spec.agent_type];
      if (sc?.detected && sc?.auto_connect_supported && !isConn) return 0; // Detected & ready to 1-click connect first!
      if (isConn) return 1;
      if (sc?.detected) return 2;
      if (spec.agent_type === "chatgpt_web") return 3;
      return 4;
    };
    return rank(a) - rank(b);
  });

  return (
    <div className="edca-main">
      <div className="edca-topbar">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <div>
            <h2 style={{ margin: 0, fontSize: 18 }}>自动扫描与一键连接</h2>
            <div style={{ fontSize: 12, color: "var(--ink-muted)", marginTop: 2 }}>
              EDCA 会自动扫描本机已安装的 AI 客户端并直接合并写入配置（修改前自动备份，保留你原有的其他 MCP/规则），无需再手动复制提示词。
              {autoSummary && (
                <span style={{ marginLeft: 8, color: "var(--accent)" }}>
                  已检测 {autoSummary.detected} 个 · 待直连 {autoSummary.ready} 个 · 已连接 {autoSummary.connected} 个
                </span>
              )}
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <button className="btn" disabled={scanningLocal} onClick={() => runLocalScan(false)}>
              {scanningLocal ? "正在扫描…" : "扫描本机 Agent"}
            </button>
            <button
              className="btn btn-primary"
              disabled={readyCount === 0 || connectingAll}
              onClick={handleConnectAllDetected}
              title={readyCount === 0 ? "本机暂无待连接的已检测 Agent" : "自动备份原配置并一键接入全部已检测到的本机 Agent"}
            >
              {connectingAll ? "正在一键连接…" : `一键连接全部 (${readyCount})`}
            </button>
            <button
              className="btn"
              disabled={connectedCount === 0 || bulkImporting}
              title={connectedCount === 0 ? "请先连接至少一个 Agent" : "自动扫描所有已连接 Agent 的本机历史并去重导入"}
              onClick={handleBulkImportAll}
            >
              {bulkImporting ? "正在读取…" : `读取以往记忆 (${connectedCount})`}
            </button>
          </div>
        </div>
        {autoMsg && (
          <div
            style={{
              fontSize: 12.5,
              color: autoMsg.kind === "err" ? "var(--status-err)" : autoMsg.kind === "warn" ? "var(--status-warn)" : "var(--status-ok)",
              background: autoMsg.kind === "err" ? "var(--status-err-bg)" : autoMsg.kind === "warn" ? "var(--status-warn-bg)" : "var(--status-ok-bg)",
              padding: "9px 13px",
              borderRadius: 10,
              border: "1px solid rgba(255,255,255,0.08)",
            }}
          >
            {autoMsg.text}
          </div>
        )}
        {bulkMsg && (
          <div style={{ fontSize: 12, color: "var(--status-ok)", background: "var(--status-ok-bg)", padding: "8px 12px", borderRadius: 8 }}>
            {bulkMsg}
          </div>
        )}
      </div>

      <div className="timeline-scroll">
        {sortedCatalog.map((spec) => {
          const conn = connByType.get(spec.agent_type);
          const isConnected = conn?.status === "connected" && conn?.authorized;
          const sc = scanMap[spec.agent_type];
          const canOneClick = Boolean(sc?.auto_connect_supported);
          const isDetected = Boolean(sc?.detected);
          const isBusy = connectingAgent === spec.agent_type;
          const caps = conn?.capabilities || spec.default_capabilities;
          return (
            <div key={spec.agent_type} className="agent-row">
              <div>
                <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <strong>{spec.display_name}</strong>
                  <span className="mono" style={{ color: "var(--ink-muted)" }}>{spec.category}</span>
                  {isConnected && <span className="status-pill ok">已连接</span>}
                  {!isConnected && isDetected && canOneClick && (
                    <span className="status-pill warn">已检测到 · 可一键连接</span>
                  )}
                  {!canOneClick && (
                    <span className="status-pill" style={{ color: "var(--ink-muted)" }}>网页端 / 远程接入</span>
                  )}
                </div>
                <div style={{ fontSize: 12, color: "var(--ink-secondary)", marginTop: 4 }}>
                  {sc?.detect_reason ? `${sc.detect_reason} · ` : ""}
                  {spec.notes}
                </div>
                {sc?.config_path && (
                  <div className="mono" style={{ fontSize: 11, color: "var(--ink-muted)", marginTop: 3 }}>
                    配置：{sc.config_path}
                    {sc.config_has_edca ? "（已写入 edca-memory）" : ""}
                  </div>
                )}
                {spec.history_retention_warning && (
                  <div style={{ fontSize: 12, color: "var(--status-warn)", marginTop: 4 }}>
                    提示：{spec.history_retention_warning}
                  </div>
                )}
              </div>
              <div className="cap-grid">
                {capLabels.map(([k, lbl]) => {
                  const v = caps[k] || "未实测";
                  return (
                    <span
                      key={k}
                      className={v === "已验证" || v === "已授权" ? "cap-chip verified" : v === "当前不支持" ? "cap-chip unsupported" : "cap-chip"}
                    >
                      {lbl}：{v}
                    </span>
                  );
                })}
              </div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap", justifyContent: "flex-end" }}>
                {canOneClick && !isConnected && (
                  <button
                    className="btn btn-primary"
                    disabled={isBusy}
                    onClick={() => handleOneClickConnect(spec)}
                  >
                    {isBusy ? "连接中…" : "一键连接"}
                  </button>
                )}
                {!canOneClick && (
                  <button className="btn btn-primary" onClick={() => openWizard(spec)}>
                    {conn ? "管理远程连接" : "网页端向导"}
                  </button>
                )}
                {canOneClick && isConnected && (
                  <button className="btn" onClick={() => openHistoryModal(spec)}>
                    读取以往记忆
                  </button>
                )}
                {canOneClick && (
                  <button className="btn btn-ghost" style={{ fontSize: 12 }} onClick={() => openWizard(spec)}>
                    提示词/详情
                  </button>
                )}
                {conn && (
                  <button
                    className="btn"
                    onClick={async () => {
                      if (canOneClick) {
                        const r = await edcaApi.oneClickDisconnect({
                          agent_type: spec.agent_type,
                          connection_id: conn.connection_id,
                          remove_config: true,
                        });
                        setAutoMsg({
                          kind: "ok",
                          text: `已断开 ${spec.display_name}${r.config_rollback?.rolled_back ? "，并已从配置文件安全移除 edca-memory 条目" : ""}。`,
                        });
                      } else {
                        await edcaApi.disconnect({ connection_id: conn.connection_id });
                      }
                      await reload();
                    }}
                  >
                    断开
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* 连接向导弹窗 */}
      {selected && (
        <div className="modal-backdrop" onClick={() => setSelected(null)}>
          <div className="modal-dialog" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <div style={{ minWidth: 0 }}>
                <strong style={{ fontSize: 17, display: "block" }}>连接向导：{selected.display_name}</strong>
                <div style={{ fontSize: 12, color: "var(--ink-muted)", marginTop: 4 }}>
                  先点击「1. 确认授权」，再复制下方提示词发给 {selected.display_name}，Agent 会自动完成本地接入与握手。
                </div>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexShrink: 0 }}>
                <div className="tab-group">
                  <button
                    className={`tab-btn ${wizardMode === "copy" ? "active" : ""}`}
                    onClick={() => setWizardMode("copy")}
                  >
                    复制提示词（推荐）
                  </button>
                  <button
                    className={`tab-btn ${wizardMode === "auto" ? "active" : ""}`}
                    onClick={() => setWizardMode("auto")}
                  >
                    配置路径
                  </button>
                </div>
                <button className="modal-close-btn" aria-label="关闭" onClick={() => setSelected(null)}>×</button>
              </div>
            </div>

            <div style={{ display: "flex", gap: 12, marginBottom: 12, flexWrap: "wrap", alignItems: "center" }}>
              <span style={{ fontSize: 12, color: "var(--ink-muted)" }}>授权访问的记忆空间：</span>
              {spaces.map((sp) => (
                <label key={sp.space_id} style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
                  <input
                    type="checkbox"
                    checked={chosenSpaces.includes(sp.space_id)}
                    onChange={(e) => toggleSpace(sp.space_id, e.target.checked)}
                  />
                  {sp.name}
                </label>
              ))}
            </div>

            {selected.agent_type === "chatgpt_web" && remoteStatus && (
              <div
                style={{
                  border: "1px solid var(--border-strong)",
                  borderRadius: 10,
                  padding: 14,
                  marginBottom: 14,
                  background: "var(--bg-app)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 10,
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <strong style={{ fontSize: 14 }}>远程 Streamable HTTP MCP 服务（默认关闭）</strong>
                    <span className={`status-pill ${remoteStatus.running ? "ok" : "warn"}`}>
                      {remoteStatus.running ? `运行中 · 127.0.0.1:${remoteStatus.port}` : "已关闭"}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                    <button
                      className="btn btn-primary"
                      disabled={remoteBusy}
                      onClick={async () => {
                        setRemoteBusy(true);
                        setRemoteNotice("");
                        try {
                          const next = remoteStatus.running
                            ? await edcaApi.remoteMcpStop()
                            : await edcaApi.remoteMcpStart({ public_url: publicUrlInput.trim() || undefined });
                          setRemoteStatus(next);
                          setRemoteNotice(next.running ? `远程 MCP 服务已启动（独立端口 ${next.port}，已隔离本地管理后台）` : "远程 MCP 服务已关闭");
                          await refreshPairingPrompt(selected, chosenSpaces);
                        } finally {
                          setRemoteBusy(false);
                        }
                      }}
                    >
                      {remoteStatus.running ? "关闭远程服务" : "开启远程 MCP 服务"}
                    </button>
                    {remoteStatus.running && remoteStatus.cloudflared_available && (
                      <button
                        className="btn"
                        disabled={remoteBusy}
                        onClick={async () => {
                          setRemoteBusy(true);
                          setRemoteNotice("");
                          try {
                            const next = remoteStatus.tunnel_running
                              ? await edcaApi.remoteMcpTunnelStop()
                              : await edcaApi.remoteMcpTunnelStart();
                            setRemoteStatus(next);
                            if (next.tunnel_url) setPublicUrlInput(next.tunnel_url);
                            setRemoteNotice(next.tunnel_error || (next.tunnel_url ? `Cloudflare 隧道已就绪：${next.tunnel_url}` : "已停止隧道"));
                            await refreshPairingPrompt(selected, chosenSpaces);
                          } finally {
                            setRemoteBusy(false);
                          }
                        }}
                      >
                        {remoteStatus.tunnel_running ? "停止 Cloudflare 隧道" : "一键启动 Cloudflare 隧道"}
                      </button>
                    )}
                    <button
                      className="btn"
                      disabled={remoteBusy}
                      onClick={async () => {
                        setRemoteBusy(true);
                        try {
                          const next = await edcaApi.remoteMcpRevoke();
                          setRemoteStatus(next);
                          setRemoteNotice("已撤销全部远程 OAuth Token 并轮换授权口令。");
                          await refreshPairingPrompt(selected, chosenSpaces);
                        } finally {
                          setRemoteBusy(false);
                        }
                      }}
                    >
                      撤销全部远程凭证
                    </button>
                  </div>
                </div>

                <div style={{ display: "grid", gridTemplateColumns: "1fr auto", gap: 8, alignItems: "center" }}>
                  <input
                    className="search-input"
                    style={{ height: 34, fontSize: 12 }}
                    placeholder="粘贴你的 HTTPS 隧道地址（例如 https://xxxx.trycloudflare.com）"
                    value={publicUrlInput}
                    onChange={(e) => setPublicUrlInput(e.target.value)}
                  />
                  <button
                    className="btn"
                    disabled={remoteBusy}
                    onClick={async () => {
                      setRemoteBusy(true);
                      try {
                        const next = await edcaApi.remoteMcpConfig(publicUrlInput.trim());
                        setRemoteStatus(next);
                        setRemoteNotice(next.mcp_endpoint_url ? `已保存远程地址：${next.mcp_endpoint_url}` : "已清空公网地址");
                        await refreshPairingPrompt(selected, chosenSpaces);
                      } finally {
                        setRemoteBusy(false);
                      }
                    }}
                  >
                    保存隧道地址
                  </button>
                </div>

                <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center", fontSize: 12 }}>
                  <span>
                    ChatGPT MCP 地址：<strong className="mono">{remoteStatus.mcp_endpoint_url || "（填完 HTTPS 隧道地址后自动生成）"}</strong>
                  </span>
                  {remoteStatus.mcp_endpoint_url && (
                    <button
                      className="btn"
                      style={{ height: 26, padding: "0 10px", fontSize: 12 }}
                      onClick={async () => {
                        await copyTextToClipboard(remoteStatus.mcp_endpoint_url);
                        setRemoteNotice("已复制 ChatGPT MCP 连接地址！");
                      }}
                    >
                      复制连接地址
                    </button>
                  )}
                  <button
                    className="btn"
                    style={{ height: 26, padding: "0 10px", fontSize: 12 }}
                    onClick={async () => {
                      await copyTextToClipboard(remoteStatus.tunnel_command);
                      setRemoteNotice("已复制 Cloudflare Tunnel 启动命令！");
                    }}
                  >
                    复制隧道命令
                  </button>
                </div>

                <div style={{ display: "flex", gap: 12, flexWrap: "wrap", alignItems: "center", fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>
                    OAuth 授权口令（Passcode）：<strong className="mono" style={{ color: "var(--ink-primary)" }}>{remoteStatus.passcode}</strong>
                  </span>
                  <button
                    className="btn"
                    style={{ height: 26, padding: "0 10px", fontSize: 12 }}
                    onClick={async () => {
                      await copyTextToClipboard(remoteStatus.passcode);
                      setRemoteNotice("已复制 OAuth 授权口令！");
                    }}
                  >
                    复制口令
                  </button>
                  <span>已签发 OAuth Token：{remoteStatus.active_oauth_tokens} 个</span>
                </div>

                {remoteNotice && (
                  <div style={{ fontSize: 12, color: "var(--status-ok)" }}>{remoteNotice}</div>
                )}
              </div>
            )}

            {wizardMode === "copy" ? (
              <div>
                <textarea
                  readOnly
                  value={loadingPrompt ? "正在生成专属连接提示词..." : copyPrompt}
                  rows={14}
                  onFocus={(e) => e.currentTarget.select()}
                  style={{
                    width: "100%",
                    fontFamily: "var(--font-mono)",
                    fontSize: 12,
                    lineHeight: 1.55,
                    padding: 12,
                    borderRadius: 8,
                    border: "1px solid var(--border-hairline)",
                    background: "var(--bg-app)",
                    color: "var(--ink-primary)",
                    resize: "vertical",
                  }}
                />
              </div>
            ) : (
              <div style={{ fontSize: 13, color: "var(--ink-secondary)", lineHeight: 1.75 }}>
                <div>目标配置文件：<span className="mono">{selected.config_path_template}</span></div>
                <div>生效与撤销：{selected.restart_required}；点击「断开」即撤销本地授权，或手动删除配置中的 `edca-memory` 条目。</div>
              </div>
            )}

            <div style={{ display: "flex", gap: 8, marginTop: 14, alignItems: "center", flexWrap: "wrap" }}>
              <button
                className="btn btn-primary"
                onClick={async () => {
                  await edcaApi.saveConnection({
                    connection_id: `conn_${selected.agent_type}`,
                    agent_type: selected.agent_type,
                    display_name: selected.display_name,
                    allowed_spaces: chosenSpaces,
                    authorized: true,
                    status: "connected",
                  });
                  setStatusMsg(`已授权 ${selected.display_name}（空间：${chosenSpaces.join(", ")}）`);
                  await reload();
                }}
              >
                1. 确认授权
              </button>
              <button className="btn btn-primary" onClick={handleCopyPrompt} disabled={loadingPrompt || !copyPrompt}>
                {copied ? "✓ 已复制到剪贴板" : "2. 一键复制提示词给 Agent"}
              </button>
              <button className="btn" onClick={() => openHistoryModal(selected)}>
                读取以往记忆
              </button>
              <button className="btn" onClick={() => setSelected(null)}>关闭</button>
              {statusMsg && <span style={{ fontSize: 12, color: "var(--status-ok)" }}>{statusMsg}</span>}
            </div>
          </div>
        </div>
      )}

      {/* 读取已连接 Agent 以往记忆弹窗 */}
      {historyAgent && (
        <div className="modal-backdrop" onClick={() => setHistoryAgent(null)}>
          <div className="modal-dialog" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <div style={{ minWidth: 0 }}>
                <strong style={{ fontSize: 17, display: "block" }}>读取以往记忆：{historyAgent.display_name}</strong>
                <div style={{ fontSize: 12, color: "var(--ink-muted)", marginTop: 4 }}>
                  要用大模型逐条审核，请选「只归档会话」。直接导入会按原有规则提炼并写入长期记忆。
                </div>
              </div>
              <button className="modal-close-btn" aria-label="关闭" onClick={() => setHistoryAgent(null)}>×</button>
            </div>

            <div style={{ display: "grid", gridTemplateColumns: "1fr auto", gap: 8, marginBottom: 12 }}>
              <input
                className="search-input"
                style={{ height: 36 }}
                placeholder="可选：留空则自动扫描默认位置，或粘贴本机历史文件/文件夹路径（.jsonl / .json / .md / .txt）"
                value={customPath}
                onChange={(e) => { setCustomPath(e.target.value); setScanResult(null); }}
              />
              <button className="btn" disabled={scanningHistory} onClick={() => runHistoryScan(historyAgent)}>
                {scanningHistory ? "扫描中..." : "重新扫描"}
              </button>
            </div>

            <div style={{ display: "flex", gap: 12, alignItems: "center", marginBottom: 12, flexWrap: "wrap" }}>
              <span style={{ fontSize: 12, color: "var(--ink-muted)" }}>导入到记忆空间：</span>
              <select
                className="space-select"
                style={{ width: 180, marginBottom: 0 }}
                value={historySpace}
                onChange={(e) => setHistorySpace(e.target.value)}
              >
                {spaces.map((sp) => (
                  <option key={sp.space_id} value={sp.space_id}>{sp.name}</option>
                ))}
              </select>
              {scanResult && (
                <span style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
                  发现 <strong>{scanResult.file_count}</strong> 个文件 · 读取 <strong>{scanResult.total_turns_found}</strong> 条记录 · 预计提炼 <strong>{scanResult.extractable_memories_estimate}</strong> 条长期记忆
                </span>
              )}
            </div>

            {scanningHistory ? (
              <div style={{ padding: 24, textAlign: "center", color: "var(--ink-muted)" }}>
                正在只读扫描 {historyAgent.display_name} 的本机历史与记忆文件...
              </div>
            ) : scanResult ? (
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                {scanResult.sample_items.length > 0 ? (
                  <div
                    style={{
                      maxHeight: 260,
                      overflowY: "auto",
                      border: "1px solid var(--border-hairline)",
                      borderRadius: 8,
                      background: "var(--bg-app)",
                      padding: 10,
                      display: "flex",
                      flexDirection: "column",
                      gap: 8,
                    }}
                  >
                    {scanResult.sample_items.map((it) => (
                      <div
                        key={it.turn_key}
                        style={{
                          background: "var(--bg-paper)",
                          border: "1px solid var(--border-hairline)",
                          borderRadius: 6,
                          padding: "8px 10px",
                          fontSize: 12,
                        }}
                      >
                        <div style={{ display: "flex", justifyContent: "space-between", gap: 8, marginBottom: 4, color: "var(--ink-muted)" }}>
                          <span className="mono">{it.source_name} · {it.recorded_at.slice(0, 10)}</span>
                          {it.will_extract_memory ? (
                            <span className="cap-chip verified">直接导入时提炼</span>
                          ) : (
                            <span className="cap-chip">仅留原文</span>
                          )}
                        </div>
                        <div style={{ color: "var(--ink-primary)", lineHeight: 1.5 }}>{it.text}</div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div
                    style={{
                      padding: 14,
                      borderRadius: 8,
                      background: "var(--bg-app)",
                      border: "1px solid var(--border-hairline)",
                      fontSize: 12,
                      color: "var(--ink-secondary)",
                      lineHeight: 1.7,
                    }}
                  >
                    <div><strong>未在默认本机目录发现可读的历史记录文件。</strong></div>
                    <div>已检查路径：<span className="mono">{scanResult.checked_paths.join(" ； ")}</span></div>
                    <div style={{ marginTop: 6 }}>
                      你可以：1）在上方输入框粘贴该 Agent 的导出文件或历史目录路径后点「重新扫描」；2）或点击下方「复制自助同步提示词」，直接发给已连接的 {historyAgent.display_name} 让它主动把以往记忆通过 `edca_save` 写入 EDCA。
                    </div>
                  </div>
                )}

                {historyMsg && (
                  <div style={{ fontSize: 12, color: "var(--status-ok)", background: "var(--status-ok-bg)", padding: "8px 12px", borderRadius: 8 }}>
                    {historyMsg}
                  </div>
                )}

                <div style={{ display: "flex", gap: 8, marginTop: 6, flexWrap: "wrap", alignItems: "center" }}>
                  <button
                    className="btn btn-primary"
                    disabled={importingHistory || !scanResult.total_turns_found}
                    onClick={() => handleImportHistory(true)}
                  >只归档会话，稍后整理</button>
                  <button
                    className="btn"
                    disabled={importingHistory || scanResult.extractable_memories_estimate === 0}
                    onClick={() => handleImportHistory()}
                  >
                    {importingHistory
                      ? "正在导入并建立本地索引..."
                      : `直接导入 ${scanResult.extractable_memories_estimate} 条候选记忆`}
                  </button>
                  <button
                    className="btn"
                    onClick={async () => {
                      const ok = await copyTextToClipboard(scanResult.sync_prompt);
                      if (ok) {
                        setCopiedSyncPrompt(true);
                        setTimeout(() => setCopiedSyncPrompt(false), 2500);
                      }
                    }}
                  >
                    {copiedSyncPrompt ? "✓ 已复制自助同步提示词" : "复制「让 Agent 自助同步以往记忆」提示词"}
                  </button>
                  <button className="btn" onClick={() => setHistoryAgent(null)}>关闭</button>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      )}
    </div>
  );
};
