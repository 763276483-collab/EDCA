import React, { useEffect, useRef, useState } from "react";
import {
  ArrowRight, AudioLines, Check, ChevronRight, CircleAlert, Command, Cpu, Eye, EyeOff,
  Keyboard, LockKeyhole, MessageSquareText, Mic, MicOff, MousePointer2,
  PanelTop, Play, Power, RefreshCw, ScanEye, Settings2, ShieldCheck, Square,
  TextCursorInput, X, type LucideIcon,
} from "lucide-react";
import { edcaApi, type CommandPreview, type SkydiveLive } from "../api/edcaClient";
import { hotkeyLabel, reloadAssistant, useSkydive, type PanelTab, type SettingsTarget } from "./state";
import type { SkyAction } from "./SkydiveControl";
import "./panel.css";

type Props = {
  tab: PanelTab; switchTab: (tab: PanelTab) => void;
  onSettings: (target: SettingsTarget) => void;
  onClose: () => void; notice: string;
  busy: SkyAction | null; perform: (what: SkyAction) => void;
};

const examples = {
  "键鼠": ["向下滚一页", "把鼠标移到搜索框", "点击搜索", "全选", "输入：下午三点开会", "点击发送"],
  "看屏": ["总结当前页面", "请圈出论文中的公式二并解释", "解释一下我鼠标指向的内容", "这个按钮是干什么的，只讲别点", "清除标注"],
  "悬浮窗": ["把回答框移到右下角", "把字体改成黄色", "把悬浮输入条字号调到二十二", "在屏幕左上角写：复习第二节"],
  "日常": ["查看助手状态", "口令帮助", "十二加八等于多少", "打开浏览器", "打开哔哩哔哩", "停止"],
};
const actions: Record<string, string> = {
  chat: "文字问答", paper_read: "看屏标注", question: "页面问答", app_status: "窗口查询",
  local_answer: "本机速答", move_cursor: "移动鼠标", click: "点击", activate_app: "切换应用",
  type_text: "听写", click_and_type: "定位填写", scroll: "滚动", shortcut: "快捷键",
  replace_last: "更正", open_browser: "打开浏览器", overlay_style: "调整样式", move_card: "移动回答框",
  plan_style: "调整样式", screen_note: "屏幕批注", clear_reading: "清除标注", explain_only: "解释控件",
  nl_action: "多步任务", stop: "停止", risky_action: "敏感操作", select_candidate: "选择候选",
  status: "助手状态", help: "口令帮助", refuse: "取消", finished: "结束",
};
const results: Record<string, string> = {
  ok: "完成", stopped: "已停止", pending_confirm: "待确认", needs_disambiguation: "待选择",
  cancelled: "已取消", blocked: "已拦截", failed: "未完成", finished: "已结束", ignored_while_busy: "忙碌时忽略",
};
const times = (ms: number | null) => ms === null ? "—" : ms < 1000 ?
  (ms < 1 ? "<1" : Math.round(ms)) + " ms" : (ms / 1000).toFixed(1) + " 秒";

