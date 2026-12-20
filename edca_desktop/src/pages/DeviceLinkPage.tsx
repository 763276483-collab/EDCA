import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ExternalLink,
  Laptop,
  Play,
  RefreshCw,
  Shield,
  Smartphone,
  Square,
  Wifi,
  WifiOff,
} from "lucide-react";
import { DeviceLinkStatus, edcaApi } from "../api/edcaClient";

const POLL_INTERVAL_MS = 3000;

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

export const DeviceLinkPage: React.FC = () => {
  const [status, setStatus] = useState<DeviceLinkStatus | null>(null);
  const [backendOutdated, setBackendOutdated] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState<"start" | "stop" | "login" | "config" | "grant" | null>(null);
  const [grantBusyPeerId, setGrantBusyPeerId] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [noticeMsg, setNoticeMsg] = useState<string | null>(null);

  const inFlightRef = useRef(false);
  const revision = useRef(0);
  const acting = useRef(false);
  const mountedRef = useRef(true);

  const fetchStatus = useCallback(async (silent = false) => {
    if (inFlightRef.current || acting.current) return;
    const requestRevision = revision.current;
    inFlightRef.current = true;
    if (!silent) setErrorMsg(null);
    try {
      const next = await edcaApi.deviceLinkStatus();
      if (!mountedRef.current || requestRevision !== revision.current) return;
      setStatus(next);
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
  }, []);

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

  const handleAction = useCallback(
    async (action: "start" | "stop" | "login") => {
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
          setNoticeMsg("已请求系统浏览器打开官方授权页，请在浏览器中完成登录授权。");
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
    []
  );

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
          : `已更新授权：${scopes.map((s) => (s === "memory" ? "记忆库" : s === "chat" ? "群聊协作" : s)).join("、")}`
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

  const isRunning = status?.state === "running";
  const isStarting = status?.state === "starting";
  const isNeedsLogin = status?.state === "needs_login";
  const canStop = isRunning || isStarting || isNeedsLogin;
  const peers = status?.peers || [];
  const ips = status?.tailscale_ips || [];
  const grants = status?.grants || {};
  const grantedPeerCount = Object.values(grants).filter((s) => Array.isArray(s) && s.length > 0).length;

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

  return (
    <div style={{ flex: 1, overflowY: "auto", padding: "24px 28px" }}>
      <div style={{ maxWidth: 880, margin: "0 auto", display: "flex", flexDirection: "column", gap: 16 }}>
        {/* Header */}
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 16, flexWrap: "wrap" }}>
          <div>
            <h2 style={{ margin: 0, fontSize: 20, fontWeight: 700, display: "flex", alignItems: "center", gap: 8 }}>
              <Wifi size={20} color="var(--accent)" />
              设备互联（内嵌 Tailscale）
            </h2>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
              管理电脑端内置 Tailscale 私网引擎，供手机端 EDCA 安全发现并连接本机。无需额外安装客户端或租用服务器。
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
              当前运行中的 EDCA 后台尚未包含设备互联接口（返回 404）。请在合适时机重启 EDCA 以加载新版本，其他页面（星海图谱、群聊、连接、设置）可继续正常使用。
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

        {/* Status Overview Card */}
        <section style={cardStyle}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
            <strong style={{ fontSize: 14.5 }}>连接状态总览</strong>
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
              <span style={{ color: "var(--ink-secondary)" }}>电脑名称：</span>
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

          {/* Explicit Prototype Scope Notice */}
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
              手机上选中此电脑后，在下方找到<strong>最近 20 秒有请求</strong>的设备。核对手机 EDCA 显示的私网 IP 再授权。同一手机上的系统 Tailscale 和 EDCA 会显示为不同设备。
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
              暂未发现私网设备。请先启动引擎并完成登录授权，再打开手机端 EDCA 登录同一账号。
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {peers.map((peer, idx) => {
                const peerId = peer.id || "";
                const active = peer.recent_request || peer.online;
                const peerScopes = peerId && Array.isArray(grants[peerId]) ? grants[peerId] : [];
                const hasMemory = peerScopes.includes("memory");
                const hasChat = peerScopes.includes("chat");
                const isGranted = peerScopes.length > 0;
                const peerBusy = busyAction !== null || !peerId || backendOutdated;
                const toggleScope = (scope: "memory" | "chat", checked: boolean) => {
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
                          {peer.recent_request && <strong style={{color:"var(--status-ok)"}}>最近 20 秒有请求</strong>}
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
                            {isGranted
                              ? `已授权：${peerScopes.map((s) => (s === "memory" ? "记忆库" : s === "chat" ? "群聊" : s)).join(" / ")}`
                              : "未授权"}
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

        {Object.keys(grants).filter(id => !peers.some(p => p.id === id)).map(id => (
          <section key={id} style={cardStyle}>
            <span>未发现的已授权设备 · {id} · {grants[id].map(s => s === "chat" ? "群聊" : "记忆库").join(" / ")}</span>
            <button className="btn btn-danger" disabled={busyAction !== null}
              onClick={() => void handleSetGrant(id, [])}>撤销授权</button>
          </section>
        ))}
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
      </div>
    </div>
  );
};
