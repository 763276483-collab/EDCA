import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft, ArrowRight, CalendarClock, Check, ChevronLeft, ChevronRight, Clock3,
  History, Layers3, Search, Tags, X,
} from "lucide-react";
import { edcaApi } from "../api/edcaClient";
import type { MemoryItem, MemoryReviewInput, MemoryReviewResult, ReviewView } from "../api/edcaClient";
import "../styles/memory-review.css";

type Space = { space_id: string; name: string; excluded?: number | boolean };
type Row = MemoryReviewResult["items"][number];
type Criteria = { space: string; date: string; minute: string; q: string; view: ReviewView;
  changed: boolean; labels: string[]; page: number; revision?: string };
type Props = { spaces: Space[]; initial: { date: string; space: string; query: string };
  nodes: MemoryItem[]; close: () => void };
const views = [
  { id: "known", label: "当时已知", hint: "只看当时已经记下、在所选时刻适用的记录。" },
  { id: "review", label: "事后回看", hint: "把后来补录和修正的内容也算上，再看那一刻。" },
  { id: "current", label: "当前", hint: "查看现在适用的版本，便于核对后续变化。" },
] as const;

const dayMs = 86400000;
const stamp = (ms: number) => Number.isFinite(ms)
  ? new Date(ms + 8 * 3600000).toISOString().slice(0, 16).replace("T", " ") : "";
export const reviewDay = (ms = Date.now()) => stamp(ms).slice(0, 10);
const step = (date: string, by: number) => reviewDay(Date.parse(date + "T00:00:00+08:00") + dayMs * by);
const canonical = (s: string) => s.normalize("NFKC").trim().toLowerCase();

function Entry({ row, labels, toggle }: { row: Row; labels: string[]; toggle: (s: string) => void }) {
  const [open, expand] = useState(false);
  const date = stamp(Date.parse(row.recorded_at));
  const applies = stamp(Date.parse(row.effective_at));
  const multiple = row.summary.length > 148 || row.labels.length > 5;
  const badge = row.difference === "later" ? "后来补录" : row.difference === "replaced" ? "后来已修正" : "";
  return <article className={"mr-entry " + row.difference}>
    <time dateTime={row.recorded_at}>{date.slice(0, 10)} <b>{date.slice(11)} 记录</b></time>
    <div className="mr-copy">
      <div className="mr-badges">
        <b>{row.category || "记忆"}</b>
        {row.speaker !== "user" && <span>{row.speaker === "assistant" ? "助手" : "其他来源"}</span>}
        {row.modality === "planned" && <span>计划</span>}
        {row.modality === "historical" && <span>历史陈述</span>}
        {badge && <strong>{badge}</strong>}
        {(row.pending || row.disputed) && <em>{row.disputed ? "冲突待核对" : "待确认"}</em>}
        {applies && applies !== date && <small>{applies} 生效</small>}
      </div>
      <p>{!open && row.summary.length > 148 ? row.summary.slice(0, 148) + "…"
        : (row.summary || "暂无简介") + (row.shortened ? "…（已截短）" : "")}</p>
      <div className="mr-labels">
        {row.labels.slice(0, open ? 16 : 5).map(label => {
          const pressed = labels.some(t => canonical(t) === canonical(label));
          return <button key={label} aria-pressed={pressed} disabled={!pressed && labels.length >= 8}
            title={(pressed ? "移除标签 " : "按标签精确筛选 ") + label} onClick={() => toggle(label)}>
            <span>{label}</span></button>;
        })}
        {multiple && <button className="mr-more" aria-expanded={open}
          onClick={() => expand(!open)}>{open ? "收起" : "展开"}</button>}
      </div>
    </div>
  </article>;
}