function Practice({wake}: {wake: string}) {
  const [category, setCategory] = useState<keyof typeof examples>("键鼠");
  const [text, setText] = useState("");
  const [preview, setPreview] = useState<CommandPreview | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => { request.current?.abort(); }, []);
  function edit(value: string) {
    request.current?.abort();
    setText(value);
    setPreview(null);
    setChecking(false);
    setError("");
  }
  async function test(value: string) {
    if (!value.trim()) return;
    edit(value);
    const ctrl = new AbortController();
    request.current = ctrl;
    setChecking(true);
    try {
      const answer = await edcaApi.skydivePreviewCommand(value, ctrl.signal);
      if (!ctrl.signal.aborted) setPreview(answer);
    } catch {
      if (!ctrl.signal.aborted) setError("未能连接到本地口令解析器，请检查后台。");
    } finally {
      if (!ctrl.signal.aborted) setChecking(false);
    }
  }
  return <div className="sd-practice">
    <h2>试试一句话</h2>
    <p className="sd-desc">只在本机分析口令，不执行、不截屏、不调用模型。</p>
    <form className="sd-phrase" onSubmit={e => {e.preventDefault(); void test(text);}}>
      <input value={text} aria-label="试用口令" placeholder="例如，把回答框移到右下角" maxLength={320}
        autoComplete="off" spellCheck={false} onChange={e => edit(e.target.value)}
        onKeyDown={e => { if (e.nativeEvent.isComposing && e.key === "Enter") e.preventDefault(); }} />
      <button className="sd-primary" disabled={!text.trim() || checking}>{checking ? "分析中" : "试一试"}<ArrowRight size={15}/></button>
    </form>
    <div className={"sd-example-result" + (preview?.blocked || preview?.confirmation || error ? " warn" : "")} role="status">
      {preview ? <>
        <b>{preview.confirmation || preview.blocked ? <CircleAlert/> : <Check/>}{preview.title}</b>
        <span>{preview.detail}</span>
        <span className="sd-wake">{preview.kind === "filler" ? "请试试完整的指令。" : preview.needs_wake ?
          "免按键时，先说「" + wake + "」。按键和打字无需唤醒。" : "免按键时可以直接这样说。"}</span>
      </> : <span>{error || "按单句预览。选一个下方示例，看看会如何处理。"}</span>}
    </div>
    <div role="group" aria-label="示例分类" className="sd-categories">
      {(Object.keys(examples) as (keyof typeof examples)[]).map(c =>
        <button key={c} aria-pressed={category === c} onClick={() => setCategory(c)}>{c}</button>)}
    </div>
    <div className="sd-examples">{examples[category].map(ex =>
      <button key={ex} aria-pressed={text === ex} onClick={() => void test(ex)}>{ex}</button>)}</div>
  </div>;
}

function Activity({live}: {live: SkydiveLive}) {
  const rows = live.events || [];
  return <div className="sd-activity">
    <div className="sd-activity-title"><strong>最近操作</strong><span>仅显示类型与耗时</span></div>
    {!rows.length && <div className="sd-no-events">还没有操作。试试输入「助手状态」。</div>}
    {rows.slice(0, 3).map((r, i) => <div className="sd-event" key={i}
      title={(r.asr_ms == null ? "" : "语音识别 " + times(r.asr_ms) + " · ") +
        (r.first_ms == null ? "" : "首段回复 " + times(r.first_ms) + " · ") + "处理耗时 " + times(r.total_ms)}>
      {r.source === "voice" ? <Mic aria-label="语音"/> : <Keyboard aria-label="文字"/>}
      <span>{actions[r.kind] || "其他指令"}</span>
      <span className={r.result === "ok" ? "sd-ok" : ""}>{results[r.result] || "未完成"}</span>
      <span>{times(r.total_ms)}</span>
    </div>)}
  </div>;
}

function Wave({listening}: {listening: boolean}) {
  return <svg className={"sd-wave" + (listening ? " listening" : "")} aria-hidden="true" viewBox="0 0 280 92">
    <defs><linearGradient id="sd-spectrum"><stop stopColor="#5891ff" stopOpacity=".15" />
      <stop offset=".29" stopColor="#59befc"/><stop offset=".51" stopColor="#5eead4"/>
      <stop offset=".8" stopColor="#a58bff"/><stop offset="1" stopColor="#9377f4" stopOpacity=".12"/></linearGradient></defs>
    {Array.from({length: 18}, (_, i) => {
      const path = Array.from({length: 141}, (_, j) => {
        const x = j * 2, d = (x - 140) / 140;
        const y = 46 + Math.cos(d * 8.5 + i * .18) * (34 - i * .8) * Math.exp(-4 * d * d)
          + Math.sin(d * 13 - i * .12) * 7 * (1 - d * d);
        return (j === 0 ? "M" : "L") + x + " " + y.toFixed(1);
      }).join("");
      return <path key={i} d={path} stroke="url(#sd-spectrum)" fill="none" strokeWidth={.94} opacity={.34 + i * .025}/>;
    })}
  </svg>;
}
const AudioWave = React.memo(Wave);

