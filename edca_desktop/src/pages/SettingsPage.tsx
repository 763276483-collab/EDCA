import React, { useEffect, useState } from "react";
import "../styles/pages-settings.css";
import {
  AudioLines,
  MessageSquareText,
  ChevronRight,
  Cpu,
  Keyboard,
  Mic,
  MousePointer2,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  GitMerge,
  MessagesSquare,
  RefreshCw,
  Sparkles,
  Type,
} from "lucide-react";
import { edcaApi, type OverlayTextStyle } from "../api/edcaClient";

import { SettingsNav, type SettingsKey } from "./SettingsNav";
import {
  acceptAssistant as setAssistant, reloadAssistant as loadAssistant,
  useSkydive, openSkydive, type SettingsTarget,
} from "../skydive/state";

const DEFAULT_WAKE_WORD = "龙龙";
type AssistantStatus = Awaited<ReturnType<typeof edcaApi.getDesktopAssistantStatus>>;
const DEFAULT_STYLES = {
  card_style: { font_size: 16, text_color: "#EFF5FC", bold: false },
  bar_style: { font_size: 18, text_color: "#EFF5FC", bold: false },
};
type StyleTarget = keyof typeof DEFAULT_STYLES;

function sameStyle(style: OverlayTextStyle | undefined, other: OverlayTextStyle) {
  return style?.font_size === other.font_size && style.text_color === other.text_color && style.bold === other.bold;
}

function screenContextLabel(state?: string): string {
  switch (state) {
    case "idle": return "待启动";
    case "tracking": return "本机跟踪";
    case "sending": return "正在看图";
    case "ready": return "已看当前画面";
    case "protected": return "已拦截";
    case "paused": return "已暂停";
    case "error": return "暂未看清";
    default: return "状态待确认";
  }
}

export type SettingsToolKey = "fusion" | "sessions" | "curate" | "recurate";

interface SettingsPageProps {
  jump?: { target: SettingsTarget } | null;
  onThemeChange: (t: string) => void;
  onOpenTool: (tool: SettingsToolKey) => void;
  fusionSuggestionCount?: number;
  totalMemoriesCount?: number;
}

const ToggleSwitch: React.FC<{
  checked: boolean;
  onChange: (checked: boolean) => void;
  ariaLabel: string;
  disabled?: boolean;
}> = ({ checked, onChange, ariaLabel, disabled }) => (
  <label className="edca-switch">
    <input
      type="checkbox"
      checked={checked}
      disabled={disabled}
      aria-label={ariaLabel}
      onChange={(e) => onChange(e.target.checked)}
    />
    <span className="edca-switch-track" />
  </label>
);

