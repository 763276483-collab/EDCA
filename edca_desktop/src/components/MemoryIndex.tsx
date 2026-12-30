import React, { useLayoutEffect, useMemo, useRef } from "react";
import { ChevronLeft, ChevronRight, Search } from "lucide-react";
import type { GraphMatch, MemoryItem } from "../api/edcaClient";
import { getClusterKey, getKindLabel, kinds } from "./constellation";

const filters = [
  ["all", "全部"], ["pinned", "已固定"], ["fused", "已融合"],
  ["pending_semantic", "待整理"], ["pending_confirm", "待确认"],
] as const;
const perPage = 40;
export type IndexState = {filter: typeof filters[number][0]; page: number; order: "default" | "new" | "old"};
export const initialIndex: IndexState = {filter: "all", page: 0, order: "default"};

type Props = {
  results: MemoryItem[];
  query: string;
  matches: Map<string, GraphMatch>;
  phase: "ready" | "loading" | "error";
  selectedId?: string;
  state: IndexState;
  update: (state: IndexState) => void;
  inspect: (m: MemoryItem) => void;
};

function includes(m: MemoryItem, key: IndexState["filter"]) {
  if (key === "fused") return Boolean(m.is_fused || m.kind === "fused" || m.fusion);
  if (key === "pinned") return m.pinned;
  if (key === "pending_semantic") return m.curation_status === "pending_semantic" || m.curation_status === "local_auto";
  if (key === "pending_confirm") return m.status === "pending_confirm";
  return true;
}

export function MemoryIndex({results, query, matches, phase, selectedId, state, update, inspect}: Props) {
  const start = useRef<HTMLDivElement>(null);
  const {filter, order} = state;
  const rows = useMemo(() => {
    const list = filter === "all" ? results : results.filter(m => includes(m, filter));
    if (order === "default" || (order === "new" && !query)) return list;
    const direction = order === "new" ? -1 : 1;
    return list.slice().sort((a, b) => direction * a.recorded_at.localeCompare(b.recorded_at));
  }, [results, filter, order, query]);
  const pages = Math.ceil(rows.length / perPage);
  const page = Math.min(state.page, Math.max(0, pages - 1));
  const offset = page * perPage;
  const visible = rows.slice(offset, offset + perPage);
  useLayoutEffect(() => {
    const parent = start.current?.parentElement;
    if (parent) parent.scrollTop = 0;
  }, [page, order, filter, query]);

  const changePage = (n: number) => {
    update({...state, page: n});
    start.current?.focus({preventScroll: true});
  };
  const pager = (bottom: boolean) => pages > 1 && (
    <div className="memory-pager">
      <button aria-label="上一页" disabled={page === 0} onClick={() => changePage(page - 1)}><ChevronLeft size={15}/></button>
      {bottom ? <span>{page + 1} / {pages}</span> :
        <select aria-label="跳到记忆页" value={page} onChange={e => changePage(Number(e.target.value))}>
          {Array.from({length: pages}, (_, n) => <option value={n} key={n}>{n + 1} / {pages}</option>)}
        </select>}
      <button aria-label="下一页" disabled={page === pages - 1} onClick={() => changePage(page + 1)}><ChevronRight size={15}/></button>
    </div>
  );

  return <>
    <div ref={start} className="memory-filters" tabIndex={-1} role="group" aria-label="筛选记忆">
      {filters.map(([key, label]) => <button type="button" key={key}
        className={"filter-chip" + (key === filter ? " active" : "")}
        aria-pressed={key === filter} onClick={() => update({...state, filter:key, page:0})}>{label}</button>)}
    </div>
    <div className="memory-order">
      <span aria-live="polite">{phase === "loading" ? "读取中…" : phase === "error" ? "读取失败" :
        (pages > 1 ? (offset + 1) + "–" + (offset + visible.length) + " / " : "") + rows.length + " 条"}</span>
      <select aria-label="记忆排序" value={order}
        onChange={e => update({...state, page:0, order:e.target.value as IndexState["order"]})}>
        <option value="default">{query ? "相关优先" : "最新优先"}</option>
        {(query || order === "new") && <option value="new">最新优先</option>}
        <option value="old">最早优先</option>
      </select>
      {pager(false)}
    </div>
    <div className="memory-list">
      {visible.length === 0 && phase !== "loading" && (
        <div className="empty">
          <div className="empty-icon"><Search size={22} /></div>
          <div className="empty-title">{phase === "error" ? "未能读取记忆" : "没有匹配的记忆"}</div>
          <div className="empty-hint">{phase === "error" ? "请检查本机服务。" : "试试切换筛选或清空搜索词。"}</div>
        </div>
      )}
      {visible.map(m => {
        const title = m.summary || m.verbatim_quote;
        const hit = query ? title.toLowerCase().indexOf(query.toLowerCase()) : -1;
        const clues = query && hit === -1 && matches.get(m.memory_id)?.match_clues;
        return <button type="button" key={m.memory_id}
          className={"memory-row" + (selectedId === m.memory_id ? " selected" : "")}
          onClick={() => inspect(m)}>
          <span className="memory-row-head">
            <span className="cluster-dot" style={{background:kinds[getClusterKey(m)].color}} />
            <span className="memory-summary clamp-2">{hit === -1 ? title :
              <>{title.slice(0, hit)}<mark>{title.slice(hit, hit + query.length)}</mark>{title.slice(hit + query.length)}</>}
            </span>
          </span>
          {clues && clues.length > 0 && <span className="memory-clues">匹配 · {clues.slice(0, 3).join("、")}</span>}
          <span className="memory-meta">
            <span>{getKindLabel(m)}</span><span>·</span><span>{m.source_agent}</span>
            <span>·</span><span className="mono">{m.recorded_at.slice(0, 10)}</span>
            {m.pinned && <span className="chip chip-warn">已固定</span>}
            {m.is_fused && <span className="chip chip-accent">融合</span>}
          </span>
        </button>;
      })}
    </div>
    {pager(true)}
  </>;
}
