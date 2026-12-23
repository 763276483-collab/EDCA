import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Check,
  Copy,
  Download,
  ExternalLink,
  FolderOpen,
  Laptop,
  Monitor,
  Play,
  Plug,
  RefreshCw,
  Server,
  Shield,
  Smartphone,
  Square,
  Wifi,
  WifiOff,
} from "lucide-react";
import { DeviceLinkClientKitResult, DeviceLinkStatus, edcaApi } from "../api/edcaClient";

const POLL_INTERVAL_MS = 3000;

interface DeviceLinkPageProps {
  onRoleChanged?: () => void;
  onOpenConnections?: () => void;
}

function formatScopeLabel(s: string): string {
  if (s === "memory") return "记忆库";
  if (s === "chat") return "群聊协作";
  if (s === "mcp") return "远程 AI (MCP)";
  return s;
}

function isBackendOutdatedError(err: unknown): boolean {
  const msg = err instanceof Error ? err.message : String(err);
  return msg.includes("(404)") || msg.includes("unknown_device_link_action") || msg.toLowerCase().includes("not found");
}

function getFriendlyError(err: unknown): string {
  const msg = err instanceof Error ? err.message : String(err);
  if (msg.includes("login_unavailable")) return "当前没有可用的登录授权地址，请先启动引擎或稍后重试。";
  if (msg.includes("desktop_closed")) return "EDCA 后台正在关闭，无法执行此操作。";
  if (msg.includes("device_link_start_failed")) return "启动内嵌网络引擎失败，请确认 edca-link.exe 存在、未被拦截，且没有残留进程占用端口。";
  if (msg.includes("device_link_stop_failed")) return "停止内嵌网络引擎失败。";
  if (msg.includes("device_link_login_failed")) return "打开系统浏览器授权页失败。";
  if (msg.includes("device_link_grant_failed")) return "更新设备授权失败。";
  if (msg.includes("invalid_device_grant")) return "授权参数无效，请刷新设备列表后重试。";
  if (msg.includes("device_link_config_failed")) return "保存随 EDCA 启动偏好失败。";
  if (msg.includes("device_link_role_failed")) return "切换主/副电脑角色失败，请稍后重试。";
  return msg || "请求设备互联接口失败。";
}

function getEngineStateLabel(state?: string): string {
  switch (state) {
    case "running":
      return "网络在线";
    case "needs_login":
      return "待登录授权";
    case "starting":
      return "正在启动…";
    case "error":
      return "运行异常";
    case "stopped":
    default:
      return "已停止";
  }
}

