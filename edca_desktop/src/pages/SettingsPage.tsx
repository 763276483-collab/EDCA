import React, { useEffect, useState } from "react";
import "../styles/pages-settings.css";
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

  const [assistant, setAssistant] = useState<{
    enabled: boolean;
    remote_enabled: boolean;
    engine?: "legacy_note" | "skydive_voice";
    ptt_hotkey?: string;
    continuous_voice?: boolean;
    external_vision?: boolean;
    continuous_watch?: boolean;
    allowed_apps?: string[];
    skydive?: {
      active: boolean;
      executor_running: boolean;
      executor_binary_available?: boolean;
      hotkey_conflict?: boolean;
      allowed_apps?: string[];
      bar_visible?: boolean;
      last_diagnosis?: {
        error_code: string;
        user_message: string;
        resolution?: {
          id: string;
          kind: string;
          label: string;
          app_name?: string;
        } | null;
      } | null;
      mic_enabled?: boolean;
      continuous_voice?: boolean;
      voice?: { stream_active?: boolean; decoding?: boolean; mic_error?: string;
        asr?: { available: boolean; loaded?: boolean; error?: string; reason?: string } };
      metrics?: Record<string, { count: number; median_ms: number | null; p95_ms: number | null }>;
    };
  } | null>(null);
  const [assistantNotice, setAssistantNotice] = useState("");
  const [assistantBusy, setAssistantBusy] = useState(false);
  const [showLegacyFallback, setShowLegacyFallback] = useState(false);
  const [newAllowedApp, setNewAllowedApp] = useState("");

  // Skydive connected model selector state
  const [modelCatalog, setModelCatalog] = useState<any>(null);
  const [modelProvider, setModelProvider] = useState("local_rules");
  const [modelName, setModelName] = useState("");
  const [modelEffort, setModelEffort] = useState("");
  const [modelServiceTier, setModelServiceTier] = useState("");
  const [modelBaseUrl, setModelBaseUrl] = useState("");
  const [visionModel, setVisionModel] = useState("");
  const [modelApiKey, setModelApiKey] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const [modelMsg, setModelMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const loadSkydiveModel = (refresh = false) =>
    edcaApi
      .skydiveGetModel(refresh)
      .then((cat) => {
        setModelCatalog(cat);
        const cur = cat?.current;
        if (cur) {
          setModelProvider(cur.provider || "local_rules");
          setModelName(cur.model || "");
          setModelEffort(cur.effort || "");
          setModelServiceTier(cur.service_tier || "");
          setModelBaseUrl(cur.base_url || "");
          setVisionModel(cur.vision_model || "");
        }
      })
      .catch(() => {});

  const loadAssistant = () =>
    edcaApi.getDesktopAssistantStatus().then(setAssistant).catch(() => {
      setAssistantNotice("无法读取 Skydive 状态，请检查 EDCA 后台。");
    });

  useEffect(() => {
    void loadAssistant();
    void loadSkydiveModel(false);
    const onSync = () => {
      void loadAssistant();
    };
    window.addEventListener("edca:skydive-change", onSync);
    return () => window.removeEventListener("edca:skydive-change", onSync);
  }, []);

  const sky = assistant?.skydive;
  const voice = sky?.voice;
  const micIssue = voice?.mic_error || voice?.asr?.error;
  const modelsLoading = bge?.status === "loading" || uie?.status === "loading";
  const modelStatus = (s?: string) => s === "ready" ? "已就绪" : s === "loading" ? "加载中" :
    s === "unloaded" ? "按需加载" : "不可用";
  useEffect(() => {
    if (!sky?.active && !modelsLoading) return;
    let closed = false;
    let timer = 0;
    const poll = async () => {
      if (!document.hidden) {
        try {
          if (sky?.active) {
            const fresh = await edcaApi.getDesktopAssistantStatus();
            if (!closed) {
              setAssistant(fresh);
              if (!fresh.skydive?.active) window.dispatchEvent(new CustomEvent("edca:skydive-change"));
            }
          }
          if (modelsLoading) {
            const fresh = await edcaApi.getSettings();
            if (!closed) { setBge(fresh.bge); setUie(fresh.uie); }
          }
        } catch { /* retry on the next visible interval */ }
      }
      if (!closed) timer = window.setTimeout(poll, 1500);
    };
    timer = window.setTimeout(poll, 1200);
    return () => { closed = true; window.clearTimeout(timer); };
  }, [sky?.active, modelsLoading]);

  const selectedProviderMeta =
    (modelCatalog?.providers || []).find((p: any) => p.id === modelProvider) || null;

  const handleProviderChange = (nextProv: string) => {
    setModelProvider(nextProv);
    setModelApiKey("");
    setModelMsg(null);
    const meta = (modelCatalog?.providers || []).find((p: any) => p.id === nextProv);
    if (nextProv === "local_rules") {
      setModelName("");
      setModelEffort("");
      setModelServiceTier("");
      setModelBaseUrl("");
      setVisionModel("");
    } else if (meta) {
      const defModel = meta.default_model || meta.models?.[0]?.id || "";
      setModelName(defModel);
      const embMatch = nextProv === "antigravity"
        ? defModel.match(/-(none|minimal|low|medium|high|xhigh|max)$/i)
        : null;
      setModelEffort(embMatch ? embMatch[1].toLowerCase() : (nextProv === "codex" ? "low" : ""));
      setModelServiceTier(nextProv === "codex" ? "default" : "");
      setModelBaseUrl(meta.default_base_url || "");
      if (nextProv !== "openai_compatible") setVisionModel("");
    }
  };

  const handleModelNameChange = (nextModel: string) => {
    setModelName(nextModel);
    if (modelProvider === "antigravity") {
      const m = nextModel.match(/-(none|minimal|low|medium|high|xhigh|max)$/i);
      setModelEffort(m ? m[1].toLowerCase() : "");
    }
  };

  const handleEffortChange = (nextEffort: string) => {
    setModelEffort(nextEffort);
    if (modelProvider === "antigravity" && nextEffort && modelName) {
      const m = modelName.match(/^(.+)-(none|minimal|low|medium|high|xhigh|max)$/i);
      if (m) {
        const candidate = `${m[1]}-${nextEffort}`;
        const list = (selectedProviderMeta?.models || []) as Array<{ id: string }>;
        if (list.some((x) => x.id === candidate)) {
          setModelName(candidate);
        }
      }
    }
  };

  const handleSaveSkydiveModel = async (opts?: { clearKey?: boolean }) => {
    if (modelBusy) return;
    setModelBusy(true);
    setModelMsg(null);
    try {
      const payload: Record<string, unknown> = {
        provider: modelProvider,
        model: modelName.trim(),
        effort: modelEffort.trim(),
        service_tier: modelProvider === "codex" ? (modelServiceTier.trim() || "default") : "",
        base_url: modelBaseUrl.trim(),
        vision_model: visionModel.trim(),
      };
      if (opts?.clearKey) {
        payload.clear_api_key = true;
      } else if (modelApiKey.trim()) {
        payload.api_key = modelApiKey.trim();
      }
      const res = await edcaApi.skydiveSaveModel(payload as any);
      setModelCatalog(res);
      setModelApiKey("");
      if (res?.current) {
        setModelProvider(res.current.provider || "local_rules");
        setModelName(res.current.model || "");
        setModelEffort(res.current.effort || "");
        setModelServiceTier(res.current.service_tier || "");
        setModelBaseUrl(res.current.base_url || "");
        setVisionModel(res.current.vision_model || "");
      }
      await loadAssistant();
      window.dispatchEvent(new CustomEvent("edca:skydive-change"));
      setModelMsg({
        ok: true,
        text: opts?.clearKey
          ? "已清除保存的 API Key 并更新配置。"
          : `已保存并实时生效：${res?.current?.display_label || modelProvider}`,
      });
    } catch (err: any) {
      setModelMsg({ ok: false, text: err?.message || "保存模型配置失败，请检查地址与参数。" });
    } finally {
      setModelBusy(false);
    }
  };

  const handleTestSkydiveModel = async () => {
    if (modelBusy) return;
    setModelBusy(true);
    setModelMsg(null);
    try {
      const res = await edcaApi.skydiveTestModel({
        provider: modelProvider,
        model: modelName.trim(),
        effort: modelEffort.trim(),
        service_tier: modelProvider === "codex" ? (modelServiceTier.trim() || "default") : "",
        base_url: modelBaseUrl.trim(),
        vision_model: visionModel.trim(),
        api_key: modelApiKey.trim() || undefined,
      });
      if (res?.ok) {
        const tierInfo = res?.verified_service_tier
          ? ` · 实测档位：${res.verified_service_tier}`
          : "";
        const modelInfo = res?.model ? ` · 模型：${res.model}` : "";
        setModelMsg({
          ok: true,
          text: `连通正常（${res.latency_ms ?? 0} ms${modelInfo}${tierInfo}）· 回复：${res.reply_preview || "OK"}`,
        });
      } else {
        setModelMsg({ ok: false, text: `连通失败：${res?.error || "未知错误"}` });
      }
    } catch (err: any) {
      setModelMsg({ ok: false, text: `测试异常：${err?.message || "请检查网络或后台状态"}` });
    } finally {
      setModelBusy(false);
    }
  };

  const changeAssistant = async (
    action:
      | "skydive_toggle"
      | "skydive_preview"
      | "skydive_input_bar"
      | "skydive_stop"
      | "skydive_add_app"
      | "skydive_remove_app"
      | "legacy_open"
      | "remote_enabled"
      | "ptt_hotkey"
      | "continuous_voice"
      | "external_vision"
      | "continuous_watch",
    value: unknown = true
  ) => {
    if (assistantBusy) return;
    setAssistantBusy(true);
    setAssistantNotice("");
    try {
      if (action === "skydive_toggle") {
        const nextOn = Boolean(value);
        const r = await edcaApi.skydiveToggle(nextOn);
        await loadAssistant();
        window.dispatchEvent(new CustomEvent("edca:skydive-change"));
        setAssistantNotice(
          !nextOn
            ? "已关闭 Skydive 并释放热键、麦克风与屏幕悬浮球。"
            : r?.status?.mic_enabled === false
            ? "Skydive 已开启，当前只能使用悬浮打字条。请检查语音模型和麦克风。"
            : r?.hotkey_conflict
            ? "Skydive 已开启，但当前按键热键有冲突，请在下方切换热键。"
            : r?.status?.continuous_voice
            ? "Skydive 已开启连续说话。按 Ctrl+Alt+Esc 中断操作。"
            : "Skydive 已开启 · 顶部小球已就绪，点击小球或下方按钮可打开底部悬浮打字条，按住热键说话，Ctrl+Alt+Esc 随时中断。"
        );
      } else if (action === "skydive_input_bar") {
        await edcaApi.skydiveInputBar({ visible: Boolean(value), focus: Boolean(value) });
        await loadAssistant();
        window.dispatchEvent(new CustomEvent("edca:skydive-change"));
        setAssistantNotice(
          Boolean(value)
            ? "已打开屏幕底部悬浮打字条（Enter 发送，Shift+Enter 换行，Esc 收起，与语音共用同一执行链路）。"
            : "已收起底部悬浮打字条。"
        );
      } else if (action === "skydive_preview") {
        await edcaApi.skydivePreviewEffect();
        await loadAssistant();
        window.dispatchEvent(new CustomEvent("edca:skydive-change"));
        setAssistantNotice("已在屏幕展示 Skydive 逐字打字、虚拟目标指针与独立回复卡片效果（零键鼠动作）。");
      } else if (action === "skydive_stop") {
        await edcaApi.skydiveStop("settings_stop", false);
        await loadAssistant();
        setAssistantNotice("已立即停止当前动作队列（不会自动恢复）。");
      } else if (action === "skydive_add_app") {
        const clean = String(value || "").trim().toLowerCase();
        if (!clean) {
          setAssistantNotice("请输入应用进程名（例如 msedge.exe 或 notepad.exe）。");
        } else {
          const r = await edcaApi.skydiveAuthorizeApp(clean);
          if (r?.ok) {
            setNewAllowedApp("");
            await loadAssistant();
            setAssistantNotice(`已授权应用：${clean}`);
          } else {
            setAssistantNotice(`无法授权 ${clean}：${r?.error || "该应用属于永久禁止操控的敏感/终端程序"}`);
          }
        }
      } else if (action === "skydive_remove_app") {
        const targetApp = String(value || "").trim().toLowerCase();
        const currentApps = assistant?.allowed_apps || assistant?.skydive?.allowed_apps || [];
        const nextApps = currentApps.filter((a) => a.toLowerCase() !== targetApp);
        const result = await edcaApi.patchDesktopAssistantConfig({ desktop_assistant_allowed_apps: nextApps });
        setAssistant(result.status);
        window.dispatchEvent(new CustomEvent("edca:skydive-change"));
        setAssistantNotice(`已移除授权应用：${targetApp}`);
      } else if (action === "legacy_open") {
        await edcaApi.patchDesktopAssistantConfig({
          desktop_assistant_enabled: true,
          desktop_assistant_engine: "legacy_note",
        });
        await edcaApi.showDesktopAssistant();
        await loadAssistant();
        window.dispatchEvent(new CustomEvent("edca:skydive-change"));
        setAssistantNotice("已回退并打开旧版测试便笺悬浮窗（Skydive 独立进程已关闭）。");
      } else {
        const result = await edcaApi.patchDesktopAssistantConfig({ ["desktop_assistant_" + action]: value });
        setAssistant(result.status);
        // Live-rebind hotkey/modes seamlessly if Skydive is currently running
        if (result?.status?.skydive?.active && ["ptt_hotkey", "continuous_voice", "external_vision", "continuous_watch"].includes(action)) {
          setAssistantNotice("配置已实时生效并重新绑定到当前 Skydive 会话。");
        }
        window.dispatchEvent(new CustomEvent("edca:skydive-change"));
      }
    } catch {
      setAssistantNotice("操作未完成，请重试或检查本机后台。");
      void loadAssistant();
    } finally {
      setAssistantBusy(false);
    }
  };

  if (!st) {
    return (
      <div className="edca-main settings-loading">
        正在读取本机设置...
      </div>
    );
  }

  return (
    <div className="edca-main settings-page">
      <div className="edca-topbar">
        <div>
          <h2 className="page-title settings-title">设置与记忆维护</h2>
          <p className="page-sub">
            日常记忆读写由已连接的 AI 自动完成；融合、归档查看与离线整理等低频工具均统一收纳在此。
          </p>
        </div>
      </div>

      <div className="timeline-scroll">
        <div className="settings-wrap">
          <section id="skydive-settings" className="settings-section-card">
            <div className="settings-section-head">
              <div>
                <h3 className="settings-section-title">Skydive · 语音与屏幕操控</h3>
                <p className="settings-section-desc">
                  开启后切到已授权应用，点选输入位置。按住 {assistant?.ptt_hotkey || "F8"} 说「帮我输入明天下午三点开会」，松开执行。按 Ctrl+Alt+Esc 随时停止。
                </p>
              </div>
              {assistant && (
                <ToggleSwitch
                  checked={Boolean(assistant.skydive?.active)}
                  ariaLabel="Skydive"
                  onChange={(v) => void changeAssistant("skydive_toggle", v)}
                />
              )}
            </div>
            {assistant && <>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">本机执行器与中文语音</div>
                  <div className="settings-row-sub" role="status">
                    {sky?.executor_binary_available === false ? "缺少执行器，请完整解压安装包" :
                      sky?.executor_running ? "执行器运行中" : "执行器待机"}
                    {" · "}{voice?.asr?.available ? (voice.asr.loaded ? "语音模型已加载" : "语音模型已安装") : "缺少语音模型，可用文字指令"}
                    {" · "}{voice?.stream_active ? "正在收音" : voice?.decoding ? "正在识别" : "麦克风已关闭"}
                  </div>
                  {micIssue && <div className="settings-row-sub" role="alert">语音暂不可用，请检查输入设备和麦克风权限。可继续使用悬浮打字条。</div>}
                  {sky?.hotkey_conflict && <div className="settings-row-sub" role="alert">热键已被占用，请在下方更换按键。</div>}
                </div>
                {sky?.active && <button className="btn" type="button" disabled={assistantBusy}
                  onClick={() => void changeAssistant("skydive_toggle", false)}>退出并释放麦克风</button>}
              </div>
              {(assistant.continuous_watch || assistant.skydive?.last_diagnosis) && (
                <div className="skydive-diag-banner" role="alert">
                  <div>
                    <div className="skydive-diag-title">
                      {assistant.skydive?.last_diagnosis?.user_message || "连续看屏实验限制已开启（当前禁止点击与输入）"}
                    </div>
                    <div className="skydive-diag-detail">
                      {assistant.skydive?.last_diagnosis?.error_code
                        ? `状态码：${assistant.skydive.last_diagnosis.error_code}`
                        : "当前开启了「连续看屏（仅指示和移动）」，系统会自动拦截所有点击、打字和滚轮操作。如需正常键鼠控制，请关闭该开关。"}
                    </div>
                  </div>
                  <div className="skydive-diag-actions">
                    {(assistant.continuous_watch ||
                      assistant.skydive?.last_diagnosis?.resolution?.id === "disable_continuous_watch") && (
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={assistantBusy}
                        onClick={() => void changeAssistant("continuous_watch", false)}
                      >
                        切回键鼠控制
                      </button>
                    )}
                    {assistant.skydive?.last_diagnosis?.resolution?.kind === "authorize_app" &&
                      assistant.skydive?.last_diagnosis?.resolution?.app_name && (
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={assistantBusy}
                        onClick={() =>
                          void changeAssistant(
                            "skydive_add_app",
                            assistant.skydive?.last_diagnosis?.resolution?.app_name || ""
                          )
                        }
                      >
                        {assistant.skydive?.last_diagnosis?.resolution?.label || "授权该窗口"}
                      </button>
                    )}
                  </div>
                </div>
              )}

              <div className="settings-row">
                <div>
                  <div className="settings-row-title">悬浮打字条与屏幕提示</div>
                  <div className="settings-row-sub">
                    {assistant.skydive?.active
                      ? "切到已授权的窗口，按住语音热键说「向下滚一屏」，也可以点悬浮球打字。"
                      : "开启顶部栏或此处开关即可直接弹出屏幕悬浮球，也可直接打开底部悬浮打字条或预览屏幕回复卡片。"}
                  </div>
                </div>
                <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
                  <button type="button" className="btn btn-primary" disabled={assistantBusy}
                    onClick={() => void changeAssistant("skydive_input_bar", true)}>
                    打开悬浮打字条
                  </button>
                  <button type="button" className="btn" disabled={assistantBusy}
                    onClick={() => void changeAssistant("skydive_preview")}>
                    体验回复卡片
                  </button>
                  {assistant.skydive?.active && (
                    <button type="button" className="btn" disabled={assistantBusy}
                      onClick={() => void changeAssistant("skydive_stop")}>立即停止</button>
                  )}
                </div>
              </div>

              {/* Skydive 接入模型配置面板 */}
              <div id="skydive-model-config" className="skydive-model-panel">
                <div className="skydive-model-head">
                  <div>
                    <div className="settings-row-title">接入模型配置</div>
                    <div className="settings-row-sub">
                      本地键鼠指令优先走离线规则（零延迟）；自然语言提问与屏幕回复可接入任意模型，API 密钥仅存本机 Windows 凭据管理器。
                    </div>
                  </div>
                  <div className="skydive-model-badges">
                    <span className="settings-tool-tag accent">
                      当前模型：{modelCatalog?.current?.display_label || "本地规则（离线）"}
                    </span>
                    <span className={modelCatalog?.current?.asr?.available ? "chip chip-ok" : "chip chip-warn"}>
                      语音识别：{modelCatalog?.current?.asr?.model_name || "Paraformer ASR"}
                    </span>
                  </div>
                </div>

                <div className="skydive-model-grid">
                  <div className="skydive-model-field">
                    <label className="skydive-model-label" htmlFor="skydive-provider-select">
                      模型提供方
                    </label>
                    <select
                      id="skydive-provider-select"
                      className="skydive-model-select"
                      value={modelProvider}
                      disabled={modelBusy}
                      onChange={(e) => handleProviderChange(e.target.value)}
                    >
                      {(modelCatalog?.providers || [
                        { id: "local_rules", label: "仅本地规则（纯离线）", available: true },
                        { id: "codex", label: "Codex CLI（本机已登录）", available: true },
                        { id: "antigravity", label: "Antigravity CLI（本机 agy）", available: true },
                        { id: "dsh", label: "DeepSeek Harness（本机 dsh）", available: true },
                        { id: "minimax", label: "MiniMax 对话 API", available: true },
                        { id: "openai_compatible", label: "自定义 OpenAI 兼容 API", available: true },
                      ]).map((p: any) => (
                        <option key={p.id} value={p.id}>
                          {p.label}{p.available === false ? "（未检测到）" : ""}
                        </option>
                      ))}
                    </select>
                  </div>

                  {modelProvider !== "local_rules" && (
                    <div className="skydive-model-field">
                      <label className="skydive-model-label" htmlFor="skydive-model-select">
                        模型名称（可下拉选择或手动填写）
                      </label>
                      {selectedProviderMeta?.models?.length > 0 && modelProvider !== "openai_compatible" ? (
                        <select
                          id="skydive-model-select"
                          className="skydive-model-select"
                          value={modelName}
                          disabled={modelBusy}
                          onChange={(e) => handleModelNameChange(e.target.value)}
                        >
                          <option value="">沿用该提供方默认模型</option>
                          {modelName && !selectedProviderMeta.models.some((m: any) => m.id === modelName) && (
                            <option value={modelName}>{modelName}（当前配置）</option>
                          )}
                          {selectedProviderMeta.models.map((m: any) => (
                            <option key={m.id} value={m.id}>
                              {m.label || m.id}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <input
                          id="skydive-model-select"
                          className="skydive-model-input"
                          value={modelName}
                          disabled={modelBusy}
                          onChange={(e) => handleModelNameChange(e.target.value)}
                          placeholder="例如 deepseek-chat / gpt-4o-mini / qwen2.5:7b"
                        />
                      )}
                    </div>
                  )}

                  {(modelProvider === "codex" || modelProvider === "antigravity") &&
                    selectedProviderMeta?.supports_reasoning_effort && (
                      <div className="skydive-model-field">
                        <label className="skydive-model-label" htmlFor="skydive-effort-select">
                          思考强度（Reasoning Effort）
                        </label>
                        <select
                          id="skydive-effort-select"
                          className="skydive-model-select"
                          value={modelEffort}
                          disabled={modelBusy}
                          onChange={(e) => handleEffortChange(e.target.value)}
                        >
                          {(selectedProviderMeta.effort_options || [
                            { id: "", label: "沿用默认推理强度" },
                            { id: "low", label: "轻度 (low)" },
                            { id: "medium", label: "中度 (medium)" },
                            { id: "high", label: "深度 (high)" },
                            { id: "xhigh", label: "极深 (xhigh)" },
                          ]).map((opt: any) => (
                            <option key={opt.id || "_default"} value={opt.id}>
                              {opt.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    )}

                  {modelProvider === "codex" && (
                    <div className="skydive-model-field">
                      <label className="skydive-model-label" htmlFor="skydive-tier-select">
                        速度档位（Service Tier · 与模型独立）
                      </label>
                      <select
                        id="skydive-tier-select"
                        className="skydive-model-select"
                        value={modelServiceTier || "default"}
                        disabled={modelBusy}
                        onChange={(e) => setModelServiceTier(e.target.value)}
                      >
                        <option value="default">标准速度 (default)</option>
                        <option value="fast">快速档位 (fast / priority)</option>
                      </select>
                      <span className="skydive-field-hint">
                        模型与速度档位独立生效：选择 gpt-6.1-terra 不会自动开启 Fast，需在此显式切换。
                      </span>
                    </div>
                  )}

                  {modelProvider === "openai_compatible" && (modelCatalog?.presets || []).length > 0 && (
                    <div className="skydive-model-field full">
                      <span className="skydive-model-label">快捷预设</span>
                      <div className="skydive-preset-row">
                        {(modelCatalog.presets as any[]).map((preset) => (
                          <button
                            key={preset.id}
                            type="button"
                            className="skydive-preset-chip"
                            disabled={modelBusy}
                            onClick={() => {
                              setModelBaseUrl(preset.base_url || "");
                              setModelName(preset.model || "");
                              setVisionModel(preset.vision_model || "");
                              setModelMsg(null);
                            }}
                          >
                            {preset.label}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {(modelProvider === "openai_compatible" || modelProvider === "minimax") && (
                    <>
                      <div className="skydive-model-field">
                        <label className="skydive-model-label" htmlFor="skydive-base-url">
                          API Base URL
                        </label>
                        <input
                          id="skydive-base-url"
                          className="skydive-model-input"
                          value={modelBaseUrl}
                          disabled={modelBusy}
                          onChange={(e) => setModelBaseUrl(e.target.value)}
                          placeholder={
                            modelProvider === "minimax"
                              ? "https://api.minimax.cn/v1"
                              : "https://api.deepseek.com/v1"
                          }
                        />
                      </div>

                      <div className="skydive-model-field">
                        <label className="skydive-model-label" htmlFor="skydive-api-key">
                          API Key（
                          {selectedProviderMeta?.api_key_configured
                            ? selectedProviderMeta?.api_key_source === "voice_minimax_shared"
                              ? `已自动复用语音页密钥 ${selectedProviderMeta.api_key_hint}`
                              : `已安全保存 ${selectedProviderMeta.api_key_hint}`
                            : "仅存 Windows 凭据管理器，本机 Ollama 可留空"}
                          ）
                        </label>
                        <input
                          id="skydive-api-key"
                          type="password"
                          autoComplete="off"
                          className="skydive-model-input"
                          value={modelApiKey}
                          disabled={modelBusy}
                          onChange={(e) => setModelApiKey(e.target.value)}
                          placeholder={
                            selectedProviderMeta?.api_key_configured
                              ? "已配置密钥（留空则保持不变，输入新密钥可覆盖）"
                              : "sk-...（不会写入数据库或日志）"
                          }
                        />
                      </div>
                    </>
                  )}

                  {modelProvider === "openai_compatible" && (
                    <div className="skydive-model-field full">
                      <label className="skydive-model-label" htmlFor="skydive-vision-model">
                        按需视觉定位模型（可选，留空则沿用上方模型；仅在开启「按需外部视觉定位」时使用）
                      </label>
                      <input
                        id="skydive-vision-model"
                        className="skydive-model-input"
                        value={visionModel}
                        disabled={modelBusy}
                        onChange={(e) => setVisionModel(e.target.value)}
                        placeholder="例如 gpt-4o-mini / qwen-vl-max / qwen2.5vl:7b"
                      />
                    </div>
                  )}
                </div>

                {selectedProviderMeta?.description && (
                  <div className="settings-row-sub">
                    {selectedProviderMeta.description}
                    {selectedProviderMeta.status_note ? `（${selectedProviderMeta.status_note}）` : ""}
                  </div>
                )}
                {modelCatalog?.current?.vision_note && (
                  <div className="settings-row-sub">
                    视觉与流式能力：{modelCatalog.current.vision_note}
                    {modelCatalog.current.verified_service_tier
                      ? `（上次核验档位：${modelCatalog.current.verified_service_tier}）`
                      : ""}
                  </div>
                )}

                <div className="skydive-model-actions">
                  <div className="skydive-model-btns">
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={modelBusy}
                      onClick={() => void handleSaveSkydiveModel()}
                    >
                      保存接入模型
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={modelBusy}
                      onClick={() => void handleTestSkydiveModel()}
                    >
                      测试连通性
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={modelBusy}
                      onClick={() => void loadSkydiveModel(true)}
                    >
                      刷新模型列表
                    </button>
                    {(modelProvider === "openai_compatible" || modelProvider === "minimax") &&
                      selectedProviderMeta?.api_key_configured &&
                      selectedProviderMeta?.api_key_source === "skydive_credman" && (
                        <button
                          type="button"
                          className="btn"
                          disabled={modelBusy}
                          onClick={() => void handleSaveSkydiveModel({ clearKey: true })}
                        >
                          清除密钥
                        </button>
                      )}
                  </div>
                  {modelMsg && (
                    <span className={modelMsg.ok ? "skydive-test-ok" : "skydive-test-err"} role="status">
                      {modelMsg.text}
                    </span>
                  )}
                </div>
              </div>
              <div className="settings-row skydive-apps-row">
                <div style={{ flex: 1 }}>
                  <div className="settings-row-title">允许操控的应用白名单</div>
                  <div className="settings-row-sub">
                    仅白名单内且非敏感窗口允许键鼠操作；管理员权限窗口、终端/命令行、密码管理器、支付与验证码页面永久禁止操控。
                  </div>
                  <div className="skydive-apps-chips">
                    {(assistant.allowed_apps || assistant.skydive?.allowed_apps || []).map((app) => (
                      <span key={app} className="skydive-app-chip">
                        <span>{app}</span>
                        <button
                          type="button"
                          className="skydive-app-remove"
                          aria-label={`移除 ${app}`}
                          disabled={assistantBusy}
                          onClick={() => void changeAssistant("skydive_remove_app", app)}
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                </div>
                <div className="skydive-apps-add">
                  <input
                    className="skydive-model-input"
                    style={{ width: 170, height: 34 }}
                    value={newAllowedApp}
                    disabled={assistantBusy}
                    placeholder="如 msedge.exe"
                    onChange={(e) => setNewAllowedApp(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && newAllowedApp.trim()) {
                        void changeAssistant("skydive_add_app", newAllowedApp);
                      }
                    }}
                  />
                  <button
                    type="button"
                    className="btn"
                    disabled={assistantBusy || !newAllowedApp.trim()}
                    onClick={() => void changeAssistant("skydive_add_app", newAllowedApp)}
                  >
                    添加授权
                  </button>
                </div>
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">按住说话热键（冲突可改）</div>
                  <div className="settings-row-sub">默认 F8，松开即刻响应；紧急停止始终保留 Ctrl+Alt+Esc 与悬浮球停止键。</div>
                </div>
                <select
                  className="settings-select"
                  aria-label="Skydive 按住说话热键"
                  value={assistant.ptt_hotkey || "F8"}
                  disabled={assistantBusy}
                  onChange={(e) => void changeAssistant("ptt_hotkey", e.target.value)}
                >
                  <option value="F8">F8（默认）</option>
                  <option value="F9">F9</option>
                  <option value="F10">F10</option>
                  <option value="right_ctrl">右 Ctrl</option>
                  <option value="ctrl+alt">Ctrl+Alt</option>
                </select>
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">连续说话模式</div>
                  <div className="settings-row-sub">默认只在按住热键时收音。开启连续模式后，环境中的人声也可能触发操作。</div>
                </div>
                <ToggleSwitch checked={Boolean(sky?.active ? sky.continuous_voice : assistant.continuous_voice)} ariaLabel="Skydive 连续说话"
                  onChange={(v) => void changeAssistant("continuous_voice", v)} />
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">按需外部视觉定位（默认关闭）</div>
                  <div className="settings-row-sub">仅在本地控件树无法定位时按授权截取局部画面；严禁附带 EDCA 记忆或凭据。</div>
                </div>
                <ToggleSwitch checked={Boolean(assistant.external_vision)} ariaLabel="Skydive 外部视觉"
                  onChange={(v) => void changeAssistant("external_vision", v)} />
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">连续看屏（仅指示和移动）</div>
                  <div className="settings-row-sub">开启后只能指示和移动鼠标。要点击、滚动或打字，请关闭此项。</div>
                </div>
                <ToggleSwitch checked={Boolean(assistant.continuous_watch)} ariaLabel="Skydive 连续看屏"
                  onChange={(v) => void changeAssistant("continuous_watch", v)} />
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">允许 ChatGPT 通过远程 MCP 发送提示</div>
                  <div className="settings-row-sub">已连接的客户端可查询状态、发送文字提示和停止任务，不会共享屏幕或窗口内容。</div>
                </div>
                <ToggleSwitch checked={Boolean(assistant.remote_enabled)} ariaLabel="Skydive 远程 MCP"
                  onChange={(v) => void changeAssistant("remote_enabled", v)} />
              </div>
              <div className="settings-row">
                <div>
                  <div className="settings-row-title">兼容回退（旧版测试便笺原型）</div>
                  <div className="settings-row-sub">
                    {showLegacyFallback
                      ? "仅用于回退调试旧版空白便笺；切换时会关闭 Skydive 独立进程，无需迁移记忆库。"
                      : "已收纳为回退选项，日常直接使用 Skydive 即可。"}
                  </div>
                </div>
                {showLegacyFallback ? (
                  <button type="button" className="btn" disabled={assistantBusy}
                    onClick={() => void changeAssistant("legacy_open")}>
                    打开旧版测试便笺
                  </button>
                ) : (
                  <button type="button" className="btn" onClick={() => setShowLegacyFallback(true)}>
                    展开回退
                  </button>
                )}
              </div>
            </>}
            {assistantNotice && <div role="status" className="settings-row-sub">{assistantNotice}</div>}
          </section>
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
                  className="space-select settings-theme-select"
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

            <div className="settings-row">
              <div>
                <div className="settings-row-title">启动时预加载两个模型</div>
                <div className="settings-row-sub">关闭后，首次检索加载 BGE，写入时再加载 UIE。加载期间可用关键词检索。已加载的模型会保留到退出。</div>
              </div>
              <ToggleSwitch checked={Boolean(st.preload_local_models)} ariaLabel="启动时预加载两个模型"
                onChange={(v) => void patch({preload_local_models: v}, v ? "正在预加载本地模型" : "下次启动时按需加载")} />
            </div>
            <div className="settings-row">
              <span className="settings-row-sub">需要立即进行语义检索时，可以提前加载。</span>
              <button type="button" className="btn" disabled={modelsLoading || (bge?.status === "ready" && uie?.status === "ready")}
                onClick={() => void edcaApi.warmLocalModels().then(r => { setBge(r.bge); setUie(r.uie); })
                  .catch(() => setNotice("加载失败，请检查本机模型目录。"))}>{modelsLoading ? "正在加载…" : "立即加载"}</button>
            </div>
            <div className="settings-models">
              <div className="settings-model-row">
                <span>语义向量检索模型（BAAI / bge-small-zh-v1.5）</span>
                <span className={bge?.status === "ready" ? "chip chip-ok" : "chip chip-warn"}>
                  {modelStatus(bge?.status)} ·{" "}
                  {bge?.retrieval_mode === "hybrid_bge_lexical" ? "语义 + 关键词混合检索" : "关键词检索"}
                </span>
              </div>
              <div className="settings-model-row">
                <span>本地实体抽取模型（PaddleNLP UIE-nano · 仅写入期运行）</span>
                <span className={uie?.status === "ready" ? "chip chip-ok" : "chip chip-warn"}>
                  {modelStatus(uie?.status)} · 写入调用 {uie?.write_calls ?? 0} 次
                </span>
              </div>
            </div>

            <div className="settings-path-row">
              <input
                className="search-input settings-path-input"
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

            <div className="settings-row">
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
            <div className="row row-wrap">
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
              <div className="settings-notice">{notice}</div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
};
