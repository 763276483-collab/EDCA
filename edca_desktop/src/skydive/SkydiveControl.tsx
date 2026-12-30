import React, { lazy, Suspense, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AudioLines, ChevronDown, Keyboard, LoaderCircle, Square, X } from "lucide-react";
import { edcaApi } from "../api/edcaClient";
import { hotkeyLabel, reloadAssistant, useSkydive, useSkydiveSync, type PanelTab, type SettingsTarget } from "./state";
import "./control.css";

const Panel = lazy(() => import("./SkydivePanel"));
export type SkyAction = "start" | "text" | "ptt" | "close" | "stop" | "bar" | "hideBar" | "preview" | "pause" | "resume";
interface Props {
  connected: boolean;
  settings: boolean;
  onSettings: (target: SettingsTarget) => void;
}

export function SkydiveControl({connected, settings, onSettings}: Props) {
  const [tab, setTab] = useState<PanelTab | null>(null);
  const [busy, setBusy] = useState<SkyAction | null>(null);
  const [notice, setNotice] = useState("");
  const action = useRef<SkyAction | null>(null);
  const button = useRef<HTMLButtonElement>(null);
  const returnTo = useRef<HTMLElement | null>(null);
  const { assistant, live, stale } = useSkydive();
  const active = !!live?.active;
  const key = hotkeyLabel(assistant?.ptt_hotkey);
  const wake = assistant?.wake_word || "龙龙";
  const voice = !live?.mic_enabled ? "文字" : live.continuous_voice ? "免按键" : key;
  const auto = assistant?.screen_context && assistant?.model?.provider === "codex";
  useSkydiveSync(connected, !!tab, settings);

  function open(next: PanelTab) {
    returnTo.current = document.activeElement instanceof HTMLElement &&
      document.activeElement !== document.body ? document.activeElement : button.current;
    setNotice("");
    setTab(next);
    void reloadAssistant(false);
  }
  function close() {
    setTab(null);
    setNotice("");
    // The rest of the document remains inert until React unmounts the modal.
    window.requestAnimationFrame(() => {
      if (document.querySelector("dialog[open]")) return;
      const target = returnTo.current;
      (target?.isConnected ? target : button.current)?.focus({preventScroll: true});
    });
  }
  useEffect(() => {
    function show(event: Event) {
      open((event as CustomEvent<PanelTab>).detail === "practice" ? "practice" : "control");
    }
    function shortcut(e: KeyboardEvent) {
      // Some embedded WebViews supply a logical key without a scan code.
      const k = e.code === "KeyK" || e.key.toLowerCase() === "k";
      const chord = (e.ctrlKey && e.shiftKey && !e.altKey) || (e.altKey && !e.ctrlKey && !e.shiftKey);
      if (k && chord && !e.metaKey && !e.repeat && !e.isComposing && !e.defaultPrevented
          && !document.querySelector('dialog[open], [role="dialog"], .modal-backdrop, .modal-overlay')) {
        e.preventDefault();
        open("control");
      }
    }
    window.addEventListener("edca:skydive-open", show);
    window.addEventListener("keydown", shortcut);
    return () => {
      window.removeEventListener("edca:skydive-open", show);
      window.removeEventListener("keydown", shortcut);
    };
  }, []);
  useEffect(() => {
    if (!notice || tab) return;
    const id = window.setTimeout(() => setNotice(""), 6500);
    return () => window.clearTimeout(id);
  }, [notice, tab]);

  async function perform(next: SkyAction) {
    if (action.current) return;
    action.current = next;
    setBusy(next);
    setNotice("");
    try {
      let msg = "";
      if (next === "start" || next === "close") {
        const result = await edcaApi.skydiveToggle(next === "start");
        if (result.reused) {
          msg = "已有会话运行，已保留当前收音和看屏方式。";
        } else if (result.active) {
          msg = !result.status?.mic_enabled ? "仅文字可用，请检查麦克风或本机语音模型。" :
            result.status?.continuous_voice ? "正在免按键收音，提问先叫「" + wake + "」。" :
            result.hotkey_conflict ? "热键冲突，请在设置中更换。" : "按住 " + key + " 说话，松开处理。";
          if (auto) msg += " 自动看屏已配置，画面变化后可能发送整屏截图。";
        } else {
          msg = "Skydive 已关闭，已停止收音和自动看屏。";
        }
      } else if (next === "text" || next === "ptt") {
        const {status} = await edcaApi.skydiveQuickStart(next);
        msg = next === "text" ? "已打开输入条，本次不收音、不自动看屏。" :
          !status.mic_enabled ? "当前只能打字，请检查本机语音模型。" :
          status.hotkey_conflict ? "热键冲突，请在热键与设备中更换。" : "本次按住 " + key + " 说话，不自动看屏。";
      } else if (next === "pause" || next === "resume") {
        const result = await edcaApi.skydiveScreenPause(next === "pause", live?.session_id ?? "");
        msg = result.paused ? "已暂停自动看屏。后续口令不会自动恢复发图。" :
          result.waiting ? "已解除手动暂停，收到新指令后恢复自动看屏。" : "已恢复自动看屏，画面变化后可能发送整屏截图。";
      } else if (next === "stop") {
        await edcaApi.skydiveStop("topbar_stop", false);
        msg = "本次操作已停止。" + (live?.continuous_voice ? "仍在收音，关闭 Skydive 可结束收音。" : "等待新指令。");
      } else if (next === "bar" || next === "hideBar") {
        await edcaApi.skydiveInputBar({visible: next === "bar", focus: next === "bar", require_active: true});
      } else {
        await edcaApi.skydivePreviewEffect("", true);
        msg = "已展示回复卡片。";
      }
      if (next === "text" || next === "bar") setTab(null);
      setNotice(msg);
    } catch (err) {
      const reason = err instanceof Error ? err.message : "";
      setNotice(reason === "session_already_active" ? "已有会话运行，先关闭后再选择启动方式。" :
        reason === "skydive_session_not_active" ? "会话已结束，请重新选择启动方式。" :
        reason === "skydive_session_changed" ? "会话已更换，操作未应用。" :
        reason === "auto_screen_disabled" ? "本次会话未启用自动看屏。" :
        reason === "auto_screen_unavailable" ? "尚未恢复。请检查隐私模式、看屏权限与模型设置。" :
        reason === "input_bar_failed" ? "输入条未能打开，本次会话已关闭。" :
        reason === "executor_binary_not_found" ? "没有找到桌面执行器，请检查安装目录。" :
        reason === "desktop_assistant_endpoint_not_found" ? "请重启 EDCA 后台以使用新功能。" :
        "未能确认操作结果，请检查后台连接。");
    } finally {
      await reloadAssistant();
      action.current = null;
      setBusy(null);
    }
  }

  return <div className="sd-control">
    <div className={"obs-skydive-pill" + (active ? " active" : "")}>
      <button ref={button} type="button" className="obs-skydive-toggle sd-entry" onClick={() => open("control")}
        title="Skydive 控制面板 · Alt+K / Ctrl+Shift+K" aria-label="Skydive 控制面板"
        aria-haspopup="dialog" aria-expanded={!!tab} aria-keyshortcuts="Alt+K Control+Shift+K">
        {active && !live?.mic_enabled ? <Keyboard size={15}/> : <AudioLines size={16} />}
        <span>Skydive</span>
        {(active || stale) && <span className="obs-skydive-kbd">{stale ? "待确认" : voice}</span>}
        <ChevronDown size={13} />
      </button>
      <button type="button" className="sd-switch" aria-label="Skydive 语音操控开关"
        aria-pressed={active} disabled={!!busy || (!active && (!assistant || stale))}
        title={active ? "关闭 Skydive 并停止收音" :
          "按当前设置启动 · " + (assistant?.continuous_voice ? "免按键收音" : "按住 " + key) +
          (auto ? " · 会自动发送整屏截图" : "")}
        onClick={() => void perform(active ? "close" : "start")}>
        {busy === "start" || busy === "close" ? <LoaderCircle className="sd-spin" size={16} /> :
          <span className="obs-skydive-switch" aria-hidden="true" />}
      </button>
      {active && <button type="button" className="obs-skydive-stop" disabled={!!busy}
        onClick={() => void perform("stop")} title="停止操作并暂停自动看屏，收音模式保持不变">
        <Square size={9} fill="currentColor" /> 停止
      </button>}
    </div>
    {!tab && notice && createPortal(<div className="sd-toast" role="status">
      <span>{notice}</span>
      <button type="button" onClick={() => open("control")}>查看</button>
      <button aria-label="关闭提示" onClick={() => setNotice("")}><X size={15} /></button>
    </div>, document.body)}
    {tab && <Suspense fallback={createPortal(<div className="sd-toast" role="status">正在打开 Skydive…</div>, document.body)}>
      <Panel tab={tab} switchTab={t => {setTab(t); setNotice("");}} onClose={close}
        onSettings={target => { close(); onSettings(target); }} notice={notice} busy={busy}
        perform={next => void perform(next)} />
    </Suspense>}
  </div>;
}