export const DeviceLinkPage: React.FC<DeviceLinkPageProps> = ({ onRoleChanged, onOpenConnections }) => {
  const [status, setStatus] = useState<DeviceLinkStatus | null>(null);
  const [backendOutdated, setBackendOutdated] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState<
    "start" | "stop" | "login" | "config" | "grant" | "export" | "role" | "probe" | null
  >(null);
  const [grantBusyPeerId, setGrantBusyPeerId] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [noticeMsg, setNoticeMsg] = useState<string | null>(null);
  const [exportedKit, setExportedKit] = useState<DeviceLinkClientKitResult | null>(null);
  const [showDirectSnippet, setShowDirectSnippet] = useState(false);
  const [copiedDirect, setCopiedDirect] = useState(false);

  // Client-mode editable inputs (synced from server unless actively edited)
  const [targetHostInput, setTargetHostInput] = useState("");
  const [targetPortInput, setTargetPortInput] = useState("47841");
  const [dirtyTarget, setDirtyTarget] = useState(false);

  const inFlightRef = useRef(false);
  const revision = useRef(0);
  const acting = useRef(false);
  const mountedRef = useRef(true);

  const syncInputsFromStatus = useCallback(
    (next: DeviceLinkStatus, force = false) => {
      if (force || !dirtyTarget) {
        setTargetHostInput(next.target_host || "");
        setTargetPortInput(String(next.target_port || 47841));
        if (force) setDirtyTarget(false);
      }
    },
    [dirtyTarget]
  );

  const fetchStatus = useCallback(
    async (silent = false) => {
      if (inFlightRef.current || acting.current) return;
      const requestRevision = revision.current;
      inFlightRef.current = true;
      if (!silent) setErrorMsg(null);
      try {
        const next = await edcaApi.deviceLinkStatus();
        if (!mountedRef.current || requestRevision !== revision.current) return;
        setStatus(next);
        syncInputsFromStatus(next, false);
        setBackendOutdated(false);
        setErrorMsg(null);
      } catch (err) {
        if (!mountedRef.current || requestRevision !== revision.current) return;
        setStatus(null);
        setNoticeMsg(null);
        if (isBackendOutdatedError(err)) {
          setBackendOutdated(true);
          setErrorMsg(null);
        } else {
          setErrorMsg(getFriendlyError(err));
        }
      } finally {
        inFlightRef.current = false;
        if (mountedRef.current) setLoading(false);
      }
    },
    [syncInputsFromStatus]
  );

  useEffect(() => {
    mountedRef.current = true;
    if (backendOutdated) return () => { mountedRef.current = false; };
    void fetchStatus(false);

    const timer = window.setInterval(() => {
      if (!backendOutdated) {
        void fetchStatus(true);
      }
    }, POLL_INTERVAL_MS);

    return () => {
      mountedRef.current = false;
      window.clearInterval(timer);
    };
  }, [fetchStatus, backendOutdated]);

  const handleAction = useCallback(async (action: "start" | "stop" | "login") => {
    if (acting.current) return;
    acting.current = true;
    revision.current++;
    setBusyAction(action);
    setErrorMsg(null);
    setNoticeMsg(null);
    try {
      const next =
        action === "start"
          ? await edcaApi.deviceLinkStart()
          : action === "stop"
          ? await edcaApi.deviceLinkStop()
          : await edcaApi.deviceLinkLogin();
      if (!mountedRef.current) return;
      setStatus(next);
      setBackendOutdated(false);
      if (action === "login") {
        setNoticeMsg("已请求系统浏览器打开官方授权页，请登录与主电脑相同的 Tailscale 账号。");
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (isBackendOutdatedError(err)) {
        setBackendOutdated(true);
      } else {
        setErrorMsg(getFriendlyError(err));
      }
    } finally {
      acting.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  }, []);

  const handleToggleAutoStart = useCallback(async (checked: boolean) => {
    if (acting.current) return;
    acting.current = true;
    revision.current++;
    setBusyAction("config");
    setErrorMsg(null);
    setNoticeMsg(null);
    try {
      const next = await edcaApi.deviceLinkConfig(checked);
      if (!mountedRef.current) return;
      setStatus(next);
      setNoticeMsg(checked ? "已开启随 EDCA 启动自动连接。" : "已关闭随 EDCA 启动自动连接。");
    } catch (err) {
      if (!mountedRef.current) return;
      if (isBackendOutdatedError(err)) {
        setBackendOutdated(true);
      } else {
        setErrorMsg(getFriendlyError(err));
      }
    } finally {
      acting.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  }, []);

  const handleSetRoleConfig = useCallback(
    async (
      patch: {
        role?: "host" | "client";
        client_transport?: "tsnet" | "direct";
        target_host?: string;
        target_hostname?: string;
        target_port?: number;
      },
      successMsg?: string,
      alsoProbe = false
    ) => {
      if (acting.current) return;
      acting.current = true;
      revision.current++;
      setBusyAction("role");
      setErrorMsg(null);
      setNoticeMsg(null);
      try {
        let next = await edcaApi.deviceLinkSetRole(patch);
        if (!mountedRef.current) return;
        if (alsoProbe && next.role === "client") {
          next = await edcaApi.deviceLinkProbeHost();
          if (!mountedRef.current) return;
        }
        setStatus(next);
        syncInputsFromStatus(next, true);
        setBackendOutdated(false);
        if (successMsg) setNoticeMsg(successMsg);
        if (patch.role !== undefined && onRoleChanged) {
          onRoleChanged();
        }
      } catch (err) {
        if (!mountedRef.current) return;
        if (isBackendOutdatedError(err)) {
          setBackendOutdated(true);
        } else {
          setErrorMsg(getFriendlyError(err));
        }
      } finally {
        acting.current = false;
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [onRoleChanged, syncInputsFromStatus]
  );

  const handleProbeHost = useCallback(async () => {
    if (acting.current) return;
    acting.current = true;
    revision.current++;
    setBusyAction("probe");
    setErrorMsg(null);
    setNoticeMsg(null);
    try {
      // Save unsaved target inputs first if edited
      if (dirtyTarget) {
        const parsedPort = parseInt(targetPortInput, 10) || 47841;
        await edcaApi.deviceLinkSetRole({
          target_host: targetHostInput.trim(),
          target_port: parsedPort,
        });
      }
      const next = await edcaApi.deviceLinkProbeHost();
      if (!mountedRef.current) return;
      setStatus(next);
      syncInputsFromStatus(next, true);
      const p = next.last_probe;
      if (p?.mcp_ready) {
        setNoticeMsg(
          `连接主电脑成功（${p.latency_ms} ms）！已授权 MCP 读写${p.memory_ready ? "与记忆库浏览" : ""}，空间：${
            (p.allowed_spaces || []).join("、") || "personal"
          }`
        );
        if (onRoleChanged) onRoleChanged();
      } else if (p?.connected_needs_mcp || p?.status_code === 403) {
        setNoticeMsg(
          "已向主电脑发出探测请求！请回到主电脑 EDCA「设备互联」页，找到标有「最近 20 秒有请求」的本机，勾选「允许远程电脑 AI 接入（MCP 读写记忆库）」，再回来点一次测试。"
        );
      } else {
        setErrorMsg(p?.error || "无法连接到目标主电脑，请确认主电脑已启动设备互联且地址正确。");
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorMsg(getFriendlyError(err));
    } finally {
      acting.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  }, [dirtyTarget, onRoleChanged, syncInputsFromStatus, targetHostInput, targetPortInput]);

  const handleSetGrant = useCallback(async (peerId: string, scopes: string[]) => {
    if (!peerId || acting.current) return;
    acting.current = true;
    revision.current++;
    setBusyAction("grant");
    setGrantBusyPeerId(peerId);
    setErrorMsg(null);
    setNoticeMsg(null);
    try {
      const next = await edcaApi.deviceLinkGrant(peerId, scopes);
      if (!mountedRef.current) return;
      setStatus(next);
      setBackendOutdated(false);
      setNoticeMsg(
        scopes.length === 0
          ? "已撤销该设备的业务访问授权。"
          : `已更新授权：${scopes.map(formatScopeLabel).join("、")}`
      );
    } catch (err) {
      if (!mountedRef.current) return;
      if (isBackendOutdatedError(err)) {
        setBackendOutdated(true);
      } else {
        setErrorMsg(getFriendlyError(err));
      }
    } finally {
      acting.current = false;
      if (mountedRef.current) {
        setBusyAction(null);
        setGrantBusyPeerId(null);
      }
    }
  }, []);

  const handleExportClientKit = useCallback(async () => {
    if (acting.current) return;
    acting.current = true;
    setBusyAction("export");
    setErrorMsg(null);
    setNoticeMsg(null);
    try {
      const res = await edcaApi.deviceLinkExportClientKit();
      if (!mountedRef.current) return;
      setExportedKit(res);
      setNoticeMsg(`已生成轻量副机包（${(res.size_bytes / 1024 / 1024).toFixed(1)} MB）：${res.zip_path}`);
    } catch (err) {
      if (!mountedRef.current) return;
      if (isBackendOutdatedError(err)) {
        setBackendOutdated(true);
      } else {
        setErrorMsg(getFriendlyError(err));
      }
    } finally {
      acting.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  }, []);

  const role: "host" | "client" = status?.role === "client" ? "client" : "host";
  const clientTransport: "tsnet" | "direct" = status?.client_transport === "direct" ? "direct" : "tsnet";
  const isRunning = status?.state === "running";
  const isStarting = status?.state === "starting";
  const isNeedsLogin = status?.state === "needs_login";
  const canStop = isRunning || isStarting || isNeedsLogin;
  const peers = status?.peers || [];
  const ips = status?.tailscale_ips || [];
  const grants = status?.grants || {};
  const grantedPeerCount = Object.values(grants).filter((s) => Array.isArray(s) && s.length > 0).length;
  const lastProbe = status?.last_probe || null;

  const primaryIPv4 = ips.find((ip) => !ip.includes(":")) || ips[0] || "";
  const directSnippet = JSON.stringify(
    {
      mcpServers: {
        "edca-memory": {
          command: "C:\\Path\\To\\EDCA-Remote-Client\\edca-link.exe",
          args: [
            "mcp",
            "--agent-type",
            "antigravity",
            "--direct-host",
            primaryIPv4 || "<主电脑 Tailscale IP>",
            "--target-port",
            String(status?.proto_port ?? 47841),
          ],
        },
      },
    },
    null,
    2
  );

  const cardStyle: React.CSSProperties = {
    background: "var(--bg-panel)",
    border: "1px solid var(--border-hairline)",
    borderRadius: 12,
    padding: "18px 20px",
    display: "flex",
    flexDirection: "column",
    gap: 14,
  };

  const chipStyle = (tone: "ok" | "warn" | "err" | "neutral"): React.CSSProperties => {
    const map = {
      ok: { border: "var(--status-ok)", bg: "var(--status-ok-bg)", color: "var(--status-ok)" },
      warn: { border: "var(--status-warn)", bg: "var(--status-warn-bg)", color: "var(--status-warn)" },
      err: { border: "var(--status-err)", bg: "var(--status-err-bg)", color: "var(--status-err)" },
      neutral: { border: "var(--border-hairline)", bg: "var(--bg-app)", color: "var(--ink-primary)" },
    }[tone];
    return {
      border: `1px solid ${map.border}`,
      background: map.bg,
      color: map.color,
      borderRadius: 9,
      padding: "10px 12px",
      display: "flex",
      flexDirection: "column",
      gap: 3,
    };
  };

  const roleCardStyle = (selected: boolean): React.CSSProperties => ({
    flex: "1 1 280px",
    textAlign: "left",
    padding: "14px 16px",
    borderRadius: 10,
    border: selected ? "1.5px solid var(--accent)" : "1px solid var(--border-hairline)",
    background: selected ? "rgba(124, 102, 245, 0.10)" : "var(--bg-app)",
    color: "var(--ink-primary)",
    cursor: busyAction !== null || backendOutdated ? "not-allowed" : "pointer",
    display: "flex",
    flexDirection: "column",
    gap: 6,
    transition: "border-color 0.15s ease",
  });

  return (
    <div style={{ flex: 1, overflowY: "auto", padding: "24px 28px" }}>
      <div style={{ maxWidth: 880, margin: "0 auto", display: "flex", flexDirection: "column", gap: 16 }}>
        {/* Header */}
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 16, flexWrap: "wrap" }}>
          <div>
            <h2 style={{ margin: 0, fontSize: 20, fontWeight: 700, display: "flex", alignItems: "center", gap: 8 }}>
              <Wifi size={20} color="var(--accent)" />
              设备互联（主/副电脑与手机私网互通）
            </h2>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
              同一份 EDCA 软件包，可在每台电脑上自由选择担任<strong>主电脑（托管记忆库）</strong>或<strong>副电脑（接入主电脑记忆库）</strong>，全程走 Tailscale 私网加密通道。
            </p>
          </div>
          <button
            className="btn"
            style={{ height: 34, fontSize: 12.5 }}
            disabled={loading || busyAction !== null}
            onClick={() => void fetchStatus(false)}
          >
            <RefreshCw size={14} />
            刷新状态
          </button>
        </div>

        {/* Outdated Backend Banner */}
        {backendOutdated && (
          <div
            style={{
              ...cardStyle,
              flexDirection: "row",
              alignItems: "flex-start",
              borderColor: "var(--status-warn)",
              background: "var(--status-warn-bg)",
            }}
          >
            <AlertTriangle size={18} color="var(--status-warn)" style={{ flexShrink: 0, marginTop: 2 }} />
            <div style={{ fontSize: 13, lineHeight: 1.65, color: "var(--ink-primary)" }}>
              <strong>服务待更新：</strong>
              当前运行中的 EDCA 后台尚未包含新版设备互联接口。请重启 EDCA 以加载新版本。
            </div>
          </div>
        )}

        {/* Error / Notice */}
        {errorMsg && (
          <div
            style={{
              padding: "10px 14px",
              borderRadius: 10,
              border: "1px solid var(--status-err)",
              background: "var(--status-err-bg)",
              color: "var(--status-err)",
              fontSize: 13,
              display: "flex",
              alignItems: "center",
              gap: 8,
            }}
          >
            <WifiOff size={15} style={{ flexShrink: 0 }} />
            <span>{errorMsg}</span>
          </div>
        )}
        {noticeMsg && (
          <div
            style={{
              padding: "10px 14px",
              borderRadius: 10,
              border: "1px solid var(--status-ok)",
              background: "var(--status-ok-bg)",
              color: "var(--status-ok)",
              fontSize: 13,
            }}
          >
            {noticeMsg}
          </div>
        )}

        {/* Role Selector Card (Built directly into EDCA Desktop!) */}
        <section style={cardStyle}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
            <strong style={{ fontSize: 14.5 }}>本机角色选择</strong>
            <span style={{ fontSize: 12, color: "var(--ink-muted)" }}>
              随时可切换；切换后已连接的本机 AI 工具无需修改任何配置
            </span>
          </div>
          <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
            <button
              type="button"
              style={roleCardStyle(role === "host")}
              disabled={busyAction !== null || backendOutdated}
              onClick={() => {
                if (role !== "host") {
                  void handleSetRoleConfig({ role: "host" }, "已切换为「主电脑模式」，本机将使用并共享本地 EDCA 记忆库。");
                }
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <span style={{ fontWeight: 700, fontSize: 14, display: "inline-flex", alignItems: "center", gap: 7 }}>
                  <Server size={15} color={role === "host" ? "var(--accent)" : "var(--ink-secondary)"} />
                  主电脑（共享本机记忆库）
                </span>
                {role === "host" && (
                  <span
                    style={{
                      fontSize: 11,
                      padding: "1px 8px",
                      borderRadius: 999,
                      background: "var(--accent)",
                      color: "#fff",
                      fontWeight: 600,
                    }}
                  >
                    当前角色
                  </span>
                )}
              </div>
              <span style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.55 }}>
                本机保存 SQLite 记忆主库并运行 BGE/UIE 检索模型，供手机端 EDCA 与其他副电脑安全接入。
              </span>
            </button>

            <button
              type="button"
              style={roleCardStyle(role === "client")}
              disabled={busyAction !== null || backendOutdated}
              onClick={() => {
                if (role !== "client") {
                  void handleSetRoleConfig(
                    { role: "client" },
                    "已切换为「副电脑模式」：请选择目标主电脑并完成授权，本机所有已接入的 AI 将自动读写主电脑记忆库。"
                  );
                }
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <span style={{ fontWeight: 700, fontSize: 14, display: "inline-flex", alignItems: "center", gap: 7 }}>
                  <Monitor size={15} color={role === "client" ? "var(--accent)" : "var(--ink-secondary)"} />
                  副电脑（接入主电脑记忆库）
                </span>
                {role === "client" && (
                  <span
                    style={{
                      fontSize: 11,
                      padding: "1px 8px",
                      borderRadius: 999,
                      background: "var(--accent)",
                      color: "#fff",
                      fontWeight: 600,
                    }}
                  >
                    当前角色
                  </span>
                )}
              </div>
              <span style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.55 }}>
                本机无需下载 BGE/UIE 大模型，将本机所有 AI 工具的记忆读写透明转发至主电脑的 EDCA 记忆库。
              </span>
            </button>
          </div>
        </section>

        {/* ================= CLIENT (SECONDARY PC) VIEW ================= */}
        {role === "client" ? (
          <>
            <section style={cardStyle}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
                <strong style={{ fontSize: 14.5 }}>副电脑连接主电脑</strong>
                <span className="meta-line" style={{ fontSize: 12 }}>
                  <span>本机节点：<span className="mono">{status?.local_hostname || "edca-pc"}</span></span>
                  {ips.length > 0 && (
                    <>
                      <span className="meta-sep">·</span>
                      <span className="mono">{primaryIPv4}</span>
                    </>
                  )}
                </span>
              </div>

              {/* 3-Layer Client Status */}
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 10 }}>
                <div
                  style={chipStyle(
                    clientTransport === "direct"
                      ? "ok"
                      : isRunning
                      ? "ok"
                      : isNeedsLogin || isStarting
                      ? "warn"
                      : status?.state === "error"
                      ? "err"
                      : "neutral"
                  )}
                >
                  <span style={{ fontSize: 11.5, color: "var(--ink-secondary)" }}>1. 私网通道</span>
                  <strong style={{ fontSize: 14.5 }}>
                    {clientTransport === "direct"
                      ? "系统 Tailscale 直连"
                      : loading
                      ? "检测中…"
                      : getEngineStateLabel(status?.state)}
                  </strong>
                </div>

                <div style={chipStyle(status?.target_host ? "ok" : "warn")}>
                  <span style={{ fontSize: 11.5, color: "var(--ink-secondary)" }}>2. 目标主电脑</span>
                  <strong className="mono" style={{ fontSize: 13.5 }}>
                    {status?.target_host ? `${status.target_host}:${status.target_port ?? 47841}` : "尚未选择"}
                  </strong>
                </div>

                <div
                  style={chipStyle(
                    lastProbe?.mcp_ready
                      ? "ok"
                      : lastProbe?.connected_needs_mcp || lastProbe?.status_code === 403
                      ? "warn"
                      : lastProbe && !lastProbe.ok
                      ? "err"
                      : "neutral"
                  )}
                >
                  <span style={{ fontSize: 11.5, color: "var(--ink-secondary)" }}>3. 主电脑授权</span>
                  <strong style={{ fontSize: 14 }}>
                    {!lastProbe
                      ? "待测试连接"
                      : lastProbe.mcp_ready
                      ? lastProbe.memory_ready
                        ? "已授权 MCP + 记忆库"
                        : "已授权 MCP 读写"
                      : lastProbe.connected_needs_mcp || lastProbe.status_code === 403
                      ? "待主电脑勾选授权"
                      : "连接失败"}
                  </strong>
                </div>
              </div>

              {/* Transport Mode Selector */}
              <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
                <span style={{ fontSize: 12.5, color: "var(--ink-secondary)" }}>连接方式：</span>
                <button
                  type="button"
                  className={`btn ${clientTransport === "tsnet" ? "btn-primary" : ""}`}
                  style={{ height: 32, fontSize: 12.5 }}
                  disabled={busyAction !== null}
                  onClick={() =>
                    void handleSetRoleConfig(
                      { client_transport: "tsnet" },
                      "已切换为「内嵌 Tailscale」模式（无需安装系统 Tailscale 客户端）。"
                    )
                  }
                >
                  内嵌 Tailscale（免装客户端）
                </button>
                <button
                  type="button"
                  className={`btn ${clientTransport === "direct" ? "btn-primary" : ""}`}
                  style={{ height: 32, fontSize: 12.5 }}
                  disabled={busyAction !== null}
                  onClick={() =>
                    void handleSetRoleConfig(
                      { client_transport: "direct" },
                      "已切换为「系统 Tailscale 直连」模式：直接复用本机已登录的系统 Tailscale。"
                    )
                  }
                >
                  系统 Tailscale 直连（本机已装 Tailscale）
                </button>
              </div>

              {/* Embedded tsnet controls when transport === tsnet */}
              {clientTransport === "tsnet" && (
                <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
                  {!canStop ? (
                    <button
                      className="btn btn-primary"
                      style={{ height: 36, fontSize: 13 }}
                      disabled={backendOutdated || !status?.available || busyAction !== null}
                      onClick={() => void handleAction("start")}
                    >
                      <Play size={14} />
                      {busyAction === "start" ? "正在启动…" : "启动内嵌 Tailscale"}
                    </button>
                  ) : (
                    <button
                      className="btn btn-danger"
                      style={{ height: 36, fontSize: 13 }}
                      disabled={backendOutdated || busyAction !== null}
                      onClick={() => void handleAction("stop")}
                    >
                      <Square size={14} />
                      {busyAction === "stop" ? "正在停止…" : "停止引擎"}
                    </button>
                  )}

                  <button
                    className="btn"
                    style={{ height: 36, fontSize: 13 }}
                    disabled={backendOutdated || !status?.can_login || busyAction !== null}
                    onClick={() => void handleAction("login")}
                  >
                    <ExternalLink size={14} />
                    {busyAction === "login" ? "正在打开浏览器…" : "打开 Tailscale 登录授权"}
                  </button>
                </div>
              )}

              {/* Target Host Input & Probe */}
              <div
                className="quote-box"
                style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center", padding: "12px 14px" }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 6, flex: "1 1 220px" }}>
                  <span style={{ fontSize: 12.5, color: "var(--ink-secondary)", whiteSpace: "nowrap" }}>主电脑 IP：</span>
                  <input
                    type="text"
                    className="mono"
                    value={targetHostInput}
                    placeholder="例如 100.115.202.67"
                    onChange={(e) => {
                      setTargetHostInput(e.target.value);
                      setDirtyTarget(true);
                    }}
                    style={{
                      flex: 1,
                      minWidth: 140,
                      height: 32,
                      padding: "0 10px",
                      borderRadius: 7,
                      border: "1px solid var(--border-hairline)",
                      background: "var(--bg-panel)",
                      color: "var(--ink-primary)",
                      fontSize: 12.5,
                    }}
                  />
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <span style={{ fontSize: 12.5, color: "var(--ink-secondary)" }}>端口：</span>
                  <input
                    type="number"
                    className="mono"
                    value={targetPortInput}
                    onChange={(e) => {
                      setTargetPortInput(e.target.value);
                      setDirtyTarget(true);
                    }}
                    style={{
                      width: 82,
                      height: 32,
                      padding: "0 8px",
                      borderRadius: 7,
                      border: "1px solid var(--border-hairline)",
                      background: "var(--bg-panel)",
                      color: "var(--ink-primary)",
                      fontSize: 12.5,
                    }}
                  />
                </div>
                <button
                  className="btn"
                  style={{ height: 32, fontSize: 12.5 }}
                  disabled={busyAction !== null}
                  onClick={() =>
                    void handleSetRoleConfig(
                      {
                        target_host: targetHostInput.trim(),
                        target_port: parseInt(targetPortInput, 10) || 47841,
                      },
                      "已保存目标主电脑地址。"
                    )
                  }
                >
                  保存地址
                </button>
                <button
                  className="btn btn-primary"
                  style={{ height: 32, fontSize: 12.5 }}
                  disabled={busyAction !== null || (!targetHostInput.trim() && !status?.target_host)}
                  onClick={() => void handleProbeHost()}
                >
                  <Plug size={14} />
                  {busyAction === "probe" ? "探测中…" : "测试连接 / 请求主电脑授权"}
                </button>
              </div>

              {lastProbe && (
                <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
                  {lastProbe.mcp_ready ? (
                    <span>
                      最近探测（{lastProbe.checked_at}，{lastProbe.latency_ms} ms）：已授权空间{" "}
                      <strong className="mono">{(lastProbe.allowed_spaces || []).join(", ") || "personal"}</strong>
                      {lastProbe.retrieval_mode ? ` · 主电脑检索模式：${lastProbe.retrieval_mode}` : ""}
                      {lastProbe.memory_ready ? " · 可直接在本机「星海图谱」浏览主电脑记忆" : " · 如需在本机浏览星海图谱，可在主电脑同时勾选「允许访问记忆库」"}
                    </span>
                  ) : lastProbe.connected_needs_mcp || lastProbe.status_code === 403 ? (
                    <span style={{ color: "var(--status-warn)" }}>
                      已触达主电脑！请到主电脑 EDCA「设备互联」页找到标有<strong>「最近 20 秒有请求」</strong>的本机，勾选<strong>「允许远程电脑 AI 接入（MCP 读写记忆库）」</strong>，再点击「测试连接」。
                    </span>
                  ) : (
                    <span style={{ color: "var(--status-err)" }}>探测失败：{lastProbe.error}</span>
                  )}
                </div>
              )}

              {/* Auto-start toggle for tsnet */}
              {clientTransport === "tsnet" && (
                <label
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 12,
                    padding: "10px 12px",
                    borderRadius: 9,
                    border: "1px solid var(--border-hairline)",
                    background: "var(--bg-app)",
                    cursor: "pointer",
                  }}
                >
                  <div>
                    <div style={{ fontSize: 13.5, fontWeight: 500 }}>随 EDCA 启动自动连接内嵌 Tailscale</div>
                    <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>
                      开启后下次启动本机 EDCA 时会自动恢复与主电脑的私网通道。
                    </div>
                  </div>
                  <input
                    type="checkbox"
                    checked={Boolean(status?.auto_start)}
                    disabled={!status || backendOutdated || busyAction !== null}
                    onChange={(e) => void handleToggleAutoStart(e.target.checked)}
                    style={{ width: 17, height: 17, accentColor: "var(--accent)", flexShrink: 0 }}
                  />
                </label>
              )}
            </section>

            {/* Discovered Tailnet Hosts (in tsnet client mode) */}
            {clientTransport === "tsnet" && (
              <section style={cardStyle}>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                  <strong style={{ fontSize: 14.5, display: "inline-flex", alignItems: "center", gap: 7 }}>
                    <Laptop size={16} color="var(--accent)" />
                    私网中发现的主机（{peers.length}）
                  </strong>
                  <span style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>点击「选为主电脑」自动填入并探测</span>
                </div>
                {peers.length === 0 ? (
                  <div style={{ fontSize: 13, color: "var(--ink-muted)", padding: "8px 0" }}>
                    暂未发现私网主机。请先点击上方「启动内嵌 Tailscale」并登录与主电脑相同的账号（若本机已装系统 Tailscale，也可直接切换为「系统 Tailscale 直连」并填写主电脑 IP）。
                  </div>
                ) : (
                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                    {peers.map((peer, idx) => {
                      const peerIp =
                        (peer.tailscale_ips || []).find((x) => !x.includes(":")) || (peer.tailscale_ips || [])[0] || "";
                      const isTarget = Boolean(peerIp && peerIp === status?.target_host);
                      return (
                        <div
                          key={peer.id || peer.dns_name || idx}
                          style={{
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "space-between",
                            gap: 12,
                            flexWrap: "wrap",
                            padding: "11px 14px",
                            borderRadius: 9,
                            border: isTarget ? "1px solid var(--accent)" : "1px solid var(--border-hairline)",
                            background: "var(--bg-app)",
                          }}
                        >
                          <div>
                            <div style={{ fontWeight: 600, fontSize: 13.5, display: "flex", alignItems: "center", gap: 8 }}>
                              <span>{peer.hostname || peer.dns_name || "未命名设备"}</span>
                              <span
                                style={{
                                  fontSize: 11,
                                  padding: "1px 8px",
                                  borderRadius: 999,
                                  border: `1px solid ${peer.online ? "var(--status-ok)" : "var(--border-hairline)"}`,
                                  background: peer.online ? "var(--status-ok-bg)" : "var(--bg-panel)",
                                  color: peer.online ? "var(--status-ok)" : "var(--ink-muted)",
                                }}
                              >
                                {peer.online ? "在线" : "离线"}
                              </span>
                            </div>
                            <div className="mono" style={{ fontSize: 12, color: "var(--ink-secondary)", marginTop: 2 }}>
                              {peerIp || "无 IP"}
                              {peer.os ? ` · ${peer.os}` : ""}
                            </div>
                          </div>
                          <button
                            className={`btn ${isTarget ? "" : "btn-primary"}`}
                            style={{ height: 30, fontSize: 12 }}
                            disabled={!peerIp || busyAction !== null}
                            onClick={() =>
                              void handleSetRoleConfig(
                                {
                                  target_host: peerIp,
                                  target_hostname: peer.hostname || "edca-desktop",
                                  target_port: 47841,
                                },
                                `已选定主电脑 ${peer.hostname || peerIp} 并完成探测。`,
                                true
                              )
                            }
                          >
                            {isTarget ? "当前主电脑（重新探测）" : "选为主电脑"}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>
            )}

            {/* Next Step: Connect Local AI Agents */}
            <section style={cardStyle}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
                <div>
                  <strong style={{ fontSize: 14.5 }}>下一步：接入本机 AI 工具</strong>
                  <p style={{ margin: "4px 0 0", fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
                    副电脑模式下，直接去「连接」页一键接入本机的 Antigravity / Claude Code / Codex / Cursor 等工具。它们调用本机 EDCA 时，会自动通过 Tailscale 透明读写主电脑记忆库！
                  </p>
                </div>
                {onOpenConnections && (
                  <button className="btn btn-primary" style={{ height: 36, fontSize: 13 }} onClick={onOpenConnections}>
                    前往「连接」页一键接入
                    <ArrowRight size={14} />
                  </button>
                )}
              </div>
            </section>
          </>
        ) : (
          /* ================= HOST (PRIMARY PC) VIEW ================= */
          <>
            {/* Status Overview Card */}
            <section style={cardStyle}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
                <strong style={{ fontSize: 14.5 }}>主电脑连接状态总览</strong>
                <span className="meta-line" style={{ fontSize: 12 }}>
                  <span>引擎文件：{status?.available ? "已就绪" : loading ? "检测中…" : status ? "未找到" : "暂无法检查"}</span>
                  <span className="meta-sep">·</span>
                  <span>互联端口：<span className="mono">{status?.proto_port ?? 47841}</span></span>
                </span>
              </div>

              {/* 3-Layer Clear Status Distinction */}
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 10 }}>
                <div
                  style={chipStyle(
                    isRunning ? "ok" : isNeedsLogin || isStarting ? "warn" : status?.state === "error" ? "err" : "neutral"
                  )}
                >
                  <span style={{ fontSize: 11.5, color: "var(--ink-secondary)" }}>1. 网络引擎</span>
                  <strong style={{ fontSize: 14.5 }}>
                    {loading ? "检测中…" : status ? getEngineStateLabel(status.state) : "状态未知"}
                  </strong>
                </div>

                <div style={chipStyle(peers.length > 0 ? "ok" : "neutral")}>
                  <span style={{ fontSize: 11.5, color: "var(--ink-secondary)" }}>2. 设备发现</span>
                  <strong style={{ fontSize: 14.5 }}>
                    {peers.length > 0 ? `已发现 ${peers.length} 台设备` : "暂未发现设备"}
                  </strong>
                </div>

                <div style={chipStyle(grantedPeerCount > 0 ? "ok" : "warn")}>
                  <span style={{ fontSize: 11.5, color: "var(--ink-secondary)" }}>3. 业务授权</span>
                  <strong style={{ fontSize: 14.5 }}>
                    {grantedPeerCount > 0 ? `已授权 ${grantedPeerCount} 台设备` : "未授权设备"}
                  </strong>
                </div>
              </div>

              {/* Desktop Identity */}
              <div className="quote-box" style={{ display: "flex", flexWrap: "wrap", gap: "8px 24px", fontSize: 12.5 }}>
                <div>
                  <span style={{ color: "var(--ink-secondary)" }}>主电脑名称：</span>
                  <span className="mono" style={{ fontWeight: 600 }}>{status?.hostname || "edca-desktop"}</span>
                </div>
                <div>
                  <span style={{ color: "var(--ink-secondary)" }}>私网 IP：</span>
                  <span className="mono" style={{ fontWeight: 600 }}>
                    {ips.length > 0 ? ips.join(", ") : "尚未分配"}
                  </span>
                </div>
                <div>
                  <span style={{ color: "var(--ink-secondary)" }}>运行模式：</span>
                  <span className="mono">{status?.mode || "tsnet"}</span>
                </div>
              </div>

              {/* Action Buttons */}
              <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
                {!canStop ? (
                  <button
                    className="btn btn-primary"
                    style={{ height: 36, fontSize: 13 }}
                    disabled={backendOutdated || !status?.available || busyAction !== null}
                    onClick={() => void handleAction("start")}
                  >
                    <Play size={14} />
                    {busyAction === "start" ? "正在启动…" : "启动设备互联"}
                  </button>
                ) : (
                  <button
                    className="btn btn-danger"
                    style={{ height: 36, fontSize: 13 }}
                    disabled={backendOutdated || busyAction !== null}
                    onClick={() => void handleAction("stop")}
                  >
                    <Square size={14} />
                    {busyAction === "stop" ? "正在停止…" : "停止引擎"}
                  </button>
                )}

                <button
                  className="btn"
                  style={{ height: 36, fontSize: 13 }}
                  disabled={backendOutdated || !status?.can_login || busyAction !== null}
                  onClick={() => void handleAction("login")}
                  title={status?.can_login ? "通过系统浏览器打开官方 Tailscale 授权页" : "当前无需或暂无可用授权地址"}
                >
                  <ExternalLink size={14} />
                  {busyAction === "login" ? "正在打开浏览器…" : "打开 Tailscale 登录授权"}
                </button>
              </div>

              {/* Auto-start Toggle */}
              <label
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 12,
                  padding: "10px 12px",
                  borderRadius: 9,
                  border: "1px solid var(--border-hairline)",
                  background: "var(--bg-app)",
                  cursor: backendOutdated ? "not-allowed" : "pointer",
                  opacity: backendOutdated ? 0.6 : 1,
                }}
              >
                <div>
                  <div style={{ fontSize: 13.5, fontWeight: 500 }}>随 EDCA 启动自动连接</div>
                  <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>
                    默认关闭；开启后下次启动电脑端 EDCA 时会自动恢复内嵌网络引擎。
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(status?.auto_start)}
                  disabled={!status || backendOutdated || busyAction !== null}
                  onChange={(e) => void handleToggleAutoStart(e.target.checked)}
                  style={{ width: 17, height: 17, accentColor: "var(--accent)", flexShrink: 0 }}
                />
              </label>

              {/* Explicit Scope Notice */}
              <div
                style={{
                  display: "flex",
                  alignItems: "flex-start",
                  gap: 8,
                  fontSize: 12.5,
                  color: "var(--ink-secondary)",
                  lineHeight: 1.6,
                }}
              >
                <Shield size={15} color="var(--status-warn)" style={{ flexShrink: 0, marginTop: 2 }} />
                <span>
                  手机或副电脑点击「测试连接」后，在下方找到<strong>最近 20 秒有请求</strong>的设备，核对私网 IP 后勾选所需权限（记忆库 / 群聊 / 远程 AI MCP）。同一设备上的系统 Tailscale 与 EDCA 内嵌引擎会显示为不同节点。
                </span>
              </div>
            </section>

            {/* Discovered Peers Card */}
            <section style={cardStyle}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <strong style={{ fontSize: 14.5, display: "inline-flex", alignItems: "center", gap: 7 }}>
                  <Laptop size={16} color="var(--accent)" />
                  已发现设备（{peers.length}）
                </strong>
                <span style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>每 3 秒自动刷新</span>
              </div>

              {peers.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--ink-muted)", padding: "12px 0" }}>
                  暂未发现私网设备。请先启动引擎并完成登录授权，再打开手机端或副电脑上的 EDCA 登录同一账号。
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  {peers.map((peer, idx) => {
                    const peerId = peer.id || "";
                    const active = peer.recent_request || peer.online;
                    const peerScopes = peerId && Array.isArray(grants[peerId]) ? grants[peerId] : [];
                    const hasMemory = peerScopes.includes("memory");
                    const hasChat = peerScopes.includes("chat");
                    const hasMcp = peerScopes.includes("mcp");
                    const isGranted = peerScopes.length > 0;
                    const peerBusy = busyAction !== null || !peerId || backendOutdated;
                    const toggleScope = (scope: "memory" | "chat" | "mcp", checked: boolean) => {
                      const set = new Set(peerScopes);
                      if (checked) set.add(scope);
                      else set.delete(scope);
                      void handleSetGrant(peerId, Array.from(set));
                    };
                    return (
                      <div
                        key={peerId || peer.dns_name || idx}
                        style={{
                          display: "flex",
                          flexDirection: "column",
                          gap: 10,
                          padding: "12px 14px",
                          borderRadius: 9,
                          border: isGranted ? "1px solid var(--status-ok)" : "1px solid var(--border-hairline)",
                          background: "var(--bg-app)",
                        }}
                      >
                        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
                          <div>
                            <div style={{ fontWeight: 600, fontSize: 13.5, display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                              {peer.recent_request && <strong style={{ color: "var(--status-ok)" }}>最近 20 秒有请求</strong>}
                              <span>{peer.hostname || peer.dns_name || "未命名设备"}</span>
                              <span
                                style={{
                                  fontSize: 11,
                                  padding: "1px 8px",
                                  borderRadius: 999,
                                  border: `1px solid ${isGranted ? "var(--status-ok)" : "var(--border-hairline)"}`,
                                  background: isGranted ? "var(--status-ok-bg)" : "var(--bg-panel)",
                                  color: isGranted ? "var(--status-ok)" : "var(--ink-muted)",
                                  fontWeight: 500,
                                }}
                              >
                                {isGranted ? `已授权：${peerScopes.map(formatScopeLabel).join(" / ")}` : "未授权"}
                              </span>
                            </div>
                            <div className="mono" style={{ fontSize: 12, color: "var(--ink-secondary)", marginTop: 2 }}>
                              {(peer.tailscale_ips && peer.tailscale_ips.length > 0
                                ? peer.tailscale_ips[0]
                                : peer.dns_name || "无 IP")}
                              {peer.os ? ` · ${peer.os}` : ""}
                            </div>
                          </div>
                          <span
                            style={{
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 6,
                              padding: "3px 10px",
                              borderRadius: 999,
                              fontSize: 12,
                              fontWeight: 500,
                              border: active
                                ? "1px solid var(--status-ok)"
                                : "1px solid var(--border-hairline)",
                              background: active ? "var(--status-ok-bg)" : "var(--bg-panel)",
                              color: active ? "var(--status-ok)" : "var(--ink-muted)",
                            }}
                          >
                            <span
                              style={{
                                width: 6,
                                height: 6,
                                borderRadius: "50%",
                                background: "currentColor",
                              }}
                            />
                            {peer.recent_request ? (isGranted ? "已授权" : "待授权") : peer.online ? "私网在线" : "未报告在线"}
                          </span>
                        </div>

                        {/* Per-device independent business scope grants */}
                        <div
                          style={{
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "space-between",
                            gap: 12,
                            flexWrap: "wrap",
                            paddingTop: 8,
                            borderTop: "1px solid var(--border-hairline)",
                          }}
                        >
                          <div style={{ display: "flex", gap: 16, flexWrap: "wrap", alignItems: "center" }}>
                            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, cursor: peerBusy ? "not-allowed" : "pointer" }}>
                              <input
                                type="checkbox"
                                checked={hasMemory}
                                disabled={peerBusy}
                                onChange={(e) => toggleScope("memory", e.target.checked)}
                                style={{ width: 15, height: 15, accentColor: "var(--accent)" }}
                              />
                              <span>允许访问记忆库（含编辑和删除）</span>
                            </label>
                            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, cursor: peerBusy ? "not-allowed" : "pointer" }}>
                              <input
                                type="checkbox"
                                checked={hasChat}
                                disabled={peerBusy}
                                onChange={(e) => toggleScope("chat", e.target.checked)}
                                style={{ width: 15, height: 15, accentColor: "var(--accent)" }}
                              />
                              <span>允许群聊协作（可调用电脑 Agent）</span>
                            </label>
                            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, cursor: peerBusy ? "not-allowed" : "pointer" }}>
                              <input
                                type="checkbox"
                                checked={hasMcp}
                                disabled={peerBusy}
                                onChange={(e) => toggleScope("mcp", e.target.checked)}
                                style={{ width: 15, height: 15, accentColor: "var(--accent)" }}
                              />
                              <span>允许远程电脑 AI 接入（MCP 读写记忆库）</span>
                            </label>
                          </div>
                          {isGranted && (
                            <button
                              className="btn btn-danger"
                              style={{ height: 28, padding: "0 10px", fontSize: 12 }}
                              disabled={peerBusy}
                              onClick={() => void handleSetGrant(peerId, [])}
                            >
                              {grantBusyPeerId === peerId ? "撤销中…" : "撤销授权"}
                            </button>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>

            {Object.keys(grants).filter((id) => !peers.some((p) => p.id === id)).map((id) => (
              <section key={id} style={cardStyle}>
                <span>未发现的已授权设备 · {id} · {grants[id].map(formatScopeLabel).join(" / ")}</span>
                <button className="btn btn-danger" disabled={busyAction !== null} onClick={() => void handleSetGrant(id, [])}>
                  撤销授权
                </button>
              </section>
            ))}

            {/* Secondary PC Guide + Optional Portable Export */}
            <section style={cardStyle}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
                <strong style={{ fontSize: 14.5, display: "inline-flex", alignItems: "center", gap: 7 }}>
                  <Monitor size={16} color="var(--accent)" />
                  另一台电脑如何接入本机？
                </strong>
                <span className="mono" style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
                  本机地址：{primaryIPv4 ? `${primaryIPv4}:${status?.proto_port ?? 47841}` : "启动引擎后自动生成"}
                </span>
              </div>

              <div className="quote-box" style={{ fontSize: 13, lineHeight: 1.75 }}>
                <strong>方式 A（推荐）：另一台电脑同样从 GitHub 下载 EDCA Desktop</strong>
                <ol style={{ margin: "6px 0 0", paddingLeft: 20, color: "var(--ink-secondary)" }}>
                  <li>在另一台电脑运行 EDCA Desktop（副电脑无需下载 BGE/UIE 大模型，标准 Python 即可启动），进入<strong>「设备互联」</strong>并切换为<strong>「副电脑（接入主电脑记忆库）」</strong>。</li>
                  <li>选择「内嵌 Tailscale」登录同一账号（或已装系统 Tailscale 时选「系统 Tailscale 直连」并填入 <span className="mono">{primaryIPv4 || "本机私网 IP"}</span>），点击「测试连接」。</li>
                  <li>回到本页勾选该副电脑的<strong>「允许远程电脑 AI 接入（MCP 读写记忆库）」</strong>（如需在副电脑界面浏览星海图谱可同时勾选「允许访问记忆库」），副电脑「连接」页接入的所有 AI 工具即可自动读写本机记忆库。</li>
                </ol>
              </div>

              <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
                <button
                  className="btn"
                  style={{ height: 34, fontSize: 12.5 }}
                  disabled={backendOutdated || !status?.available || busyAction !== null}
                  onClick={() => void handleExportClientKit()}
                >
                  <Download size={14} />
                  {busyAction === "export" ? "正在打包…" : "方式 B：导出免 Python 轻量副机包（EDCA-Remote-Client.zip）"}
                </button>
                {exportedKit && (
                  <button
                    className="btn"
                    style={{ height: 34, fontSize: 12.5 }}
                    onClick={() => void edcaApi.fsOpen(exportedKit.zip_path, true)}
                  >
                    <FolderOpen size={14} />
                    打开所在文件夹
                  </button>
                )}
                <button
                  className="btn"
                  style={{ height: 34, fontSize: 12.5 }}
                  onClick={() => setShowDirectSnippet((v) => !v)}
                >
                  {showDirectSnippet ? "收起极简直连配置" : "查看极简直连 MCP 配置"}
                </button>
              </div>

              {exportedKit && (
                <div style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
                  已导出至：<span className="mono">{exportedKit.zip_path}</span>（已预置主电脑 <span className="mono">{exportedKit.target_host}:{exportedKit.proto_port}</span>）
                </div>
              )}

              {showDirectSnippet && (
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                    <span style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
                      若副机已装系统 Tailscale，也可直接在 MCP 配置中用 <span className="mono">--direct-host</span> 直连：
                    </span>
                    <button
                      className="btn"
                      style={{ height: 28, padding: "0 10px", fontSize: 12 }}
                      onClick={() => {
                        void navigator.clipboard?.writeText(directSnippet);
                        setCopiedDirect(true);
                        window.setTimeout(() => setCopiedDirect(false), 1800);
                      }}
                    >
                      {copiedDirect ? <Check size={13} /> : <Copy size={13} />}
                      {copiedDirect ? "已复制" : "复制配置"}
                    </button>
                  </div>
                  <pre
                    className="mono"
                    style={{
                      margin: 0,
                      padding: "10px 12px",
                      borderRadius: 9,
                      border: "1px solid var(--border-hairline)",
                      background: "var(--bg-app)",
                      fontSize: 12,
                      overflowX: "auto",
                    }}
                  >
                    {directSnippet}
                  </pre>
                </div>
              )}
            </section>

            {/* Mobile Pairing Guide */}
            <section style={cardStyle}>
              <strong style={{ fontSize: 14.5, display: "inline-flex", alignItems: "center", gap: 7 }}>
                <Smartphone size={16} color="var(--accent)" />
                手机端配对指引
              </strong>
              <ol style={{ margin: 0, paddingLeft: 20, fontSize: 13, color: "var(--ink-secondary)", lineHeight: 1.8 }}>
                <li>在本页点击<strong>「启动设备互联」</strong>，状态变为「待登录授权」后点击<strong>「打开 Tailscale 登录授权」</strong>并在浏览器中完成授权。</li>
                <li>打开手机端 EDCA，进入<strong>「设备互联」</strong>并选择「内嵌 Tailscale」，启动并登录同一账号。</li>
                <li>在手机上选择这台电脑。在本页核对手机身份，按需开启记忆库和群聊权限，手机会自动刷新。</li>
              </ol>
            </section>
          </>
        )}
      </div>
    </div>
  );
};