export const SettingsPage: React.FC<SettingsPageProps> = ({
  onThemeChange,
  jump,
  onOpenTool,
  fusionSuggestionCount = 0,
  totalMemoriesCount = 0,
}) => {
  const [st, setSt] = useState<any>(null);
  const [bge, setBge] = useState<any>(null);
  const [uie, setUie] = useState<any>(null);
  const [modelPath, setModelPath] = useState("");
  const [notice, setNotice] = useState("");
  const [loadError, setLoadError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [page, setPage] = useState<SettingsKey>(jump?.target || "skydive-settings");
  const scroller = React.useRef<HTMLDivElement>(null);
  const { assistant, stale: staleVision } = useSkydive();
  const skySection = page.startsWith("skydive-");

  useEffect(() => { if (jump) setPage(jump.target); }, [jump]);
  useEffect(() => {
    scroller.current?.scrollTo(0, 0);
    setNotice("");
    setAssistantNotice("");
  }, [page, jump]);

  useEffect(() => {
    edcaApi
      .getSettings()
      .then((r) => {
        setSt(r.settings);
        setBge(r.bge);
        setUie(r.uie);
        setModelPath(r.settings.bge_model_dir || "");
      })
      .catch(() => setLoadError(true));
  }, [retry]);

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

  // Status polling updates the saved value only. A draft belongs to the editor.
  const [wakeDraft, setWakeDraft] = useState<string | null>(null);
  const [wakeFeedback, setWakeFeedback] = useState<{ ok: boolean; text: string } | null>(null);
  const [assistantNotice, setAssistantNotice] = useState("");
  const [assistantBusy, setAssistantBusy] = useState(false);
  const [styleTarget, setStyleTarget] = useState<StyleTarget>("card_style");
  const [styleNotice, setStyleNotice] = useState("");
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

  const [catalogLoading, setCatalogLoading] = useState(false);
  const [catalogError, setCatalogError] = useState(false);
  const catalogRequest = React.useRef(false);
  const loadSkydiveModel = async (refresh = false) => {
    if (catalogRequest.current || modelBusy) return;
    catalogRequest.current = true;
    setCatalogLoading(true);
    setCatalogError(false);
    try {
      const cat = await edcaApi.skydiveGetModel(refresh);
      setModelCatalog(cat);
      // Refreshing an already visible catalog must not overwrite unsaved fields.
      if (!modelCatalog && cat?.current) {
        const cur = cat.current;
        setModelProvider(cur.provider || "local_rules");
        setModelName(cur.model || "");
        setModelEffort(cur.effort || "");
        setModelServiceTier(cur.service_tier || "");
        setModelBaseUrl(cur.base_url || "");
        setVisionModel(cur.vision_model || "");
      }
    } catch {
      setCatalogError(true);
    } finally {
      setCatalogLoading(false);
      catalogRequest.current = false;
    }
  };
  useEffect(() => {
    // Agent probes can spawn a CLI. Never run them just to show Settings.
    if (page === "skydive-model-config" && !modelCatalog) void loadSkydiveModel();
  }, [page]);

  useEffect(() => {
    if (skySection) void loadAssistant(false);
  }, [skySection]);

  const sky = assistant?.skydive;
  const textStyle = assistant?.[styleTarget] ?? DEFAULT_STYLES[styleTarget];
  const saveTextStyle = async (next: OverlayTextStyle) => {
    if (assistantBusy || sameStyle(textStyle, next)) return;
    setAssistantBusy(true);
    setStyleNotice("");
    try {
      const result = await edcaApi.patchDesktopAssistantConfig({ ["desktop_assistant_" + styleTarget]: next });
      const saved: AssistantStatus | undefined = result?.status;
      if (!result?.ok || !saved || !sameStyle(saved[styleTarget], next)) {
        setStyleNotice("后台未确认文字设置，请检查当前状态后重试。");
        await loadAssistant();
        return;
      }
      setAssistant(saved);
      if (result.style_applied === false) setStyleNotice("设置已保存，当前悬浮界面未能刷新，下次开启时生效。");
    } catch {
      setStyleNotice("无法确认是否已保存，请检查本机后台。");
      await loadAssistant();
    } finally {
      setAssistantBusy(false);
    }
  };
  const savedWakeWord = assistant?.wake_word ?? sky?.wake_word ?? DEFAULT_WAKE_WORD;
  const wakeWord = wakeDraft ?? savedWakeWord;
  const wakeChanged = wakeWord.trim() !== savedWakeWord;
  const saveWakeWord = async (word: string) => {
    if (assistantBusy) return;
    const value = word.trim();
    if (value === savedWakeWord) {
      setWakeDraft(null);
      setWakeFeedback(null);
      return;
    }
    if (!/^[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9]{2,12}$/.test(value)) {
      setWakeFeedback({ ok: false, text: "请输入 2 到 12 个汉字、英文字母或数字，不含空格和标点。" });
      return;
    }
    setAssistantBusy(true);
    setWakeFeedback(null);
    try {
      const result = await edcaApi.patchDesktopAssistantConfig({ desktop_assistant_wake_word: value });
      if (!result?.ok || result?.status?.wake_word !== value) {
        setWakeFeedback({ ok: false, text: "后台未确认新口令，请检查是否已更新 EDCA。" });
        return;
      }
      setAssistant(result.status);
      setWakeDraft(null);
      setWakeFeedback({ ok: true, text: "唤醒词已保存" });
    } catch (err) {
      const reserved = err instanceof Error && err.message === "invalid_wake_word";
      setWakeFeedback({ ok: false, text: reserved
        ? "请换个唤醒词，停止、取消、确认等口令已保留。"
        : "保存失败，请检查本机后台后重试。" });
    } finally {
      setAssistantBusy(false);
    }
  };
  const voice = sky?.voice;
  const micIssue = voice?.mic_error || voice?.asr?.error;
  const temporaryMode = sky?.active && (sky.session_mode === "text" || sky.session_mode === "ptt");
  const startHandsFree = assistant?.continuous_voice === true;
  const continuous = sky?.active ? sky.continuous_voice === true : startHandsFree;
  const temporaryVoice = sky?.active && !temporaryMode && sky.mic_enabled && continuous !== startHandsFree;
  const hotkey = ({ right_ctrl: "右 Ctrl", "ctrl+alt": "Ctrl+Alt" } as Record<string, string>)[assistant?.ptt_hotkey ?? ""] || assistant?.ptt_hotkey || "F8";
  const listening = Boolean(sky?.active && voice?.stream_active && !micIssue);
  const statusLabel = !sky?.active ? "未开启" : micIssue || !sky.mic_enabled ? "仅文字" :
    sky.wake_pending ? "已唤醒，请说" : voice?.decoding ? "正在识别" :
    listening && sky.followup_remaining ? (sky.followup_chat ? "可接着问" : "可接着说") + " · 还可 " + sky.followup_remaining + " 轮" :
    listening ? "正在收音" :
    continuous ? "收音暂停" : sky.hotkey_conflict ? "热键冲突" : "等待按键";
  const apps = assistant?.allowed_apps || sky?.allowed_apps || [];
  const foregroundControl = (assistant?.foreground_control ?? sky?.foreground_control) === true;
  const movementOnly = (sky?.active ? sky.continuous_watch ?? assistant?.continuous_watch : assistant?.continuous_watch) === true;
  const controlScope = movementOnly ? "仅指示与移动" : foregroundControl ? "前台鼠标控制" : "键鼠仅限名单";
  const codexVision = (assistant?.model?.provider ?? sky?.model?.provider) === "codex";
  const externalVision = assistant?.external_vision === true;
  const screenOnRequest = externalVision && (assistant?.screen_on_request ?? sky?.screen_on_request) === true;
  const screenContext = (assistant?.screen_context ?? sky?.screen_context) === true;
  const resumeHint = screenContext && codexVision && continuous && !micIssue
    ? "说「" + savedWakeWord + "，继续」或发出新的明确口令即可恢复看屏。"
    : "发出新的明确口令即可继续。";
  const yieldedPreload = sky?.active && sky.screen_context_state === "error" &&
    sky.screen_context_stats?.reason === "prefetch_interrupted";
  const contextLabel = staleVision ? "状态待确认" : temporaryMode ? "本次关闭" : sky?.active && sky.manual_screen_pause ? "手动暂停" : !screenOnRequest || !codexVision ? "已暂停" :
    !sky?.active ? "待启动" : yieldedPreload ? "本机跟踪" : screenContextLabel(sky.screen_context_state);
  const visionScope = screenContext ? "自动看屏 · " + contextLabel :
    !externalVision ? "外部视觉已关" : screenOnRequest ? "提问时截整屏" : "仅授权窗口";
  const movementOnlyDiagnosis = sky?.last_diagnosis?.resolution?.id === "disable_continuous_watch";
  const modelsLoading = bge?.status === "loading" || uie?.status === "loading";
  const modelStatus = (s?: string) => s === "ready" ? "已就绪" : s === "loading" ? "加载中" :
    s === "unloaded" ? "按需加载" : "不可用";
  useEffect(() => {
    if (page !== "models" || !modelsLoading) return;
    let closed = false;
    let timer = 0;
    const poll = async () => {
      if (!document.hidden) {
        try {
          const fresh = await edcaApi.getSettings();
          if (!closed) { setBge(fresh.bge); setUie(fresh.uie); }
        } catch { /* retry when visible */ }
      }
      if (!closed) timer = window.setTimeout(poll, 1800);
    };
    timer = window.setTimeout(poll, 1000);
    return () => { closed = true; window.clearTimeout(timer); };
  }, [modelsLoading, page]);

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
      | "reset_overlay_positions"
      | "skydive_add_app"
      | "skydive_remove_app"
      | "legacy_open"
      | "remote_enabled"
      | "ptt_hotkey"
      | "continuous_voice"
      | "followup"
      | "external_vision"
      | "screen_on_request"
      | "screen_context"
      | "foreground_control"
      | "continuous_watch",
    value: unknown = true
  ) => {
    if (assistantBusy) return;
    if (action === "foreground_control" && value === true && movementOnly) {
      setAssistantNotice("请先关闭「仅指示与移动（试验）」，再开启前台鼠标控制。");
      return;
    }
    if (action === "screen_on_request" && value === true) {
      if (!externalVision || !window.confirm(
        "开启「问时截一张屏幕」？\n\n每次你明确询问屏幕内容时，Skydive 会将前台窗口所在显示器的一张完整截图发送给当前外部视觉模型。画面可能包含其他窗口和通知。\n\n无需逐个授权应用。此开关不会开启自动看屏或授予键鼠操控权限。"
      )) return;
    }
    if (action === "screen_context" && value === true) {
      if (!screenOnRequest || !codexVision || !window.confirm(
        "开启「自动看屏」？\n\n在当前和后续 Skydive 会话中，画面短暂稳定后就会向 Codex 发送首张整屏截图。切换应用或页面后，画面有变化就会自动发图，无需提问。\n\n截图包含前台窗口所在的整块屏幕，可能泄露其他窗口、通知等私人内容。系统会限制发送频率，仍会额外消耗模型额度。\n\n看屏时，只有明确指向某处才会读取鼠标位置。关闭自动看屏或 Skydive 即停止自动发送。"
      )) return;
    }
    setAssistantBusy(true);
    setAssistantNotice("");
    try {
      if (action === "skydive_toggle") {
        const nextOn = Boolean(value);
        const r = await edcaApi.skydiveToggle(nextOn);
        await loadAssistant();
        setAssistantNotice(
          !nextOn
            ? "已关闭 Skydive 并释放热键、麦克风与屏幕悬浮球。"
            : r?.reused
            ? "已保留当前会话的收音和看屏方式。"
            : r?.status?.mic_enabled === false
            ? "Skydive 已开启，当前只能使用悬浮输入条。请检查语音模型和麦克风。"
            : r?.hotkey_conflict
            ? "Skydive 已开启，但当前按键热键有冲突，请在下方切换热键。"
            : r?.status?.continuous_voice
            ? "Skydive 已开启连续说话。按 Ctrl+Alt+Esc 中断操作。"
            : "Skydive 已开启。点击小球或下方按钮可打开悬浮输入条，按住热键说话，Ctrl+Alt+Esc 随时中断。"
        );
      } else if (action === "reset_overlay_positions") {
        const result = await edcaApi.patchDesktopAssistantConfig({
          desktop_assistant_ball_position: null, desktop_assistant_card_position: null,
        });
        setAssistant(result.status);
        setAssistantNotice("悬浮球已恢复默认位置。下一张回复卡会自动选择位置。");
      } else if (action === "skydive_input_bar") {
        if (value && !sky?.active) await edcaApi.skydiveQuickStart("text");
        else await edcaApi.skydiveInputBar({ visible: Boolean(value), focus: Boolean(value), require_active: true });
        await loadAssistant();
        setAssistantNotice(
          Boolean(value)
            ? "已打开悬浮输入条。Enter 发送，Shift+Enter 换行，Esc 收起。"
            : "已收起悬浮输入条。"
        );
      } else if (action === "skydive_preview") {
        await edcaApi.skydivePreviewEffect("", true);
        await loadAssistant();
        setAssistantNotice("已展示回复卡片，本次预览不会操作键鼠。");
      } else if (action === "skydive_stop") {
        await edcaApi.skydiveStop("settings_stop", false);
        await loadAssistant();
        setAssistantNotice("已停止本次操作。" + resumeHint);
      } else if (action === "skydive_add_app") {
        const clean = String(value || "").trim().toLowerCase();
        if (!clean) {
          setAssistantNotice("请输入应用进程名（例如 msedge.exe 或 notepad.exe）。");
        } else {
          const r = await edcaApi.skydiveAuthorizeApp(clean);
          if (r?.ok) {
            setNewAllowedApp("");
            await loadAssistant();
            setAssistantNotice(`已将 ${clean} 加入应用白名单，可在其中输入文字和使用快捷键。`);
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
        setAssistantNotice(`已从应用白名单移除 ${targetApp}。` + (foregroundControl ? "普通前台窗口仍可使用鼠标控制。" : ""));
      } else if (action === "screen_context" || action === "screen_on_request" || action === "external_vision") {
        // Disabling or re-enabling a prerequisite always clears downstream
        // permissions. Automatic sharing cannot turn on without confirmation.
        const setExternal = action === "external_vision";
        const setContext = action === "screen_context";
        const enableScreen = setContext ? screenOnRequest : action === "screen_on_request" && value === true;
        const enableContext = setContext && value === true;
        const result = await edcaApi.patchDesktopAssistantConfig({
          ...(setExternal && { desktop_assistant_external_vision: value }),
          ...(!setContext && { desktop_assistant_screen_on_request: enableScreen }),
          desktop_assistant_screen_context: enableContext,
        });
        // Ignore any pending poll that still reflects the old permission.
        const saved: AssistantStatus | undefined = result?.status;
        const savedScreen = saved?.screen_on_request ?? saved?.skydive?.screen_on_request;
        const savedContext = saved?.screen_context ?? saved?.skydive?.screen_context;
        if (!result?.ok || !saved || saved.external_vision !== (setExternal ? value : externalVision)
            || (setExternal ? savedScreen === true : savedScreen !== enableScreen)
            || (setContext ? savedContext !== enableContext : savedContext === true)) {
          setAssistantNotice("后台未确认看屏范围，请检查本机服务并重试。");
          await loadAssistant();
          return;
        }
        setAssistant(saved);
        setAssistantNotice(enableContext
          ? (saved.skydive?.active && saved.skydive.screen_context ? "自动看屏已开启。切换应用或页面可能自动发送整屏截图。" : "设置已保存。下次按默认设置启动时会自动发图。")
          : !saved.external_vision
          ? "外部视觉和自动看屏已关闭，不会向视觉模型发送截图。"
          : setContext && enableScreen
          ? "自动看屏已关闭。只有明确询问屏幕内容时才发送截图。"
          : enableScreen
          ? "问时截屏已开启。每次明确询问屏幕时仅发送一张整屏截图。"
          : "自动看屏已关闭。外部视觉仅限已授权窗口。");
      } else if (action === "legacy_open") {
        await edcaApi.patchDesktopAssistantConfig({
          desktop_assistant_enabled: true,
          desktop_assistant_engine: "legacy_note",
        });
        await edcaApi.showDesktopAssistant();
        await loadAssistant();
        setAssistantNotice("已回退并打开旧版测试便笺悬浮窗（Skydive 独立进程已关闭）。");
      } else {
        const result = await edcaApi.patchDesktopAssistantConfig({ ["desktop_assistant_" + action]: value });
        const saved: AssistantStatus | undefined = result?.status;
        if (!result?.ok || !saved || (action === "foreground_control" && (
          (saved.foreground_control ?? saved.skydive?.foreground_control) !== value ||
          (saved.skydive?.active && saved.skydive.foreground_control !== value)
        )) || (action === "continuous_voice" && saved.continuous_voice !== value)) {
          setAssistantNotice("后台未确认设置，请检查当前状态后重试。");
          await loadAssistant();
          return;
        }
        setAssistant(saved);
        if (action === "foreground_control") {
          setAssistantNotice(value ? "已开启前台鼠标控制。文字输入和快捷键仍需应用授权。" : "已关闭前台鼠标控制，键鼠操作仅限已授权应用。");
        } else if (action === "continuous_voice") {
          const mode = value ? "免按键" : "按住 " + hotkey;
          setAssistantNotice(temporaryMode ? "已更新默认收音方式，本次临时启动保持不变。" :
            saved.skydive?.active && (saved.skydive.continuous_voice !== value || !saved.skydive.mic_enabled)
            ? "已保存启动模式「" + mode + "」，本次收音未生效。请检查麦克风和语音模型。"
            : "已保存启动模式「" + mode + "」。");
        } else if (saved.skydive?.active && ["ptt_hotkey", "continuous_watch"].includes(action)) {
          setAssistantNotice("设置已更新。");
        }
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
        {loadError ? <div role="alert">无法读取本机设置。 <button className="btn" onClick={() => {
          setLoadError(false); setRetry(n => n + 1);
        }}>重试</button></div> : "正在读取本机设置…"}
      </div>
    );
  }

  return (
    <div className="edca-main settings-page">
      <div className="settings-layout">
        <SettingsNav page={page} select={setPage}/>
        <div className="timeline-scroll" ref={scroller}>
        <div className="settings-wrap">
          {notice && <div className="settings-notice" role="status">{notice}</div>}
          {skySection && <section id="skydive-settings" className="settings-section-card">
            <div className="sky-head">
              <div className="sky-brand">
                <span className="sky-mark"><AudioLines size={22} aria-hidden="true" /></span>
                <h3 className="settings-section-title">Skydive</h3>
                {assistant && <span role="status" className={listening ? "sky-live on" : "sky-live"}>{statusLabel}</span>}
              </div>
              {assistant && <div className="sky-settings-actions">
                <button className="btn" onClick={() => openSkydive("practice")}><MessageSquareText size={15}/>口令练习</button>
                <button className="btn" onClick={() => openSkydive("control")}>控制面板</button>
                {sky?.active && <button type="button" className="btn sky-stop" disabled={assistantBusy}
                  title="Ctrl+Alt+Esc 停止本次操作，麦克风模式保持不变"
                  onClick={() => void changeAssistant("skydive_stop")}>
                  <Square size={11} fill="currentColor" aria-hidden="true" /> 停止操作
                </button>}
                <ToggleSwitch checked={Boolean(sky?.active)} ariaLabel="Skydive" disabled={assistantBusy || (staleVision && !sky?.active)}
                  onChange={(v) => void changeAssistant("skydive_toggle", v)} />
              </div>}
            </div>
            {assistantNotice && <div role="status" className="sky-settings-notice">{assistantNotice}</div>}
            {staleVision && <div className="sky-settings-notice" role="alert">无法确认当前状态，请检查本机后台。
              <button type="button" className="btn" onClick={() => void loadAssistant()}>重试</button></div>}
            {!assistant && !staleVision && <div className="sky-help">正在读取助手状态…</div>}
            {assistant && <>
              {temporaryMode && <div className="sky-settings-notice" role="status">
                本次临时启动 · {!sky?.mic_enabled ? "只用键盘" : continuous ? "免按键收音" : "按住 " + hotkey + " 说话"}，自动看屏关闭。更改默认收音和自动看屏选项会在下次常规启动时生效。
              </div>}
              {page === "skydive-settings" && <>
              {screenContext && !temporaryMode && <div className="sky-tools">
                <span className="sky-help" role="status">
                  <strong>自动看屏 · {contextLabel}</strong>{" "}
                  {!codexVision ? "自动看屏仅支持 Codex，请在模型设置中切换后重新开启 Skydive。"
                    : !screenOnRequest ? "看屏权限不完整，自动发送已暂停。"
                    : staleVision ? "无法确认是否仍在发图，请检查本机后台。"
                    : sky?.active && sky.manual_screen_pause ? "可在控制面板恢复。明确询问画面时仍可能发送整屏截图。"
                    : sky?.active && sky.screen_context_state === "paused" ? (sky.stopped_reason ? resumeHint : "请检查隐私模式和暂停设置。")
                    : sky?.active && sky.screen_context_state === "protected" ? "当前画面受保护，请切换到普通应用。"
                    : yieldedPreload ? "已优先处理你的指令。切换页面后会继续自动看屏。"
                    : sky?.active ? "画面变化后可能自动发送整屏截图。"
                    : "开启 Skydive 后会自动发送整屏截图。"}
                </span>
                <button type="button" className="btn" disabled={assistantBusy}
                  onClick={() => void changeAssistant("screen_context", false)}>关闭自动看屏</button>
              </div>}
              {micIssue && <div className="sky-settings-notice" role="alert">请检查输入设备和麦克风权限。仍可使用悬浮输入条。</div>}
              {sky?.hotkey_conflict && <div className="sky-settings-notice" role="alert">热键已被占用，请在「热键与设备」中更换。</div>}
              {(movementOnly || assistant.skydive?.last_diagnosis) && (
                <div className="skydive-diag-banner" role="alert">
                  <div>
                    <div className="skydive-diag-title">
                      {movementOnlyDiagnosis || !sky?.last_diagnosis?.user_message
                        ? "已启用「仅指示与移动（试验）」，点击、输入和滚动已被拦截。"
                        : sky.last_diagnosis.user_message}
                    </div>
                    <div className="skydive-diag-detail">
                      {assistant.skydive?.last_diagnosis?.error_code
                        ? `状态码：${assistant.skydive.last_diagnosis.error_code}`
                        : "此开关只限制键鼠操作，不控制自动看屏。需要点击、输入或滚动时请关闭此项。"}
                    </div>
                  </div>
                  <div className="skydive-diag-actions">
                    {(movementOnly || movementOnlyDiagnosis) && (
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={assistantBusy}
                        onClick={() => void changeAssistant("continuous_watch", false)}
                      >
                        关闭仅指示与移动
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
                        加入白名单 · {assistant.skydive.last_diagnosis.resolution.app_name}
                      </button>
                    )}
                  </div>
                </div>
              )}

              <div className="sky-settings-main">
                <div className="sky-mode">
                  <div className="settings-row-title">启动时收音模式</div>
                  <div className="sky-segment" role="group" aria-label="启动时收音模式">
                    <button type="button" aria-pressed={startHandsFree} disabled={assistantBusy}
                      onClick={() => (!startHandsFree || temporaryVoice) && void changeAssistant("continuous_voice", true)}>
                      <Mic size={15} aria-hidden="true" /> 免按键
                    </button>
                    <button type="button" aria-pressed={!startHandsFree} disabled={assistantBusy}
                      onClick={() => (startHandsFree || temporaryVoice) && void changeAssistant("continuous_voice", false)}>
                      <Keyboard size={16} aria-hidden="true" /> 按住 {hotkey}
                    </button>
                  </div>
                  {temporaryVoice && <p className="sky-help" role="status">
                    本次临时切换为「{continuous ? "免按键" : "按住 " + hotkey}」。点击上方选项可立即切换并保存。
                  </p>}
                  <div className="sky-examples">
                    {continuous ? <>
                      <div><MousePointer2 size={15} aria-hidden="true" /><span>直接说</span><strong>{movementOnly ? "鼠标移到搜索框" : "点击搜索 · 向下滚一页"}</strong></div>
                      <div><Sparkles size={15} aria-hidden="true" /><span>先唤醒</span><strong>{savedWakeWord}，总结当前页面</strong></div>
                    </> : <>
                      <div><Mic size={15} aria-hidden="true" /><span>按住说</span><strong>{movementOnly ? "鼠标移到搜索框" : "向下滚一页"}</strong></div>
                      <div><Sparkles size={15} aria-hidden="true" /><span>提问</span><strong>总结当前页面</strong></div>
                    </>}
                  </div>
                  <p className="sky-help">{continuous ? "明确的鼠标口令无需唤醒。周围人声也可能触发操作。" : "只在按住热键时收音。松开后处理，无需说唤醒词。"}</p>
                  <p className="sky-help">悬浮麦克风按钮只改变本次收音。</p>
                </div>
                <div id="skydive-wake-word">
                  <label className="settings-row-title" htmlFor="skydive-wake-word-input">免按键唤醒词</label>
                  <p className="sky-help" id="skydive-wake-help">提问或复杂操作先说「{savedWakeWord}」。没听清时，试试「嘿，{savedWakeWord}」，等提示后在 6 秒内说完下一句。</p>
                  <div className="sky-wake-edit">
                    <input
                      id="skydive-wake-word-input"
                      className="skydive-model-input"
                      placeholder="输入唤醒词"
                      aria-describedby="skydive-wake-help skydive-wake-format"
                      autoComplete="off"
                      spellCheck={false}
                      value={wakeWord}
                      disabled={assistantBusy}
                      onChange={(e) => { setWakeDraft(e.target.value); setWakeFeedback(null); }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && !e.nativeEvent.isComposing && wakeChanged) {
                          e.preventDefault();
                          void saveWakeWord(wakeWord);
                        }
                      }}
                    />
                    <button type="button" className="btn btn-primary" disabled={assistantBusy || !wakeChanged}
                      onClick={() => void saveWakeWord(wakeWord)}>保存唤醒词</button>
                    <button type="button" className="btn"
                      disabled={assistantBusy || (savedWakeWord === DEFAULT_WAKE_WORD && !wakeChanged)}
                      onClick={() => void saveWakeWord(DEFAULT_WAKE_WORD)}>恢复默认</button>
                    {wakeFeedback && <span role="status" className={wakeFeedback.ok ? "skydive-test-ok" : "skydive-test-err"}>
                      {wakeFeedback.text}
                    </span>}
                  </div>
                  <div className="settings-row-sub" id="skydive-wake-format">
                    2–12 个汉字、字母或数字，推荐使用中文。
                  </div>
                </div>
              </div>
              <div className="sky-followup" id="skydive-foreground-control">
                <div>
                  <div className="settings-row-title">前台鼠标控制</div>
                  <p className="sky-help">直接说「切到 Gemini」「点右上角的登录」或「往下滚一点」。支持切换常用窗口，普通前台应用无需逐个授权。文字输入和快捷键仍需白名单，敏感操作会拦截。</p>
                  {movementOnly
                    ? <p className="sky-help" role="status">点击和滚动已被限制。请先关闭「仅指示与移动（试验）」。</p>
                    : <p className="sky-help">先在本机查找控件、识别文字。自动看屏开启时可借助视觉模型定位。出现多个候选时说「选 2」。</p>}
                </div>
                <ToggleSwitch checked={foregroundControl} ariaLabel="前台鼠标控制"
                  disabled={assistantBusy || (movementOnly && !foregroundControl)}
                  onChange={(v) => void changeAssistant("foreground_control", v)} />
              </div>
              <div className="sky-followup">
                <div>
                  <div className="settings-row-title">连续对话</div>
                  <p className="sky-help">免按键时最多再接 4 轮，每轮等 20 秒。打开 B 站后说「然后搜猫咪」，提问后说「举个例子」。</p>
                  <p className="sky-help">说「结束对话」清空上下文。新的读屏请求或复杂操作仍需先叫「{savedWakeWord}」。</p>
                </div>
                <ToggleSwitch ariaLabel="Skydive 连续对话" disabled={assistantBusy}
                  checked={assistant.followup ?? true} onChange={(v) => void changeAssistant("followup", v)} />
              </div>
              {sky?.active && sky.voice_filter && <div className="sky-session" aria-label="本次会话的语音统计">
                <span>本次语音</span>
                <span>已忽略 <b>{sky.voice_filter.ignored}</b></span>
                <span>本机处理 <b>{sky.voice_filter.local}</b></span>
                <span>模型请求 <b>{sky.voice_filter.model_requests}</b></span>
              </div>}
              <div className="sky-tools">
                <div className="sky-settings-actions">
                  <button type="button" className="btn" disabled={assistantBusy || staleVision}
                    onClick={() => void changeAssistant("skydive_input_bar", !sky?.active || !sky.bar_visible)}><Keyboard size={15} aria-hidden="true" /> {sky?.active ? sky.bar_visible ? "收起输入条" : "打开输入条" : "静音打开输入条"}</button>
                  {sky?.active && <button type="button" className="btn" disabled={assistantBusy || sky?.busy || staleVision}
                    onClick={() => void changeAssistant("skydive_preview")}>预览回复卡片</button>}
                </div>
                <span className="sky-help"><kbd>Ctrl+Alt+Esc</kbd> 停止操作 · 关闭总开关可释放麦克风{screenContext && "并停止自动看屏"}</span>
              </div>
              </>}
              {page !== "skydive-settings" && <div className="sky-options">
                {page === "skydive-appearance" && <section id="skydive-appearance">
                  <div className="sky-option-title">
                    <Type size={16} /><span>悬浮文字与位置</span>
                    <small>回答框 {assistant.card_style?.font_size ?? DEFAULT_STYLES.card_style.font_size} px · 输入条 {assistant.bar_style?.font_size ?? DEFAULT_STYLES.bar_style.font_size} px</small>
                    
                  </div>
                  <div className="sky-tools sky-style-tools">
                    <div className="sky-segment" role="group" aria-label="文字设置范围">
                      {(["card_style", "bar_style"] as const).map((target) => (
                        <button type="button" key={target} disabled={assistantBusy}
                          aria-pressed={styleTarget === target} onClick={() => { setStyleTarget(target); setStyleNotice(""); }}>
                          {target === "card_style" ? "回答框与批注" : "悬浮输入条"}
                        </button>
                      ))}
                    </div>
                    <div className="sky-settings-actions">
                      <div className="sky-style-size" role="group" aria-label="字号">
                        <button type="button" aria-label="减小字号" disabled={assistantBusy || textStyle.font_size <= 12}
                          onClick={() => void saveTextStyle({ ...textStyle, font_size: textStyle.font_size - 1 })}>−</button>
                        <select aria-label="选择字号" disabled={assistantBusy} value={textStyle.font_size}
                          onChange={(e) => void saveTextStyle({ ...textStyle, font_size: Number(e.target.value) })}>
                          {Array.from({ length: 25 }, (_, i) => <option key={i} value={12 + i}>{12 + i} px</option>)}
                        </select>
                        <button type="button" aria-label="增大字号" disabled={assistantBusy || textStyle.font_size >= 36}
                          onClick={() => void saveTextStyle({ ...textStyle, font_size: textStyle.font_size + 1 })}>+</button>
                      </div>
                      <label className="sky-style-color" title={"文字颜色 " + textStyle.text_color}>
                        <input type="color" aria-label="文字颜色" disabled={assistantBusy}
                          key={styleTarget + textStyle.text_color} defaultValue={textStyle.text_color}
                          ref={(input) => {
                            // Commit the native picker once, not every intermediate color while dragging.
                            if (input) input.onchange = () => {
                              const color = input.value.toUpperCase();
                              input.value = textStyle.text_color;
                              void saveTextStyle({ ...textStyle, text_color: color });
                            };
                          }} />
                        颜色
                      </label>
                      <button type="button" className="btn sky-style-bold" disabled={assistantBusy} aria-pressed={textStyle.bold}
                        onClick={() => void saveTextStyle({ ...textStyle, bold: !textStyle.bold })}>加粗</button>
                      <button type="button" className="btn" disabled={assistantBusy || sameStyle(textStyle, DEFAULT_STYLES[styleTarget])}
                        onClick={() => void saveTextStyle(DEFAULT_STYLES[styleTarget])}>恢复默认</button>
                    </div>
                  </div>
                  <div className="sky-style-sample" style={{ fontSize: textStyle.font_size, color: textStyle.text_color,
                    fontWeight: textStyle.bold ? 700 : 400 }}>
                    {styleTarget === "card_style" ? "龙龙的回答和屏幕批注" : "在这里输入问题"}
                  </div>
                  {styleNotice && <p className="sky-settings-notice" role="status">{styleNotice}</p>}
                  <p className="sky-help">设置会自动保存。试着说{styleTarget === "card_style"
                    ? "「把字调大」「把字改成黄色」或「把回答框移到右下角」。"
                    : "「把悬浮输入条字号调到二十二」。"}</p>
                  <div className="settings-row">
                    <div>
                      <div className="settings-row-title">悬浮界面位置</div>
                      <div className="settings-row-sub">拖动悬浮球或回答框标题栏即可移位，松手后会记住位置。</div>
                    </div>
                    <button type="button" className="btn" disabled={assistantBusy || sky?.busy || (!assistant.ball_position && !assistant.card_position)}
                      onClick={() => void changeAssistant("reset_overlay_positions")}>恢复自动摆放</button>
                  </div>
                </section>}
                {page === "skydive-model-config" && <section id="skydive-model-config">
                  <div className="sky-option-title"><Cpu size={16} /><span>模型设置</span><small>{assistant.model?.display_label || "待确认"}</small></div>
                  {catalogError && <div className="sky-settings-notice" role="alert">
                    未能读取模型列表。 <button className="btn" disabled={catalogLoading} onClick={() => void loadSkydiveModel(true)}>重试</button></div>}
                  {catalogLoading && <p className="sky-help" role="status">正在检查本机模型…</p>}
                  {modelCatalog && <div className="skydive-model-panel">
                    <div className="skydive-model-head">
                      <div>
                        <div className="settings-row-title">接入模型配置</div>
                        <div className="settings-row-sub">
                          本地口令不消耗模型额度。API 密钥仅保存在本机 Windows 凭据管理器。
                        </div>
                      </div>
                      <div className="skydive-model-badges">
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
                          disabled={modelBusy || catalogLoading}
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
                              disabled={modelBusy || catalogLoading}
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
                              disabled={modelBusy || catalogLoading}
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
                              disabled={modelBusy || catalogLoading}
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
                            disabled={modelBusy || catalogLoading}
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
                                disabled={modelBusy || catalogLoading}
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
                              disabled={modelBusy || catalogLoading}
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
                              disabled={modelBusy || catalogLoading}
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
                            disabled={modelBusy || catalogLoading}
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
                          disabled={modelBusy || catalogLoading}
                          onClick={() => void handleSaveSkydiveModel()}
                        >
                          保存接入模型
                        </button>
                        <button
                          type="button"
                          className="btn"
                          disabled={modelBusy || catalogLoading}
                          onClick={() => void handleTestSkydiveModel()}
                        >
                          测试连通性
                        </button>
                        <button
                          type="button"
                          className="btn"
                          disabled={modelBusy || catalogLoading}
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
                              disabled={modelBusy || catalogLoading}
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
                  </div>}
                </section>}
                {page === "skydive-permissions" && <section id="skydive-permissions">
                  <div className="sky-option-title"><ShieldCheck size={16} /><span>应用与权限</span><small>{controlScope} · {visionScope}</small></div>
                  <div className="settings-row">
                    <div>
                      <div className="settings-row-title">按需外部视觉定位</div>
                      <div className="settings-row-sub">开启后，当前视觉模型可接收截图。试说「{savedWakeWord}，请圈出论文中的公式二并解释」。独立指针只作标注，说「清除标注」即可收起。</div>
                    </div>
                    <ToggleSwitch checked={externalVision} ariaLabel="Skydive 外部视觉" disabled={assistantBusy}
                      onChange={(v) => void changeAssistant("external_vision", v)} />
                  </div>
                  <div className="settings-row" id="skydive-screen-on-request">
                    <div>
                      <div className="settings-row-title">问时截一张屏幕</div>
                      <div className="settings-row-sub">
                        明确询问当前内容时，将前台窗口所在显示器的一张完整截图发送给当前外部视觉模型，可能包含其他窗口和通知。
                        无需逐个授权应用，不授予键鼠操控权限。
                      </div>
                      <div className="settings-row-sub" role="status">
                        {!externalVision ? "请先开启外部视觉。当前不会发送截图。"
                          : screenOnRequest ? "关闭此项也会停用自动看屏，仅查看下方已授权窗口。"
                          : "当前仅查看下方已授权窗口。"}
                      </div>
                    </div>
                    <ToggleSwitch checked={screenOnRequest} ariaLabel="问时截一张屏幕" disabled={assistantBusy || !externalVision}
                      onChange={(v) => void changeAssistant("screen_on_request", v)} />
                  </div>
                  <div className="settings-row" id="skydive-screen-context">
                    <div>
                      <div className="settings-row-title">自动看屏{screenContext && " · " + contextLabel}</div>
                      <div className="settings-row-sub">
                        仅在 Skydive 会话期间工作。画面短暂稳定后，自动向 Codex 发送首张整屏截图。
                        切换应用或页面后，画面有变化就会自动发图。系统会限制频率，但仍可能发送私人内容并额外消耗模型额度。
                      </div>
                      <div className="settings-row-sub">
                        本机跟踪前台窗口和画面变化，不记录按键。可直接问「{savedWakeWord}，这是什么意思？」
                        看屏时，只有明确指向某处才会读取鼠标位置。关闭此项或 Skydive 即停止自动发送。
                      </div>
                      {!codexVision && <div className="settings-row-sub">自动看屏仅支持 Codex，请先在模型设置中选择并保存 Codex。</div>}
                      {!screenOnRequest && <div className="settings-row-sub">
                        {externalVision ? "请先开启「问时截一张屏幕」。" : "请先开启「按需外部视觉定位」和「问时截一张屏幕」。"}
                      </div>}
                    </div>
                    <ToggleSwitch checked={screenContext} ariaLabel="自动看屏"
                      disabled={assistantBusy || ((!screenOnRequest || !codexVision) && !screenContext)}
                      onChange={(v) => void changeAssistant("screen_context", v)} />
                  </div>
                  <div className="settings-row skydive-apps-row">
                    <div style={{ flex: 1 }}>
                      <div className="settings-row-title">应用白名单 · {apps.length} 个</div>
                      <div className="settings-row-sub">
                        {foregroundControl ? "文字输入和快捷键仅限名单内应用。移除应用不会关闭前台鼠标控制。" : "键鼠操作仅限名单内应用。"}
                        限定窗口模式也只查看名单内的应用。管理员窗口、终端和密码管理器禁止操控。
                      </div>
                      <div className="skydive-apps-chips">
                        {apps.map((app) => (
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
                        加入白名单
                      </button>
                    </div>
                  </div>
                  <div className="settings-row">
                    <div>
                      <div className="settings-row-title">仅指示与移动（试验）</div>
                      <div className="settings-row-sub">本机定期读取前台控件，禁止点击、滚动和输入，即使开启前台鼠标控制也会拦截。此项不会开启自动看屏。</div>
                    </div>
                    <ToggleSwitch checked={movementOnly} ariaLabel="仅指示与移动（试验）" disabled={assistantBusy}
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
                </section>}
                {page === "skydive-keys" && <section id="skydive-keys">
                  <div className="sky-option-title"><SlidersHorizontal size={16} /><span>热键与设备</span><small>{hotkey} · {voice?.asr?.available ? "本地识别" : "检查语音模型"}</small></div>
                  <div className="settings-row">
                    <div>
                      <div className="settings-row-title">按住说话热键</div>
                      <div className="settings-row-sub">按住说话，松开处理。默认 F8。</div>
                    </div>
                    <select
                      className="skydive-model-select sky-key-select"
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
                      <div className="settings-row-title">设备状态</div>
                      <div className="settings-row-sub" role="status">
                        {sky?.executor_binary_available === false ? "缺少执行器，请完整解压安装包" :
                          sky?.executor_running ? "执行器运行中" : "执行器待机"}
                        {" · "}{voice?.asr?.available ? (voice.asr.loaded ? "语音模型已加载" : "语音模型已安装") : "缺少语音模型，可用文字指令"}
                        {" · "}{voice?.stream_active ? "正在收音" : voice?.decoding ? "正在识别" : "麦克风已关闭"}
                      </div>
                    </div>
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
                </section>}
              </div>}
            </>}
          </section>}
          {/* Section 1: Advanced Memory Maintenance Tools */}
          {page === "maintenance" && <section className="settings-section-card">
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
                    {fusionSuggestionCount > 0 ? `${fusionSuggestionCount} 组待核对` : "核对来源"}
                  </span>
                </div>
                <div className="settings-tool-desc">
                  把同一空间的相关记忆整理成摘要，保存前核对来源、重复内容和适用条件。
                </div>
                <div className="settings-tool-when">
                  <span>默认保留每条原始记录</span>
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
          </section>}

          {/* Section 2: Startup, Background & Appearance */}
          {page === "general" && <section className="settings-section-card">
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
          </section>}

          {/* Section 3: Local Dual Small Models */}
          {page === "models" && <section className="settings-section-card">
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
          </section>}

          {/* Section 4: Data Backup & Process Control */}
          {page === "backup" && <section className="settings-section-card">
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

          </section>}
        </div>
        </div>
      </div>
    </div>
  );
};
