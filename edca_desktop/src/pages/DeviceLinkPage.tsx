import React, { useCallback, useEffect, useRef, useState } from "react";
import "../styles/pages-devicelink.css";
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
  onRoleChanged?: (phase: "start" | "ready" | "sync") => void;
  onOpenConnections?: () => void;
}

function formatScopeLabel(s: string): string {
  if (s === "memory") return "记忆库";
  if (s === "chat") return "群聊协作";
  if (s === "control") return "电脑管理";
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
    "start" | "stop" | "login" | "config" | "grant" | "export" | "role" | "probe" | "sync" | null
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

  const saveRole = useCallback(async (patch: Parameters<typeof edcaApi.deviceLinkSetRole>[0]) => {
    // Old requests or search terms must never follow the user to another library.
    onRoleChanged?.("start");
    try {
      return await edcaApi.deviceLinkSetRole(patch);
    } finally {
      onRoleChanged?.("ready");
    }
  }, [onRoleChanged]);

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
        let next = await saveRole(patch);
        if (!mountedRef.current) return;
        if (alsoProbe && next.role === "client") {
          next = await edcaApi.deviceLinkProbeHost();
          if (!mountedRef.current) return;
        }
        setStatus(next);
        syncInputsFromStatus(next, true);
        setBackendOutdated(false);
        if (successMsg) setNoticeMsg(successMsg);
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
    [saveRole, syncInputsFromStatus]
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
        await saveRole({
          target_host: targetHostInput.trim(),
          target_port: parsedPort,
        });
      }
      const next = await edcaApi.deviceLinkProbeHost();
      onRoleChanged?.("sync");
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
  }, [dirtyTarget, onRoleChanged, saveRole, syncInputsFromStatus, targetHostInput, targetPortInput]);

  const handleSyncNow = useCallback(async () => {
    if (acting.current) return;
    acting.current = true;
    revision.current++;
    setBusyAction("sync");
    setErrorMsg(null);
    setNoticeMsg(null);
    try {
      const next = await edcaApi.deviceLinkSyncNow();
      onRoleChanged?.("sync");
      if (!mountedRef.current) return;
      setStatus(next);
      const sr = next.sync_result || {};
      if (sr.ok) {
        setNoticeMsg(
          `记忆库镜像同步完成：拉取 ${sr.pulled ?? 0} 条、回传 ${sr.pushed ?? 0} 条，本机共保存 ${
            next.mirror_sync?.local_count ?? next.mirror_sync?.synced_count ?? 0
          } 条可用记忆。`
        );
      } else if (sr.failover_active) {
        setNoticeMsg("主电脑暂时离线，已在本机使用通过核对的记忆副本。");
      } else {
        setErrorMsg(sr.error || next.mirror_sync?.last_error || "同步失败，请确认主电脑已勾选本机的「允许访问记忆库」权限。");
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setErrorMsg(getFriendlyError(err));
    } finally {
      acting.current = false;
      if (mountedRef.current) setBusyAction(null);
    }
  }, [onRoleChanged]);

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
  const mirrorSync = status?.mirror_sync || null;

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

  return (
    <div className="dl-scroll">
      <div className="dl-page">
        {/* Header */}
        <div className="dl-head">
          <div>
            <h2 className="dl-title">
              <Wifi size={20} color="var(--accent)" />
              设备互联（主/副电脑与手机私网互通）
            </h2>
            <p className="dl-sub">
              同一份 EDCA 软件包，可在每台电脑上自由选择担任<strong>主电脑（托管记忆库）</strong>或<strong>副电脑（接入主电脑记忆库）</strong>，全程走 Tailscale 私网加密通道。
            </p>
          </div>
          <button
            className="btn dl-btn"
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
            className="card dl-card dl-card-warn"
          >
            <AlertTriangle size={18} color="var(--status-warn)" className="dl-icon" />
            <div className="dl-text">
              <strong>服务待更新：</strong>
              当前运行中的 EDCA 后台尚未包含新版设备互联接口。请重启 EDCA 以加载新版本。
            </div>
          </div>
        )}

        {/* Error / Notice */}
        {errorMsg && (
          <div
            className="dl-alert err"
          >
            <WifiOff size={15} className="dl-noshrink" />
            <span>{errorMsg}</span>
          </div>
        )}
        {noticeMsg && (
          <div
            className="dl-alert ok"
          >
            {noticeMsg}
          </div>
        )}

        {/* Role Selector Card (Built directly into EDCA Desktop!) */}
        <section className="card dl-card">
          <div className="dl-between wrap">
            <strong className="dl-card-title">本机角色选择</strong>
            <span className="dl-muted">
              随时可切换；切换后已连接的本机 AI 工具无需修改任何配置
            </span>
          </div>
          <div className="dl-roles">
            <button
              type="button"
              className={`dl-role ${(role === "host") ? "selected" : ""}`}
              disabled={busyAction !== null || backendOutdated}
              onClick={() => {
                if (role !== "host") {
                  void handleSetRoleConfig({ role: "host" }, "已切换为「主电脑模式」，本机将使用并共享本地 EDCA 记忆库。");
                }
              }}
            >
              <div className="dl-between">
                <span className="dl-role-name">
                  <Server size={15} color={role === "host" ? "var(--accent)" : "var(--ink-secondary)"} />
                  主电脑（共享本机记忆库）
                </span>
                {role === "host" && (
                  <span
                    className="dl-chip solid"
                  >
                    当前角色
                  </span>
                )}
              </div>
              <span className="dl-text">
                本机保存 SQLite 记忆主库并运行 BGE/UIE 检索模型，供手机端 EDCA 与其他副电脑安全接入。
              </span>
            </button>

            <button
              type="button"
              className={`dl-role ${(role === "client") ? "selected" : ""}`}
              disabled={busyAction !== null || backendOutdated}
              onClick={() => {
                if (role !== "client") {
                  void handleSetRoleConfig(
                    { role: "client" },
                    "已切换为副电脑，请确认目标主电脑、授权和首次同步状态。"
                  );
                }
              }}
            >
              <div className="dl-between">
                <span className="dl-role-name">
                  <Monitor size={15} color={role === "client" ? "var(--accent)" : "var(--ink-secondary)"} />
                  副电脑（接入主电脑记忆库）
                </span>
                {role === "client" && (
                  <span
                    className="dl-chip solid"
                  >
                    当前角色
                  </span>
                )}
              </div>
              <span className="dl-text">
                保留主电脑已授权的记忆副本。核对通过后可在离线时继续使用。手机可直连本机发起群聊。
              </span>
            </button>
          </div>
        </section>

        {(mirrorSync?.quarantine_count ?? 0) > 0 && (
          <div className="card dl-card dl-card-warn" role="status">
            <AlertTriangle size={18} color="var(--status-warn)" className="dl-icon" />
            <div className="dl-text">
              <strong>暂时隔离了 {mirrorSync?.quarantine_count} 条记忆。</strong>
              这些内容无法确认归属或授权，已从检索和融合中隐藏，原件仍保留在本机。请连接原主电脑后重新同步。
            </div>
          </div>
        )}
        {/* ================= CLIENT (SECONDARY PC) VIEW ================= */}
        {role === "client" ? (
          <>
            <section className="card dl-card">
              <div className="dl-between wrap">
                <strong className="dl-card-title">副电脑连接主电脑</strong>
                <span className="meta-line dl-meta">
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
              <div className="dl-steps">
                <div
                  className={`dl-step ${
                    clientTransport === "direct"
                      ? "ok"
                      : isRunning
                      ? "ok"
                      : isNeedsLogin || isStarting
                      ? "warn"
                      : status?.state === "error"
                      ? "err"
                      : "neutral"
                  }`}
                >
                  <span className="dl-step-label">1. 私网通道</span>
                  <strong className="dl-card-title">
                    {clientTransport === "direct"
                      ? "系统 Tailscale 直连"
                      : loading
                      ? "检测中…"
                      : getEngineStateLabel(status?.state)}
                  </strong>
                </div>

                <div className={`dl-step ${status?.target_host ? "ok" : "warn"}`}>
                  <span className="dl-step-label">2. 目标主电脑</span>
                  <strong className="mono dl-step-value sm">
                    {status?.target_host ? `${status.target_host}:${status.target_port ?? 47841}` : "尚未选择"}
                  </strong>
                </div>

                <div
                  className={`dl-step ${
                    lastProbe?.mcp_ready
                      ? "ok"
                      : lastProbe?.connected_needs_mcp || lastProbe?.status_code === 403
                      ? "warn"
                      : lastProbe && !lastProbe.ok
                      ? "err"
                      : "neutral"
                  }`}
                >
                  <span className="dl-step-label">3. 主电脑授权</span>
                  <strong className="dl-step-value">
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
              <div className="dl-actions">
                <span className="dl-label">连接方式：</span>
                <button
                  type="button"
                  className={`btn btn-sm ${clientTransport === "tsnet" ? "btn-primary" : ""}`}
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
                  className={`btn btn-sm ${clientTransport === "direct" ? "btn-primary" : ""}`}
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
                <div className="dl-actions">
                  {!canStop ? (
                    <button
                      className="btn btn-primary dl-btn"
                      disabled={backendOutdated || !status?.available || busyAction !== null}
                      onClick={() => void handleAction("start")}
                    >
                      <Play size={14} />
                      {busyAction === "start" ? "正在启动…" : "启动内嵌 Tailscale"}
                    </button>
                  ) : (
                    <button
                      className="btn btn-danger dl-btn"
                      disabled={backendOutdated || busyAction !== null}
                      onClick={() => void handleAction("stop")}
                    >
                      <Square size={14} />
                      {busyAction === "stop" ? "正在停止…" : "停止引擎"}
                    </button>
                  )}

                  <button
                    className="btn dl-btn"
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
                className="quote-box dl-actions pad"
              >
                <div className="dl-field">
                  <span className="dl-label nowrap">主电脑 IP：</span>
                  <input
                    type="text"
                    className="mono dl-input"
                    value={targetHostInput}
                    placeholder="例如 100.115.202.67"
                    onChange={(e) => {
                      setTargetHostInput(e.target.value);
                      setDirtyTarget(true);
                    }}
                  />
                </div>
                <div className="dl-row">
                  <span className="dl-label">端口：</span>
                  <input
                    type="number"
                    className="mono dl-input port"
                    value={targetPortInput}
                    onChange={(e) => {
                      setTargetPortInput(e.target.value);
                      setDirtyTarget(true);
                    }}
                  />
                </div>
                <button
                  className="btn btn-sm"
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
                  className="btn btn-primary btn-sm"
                  disabled={busyAction !== null || (!targetHostInput.trim() && !status?.target_host)}
                  onClick={() => void handleProbeHost()}
                >
                  <Plug size={14} />
                  {busyAction === "probe" ? "探测中…" : "测试连接 / 请求主电脑授权"}
                </button>
              </div>

              {lastProbe && (
                <div className="dl-text">
                  {lastProbe.mcp_ready ? (
                    <span>
                      最近探测（{lastProbe.checked_at}，{lastProbe.latency_ms} ms）：已授权空间{" "}
                      <strong className="mono">{(lastProbe.allowed_spaces || []).join(", ") || "personal"}</strong>
                      {lastProbe.retrieval_mode ? ` · 主电脑检索模式：${lastProbe.retrieval_mode}` : ""}
                      {lastProbe.memory_ready ? " · 可直接在本机「星海图谱」浏览主电脑记忆" : " · 如需在本机浏览星海图谱，可在主电脑同时勾选「允许访问记忆库」"}
                    </span>
                  ) : lastProbe.connected_needs_mcp || lastProbe.status_code === 403 ? (
                    <span className="dl-warn">
                      已触达主电脑！请到主电脑 EDCA「设备互联」页找到标有<strong>「最近 20 秒有请求」</strong>的本机，勾选<strong>「允许远程电脑 AI 接入（MCP 读写记忆库）」</strong>，再点击「测试连接」。
                    </span>
                  ) : (
                    <span className="dl-err">探测失败：{lastProbe.error}</span>
                  )}
                </div>
              )}

              {/* Auto-start toggle for tsnet */}
              {clientTransport === "tsnet" && (
                <label
                  className="dl-toggle"
                >
                  <div>
                    <div className="dl-toggle-title">随 EDCA 启动自动连接内嵌 Tailscale</div>
                    <div className="dl-muted">
                      开启后下次启动本机 EDCA 时会自动恢复与主电脑的私网通道。
                    </div>
                  </div>
                  <input
                    type="checkbox"
                    checked={Boolean(status?.auto_start)}
                    disabled={!status || backendOutdated || busyAction !== null}
                    onChange={(e) => void handleToggleAutoStart(e.target.checked)}
                    className="dl-checkbox lg"
                  />
                </label>
              )}
            </section>

            {/* Secondary PC Local Memory Mirror & Failover Status Card */}
            <section className="card dl-card">
              <div className="dl-between wrap">
                <strong className="dl-card-title icon">
                  <Shield size={16} color="var(--accent)" />
                  本地记忆库热备镜像 &amp; 离线顶替
                </strong>
                <button
                  className="btn btn-primary btn-sm"
                  disabled={busyAction !== null || (!status?.target_host && !targetHostInput.trim())}
                  onClick={() => void handleSyncNow()}
                >
                  <RefreshCw size={13} />
                  {busyAction === "sync" ? "同步中…" : "立即同步记忆库"}
                </button>
              </div>
              <div className="dl-steps">
                <div
                  className={`dl-step ${
                    mirrorSync?.failover_active || mirrorSync?.failover_blocked
                      ? "warn"
                      : mirrorSync?.host_online === true
                      ? "ok"
                      : "neutral"
                  }`}
                >
                  <span className="dl-step-label">当前运行状态</span>
                  <strong className="dl-step-value">
                    {mirrorSync?.failover_blocked
                      ? "待核对 · 离线记忆已暂停"
                      : mirrorSync?.failover_active
                      ? "主电脑离线 · 使用本机副本"
                      : mirrorSync?.host_online === true
                      ? "主电脑在线 · 自动双向热备"
                      : "待同步主电脑记忆库"}
                  </strong>
                </div>
                <div className={`dl-step ${mirrorSync?.failover_blocked ? "neutral" : "ok"}`}>
                  <span className="dl-step-label">本机保存记录</span>
                  <strong className="mono dl-step-value">
                    {mirrorSync?.local_count ?? mirrorSync?.synced_count ?? 0} 条
                  </strong>
                </div>
                <div className={`dl-step ${(mirrorSync?.pending_push_count ?? 0) > 0 ? "warn" : "neutral"}`}>
                  <span className="dl-step-label">离线待回传变更</span>
                  <strong className="mono dl-step-value">
                    {mirrorSync?.pending_push_count ?? 0} 条
                  </strong>
                </div>
              </div>
              <div className="dl-text">
                {mirrorSync?.last_sync_at ? `最近同步：${mirrorSync.last_sync_at}。` : "尚未完成首次镜像同步。"}
                {mirrorSync?.failover_blocked
                  ? "请检查所选主电脑和记忆库授权，再点「立即同步记忆库」。通过核对前暂停使用离线副本。"
                  : "主电脑短暂离线时可使用已核对的本机副本。恢复连接后会核对来源和权限，再回传离线更改。"}
                {mirrorSync?.last_error ? <div role="status">{mirrorSync.last_error}</div> : null}
              </div>
            </section>

            {/* Discovered Tailnet Peers & Mobile Authorization (in tsnet client mode) */}
            {clientTransport === "tsnet" && (
              <section className="card dl-card">
                <div className="dl-between wrap">
                  <strong className="dl-card-title icon">
                    <Laptop size={16} color="var(--accent)" />
                    私网设备管理（选主电脑 / 授权手机在本机建群）({peers.length})
                  </strong>
                  <span className="dl-muted">勾选手机的「群聊协作」与「记忆库」即可支持手机在本机建群及离线顶替</span>
                </div>
                {peers.length === 0 ? (
                  <div className="dl-empty sm">
                    暂未发现私网设备。请先点击上方「启动内嵌 Tailscale」并登录与主电脑、手机相同的账号。
                  </div>
                ) : (
                  <div className="dl-list">
                    {peers.map((peer, idx) => {
                      const peerId = peer.id || "";
                      const peerIp =
                        (peer.tailscale_ips || []).find((x) => !x.includes(":")) || (peer.tailscale_ips || [])[0] || "";
                      const isTarget = Boolean(peerIp && peerIp === status?.target_host);
                      const peerScopes = peerId && Array.isArray(grants[peerId]) ? grants[peerId] : [];
                      const hasMemory = peerScopes.includes("memory");
                      const hasChat = peerScopes.includes("chat");
                      const hasMcp = peerScopes.includes("mcp");
                      const isGranted = peerScopes.length > 0;
                      const peerBusy = busyAction !== null || !peerId || backendOutdated;
                      const toggleScope = (scope: "memory" | "chat" | "mcp" | "control", checked: boolean) => {
                        if (scope === "control" && checked && !window.confirm("允许此设备管理这台电脑的 EDCA 设置？搭配记忆库权限可整理和删除归档，搭配群聊权限可修改工作区及联网设置。请仅授权自己的设备。")) return;
                        const set = new Set(peerScopes);
                        if (checked) set.add(scope);
                        else set.delete(scope);
                        void handleSetGrant(peerId, Array.from(set));
                      };
                      return (
                        <div
                          key={peerId || peer.dns_name || idx}
                          className={`dl-peer col ${isTarget ? "target" : isGranted ? "granted" : ""}`}
                        >
                          <div className="dl-between wrap">
                            <div>
                              <div className="dl-peer-name wrap">
                                {peer.recent_request && <strong className="dl-ok">最近 20 秒有请求</strong>}
                                <span>{peer.hostname || peer.dns_name || "未命名设备"}</span>
                                <span className={`dl-chip ${peer.online ? "ok" : ""}`}>
                                  {peer.online ? "在线" : "离线"}
                                </span>
                                {isGranted && (
                                  <span className="dl-chip ok">
                                    已授权：{peerScopes.map(formatScopeLabel).join(" / ")}
                                  </span>
                                )}
                              </div>
                              <div className="mono dl-mono">
                                {peerIp || "无 IP"}
                                {peer.os ? ` · ${peer.os}` : ""}
                              </div>
                            </div>
                            <button
                              className={`btn btn-sm ${isTarget ? "" : "btn-primary"}`}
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
                              {isTarget ? "当前主电脑（重测）" : "选为主电脑"}
                            </button>
                          </div>

                          <div className="dl-between wrap">
                            <div className="dl-scopes-row">
                            <label className="dl-scope">
                              <input className="dl-checkbox" type="checkbox" checked={peerScopes.includes("control")} disabled={peerBusy}
                                onChange={e=>toggleScope("control",e.target.checked)}/>
                              <span>电脑管理（设置、归档与协作权限）</span>
                            </label>
                              <label className={`dl-scope ${peerBusy ? "disabled" : ""}`}>
                                <input
                                  type="checkbox"
                                  checked={hasMemory}
                                  disabled={peerBusy}
                                  onChange={(e) => toggleScope("memory", e.target.checked)}
                                  className="dl-checkbox"
                                />
                                <span>允许访问记忆库（主电脑离线自动顶替）</span>
                              </label>
                              <label className={`dl-scope ${peerBusy ? "disabled" : ""}`}>
                                <input
                                  type="checkbox"
                                  checked={hasChat}
                                  disabled={peerBusy}
                                  onChange={(e) => toggleScope("chat", e.target.checked)}
                                  className="dl-checkbox"
                                />
                                <span>允许群聊协作（在本机建群并调用本机 Agent）</span>
                              </label>
                              <label className={`dl-scope ${peerBusy ? "disabled" : ""}`}>
                                <input
                                  type="checkbox"
                                  checked={hasMcp}
                                  disabled={peerBusy}
                                  onChange={(e) => toggleScope("mcp", e.target.checked)}
                                  className="dl-checkbox"
                                />
                                <span>允许远程电脑 AI 接入（MCP）</span>
                              </label>
                            </div>
                            {isGranted && (
                              <button
                                className="btn btn-danger btn-sm"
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
            )}

            {/* Next Step: Connect Local AI Agents */}
            <section className="card dl-card">
              <div className="dl-between wrap">
                <div>
                  <strong className="dl-card-title">下一步：接入本机 AI 工具</strong>
                  <p className="dl-sub">
                    副电脑模式下，直接去「连接」页一键接入本机的 Antigravity / Claude Code / Codex / Cursor 等工具。它们调用本机 EDCA 时，会自动通过 Tailscale 透明读写主电脑记忆库！
                  </p>
                </div>
                {onOpenConnections && (
                  <button className="btn btn-primary dl-btn" onClick={onOpenConnections}>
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
            <section className="card dl-card">
              <div className="dl-between wrap">
                <strong className="dl-card-title">主电脑连接状态总览</strong>
                <span className="meta-line dl-meta">
                  <span>引擎文件：{status?.available ? "已就绪" : loading ? "检测中…" : status ? "未找到" : "暂无法检查"}</span>
                  <span className="meta-sep">·</span>
                  <span>互联端口：<span className="mono">{status?.proto_port ?? 47841}</span></span>
                </span>
              </div>

              {/* 3-Layer Clear Status Distinction */}
              <div className="dl-steps">
                <div
                  className={`dl-step ${
                    isRunning ? "ok" : isNeedsLogin || isStarting ? "warn" : status?.state === "error" ? "err" : "neutral"
                  }`}
                >
                  <span className="dl-step-label">1. 网络引擎</span>
                  <strong className="dl-card-title">
                    {loading ? "检测中…" : status ? getEngineStateLabel(status.state) : "状态未知"}
                  </strong>
                </div>

                <div className={`dl-step ${peers.length > 0 ? "ok" : "neutral"}`}>
                  <span className="dl-step-label">2. 设备发现</span>
                  <strong className="dl-card-title">
                    {peers.length > 0 ? `已发现 ${peers.length} 台设备` : "暂未发现设备"}
                  </strong>
                </div>

                <div className={`dl-step ${grantedPeerCount > 0 ? "ok" : "warn"}`}>
                  <span className="dl-step-label">3. 业务授权</span>
                  <strong className="dl-card-title">
                    {grantedPeerCount > 0 ? `已授权 ${grantedPeerCount} 台设备` : "未授权设备"}
                  </strong>
                </div>
              </div>

              {/* Desktop Identity */}
              <div className="quote-box dl-facts">
                <div>
                  <span className="dl-ink-2">主电脑名称：</span>
                  <span className="mono dl-strong">{status?.hostname || "edca-desktop"}</span>
                </div>
                <div>
                  <span className="dl-ink-2">私网 IP：</span>
                  <span className="mono dl-strong">
                    {ips.length > 0 ? ips.join(", ") : "尚未分配"}
                  </span>
                </div>
                <div>
                  <span className="dl-ink-2">运行模式：</span>
                  <span className="mono">{status?.mode || "tsnet"}</span>
                </div>
              </div>

              {/* Action Buttons */}
              <div className="dl-actions">
                {!canStop ? (
                  <button
                    className="btn btn-primary dl-btn"
                    disabled={backendOutdated || !status?.available || busyAction !== null}
                    onClick={() => void handleAction("start")}
                  >
                    <Play size={14} />
                    {busyAction === "start" ? "正在启动…" : "启动设备互联"}
                  </button>
                ) : (
                  <button
                    className="btn btn-danger dl-btn"
                    disabled={backendOutdated || busyAction !== null}
                    onClick={() => void handleAction("stop")}
                  >
                    <Square size={14} />
                    {busyAction === "stop" ? "正在停止…" : "停止引擎"}
                  </button>
                )}

                <button
                  className="btn dl-btn"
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
                className={`dl-toggle ${backendOutdated ? "disabled" : ""}`}
              >
                <div>
                  <div className="dl-toggle-title">随 EDCA 启动自动连接</div>
                  <div className="dl-muted">
                    默认关闭；开启后下次启动电脑端 EDCA 时会自动恢复内嵌网络引擎。
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(status?.auto_start)}
                  disabled={!status || backendOutdated || busyAction !== null}
                  onChange={(e) => void handleToggleAutoStart(e.target.checked)}
                  className="dl-checkbox lg"
                />
              </label>

              {/* Explicit Scope Notice */}
              <div className="dl-text dl-notice-row">
                <Shield size={15} color="var(--status-warn)" className="dl-icon" />
                <span>
                  手机或副电脑点击「测试连接」后，在下方找到<strong>最近 20 秒有请求</strong>的设备，核对私网 IP 后勾选所需权限（记忆库 / 群聊 / 远程 AI MCP）。同一设备上的系统 Tailscale 与 EDCA 内嵌引擎会显示为不同节点。
                </span>
              </div>
            </section>

            {/* Discovered Peers Card */}
            <section className="card dl-card">
              <div className="dl-between">
                <strong className="dl-card-title icon">
                  <Laptop size={16} color="var(--accent)" />
                  已发现设备（{peers.length}）
                </strong>
                <span className="dl-muted">每 3 秒自动刷新</span>
              </div>

              {peers.length === 0 ? (
                <div className="dl-empty">
                  暂未发现私网设备。请先启动引擎并完成登录授权，再打开手机端或副电脑上的 EDCA 登录同一账号。
                </div>
              ) : (
                <div className="dl-list">
                  {peers.map((peer, idx) => {
                    const peerId = peer.id || "";
                    const active = peer.recent_request || peer.online;
                    const peerScopes = peerId && Array.isArray(grants[peerId]) ? grants[peerId] : [];
                    const hasMemory = peerScopes.includes("memory");
                    const hasChat = peerScopes.includes("chat");
                    const hasMcp = peerScopes.includes("mcp");
                    const isGranted = peerScopes.length > 0;
                    const peerBusy = busyAction !== null || !peerId || backendOutdated;
                    const toggleScope = (scope: "memory" | "chat" | "mcp" | "control", checked: boolean) => {
                      if (scope === "control" && checked && !window.confirm("允许此设备管理这台电脑的 EDCA 设置？搭配记忆库权限可整理和删除归档，搭配群聊权限可修改工作区及联网设置。请仅授权自己的设备。")) return;
                        const set = new Set(peerScopes);
                      if (checked) set.add(scope);
                      else set.delete(scope);
                      void handleSetGrant(peerId, Array.from(set));
                    };
                    return (
                      <div
                        key={peerId || peer.dns_name || idx}
                        className={`dl-peer col ${isGranted ? "granted" : ""}`}
                      >
                        <div className="dl-between wrap">
                          <div>
                            <div className="dl-peer-name wrap">
                              {peer.recent_request && <strong className="dl-ok">最近 20 秒有请求</strong>}
                              <span>{peer.hostname || peer.dns_name || "未命名设备"}</span>
                              <span
                                className={`dl-chip ${isGranted ? "ok" : ""}`}
                              >
                                {isGranted ? `已授权：${peerScopes.map(formatScopeLabel).join(" / ")}` : "未授权"}
                              </span>
                            </div>
                            <div className="mono dl-mono">
                              {(peer.tailscale_ips && peer.tailscale_ips.length > 0
                                ? peer.tailscale_ips[0]
                                : peer.dns_name || "无 IP")}
                              {peer.os ? ` · ${peer.os}` : ""}
                            </div>
                          </div>
                          <span
                            className={`dl-pill ${active ? "ok" : ""}`}
                          >
                            <span
                              className="dl-dot"
                            />
                            {peer.recent_request ? (isGranted ? "已授权" : "待授权") : peer.online ? "私网在线" : "未报告在线"}
                          </span>
                        </div>

                        {/* Per-device independent business scope grants */}
                        <div
                          className="dl-between wrap"
                        >
                          <div className="dl-scopes-row">
                            <label className="dl-scope">
                              <input className="dl-checkbox" type="checkbox" checked={peerScopes.includes("control")} disabled={peerBusy}
                                onChange={e=>toggleScope("control",e.target.checked)}/>
                              <span>电脑管理（设置、归档与协作权限）</span>
                            </label>
                            <label className={`dl-scope ${peerBusy ? "disabled" : ""}`}>
                              <input
                                type="checkbox"
                                checked={hasMemory}
                                disabled={peerBusy}
                                onChange={(e) => toggleScope("memory", e.target.checked)}
                                className="dl-checkbox"
                              />
                              <span>允许访问记忆库（含编辑和删除）</span>
                            </label>
                            <label className={`dl-scope ${peerBusy ? "disabled" : ""}`}>
                              <input
                                type="checkbox"
                                checked={hasChat}
                                disabled={peerBusy}
                                onChange={(e) => toggleScope("chat", e.target.checked)}
                                className="dl-checkbox"
                              />
                              <span>允许群聊协作（可调用电脑 Agent）</span>
                            </label>
                            <label className={`dl-scope ${peerBusy ? "disabled" : ""}`}>
                              <input
                                type="checkbox"
                                checked={hasMcp}
                                disabled={peerBusy}
                                onChange={(e) => toggleScope("mcp", e.target.checked)}
                                className="dl-checkbox"
                              />
                              <span>允许远程电脑 AI 接入（MCP 读写记忆库）</span>
                            </label>
                          </div>
                          {isGranted && (
                            <button
                              className="btn btn-danger btn-sm"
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
              <section key={id} className="card dl-card">
                <span>未发现的已授权设备 · {id} · {grants[id].map(formatScopeLabel).join(" / ")}</span>
                <button className="btn btn-danger" disabled={busyAction !== null} onClick={() => void handleSetGrant(id, [])}>
                  撤销授权
                </button>
              </section>
            ))}

            {/* Secondary PC Guide + Optional Portable Export */}
            <section className="card dl-card">
              <div className="dl-between wrap">
                <strong className="dl-card-title icon">
                  <Monitor size={16} color="var(--accent)" />
                  另一台电脑如何接入本机？
                </strong>
                <span className="mono dl-muted">
                  本机地址：{primaryIPv4 ? `${primaryIPv4}:${status?.proto_port ?? 47841}` : "启动引擎后自动生成"}
                </span>
              </div>

              <div className="quote-box dl-quote">
                <strong>方式 A（推荐）：另一台电脑同样从 GitHub 下载 EDCA Desktop</strong>
                <ol className="dl-ol">
                  <li>在另一台电脑运行 EDCA Desktop（副电脑无需下载 BGE/UIE 大模型，标准 Python 即可启动），进入<strong>「设备互联」</strong>并切换为<strong>「副电脑（接入主电脑记忆库）」</strong>。</li>
                  <li>选择「内嵌 Tailscale」登录同一账号（或已装系统 Tailscale 时选「系统 Tailscale 直连」并填入 <span className="mono">{primaryIPv4 || "本机私网 IP"}</span>），点击「测试连接」。</li>
                  <li>回到本页勾选该副电脑的<strong>「允许远程电脑 AI 接入（MCP 读写记忆库）」</strong>（如需在副电脑界面浏览星海图谱可同时勾选「允许访问记忆库」），副电脑「连接」页接入的所有 AI 工具即可自动读写本机记忆库。</li>
                </ol>
              </div>

              <div className="dl-actions">
                <button
                  className="btn dl-btn"
                  disabled={backendOutdated || !status?.available || busyAction !== null}
                  onClick={() => void handleExportClientKit()}
                >
                  <Download size={14} />
                  {busyAction === "export" ? "正在打包…" : "方式 B：导出免 Python 轻量副机包（EDCA-Remote-Client.zip）"}
                </button>
                {exportedKit && (
                  <button
                    className="btn dl-btn"
                    onClick={() => void edcaApi.fsOpen(exportedKit.zip_path, true)}
                  >
                    <FolderOpen size={14} />
                    打开所在文件夹
                  </button>
                )}
                <button
                  className="btn dl-btn"
                  onClick={() => setShowDirectSnippet((v) => !v)}
                >
                  {showDirectSnippet ? "收起极简直连配置" : "查看极简直连 MCP 配置"}
                </button>
              </div>

              {exportedKit && (
                <div className="dl-muted">
                  已导出至：<span className="mono">{exportedKit.zip_path}</span>（已预置主电脑 <span className="mono">{exportedKit.target_host}:{exportedKit.proto_port}</span>）
                </div>
              )}

              {showDirectSnippet && (
                <div className="dl-list">
                  <div className="dl-between">
                    <span className="dl-muted">
                      若副机已装系统 Tailscale，也可直接在 MCP 配置中用 <span className="mono">--direct-host</span> 直连：
                    </span>
                    <button
                      className="btn btn-sm"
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
                    className="mono dl-pre"
                  >
                    {directSnippet}
                  </pre>
                </div>
              )}
            </section>

            {/* Mobile Pairing Guide */}
            <section className="card dl-card">
              <strong className="dl-card-title icon">
                <Smartphone size={16} color="var(--accent)" />
                手机端配对指引
              </strong>
              <ol className="dl-ol">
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