export function MemoryReview({ spaces, initial, close, nodes }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const feed = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const today = reviewDay();
  const choices = useMemo(() => spaces.filter(s => !s.excluded && s.space_id !== "all" && s.name), [spaces]);
  const [criteria, set] = useState<Criteria>(() => ({
    space: choices.find(s => s.space_id === initial.space)?.space_id ??
      choices.find(s => s.space_id === "personal")?.space_id ?? choices[0]?.space_id ?? "",
    date: initial.date, minute: "", q: initial.query.slice(0, 128), view: "known", changed: false, labels: [], page: 0,
  }));
  const [typed, type] = useState("");
  const [typing, compose] = useState(false);
  const valid = choices.some(s => s.space_id === criteria.space);
  const patch = (p: Partial<Criteria>) => set(c => ({ ...c, page: 0, revision: undefined, ...p }));
  const latest = useMemo(() => ({ criteria, valid, typing, nodes }), [criteria, valid, typing, nodes]);
  const [response, respond] = useState<{ key: typeof latest; data?: MemoryReviewResult; error?: string }>();
  const result = response?.key === latest ? response.data : undefined;
  const message = !valid ? "请选择可查看的记忆空间。" : !criteria.date ? "请先选择日期。"
    : response?.key === latest ? response.error : undefined;
  const busy = !result && !message;
  const suggestions = useMemo(() => {
    const counts = new Map<string, number>();
    for (const n of nodes) {
      if (n.space_id !== criteria.space) continue;
      for (const t of [...(n.entities || []), ...(n.keywords || [])]) {
        if (typeof t === "string" && t.trim() && t.length <= 96) counts.set(t, (counts.get(t) ?? 0) + 1);
      }
    }
    return [...counts.keys()].sort((a, b) => counts.get(b)! - counts.get(a)!).slice(0, 150);
  }, [nodes, criteria.space]);
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  useEffect(() => {
    if (!valid || !criteria.date || typing) return;
    const ctrl = new AbortController();
    const payload: MemoryReviewInput = {
      space_id: criteria.space, date: criteria.date, minute: criteria.minute, q: criteria.q,
      view: criteria.view, changes_only: criteria.changed, page: criteria.page, revision: criteria.revision,
      ...(criteria.labels.length ? { focus_tags: criteria.labels } : {}),
    };
    const delay = window.setTimeout(async () => {
      try {
        const data = await edcaApi.reviewMemories(payload, ctrl.signal);
        if (ctrl.signal.aborted) return;
        if (data.space_id !== payload.space_id || data.view !== payload.view || data.page !== payload.page)
          throw new Error("所选范围发生了变化，请重新加载。");
        respond({ key: latest, data });
        if (feed.current) feed.current.scrollTop = 0;
      } catch (err) {
        if (!ctrl.signal.aborted) respond({ key: latest,
          error: err instanceof Error ? err.message : "暂时无法回看，请稍后重试。" });
      }
    }, criteria.q && criteria.page === 0 ? 160 : 0);
    return () => { window.clearTimeout(delay); ctrl.abort(); };
  }, [latest, criteria, typing, valid]);

  function toggle(value: string, adding = false) {
    const tag = canonical(value);
    if (!tag) return;
    const rest = criteria.labels.filter(t => canonical(t) !== tag);
    if (rest.length < criteria.labels.length) {
      if (!adding) patch({ labels: rest });
    } else if (criteria.labels.length < 8) patch({ labels: [...criteria.labels, value.trim()] });
    type("");
  }
  function addLabel() {
    toggle(typed, true);
    input.current?.focus();
  }
  const current = criteria.view === "current";
  const pages = result ? Math.ceil(result.total / result.page_size) : 0;
  const route = (by: number) => patch({ page: criteria.page + by, revision: result?.revision });
  const changeDay = (date: string) => patch({ date, minute: "", view: current ? "known" : criteria.view });
  const viewHint = views.find(t => t.id === criteria.view)!.hint;
  const narrowed = !!criteria.q || criteria.labels.length > 0 || criteria.changed;

  return <dialog className="memory-review" ref={dialog} aria-labelledby="mr-title"
    onCancel={e => { e.preventDefault(); close(); }}
    onClick={e => { if (e.target === dialog.current) close(); }}>
    <div className="mr-frame">
      <header>
        <div className="mr-symbol"><History /></div>
        <div><h2 id="mr-title">记忆回看</h2><p>只读 · {result?.local_mirror ? "本机镜像" : "本机记忆"} · 东八区</p></div>
        <button className="mr-close" aria-label="关闭记忆回看" onClick={close}><X /></button>
      </header>
      <div className="mr-form">
        <div className="mr-top">
          <label className="mr-field mr-space"><Layers3 /><select aria-label="回看空间" value={valid ? criteria.space : ""}
            onChange={e => { type(""); patch({ space: e.target.value, q: "", labels: [], changed: false }); }}>
            {!valid && <option disabled value="">选择空间</option>}
            {choices.map(s => <option key={s.space_id} value={s.space_id}>{s.name}</option>)}
          </select></label>
          <div className="mr-field mr-date">
            <button aria-label="前一天" disabled={!criteria.date} onClick={() => changeDay(step(criteria.date, -1))}><ChevronLeft /></button>
            <input aria-label="回看日期" type="date" max={today} value={criteria.date}
              onChange={e => changeDay(e.currentTarget.value)} />
            <button aria-label="后一天" disabled={!criteria.date || criteria.date >= today}
              onClick={() => changeDay(step(criteria.date, 1))}><ChevronRight /></button>
          </div>
          <label className="mr-field mr-minute" title="未选时刻时包含全天，今天只截至现在">
            <Clock3 /><input aria-label="回看至该分钟结束" type="time" value={criteria.minute}
              onChange={e => patch({ minute: e.target.value, view: current ? "known" : criteria.view })} />
            <button title="清空时刻，查看全天" onClick={e => { e.preventDefault(); changeDay(criteria.date); }}>全天</button>
          </label>
        </div>
        <div className="mr-find">
          <label className="mr-field"><Search /><input type="search" aria-label="回看筛选词" placeholder="筛选简介或标签"
            maxLength={128} value={criteria.q} onCompositionStart={() => compose(true)}
            onCompositionEnd={() => compose(false)} onChange={e => patch({ q: e.target.value })} /></label>
          <div className="mr-field"><Tags /><input ref={input} value={typed} aria-label="输入精确标签"
            onChange={e => type(e.target.value)} maxLength={96} list="mr-suggestions" disabled={criteria.labels.length === 8}
            placeholder={criteria.labels.length === 8 ? "已选 8 个标签" : "输入完整标签，回车添加"}
            onKeyDown={e => {
              if (e.key === "Enter" && !e.nativeEvent.isComposing && e.nativeEvent.keyCode !== 229) {
                e.preventDefault(); addLabel();
              }
            }} />
            <datalist id="mr-suggestions">{suggestions.map(v => <option key={v} value={v} />)}</datalist>
            <button aria-label="添加精确标签" disabled={!typed.trim() || criteria.labels.length >= 8} onClick={addLabel}><Check /></button>
          </div>
        </div>
        {criteria.labels.length > 0 && <div className="mr-selected">
          <span>同时包含</span>
          {criteria.labels.map(t => <button key={t} onClick={() => toggle(t)} aria-label={"移除精确标签 " + t}>
            <span>{t}</span><X /></button>)}
        </div>}
      </div>
      <div className="mr-views" role="group" aria-label="回看方式">
        {views.map(t => <button key={t.id} aria-pressed={t.id === criteria.view}
          onClick={() => patch({ view: t.id, changed: t.id !== "current" && criteria.changed })}>
          {t.label}<b>{result ? result.counts[t.id].toLocaleString() : "–"}</b>
        </button>)}
      </div>
      <div className="mr-hint">
        <span>{viewHint}</span>
        {!current && <label><input type="checkbox" checked={criteria.changed}
          onChange={e => patch({ changed: e.target.checked })} />仅看差异</label>}
      </div>
      <div className="mr-list" ref={feed} aria-busy={busy} aria-label="回看结果" tabIndex={0}>
        {busy ? <div className="mr-blank" role="status"><History />正在按时间核对记录…</div> :
          message ? <div className="mr-blank" role="alert"><CalendarClock />{message}
            {valid && criteria.date && <button onClick={() => patch({})}>重新加载</button>}</div> :
          result && <>
            {!current && !!(result.counts.later || result.counts.replaced) && <div className="mr-delta">
              <CalendarClock /><span>事后回看多出 <b>{result.counts.later}</b> 条，替换了当时的 <b>{result.counts.replaced}</b> 条</span>
            </div>}
            {result.items.length ? result.items.map(row =>
              <Entry key={row.memory_id} row={row} labels={criteria.labels} toggle={toggle} />)
              : <div className="mr-blank" role="status"><CalendarClock />
                {criteria.changed ? "这个视角下没有差异" : narrowed ? "没有符合全部条件的记录" : "这个时点还没有可查看的记录"}
                {narrowed && <button onClick={() => { type(""); patch({ q: "", labels: [], changed: false }); }}>清除筛选</button>}</div>}
          </>}
      </div>
      <footer><p title="按现存原件与修订关系重建，不计融合摘要。无法复原已删除的内容或原地覆盖的字段。">
        {current ? "只看保留的原始记录，不计融合摘要。" : "按原件和修订回看。简介、标签与确认状态按现值显示。"}
      </p>
        {result && <span role="status">{result.total.toLocaleString()} 条</span>}
        {pages > 1 && <div className="mr-pages">
          <button disabled={!criteria.page} onClick={() => route(-1)} aria-label="上一页"><ArrowLeft /></button>
          {criteria.page+1} / {pages}
          <button disabled={criteria.page+1 >= pages} onClick={() => route(1)} aria-label="下一页"><ArrowRight /></button>
        </div>}
      </footer>
    </div>
  </dialog>;
}