export default function SkydivePanel({tab, switchTab, onClose, onSettings, notice, busy, perform}: Props) {
  const {assistant, live, stale} = useSkydive();
  const modal = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = modal.current!;
    dialog.showModal();
    dialog.querySelector<HTMLButtonElement>(".sd-tabs [aria-pressed=true]")?.focus({preventScroll: true});
    return () => { dialog.close(); };
  }, []);
  const sky = assistant?.skydive;
  const key = hotkeyLabel(assistant?.ptt_hotkey);
  const wake = assistant?.wake_word || "龙龙";
  const active = live?.active;
  const unavailable = !assistant || stale;
  const auto = !!(assistant?.screen_context && assistant?.model?.provider === "codex");
  const voiceMode = assistant?.continuous_voice ? "免按键收音" : "按住 " + key + " 说话";
  const reading = live?.screen_context_state;
  const screen = !active ? "未开启" : !live.screen_context ? "已关闭" :
    live.manual_screen_pause ? "手动暂停" : reading === "protected" ? "已拦截" : reading === "paused" || reading === "idle" ? "已暂停" :
    reading === "error" ? "未看清" : reading === "sending" ? "正在发送" : reading === "ready" ? "已看当前画面" : "本机跟踪";
  const listening = !!(active && live.stream_active && !stale);
  const audio = !active || !live.mic_enabled ? "已关闭" :
    listening ? "正在收音" : live.mic_issue ? "设备异常" : live.hotkey_conflict ? "热键冲突" :
    live.continuous_voice ? "收音暂停" : "等待 " + key;
  const status = stale ? "连接待确认" : !assistant ? "正在连接" : !active ? "未开启" :
    live.pending ? "等待本机确认" : live.choices ? "等待选择" : live.decoding ? "正在识别" :
    live.busy ? "正在处理" : live.wake_pending ? "已唤醒" : !live.mic_enabled ? "仅文字" :
    live.continuous_voice ? "免按键" : "按键说话";
  const stopped = sky?.stop_hotkey || "Ctrl+Alt+Esc";
  const startRow = (what: SkyAction, Icon: LucideIcon, name: string, detail: string) =>
    <button className={"sd-start" + (what === "start" ? " default" : "")} disabled={!!busy || unavailable}
      onClick={() => perform(what)}>
      <i><Icon size={19}/></i><span><strong>{busy === what ? "正在开启…" : name}</strong>{detail}</span>
      <ChevronRight size={17}/>
    </button>;
  return <dialog ref={modal} className="sd-dialog" aria-label="Skydive 控制面板"
    onCancel={e => {e.preventDefault(); onClose();}}
    onClick={e => { if (e.target === e.currentTarget) onClose(); }}>
    <div className="sd-panel">
      <aside className="sd-side">
        <div className="sd-logo"><AudioLines size={22}/> Skydive</div>
        <AudioWave listening={listening}/>
        <div className={"sd-status" + (active && !stale ? " on" : "")}><i/>{status}</div>
        <div className="sd-info">
          <div>{listening ? <Mic/> : <MicOff/>}麦克风<b>{unavailable ? "待确认" : audio}</b></div>
          <div><ScanEye/>自动看屏<b>{unavailable ? "待确认" : screen}</b></div>
          <div><MousePointer2/>控制范围<b>{unavailable ? "待确认" :
            assistant.continuous_watch ? "仅指示与移动" : assistant.foreground_control ? "前台鼠标" : "授权应用"}</b></div>
        </div>
        <div className="sd-side-links">
          <button onClick={() => onSettings("skydive-model-config")} title="切换模型">
            <Cpu/><span>{assistant?.model?.display_label || "模型设置"}</span><ChevronRight/></button>
          <button onClick={() => onSettings("skydive-settings")}><Settings2/>语音与控制<ChevronRight/></button>
          <button onClick={() => onSettings("skydive-permissions")}><ShieldCheck/>应用与权限<ChevronRight/></button>
        </div>
      </aside>
      <section className="sd-col">
        <header>
          <div className="sd-tabs" role="group" aria-label="面板视图">
            <button aria-pressed={tab === "control"} onClick={() => switchTab("control")}><Command/>控制</button>
            <button aria-pressed={tab === "practice"} onClick={() => switchTab("practice")}><MessageSquareText/>口令练习</button>
          </div>
          <button className="sd-dismiss" title="关闭面板 (Esc)" aria-label="关闭面板" onClick={onClose}><X size={19}/></button>
        </header>
        {stale && <div className="sd-message warn" role="alert">状态无法确认，请检查本机后台。
          <button onClick={() => void reloadAssistant()}><RefreshCw size={13}/>重试</button></div>}
        {notice && <div role="status" className="sd-message">{notice}</div>}
        {tab === "practice" ? <Practice wake={wake}/> :
          active ? <div className="sd-running">
            <h2>{live.mic_enabled ? live.continuous_voice ? "直接说，或先叫「" + wake + "」" : "按住 " + key + " 说话" : "在悬浮输入条中提问"}</h2>
            <p className="sd-desc">{live.mic_enabled && live.continuous_voice ?
              "键鼠口令可直接说。提问或复杂操作请先唤醒。" : live.mic_enabled ?
              "松开后识别并处理。也可以打开输入条打字。" : "Enter 提交文字，Shift + Enter 换行，Esc 收起。"}
              {!!live.followup_remaining && " 还能追问 " + live.followup_remaining + " 轮。"}</p>
            <div className="sd-running-ops">
              <button className="sd-primary" disabled={!!busy || stale} onClick={() => perform(live.bar_visible ? "hideBar" : "bar")}>
                <TextCursorInput/>{live.bar_visible ? "收起输入条" : "打开输入条"}
              </button>
              <button disabled={!!busy || !!live.busy || !!live.pending || stale} onClick={() => perform("preview")}><PanelTop/>预览回答框</button>
              {live.screen_context && (auto || live.manual_screen_pause) && (
                <button disabled={!!busy || stale || !live.session_id}
                  title={live.manual_screen_pause ? "允许再次自动发送整屏截图" : "只暂停本次自动看屏，仍可明确提问画面"}
                  onClick={() => perform(live.manual_screen_pause ? "resume" : "pause")}>
                  {live.manual_screen_pause ? <><Eye/>恢复自动看屏</> : <><EyeOff/>暂停自动看屏</>}
                </button>)}
            </div>
            <div className="sd-facts">
              {live.mic_enabled && <><span><AudioLines/>本机处理语音 {live.voice_filter?.local ?? 0} 句</span>
              <span><Cpu/>语音请求模型 {live.voice_filter?.model_requests ?? 0} 次</span></>}
              {live.screen_context && <span><Eye/>看屏发图 {live.sent ?? 0} 次</span>}
            </div>
            <Activity live={live}/>
            <p className="sd-small">{live.mic_issue || live.hotkey_conflict ?
              <button onClick={() => onSettings("skydive-keys")}>检查热键与设备 <ChevronRight size={14}/></button> :
              live.manual_screen_pause ? "本次手动暂停，明确询问画面时仍可能发送整屏截图。" :
              live.screen_context && auto ? "画面变化后可能发送整屏截图。手动暂停仅对本次会话生效。" :
              (assistant?.screen_on_request ? "本次不自动看屏。明确询问画面时可能发送整屏截图。" : "本次不自动看屏。")}</p>
          </div> : <div className="sd-launch">
            <h2>选择启动方式</h2>
            <p className="sd-desc">{assistant?.enabled && assistant.engine === "skydive_voice" ? "临时启动仅对这一次生效，保留原有偏好。" : "启动将启用 Skydive，临时模式保留收音和看屏偏好。"}</p>
            {startRow("start", Play, "按当前设置启动", voiceMode + (auto ? " · 自动发送整屏截图" : " · 不自动看屏"))}
            <div className="sd-rule">临时启动</div>
            {startRow("text", Keyboard, "只用键盘", "打开悬浮输入条，不收音、不自动看屏")}
            {startRow("ptt", Mic, "按住 " + key + " 说话", "松开后处理，不常听、不自动看屏")}
            <p className="sd-small"><LockKeyhole size={14}/>{assistant?.screen_on_request ?
              "临时模式仍允许在明确询问画面时发送整屏截图。" :
              assistant?.external_vision ? "按需外部视觉仅限已授权的窗口。" : "外部视觉已关闭，文字提问仍使用当前模型。"}</p>
          </div>}
        <footer>
          {active ? <>
            <button className="sd-halt" disabled={!!busy} title={stopped + " · 保留当前收音模式"} onClick={() => perform("stop")}><Square size={12} fill="currentColor"/>停止操作</button>
            <button className="sd-exit" disabled={!!busy} onClick={() => perform("close")}><Power/>关闭 Skydive</button>
          </> : <><span><kbd>Alt</kbd> + <kbd>K</kbd> 打开面板</span>
            <button className="sd-foot-link" onClick={() => onSettings("skydive-keys")}>热键与设备 <ArrowRight size={14}/></button></>}
        </footer>
      </section>
    </div>
  </dialog>;
}
