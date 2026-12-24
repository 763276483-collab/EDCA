import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  CheckCircle2,
  Copy,
  KeyRound,
  Mic,
  MicOff,
  Play,
  RefreshCw,
  ShieldAlert,
  Square,
  Volume2,
  VolumeX,
} from "lucide-react";
import { edcaApi } from "../api/edcaClient";
import "../styles/pages-voice.css";

const TASK_STATE_LABEL: Record<string, string> = {
  idle: "待命",
  listening: "正在听取指令",
  awaiting_confirmation: "等待本机确认",
  running: "任务执行中",
  completed: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
  locked_rejected: "锁屏已拒绝",
  manual_required: "需手动复制指令",
};

const INVOCATION_LABEL: Record<string, { label: string; cls: string }> = {
  verified: { label: "已验证只读 CLI", cls: "status-pill ok" },
  cli_detected_unverified_readonly: { label: "已发现 CLI（待实测）", cls: "status-pill warn" },
  cli_detected_no_sandbox: { label: "无只读沙箱（需每次确认）", cls: "status-pill warn" },
  unverified_external: { label: "未验证外部调用", cls: "status-pill warn" },
  unavailable: { label: "未检测到", cls: "status-pill" },
};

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

export const VoicePage: React.FC = () => {
  const [status, setStatus] = useState<any>(null);
  const [agents, setAgents] = useState<Record<string, any>>({});
  const [voices, setVoices] = useState<any>(null);
  const [notice, setNotice] = useState<{ kind: "ok" | "error" | "warn"; text: string } | null>(null);
  const [loading, setLoading] = useState(true);

  const [wakeInput, setWakeInput] = useState("");
  const [hotkeyInput, setHotkeyInput] = useState("Ctrl+Alt+V");
  const [defaultDirInput, setDefaultDirInput] = useState("");
  const [cmdInput, setCmdInput] = useState("");
  const [ttsSample, setTtsSample] = useState("");
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [groupIdInput, setGroupIdInput] = useState("");
  const [aliasDrafts, setAliasDrafts] = useState<Record<string, string>>({});
  const [agentDirDrafts, setAgentDirDrafts] = useState<Record<string, string>>({});
  const [ttsBusy, setTtsBusy] = useState(false);
  const [probing, setProbing] = useState(false);
  const [lastTtsError, setLastTtsError] = useState<string>("");
  const [copiedKey, setCopiedKey] = useState(false);

  const [chatKey,setChatKey] = useState("");
  const [chatNotice,setChatNotice] = useState("");
  const hydratedRef = useRef(false);

  const flash = (kind: "ok" | "error" | "warn", text: string) => setNotice({ kind, text });

  const refreshStatus = useCallback(async (withPowercfg = false) => {
    try {
      const s = await edcaApi.voiceStatus(withPowercfg);
      setStatus(s);
      if (!hydratedRef.current && s?.settings) {
        hydratedRef.current = true;
        setWakeInput(s.settings.wake_word || "");
        setHotkeyInput(s.settings.hotkey || "Ctrl+Alt+V");
        setDefaultDirInput(s.settings.default_project_dir || "");
        const aliases: Record<string, string> = {};
        const dirs: Record<string, string> = {};
        for (const [k, prof] of Object.entries<any>(s.settings.agents || {})) {
          aliases[k] = (prof.aliases || []).join(", ");
          dirs[k] = prof.project_dir || "";
        }
        setAliasDrafts(aliases);
        setAgentDirDrafts(dirs);
      }
    } catch (err) {
      flash("error", err instanceof Error ? err.message : "无法读取语音助手状态（请确认后台服务已重启加载新版接口）");
    } finally {
      setLoading(false);
    }
  }, []);

  const refreshVoices = useCallback(async (refresh = false) => {
    try {
      const v = await edcaApi.voiceTtsVoices(refresh);
      setVoices(v);
    } catch {}
  }, []);

  const handleProbe = useCallback(async () => {
    setProbing(true);
    try {
      const r = await edcaApi.voiceProbeAgents();
      setAgents(r.agents || {});
    } catch (err) {
      flash("error", err instanceof Error ? err.message : "探测 Agent 失败");
    } finally {
      setProbing(false);
    }
  }, []);

  useEffect(() => {
    void refreshStatus(true);
    void refreshVoices(false);
    void handleProbe();
    const timer = window.setInterval(() => {
      void refreshStatus(false);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [refreshStatus, refreshVoices, handleProbe]);

  const patchVoice = async (patch: Record<string, unknown>, okMsg = "语音设置已保存") => {
    try {
      const r = await edcaApi.voicePatchSettings(patch);
      if (r?.status) setStatus(r.status);
      flash("ok", okMsg);
      return true;
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存失败";
      flash("error", msg);
      // Restore previously saved wake word on rejection
      if ("wake_word" in patch && status?.settings) {
        setWakeInput(status.settings.wake_word || "");
      }
      return false;
    }
  };

  if (loading && !status) {
    return (
      <div className="edca-main voice-loading">
        正在加载语音助手状态…
      </div>
    );
  }

  const st = status?.settings || {};
  const rt = status?.runtime || {};
  const pw = status?.power || {};
  const hk = status?.hotkey || {};
  const task = status?.active_task || {};
  const pending = status?.pending_confirmation || null;
  const events: any[] = status?.events || [];
  const devices: any[] = status?.devices || [];
  const ttsMode: "local" | "api" = st.tts_mode === "api" ? "api" : "local";
  const localVoiceInfo = voices?.local || {};
  const apiVoiceInfo = voices?.api || {};
  const minimaxKey = status?.tts?.minimax_key || {};

  const micPct = Math.round(Math.min(1, rt.mic_level || 0) * 100);
  const pcfg = pw?.powercfg || {};

  const handleSaveWake = async () => {
    const clean = wakeInput.trim();
    if (!clean) {
      await patchVoice({ wake_word: "", wake_enabled: false }, "已清空唤醒词（快捷键说话仍可用）");
      return;
    }
    const ok = await patchVoice({ wake_word: clean }, `唤醒词已保存为「${clean}」，旧词已立即失效`);
    if (!ok) {
      setWakeInput(st.wake_word || "");
    }
  };

  const handleTestWakeToggle = async () => {
    try {
      if (rt.test_wake_mode) {
        await edcaApi.voiceTestWakeStop();
        flash("ok", "已退出试唤醒模式");
      } else {
        const res = await edcaApi.voiceTestWakeStart(wakeInput.trim());
        flash("ok", `试唤醒已开启（测试词：${res.test_word}），对着麦克风喊一下试试`);
      }
      await refreshStatus(false);
    } catch (err) {
      flash("error", err instanceof Error ? err.message : "试唤醒启动失败");
    }
  };

  const handleTtsTest = async () => {
    setTtsBusy(true);
    setLastTtsError("");
    try {
      const r = await edcaApi.voiceTtsTest(ttsSample.trim());
      if (r?.ok) {
        flash("ok", ttsMode === "local" ? "本地离线语音试听完成（无外部请求）" : "MiniMax API 流式语音试听完成");
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "试听失败";
      setLastTtsError(msg);
      flash("error", msg);
    } finally {
      setTtsBusy(false);
    }
  };

  const handleSaveAgentProfile = async (agentType: string) => {
    const aliases = (aliasDrafts[agentType] || "")
      .split(/[,，、;；]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const project_dir = (agentDirDrafts[agentType] || "").trim();
    await patchVoice(
      { agents: { [agentType]: { aliases, project_dir } } },
      `已保存 ${agents[agentType]?.display_name || agentType} 配置`
    );
  };

  return (
    <div className="edca-main">
      <div className="edca-topbar">
        <div>
          <h2 className="voice-title">本地语音助手（Windows 电脑端）</h2>
          <div className="voice-sub">
            常驻后台采集麦克风（不依赖界面可见性），默认不落盘原始录音；锁屏状态下仅提示、不派发新任务或播报私密内容。
          </div>
        </div>
        <div className="voice-status-group">
          <span className={rt.listening ? "status-pill ok" : "status-pill"}>
            {rt.listening ? (rt.echo_suppressed ? "播报抑制回声中" : rt.mode === "followup" ? "可直接回答 · " + rt.follow_agent + " · " + rt.follow_remaining + " 秒" : "正在监听") : "已停听"}
          </span>
          <span className={pw.session_locked ? "status-pill warn" : "status-pill ok"}>
            {pw.session_locked ? "已锁屏（拒绝新任务）" : "桌面已解锁"}
          </span>
          <span className="status-pill">
            {pw.ac_online === true ? "AC 接电" : pw.ac_online === false ? "电池供电" : "电源未知"}
          </span>
        </div>
      </div>

      <div className="timeline-scroll">
        <div className="settings-wrap">
          {notice && (
            <div className={`voice-notice ${notice.kind}`}>
              {notice.text}
            </div>
          )}

          {/* Section 1: Live Mic Control & Status */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">实时监听与快捷键备用入口</h3>
                <p className="settings-section-desc">
                  支持「唤醒词 + 指令」一句话直达，也支持「先喊唤醒词 → 听到提示音 → 再说指令」。未配置唤醒词时仍可按快捷键说话。
                </p>
              </div>
              <div className="voice-head-actions">
                <button
                  className={rt.listening ? "btn btn-danger voice-btn-gap" : "btn btn-primary voice-btn-gap"}
                  onClick={async () => {
                    try {
                      if (rt.listening) await edcaApi.voiceListenStop();
                      else await edcaApi.voiceListenStart();
                      await refreshStatus(false);
                    } catch (err) {
                      flash("error", err instanceof Error ? err.message : "操作失败");
                    }
                  }}
                >
                  {rt.listening ? <MicOff size={14} /> : <Mic size={14} />}
                  <span>{rt.listening ? "一键停听" : "开始监听"}</span>
                </button>
                <button
                  className="btn"
                  onClick={async () => {
                    try {
                      await edcaApi.voiceTrigger();
                      flash("ok", "已触发收音，请说出指令");
                      await refreshStatus(false);
                    } catch (err) {
                      flash("error", err instanceof Error ? err.message : "无法触发收音");
                    }
                  }}
                >
                  手动说话
                </button>
                <button
                  className="btn voice-btn-gap-sm"
                  onClick={async () => {
                    await edcaApi.voiceTtsStop();
                    flash("ok", "已打断播报");
                  }}
                >
                  <VolumeX size={14} />
                  <span>打断播报</span>
                </button>
              </div>
            </div>

            <div className="voice-stack">
              <div className="voice-meter-row">
                <span className="voice-meter-label">麦克风电平</span>
                <div className="voice-meter-track">
                  <div
                    className={`voice-meter-fill ${rt.echo_suppressed ? "suppressed" : ""}`}
                    style={{ width: `${micPct}%` }}
                  />
                </div>
                <span className="voice-meter-meta">
                  帧数 {rt.frames_received ?? 0} · 重连 {rt.reconnect_count ?? 0}
                </span>
              </div>

              {rt.mic_error && (
                <div className="voice-inline-warn">{rt.mic_error}</div>
              )}

              <div className="settings-row">
                <div>
                  <div className="settings-row-title">启用后台语音助手（重启后保持）</div>
                  <div className="settings-row-sub">
                    当前电源策略（只读）：接电熄屏 {pcfg.video_idle_ac_sec ?? "—"}s / 睡眠{" "}
                    {pcfg.sleep_idle_ac_sec === 0 ? "从不" : pcfg.sleep_idle_ac_sec ?? "—"}；电池熄屏{" "}
                    {pcfg.video_idle_dc_sec ?? "—"}s / 睡眠 {pcfg.sleep_idle_dc_sec ?? "—"}s
                    {pcfg.s0_low_power_idle ? " · 支持 S0 低功耗待机" : ""}
                  </div>
                </div>
                <ToggleSwitch
                  checked={!!st.enabled}
                  ariaLabel="启用后台语音助手"
                  onChange={(checked) => patchVoice({ enabled: checked }, checked ? "已启用语音助手" : "已关闭语音助手")}
                />
              </div>

              <div className="settings-row">
                <div>
                  <div className="settings-row-title">连续对话与语音切换</div>
                  <div className="settings-row-sub">播完后直接说“换成 MiniMax”“切回 Codex”或“让反重力检查项目”。切换只在本轮有效，附近人声也可能发送给当前助手。说“结束对话”即可退出。Codex 使用 GPT-6 Luna 轻度普通档，仍消耗额度。</div>
                </div>
                <select className="space-select voice-select voice-select-sm" aria-label="连续对话等待时间" value={st.continuous_voice ? st.followup_seconds : 0}
                  onChange={e=>patchVoice({continuous_voice: e.target.value !== "0",followup_seconds:Number(e.target.value)||30})}>
                  <option value={0}>关闭</option>
                  {[15,30,60].map(n=><option key={n} value={n}>{n} 秒</option>)}
                </select>
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">选择麦克风设备</div>
                  <div className="settings-row-sub">设备断开或系统恢复后将自动重试初始化。</div>
                </div>
                <select
                  className="space-select voice-select voice-select-lg"
                  value={st.mic_device === null || st.mic_device === undefined ? "" : String(st.mic_device)}
                  onChange={(e) =>
                    patchVoice({ mic_device: e.target.value === "" ? null : Number(e.target.value) }, "已切换麦克风")
                  }
                >
                  <option value="">系统默认麦克风</option>
                  {devices.map((d) => (
                    <option key={d.index} value={String(d.index)}>
                      {d.name} {d.is_default ? "（默认）" : ""}
                    </option>
                  ))}
                </select>
              </div>

              <div className="settings-row voice-row-tight">
                <div>
                  <div className="settings-row-title">全局唤醒快捷键（备用入口）</div>
                  <div className="settings-row-sub">
                    {hk.active
                      ? `已注册全局热键：${hk.hotkey}`
                      : hk.error || "未注册（关闭窗口后也可使用全局快捷键说话）"}
                  </div>
                </div>
                <div className="voice-controls-nowrap">
                  <input
                    className="search-input voice-input voice-input-hotkey mono"
                    value={hotkeyInput}
                    onChange={(e) => setHotkeyInput(e.target.value)}
                    placeholder="Ctrl+Alt+V"
                  />
                  <button
                    className="btn"
                    onClick={() => patchVoice({ hotkey: hotkeyInput.trim() }, "全局快捷键已更新")}
                  >
                    保存热键
                  </button>
                </div>
              </div>
            </div>
          </section>

          {/* Section 2: Custom Wake Word (no hardcoded default) */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">自定义语音唤醒词（本地离线 KWS）</h3>
                <p className="settings-section-desc">
                  不预设或硬编码固定名称。使用 sherpa-onnx 中英双语 3M Zipformer KWS 模型，本地检测无上传。
                </p>
              </div>
              <ToggleSwitch
                checked={!!st.wake_enabled}
                ariaLabel="开启语音唤醒"
                onChange={(checked) =>
                  patchVoice(
                    { wake_enabled: checked },
                    checked ? "已开启语音唤醒" : "已关闭语音唤醒（快捷键说话仍可用）"
                  )
                }
              />
            </div>

            <div className="voice-controls">
              <input
                className="search-input voice-input-lg voice-input-grow"
                value={wakeInput}
                onChange={(e) => setWakeInput(e.target.value)}
                placeholder="请输入你的自定义唤醒词（如中文名或英文词组），不预设默认词"
              />
              <button className="btn btn-primary" onClick={handleSaveWake}>
                校验并保存
              </button>
              <button className="btn" onClick={handleTestWakeToggle}>
                {rt.test_wake_mode ? "结束试唤醒" : "试唤醒"}
              </button>
            </div>

            <div className="voice-meta-strip">
              <span>当前已保存唤醒词：{st.wake_word ? <strong>{st.wake_word}</strong> : "未设置（可用快捷键说话）"}</span>
              <span>KWS 模型：{rt.kws_model_available ? "已就绪" : "缺失"}</span>
              <span>ASR 模型：{rt.asr_model_available ? "已就绪" : "缺失"}</span>
              {rt.kws_keyword_line && <span className="voice-meta-muted">编码：{rt.kws_keyword_line}</span>}
            </div>

            {rt.test_wake_mode && (
              <div className="voice-inline-ok">
                试唤醒监听中… 命中次数：{(rt.test_wake_hits || []).length}
                {(rt.test_wake_hits || []).length > 0 && `（最近：${rt.test_wake_hits[0].ts}）`}
              </div>
            )}
            {rt.kws_error && (
              <div className="voice-inline-err">{rt.kws_error}</div>
            )}
          </section>

          {/* Section 3: Peer TTS Playback Modes */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">语音播报模式（本地语音 / API 语音平级切换）</h3>
                <p className="settings-section-desc">
                  切换仅影响语音合成，不影响本地唤醒、语音识别与 Agent 选择。重启后自动保留所选模式。
                </p>
              </div>
              <div className="voice-tabs">
                <button
                  className={`tab-btn ${ttsMode === "local" ? "active" : ""}`}
                  onClick={() => patchVoice({ tts_mode: "local" }, "已切换为「本地语音」（纯离线，无外部请求）")}
                >
                  本地语音（默认）
                </button>
                <button
                  className={`tab-btn ${ttsMode === "api" ? "active" : ""}`}
                  onClick={() => patchVoice({ tts_mode: "api" }, "已切换为「API 语音」（MiniMax 流式合成）")}
                >
                  API 语音（MiniMax）
                </button>
              </div>
            </div>

            {ttsMode === "local" ? (
              <div className="voice-stack">
                <div className={localVoiceInfo.has_zh_voice ? "voice-inline-ok" : "voice-inline-warn"}>
                  {localVoiceInfo.has_zh_voice
                    ? "已检测到 Windows 中文语音包，无需 API Key，断网也能离线播报。"
                    : localVoiceInfo.install_hint || "正在检测本机 Windows 语音包…"}
                </div>
                <div className="settings-row voice-row-plain">
                  <span className="voice-row-label">本机音色</span>
                  <div className="voice-controls-nowrap">
                    <select
                      className="space-select voice-select voice-select-lg"
                      value={st.tts_local_voice || ""}
                      onChange={(e) => patchVoice({ tts_local_voice: e.target.value }, "已切换本地音色")}
                    >
                      <option value="">自动选择中文音色</option>
                      {(localVoiceInfo.voices || []).map((v: any) => (
                        <option key={v.name} value={v.name}>
                          {v.name} ({v.culture})
                        </option>
                      ))}
                    </select>
                    <button className="btn" onClick={() => refreshVoices(true)}>
                      <RefreshCw size={13} />
                    </button>
                  </div>
                </div>
              </div>
            ) : (
              <div className="voice-stack">
                <div className="voice-privacy-note">
                  隐私边界：仅发送经脱敏、允许外发的简短播报稿，默认不发送完整 Agent 输出。密钥严格存储在 Windows 凭据管理器，绝不写入前端、日志或源码。
                </div>
                <div className="voice-controls">
                  <select
                    className="space-select voice-select voice-select-sm"
                    value={st.tts_minimax_region || "cn"}
                    onChange={(e) => patchVoice({ tts_minimax_region: e.target.value }, "已切换 MiniMax 区域")}
                  >
                    <option value="cn">中国区 (minimaxi.com)</option>
                    <option value="intl">国际区 (minimax.io)</option>
                  </select>
                  <select
                    className="space-select voice-select voice-select-sm"
                    value={st.tts_minimax_model || "speech-02-hd"}
                    onChange={(e) => patchVoice({ tts_minimax_model: e.target.value }, "已切换 MiniMax 模型")}
                  >
                    {(apiVoiceInfo.models || ["speech-02-hd", "speech-02-turbo", "speech-2.8-hd"]).map((m: string) => (
                      <option key={m} value={m}>{m}</option>
                    ))}
                  </select>
                  <select
                    className="space-select voice-select voice-select-md"
                    value={st.tts_minimax_voice || "male-qn-qingse"}
                    onChange={(e) => patchVoice({ tts_minimax_voice: e.target.value }, "已切换 MiniMax 音色")}
                  >
                    {(apiVoiceInfo.voices || []).map((v: any) => (
                      <option key={v.voice_id} value={v.voice_id}>{v.name}</option>
                    ))}
                  </select>
                </div>

                <div className="voice-controls">
                  <KeyRound size={15} className="voice-key-icon" />
                  <input
                    className="search-input voice-input voice-input-grow"
                    type="password"
                    value={apiKeyInput}
                    onChange={(e) => setApiKeyInput(e.target.value)}
                    placeholder={minimaxKey.configured ? `已安全保存（${minimaxKey.hint}），输入可覆盖` : "输入 MiniMax API Key（存入 Windows 凭据管理器）"}
                  />
                  <input
                    className="search-input voice-input voice-input-group"
                    value={groupIdInput}
                    onChange={(e) => setGroupIdInput(e.target.value)}
                    placeholder="GroupId（可选）"
                  />
                  <button
                    className="btn btn-primary"
                    onClick={async () => {
                      if (!apiKeyInput.trim()) return flash("warn", "请先输入 API Key");
                      try {
                        await edcaApi.voiceSaveMinimaxSecret(apiKeyInput.trim(), groupIdInput.trim());
                        setApiKeyInput("");
                        setGroupIdInput("");
                        await refreshStatus(false);
                        flash("ok", "MiniMax 密钥已存入 Windows 凭据管理器");
                      } catch (err) {
                        flash("error", err instanceof Error ? err.message : "保存密钥失败");
                      }
                    }}
                  >
                    保存密钥
                  </button>
                  {minimaxKey.configured && (
                    <button
                      className="btn btn-danger"
                      onClick={async () => {
                        await edcaApi.voiceDeleteMinimaxSecret();
                        await refreshStatus(false);
                        flash("ok", "已清除 MiniMax 密钥");
                      }}
                    >
                      删除
                    </button>
                  )}
                </div>
              </div>
            )}

            {/* Shared rate, volume, sample text, preview & stop */}
            <div className="voice-sliders">
              <label className="voice-slider-label">
                语速 {Number(st.tts_rate ?? 1).toFixed(1)}x
                <input
                  type="range"
                  min={0.6}
                  max={1.8}
                  step={0.1}
                  value={st.tts_rate ?? 1}
                  onChange={(e) => patchVoice({ tts_rate: Number(e.target.value) }, "已调整语速")}
                />
              </label>
              <label className="voice-slider-label">
                音量 {Math.round(Number(st.tts_volume ?? 0.9) * 100)}%
                <input
                  type="range"
                  min={0.1}
                  max={1.0}
                  step={0.05}
                  value={st.tts_volume ?? 0.9}
                  onChange={(e) => patchVoice({ tts_volume: Number(e.target.value) }, "已调整音量")}
                />
              </label>
            </div>

            <div className="voice-controls">
              <input
                className="search-input voice-input voice-input-grow"
                value={ttsSample}
                onChange={(e) => setTtsSample(e.target.value)}
                placeholder="试听文本（留空则使用默认中文测试句）"
              />
              <button className="btn btn-primary voice-btn-gap-sm" disabled={ttsBusy} onClick={handleTtsTest}>
                <Play size={13} />
                <span>{ttsBusy ? "播报中…" : "试听"}</span>
              </button>
              <button className="btn voice-btn-gap-sm" onClick={() => edcaApi.voiceTtsStop()}>
                <Square size={13} />
                <span>停止播报</span>
              </button>
            </div>

            {lastTtsError && (
              <div className="voice-inline-err-row">
                <span>{lastTtsError}</span>
                {ttsMode === "api" && (
                  <button
                    className="btn voice-btn-gap-sm"
                    onClick={() => {
                      setLastTtsError("");
                      void patchVoice({ tts_mode: "local" }, "已手动切回「本地语音」");
                    }}
                  >
                    <Volume2 size={13} />
                    <span>切换至本地语音</span>
                  </button>
                )}
              </div>
            )}
          </section>

          {/* Section 4: Agent Selection & Probed Capabilities */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">默认 Agent 与能力探测</h3>
                <p className="settings-section-desc">
                  可口头说「这次用 DSH 看看……」临时切换，不覆盖默认 Agent。写入/删除/外发/提权操作必须本机确认。
                </p>
              </div>
              <button className="btn voice-btn-gap-sm" disabled={probing} onClick={handleProbe}>
                <RefreshCw size={13} />
                <span>{probing ? "探测中…" : "重新探测"}</span>
              </button>
            </div>

            <div className="voice-minimax-box">
              <div>
                <strong className="voice-minimax-title">MiniMax 对话 · 国内站</strong>
                <p className="voice-minimax-desc">M3.1 Flash · {status?.chat_configured ? "已保存独立密钥" : "尚未填写密钥"}。按账户规则计费。语音合成密钥不变。</p>
              </div>
              <div className="voice-controls">
                <input className="search-input voice-input voice-input-grow" type="password" autoComplete="off" aria-label="MiniMax 对话 API Key" placeholder="输入新的对话 API Key" value={chatKey} onChange={e=>setChatKey(e.target.value)} />
                <button className="btn btn-primary" disabled={!chatKey.trim()} onClick={async()=>{
                  try {
                    await edcaApi.voiceChatKey(chatKey.trim()); setChatKey("");
                    const ok=await patchVoice({default_agent:"minimax"});
                    setChatNotice(ok?"已保存并设为默认对话，尚未验证密钥。":"密钥已保存，请手动选择默认 Agent。");
                    await refreshStatus();
                  } catch(e){setChatNotice(e instanceof Error?e.message:"保存失败")}
                }}>保存并启用对话</button>
                <button className="btn" disabled={!status?.chat_configured} onClick={async()=>{
                  try {await edcaApi.voiceChatKey(); setChatKey(""); setChatNotice("已删除对话密钥。请按需重新选择默认 Agent。"); await refreshStatus()}
                  catch {setChatNotice("删除失败")}
                }}>删除对话密钥</button>
              </div>
              <div className="voice-status-msg" role="status">{chatNotice}</div>
              <label className="voice-check-row"><input type="checkbox" checked={!!st.chat_memory} onChange={e=>patchVoice({chat_memory:e.target.checked})}/> 使用 EDCA 个人记忆和最近 10 轮对话</label>
              <p className="voice-minimax-desc">将相关脱敏片段及近期对话发送至 MiniMax。关闭会清空短期对话，保留长期记忆。</p>
              <label className={`voice-check-row ${!st.chat_memory ? "disabled" : ""}`}><input type="checkbox" disabled={!st.chat_memory} checked={!!st.chat_memory && !!st.chat_auto_save} onChange={e=>patchVoice({chat_auto_save:e.target.checked})}/> 保存明确要求记住的内容和重要偏好、决定</label>
            </div>
            <div className="voice-default-row">
              <label className="voice-field-label">默认 Agent</label>
              <select
                className="space-select voice-select voice-select-md"
                value={st.default_agent || "codex"}
                onChange={(e) => patchVoice({ default_agent: e.target.value }, "已更新默认 Agent")}
              >
                <option value="minimax">MiniMax 对话</option>
                <option value="codex">Codex CLI</option>
                <option value="antigravity">Antigravity (agy)</option>
                <option value="dsh">DeepSeek Harness (DSH)</option>
                <option value="workbuddy">WorkBuddy（仅手动复制）</option>
              </select>
              <input
                className="search-input voice-input voice-input-grow mono"
                value={defaultDirInput}
                onChange={(e) => setDefaultDirInput(e.target.value)}
                placeholder="默认项目目录（如 D:\EDCA_Desktop_Release\edca_desktop）"
              />
              <button
                className="btn"
                onClick={() => patchVoice({ default_project_dir: defaultDirInput.trim() }, "已保存默认项目目录")}
              >
                保存目录
              </button>
            </div>

            <div className="voice-agent-grid">
              {Object.values(agents).map((a: any) => {
                const badge = INVOCATION_LABEL[a.invocation_status] || INVOCATION_LABEL.unavailable;
                return (
                  <div
                    key={a.agent_type}
                    className="voice-agent-card"
                  >
                    <div className="voice-agent-head">
                      <strong className="voice-agent-name">{a.display_name}</strong>
                      <span className={badge.cls}>{badge.label}</span>
                    </div>
                    <div className="voice-agent-meta">
                      {a.installed ? `版本：${a.version || "未知"} · 路径：${a.path}` : "本机未安装"}
                    </div>
                    <div className="voice-agent-note">{a.boundary_note}</div>
                    <input
                      className="search-input voice-input-compact"
                      value={aliasDrafts[a.agent_type] ?? ""}
                      onChange={(e) => setAliasDrafts((prev) => ({ ...prev, [a.agent_type]: e.target.value }))}
                      placeholder="语音别名（逗号分隔）"
                    />
                    <input
                      className="search-input voice-input-compact mono"
                      value={agentDirDrafts[a.agent_type] ?? ""}
                      onChange={(e) => setAgentDirDrafts((prev) => ({ ...prev, [a.agent_type]: e.target.value }))}
                      placeholder="专属项目目录（留空则用默认目录）"
                    />
                    <div className="voice-agent-actions">
                      <button className="btn" onClick={() => handleSaveAgentProfile(a.agent_type)}>
                        保存配置
                      </button>
                      {a.agent_type === "codex" && a.installed && (
                        <button
                          className="btn"
                          onClick={async () => {
                            try {
                              await edcaApi.voiceCommand("让 Codex 看看当前项目有哪些未提交的改动", false);
                              flash("ok", "已发起 Codex 只读检查测试任务");
                            } catch (err) {
                              flash("error", err instanceof Error ? err.message : "测试派发失败");
                            }
                          }}
                        >
                          只读测试
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>

          {/* Section 5: Active Task, Safety Confirmation & Event Log */}
          <section className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">任务状态、安全确认与诊断日志</h3>
                <p className="settings-section-desc">
                  会话按 Agent + 项目目录隔离并记录显式会话 ID，禁止盲续最近会话。不记录原始音频和密钥。
                </p>
              </div>
              <span className={task.state === "completed" ? "status-pill ok" : task.state === "awaiting_confirmation" || task.state === "failed" ? "status-pill warn" : "status-pill"}>
                {TASK_STATE_LABEL[task.state] || task.state || "待命"}
              </span>
            </div>

            {pending && (
              <div className="voice-confirm-box">
                <div className="voice-confirm-head">
                  <ShieldAlert size={16} />
                  需要本机确认：{pending.display_name}
                </div>
                <div className="voice-confirm-reason">{pending.reason}</div>
                <div className="voice-confirm-meta">
                  目录：{pending.cwd} ｜ 指令：{pending.prompt}
                </div>
                <div className="voice-controls">
                  <button
                    className="btn btn-primary voice-btn-gap-sm"
                    onClick={async () => {
                      await edcaApi.voiceConfirm(pending.task_id, true);
                      await refreshStatus(false);
                    }}
                  >
                    <CheckCircle2 size={13} />
                    <span>允许本次执行</span>
                  </button>
                  <button
                    className="btn btn-danger"
                    onClick={async () => {
                      await edcaApi.voiceConfirm(pending.task_id, false);
                      await refreshStatus(false);
                    }}
                  >
                    拒绝
                  </button>
                </div>
              </div>
            )}

            <div className="voice-controls">
              <input
                className="search-input voice-input voice-input-grow"
                value={cmdInput}
                onChange={(e) => setCmdInput(e.target.value)}
                placeholder="模拟语音指令（如：让 Codex 看看当前项目有哪些未提交的改动 / 这次用 DSH 看看状态）"
              />
              <button
                className="btn btn-primary"
                onClick={async () => {
                  if (!cmdInput.trim()) return;
                  try {
                    await edcaApi.voiceCommand(cmdInput.trim(), true);
                    setCmdInput("");
                    await refreshStatus(false);
                  } catch (err) {
                    flash("error", err instanceof Error ? err.message : "派发失败");
                  }
                }}
              >
                派发指令
              </button>
              <button
                className="btn"
                onClick={async () => {
                  await edcaApi.voiceCancelTask();
                  await refreshStatus(false);
                }}
              >
                取消任务
              </button>
            </div>

            {task.state === "manual_required" && task.manual_prompt && (
              <div className="voice-manual-box">
                <div>WorkBuddy 需手动复制指令（不会自动粘贴）：</div>
                <div className="voice-manual-row">
                  <code className="voice-manual-code">{task.manual_prompt}</code>
                  <button
                    className="btn voice-btn-gap-sm"
                    onClick={() => {
                      navigator.clipboard?.writeText(task.manual_prompt);
                      setCopiedKey(true);
                      window.setTimeout(() => setCopiedKey(false), 1500);
                    }}
                  >
                    <Copy size={13} />
                    <span>{copiedKey ? "已复制" : "复制"}</span>
                  </button>
                </div>
              </div>
            )}

            {(task.summary || task.error) && (
              <div className="voice-summary-box">
                {task.summary || task.error}
              </div>
            )}

            <div className="voice-log">
              {events.length === 0 ? (
                <span className="voice-log-empty">暂无事件记录。</span>
              ) : (
                events.slice(0, 20).map((ev, i) => (
                  <div className="voice-log-row" key={`${ev.ts}-${i}`}>
                    <span className="voice-log-ts">{ev.ts}</span> · <strong>{ev.kind}</strong> · {ev.message}
                  </div>
                ))
              )}
            </div>
          </section>
        </div>
      </div>
    </div>
  );
};
