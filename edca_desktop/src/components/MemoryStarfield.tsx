import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity, ArrowUpRight, BookOpen, Box, ChevronDown, ChevronRight, Clock3, Compass, Flag,
  GitCompareArrows, GitMerge, Heart, History, Layers3, List, Network, Orbit, Pause, Play, Search, Sparkles, X,
} from "lucide-react";
import type { FusionSuggestion, GraphEdge, MemoryItem } from "../api/edcaClient";
import { getClusterKey, getKindLabel, KindFilter, keys, kinds, makeSky } from "./constellation";
import { StarMap } from "./StarMap";
import { MemoryReview, reviewDay } from "./MemoryReview";
import "../styles/starfield.css";

export { getClusterKey, getKindLabel } from "./constellation";
export type { KindFilter } from "./constellation";

interface MemoryStarfieldProps {
  nodes: MemoryItem[];
  edges: GraphEdge[];
  suggestions: FusionSuggestion[];
  spaces: Array<{ space_id: string; name: string; excluded?: number | boolean }>;
  selectedId: string | null;
  fusionDraftIds: string[];
  fusionPickNote?: string;
  fusionPickMode: boolean;
  recentFusedId: string | null;
  searchQuery: string;
  inspectorOpen: boolean;
  activeSpace: string;
  onSpace: (space: string) => void;
  onSearch: (value: string) => void;
  onCompare?: () => void;
  onInspect: (tab: "list" | "suggestions" | null) => void;
  onTogglePause: () => void;
  paused: boolean;
  graphState: "loading" | "ready" | "error";
  onRetry: () => void;
  kind: KindFilter;
  setKind: (kind: KindFilter) => void;
  fusionView: boolean;
  setFusionView: (on: boolean) => void;
  results: MemoryItem[];
  onSelectNode: (node: MemoryItem) => void;
  onClearSelection: () => void;
  onToggleFusionPick: (nodeId: string) => void;
  onSetFusionPickMode: (next: boolean) => void;
  onOpenFusionModal: (ids?: string[]) => void;
  onClearFusionDraft: () => void;
  children?: React.ReactNode;
}

const icons = { decision_fact: Box, experience: BookOpen, preference: Heart, plan: Flag, fused: GitMerge };
const count = (n: number) => n.toLocaleString("zh-CN");

type SearchControls = { select: () => void; clear: () => void };

// Keep input drafts out of App so that typing (especially composing Chinese)
// doesn't invalidate the current results or redraw the star map.
const MemorySearch = React.forwardRef<SearchControls, {
  value: string; space: string; onSearch: (value: string) => void; review: (q: string) => void;
}>(function MemorySearch({ value, space, onSearch, review }, ref) {
  const input = useRef<HTMLInputElement>(null);
  const [draft, setDraft] = useState(value);
  const composing = useRef(false);
  const timer = useRef(0);
  const latest = useRef(onSearch);
  React.useLayoutEffect(() => { latest.current = onSearch; }, [onSearch]);
  React.useLayoutEffect(() => {
    setDraft(value);
    return () => window.clearTimeout(timer.current);
  }, [value, space]);
  const commit = (next: string) => {
    window.clearTimeout(timer.current);
    if (next !== value) latest.current(next);
  };
  const edit = (next: string) => {
    window.clearTimeout(timer.current);
    setDraft(next);
    if (composing.current || next === value) return;
    if (!next.trim()) commit(next);
    else timer.current = window.setTimeout(() => commit(next), 105);
  };
  const clear = () => {
    composing.current = false;
    setDraft("");
    commit("");
  };
  React.useImperativeHandle(ref, () => ({
    select() { input.current?.focus(); input.current?.select(); }, clear,
  }));
  return <div className="sky-search">
    <Search />
    <input ref={input} aria-label="搜索记忆" value={draft} placeholder="搜索记忆、关键词或项目"
      onCompositionStart={() => { composing.current = true; window.clearTimeout(timer.current); }}
      onCompositionEnd={e => { composing.current = false; edit(e.currentTarget.value); }}
      onChange={e => edit(e.currentTarget.value)}
      onKeyDown={e => {
        if (composing.current || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
        if (e.key === "Enter") { e.preventDefault(); commit(e.currentTarget.value); }
        if (e.key === "Escape") { e.stopPropagation(); clear(); input.current?.blur(); }
      }} />
    {draft ? <button aria-label="清空搜索" onClick={clear}><X /></button> : <kbd>Ctrl K</kbd>}
    <button className="mr-open" title="按日期和精确标签回看记忆" aria-label="记忆回看"
      onClick={() => review(draft)}><History /><span>回看</span></button>
  </div>;
});

function shortDate(d: Date) { return (d.getMonth() + 1) + "/" + d.getDate(); }
function time(iso: string) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return (d.toDateString() === new Date().toDateString() ? "今天" : shortDate(d)) +
    " " + d.toTimeString().slice(0, 5);
}
function ActivityChart({ nodes, review }: { nodes: MemoryItem[]; review: (date: string) => void }) {
  const days = useMemo(() => {
    const counts = new Map<string, number>();
    for (const n of nodes) {
      const date = reviewDay(Date.parse(n.recorded_at));
      counts.set(date, (counts.get(date) || 0) + 1);
    }
    return Array.from({ length: 14 }, (_, i) => {
      const date = reviewDay(Date.now() + (i - 13) * 86400000);
      return { date, label: Number(date.slice(5, 7)) + "/" + Number(date.slice(-2)), value: counts.get(date) || 0 };
    });
  }, [nodes]);
  const [index, setIndex] = useState<number | null>(null);
  const max = Math.max(1, ...days.map(d => d.value));
  return <section className="sky-pane sky-activity">
    <h2><Activity />记录趋势<span>近 14 天</span></h2>
    <div className="sky-total">
      <b>{count(index == null ? days.reduce((n, d) => n + d.value, 0) : days[index].value)}</b>
      <span>{index == null ? "条记忆" : days[index].label + " 记录"}</span>
    </div>
    <div className="sky-chart" onMouseLeave={() => setIndex(null)}>
      {days.map((d, i) => <button key={d.date} onMouseEnter={() => setIndex(i)}
        onFocus={() => setIndex(i)} onBlur={() => setIndex(null)} onClick={() => review(d.date)}
        aria-label={"回看 " + d.date} title={d.label + " · " + d.value + " 条记忆，点击回看"}>
        <i style={{ height: d.value ? Math.max(4, d.value / max * 100) + "%" : "2px" }} data-empty={!d.value} />
      </button>)}
    </div>
    <div className="sky-axis"><span>{days[0].label}</span><span>{days[6].label}</span><span>今天</span></div>
  </section>;
}

export function MemoryStarfield({
  nodes, edges, results, suggestions, spaces, selectedId, fusionDraftIds, fusionPickNote, fusionPickMode, recentFusedId,
  searchQuery, inspectorOpen, activeSpace, onSpace, onSearch, onInspect, onCompare, onTogglePause, paused,
  graphState, onRetry, kind, setKind, fusionView, setFusionView, onSelectNode, onClearSelection,
  onToggleFusionPick, onSetFusionPickMode, onOpenFusionModal, onClearFusionDraft, children,
}: MemoryStarfieldProps) {
  const search = useRef<SearchControls>(null);
  const [immersive, setImmersive] = useState(false);
  const [review, setReview] = useState<{ date: string; space: string; query: string } | null>(null);
  const feed = useRef<HTMLDivElement>(null);
  const [limit, setLimit] = useState(4);
  useEffect(() => {
    const el = feed.current;
    if (!el) return;
    const ro = new ResizeObserver(() => {
      if (el.clientHeight) setLimit(Math.max(1, Math.min(12, Math.floor(el.clientHeight / 89))));
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [inspectorOpen, immersive]);

  const [preview, setPreview] = useState<string | null>(null);
  const sky = useMemo(() => makeSky(nodes, edges), [nodes, edges]);
  const picked = useMemo(() => new Set(fusionDraftIds), [fusionDraftIds]);
  const visible = useMemo(() => new Set(results.map(n => n.memory_id)), [results]);
  const spacesById = useMemo(() => new Map(spaces.map(s => [s.space_id, s.name])), [spaces]);
  const counts = useMemo(() => {
    const map = new Map(keys.map(k => [k, 0]));
    for (const star of sky.stars) map.set(star.kind, map.get(star.kind)! + 1);
    return map;
  }, [sky]);
  const disputed = useMemo(() => nodes.reduce((n, row) => n + Number(!!row.has_unresolved_conflict), 0), [nodes]);
  const filtered = !!searchQuery.trim() || kind !== "all" || fusionView;
  const choosing = fusionPickMode || picked.size > 0 || !!fusionPickNote;
  const loading = graphState === "loading";
  const failed = graphState === "error";
  const title = searchQuery.trim() ? "搜索结果" : filtered ? "筛选结果" : "最近记忆";

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229 || e.defaultPrevented) return;
      if (document.querySelector('dialog[open], [role="dialog"], .modal-backdrop, .modal-overlay')) return;
      if (!e.shiftKey && !e.altKey && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        search.current?.select();
      }
      if (e.key === "Escape" && immersive) setImmersive(false);
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, [immersive]);

  useEffect(() => setPreview(null), [inspectorOpen, results]);
  useEffect(() => { if (failed) setReview(null); }, [failed]);
  const clear = () => {
    setKind("all");
    setFusionView(false);
    search.current?.clear();
  };
  const show = (m: MemoryItem, shift: boolean) => {
    if (fusionPickMode || shift) onToggleFusionPick(m.memory_id);
    else {
      setImmersive(false);
      setPreview(null);
      onSelectNode(m);
    }
  };
  const inspect = (tab: "list" | "suggestions") => {
    setPreview(null);
    setImmersive(false);
    onInspect(tab);
  };
  const message = failed ? "图谱加载失败" : loading ? "正在读取记忆…" : filtered ? "没有匹配的记忆" : "这个空间还没有记忆";
  return <div className={"sky" + (immersive ? " sky-immersive" : "") + (inspectorOpen ? " sky-inspecting" : "")}>
    <div className="sky-toolbar">
      <div className="sky-heading">
        <h1>记忆星空</h1>
        <label title={spacesById.get(activeSpace) || "全部空间"}><Layers3 />
          <select aria-label="切换记忆空间" value={activeSpace} onChange={e => {
            setPreview(null); setKind("all"); onSpace(e.target.value);
          }}>
            <option value="all">全部空间</option>
            {spaces.map(s => <option key={s.space_id} value={s.space_id}>{s.name}</option>)}
          </select><ChevronDown />
        </label>
      </div>
      <MemorySearch ref={search} value={searchQuery} space={activeSpace}
        review={query => setReview({ date: reviewDay(), space: activeSpace, query })}
        onSearch={value => { setPreview(null); onSearch(value); }} />
      <div className="sky-actions">
        <div role="group" aria-label="星图模式">
          <button aria-pressed={!fusionView} onClick={() => setFusionView(false)}><Orbit />星系全景</button>
          <button aria-pressed={fusionView} onClick={() => setFusionView(true)}><Network />融合脉络</button>
        </div>
        {!!disputed && onCompare && <button type="button" className="sky-compare"
          aria-label={`核对冲突，涉及 ${disputed} 条记忆`} title={`${disputed} 条记忆待核对，点击并排查看原文`}
          onClick={onCompare}><GitCompareArrows /><span>待核对</span><b>{disputed}</b></button>}
        <button aria-label="圈选融合" className="sky-merge" aria-pressed={fusionPickMode} title="点选多条记忆，或按住 Shift 点击星图"
          onClick={() => onSetFusionPickMode(!fusionPickMode)}><GitMerge /><span>圈选融合</span></button>
        <button className="sky-index" aria-label="记忆索引" title="记忆索引" onClick={() => inspect("list")}><List /></button>
      </div>
    </div>

    <div className="sky-main">
      <aside className="sky-left">
        <section className="sky-pane sky-overview">
          <h2><Layers3 />记忆概览
            <button className="sky-pause" title={paused ? "恢复记录" : "暂停记录"} aria-label={paused ? "恢复记录" : "暂停记录"}
              onClick={onTogglePause}>{paused ? <Play /> : <Pause />}</button>
          </h2>
          <div className="sky-numbers" data-digits={String(Math.max(nodes.length, edges.length)).length}>
            <div><b>{count(nodes.length)}</b><span>记忆节点</span></div>
            <div><b>{count(edges.length)}</b><span>关联连线</span></div>
          </div>
          <div className="sky-strip">
            {keys.map(k => counts.get(k)! > 0 && <i key={k} style={{ background: kinds[k].color, flex: counts.get(k) }} />)}
          </div>
          <div className="sky-types" aria-label="记忆类型筛选">
            {keys.map(k => {
              const Icon = icons[k];
              return <button key={k} aria-pressed={kind === k} onClick={() => setKind(kind === k ? "all" : k)}
                style={{ "--tint": kinds[k].color } as React.CSSProperties}>
                <span><Icon /></span>{kinds[k].label}<b>{count(counts.get(k)!)}</b>
              </button>;
            })}
          </div>
        </section>
        <ActivityChart nodes={nodes} review={date => setReview({ date, space: activeSpace, query: "" })} />
      </aside>

      <main className="sky-stage">
        <StarMap key={activeSpace} sky={sky} visible={visible} picked={picked} selecting={fusionPickMode} selected={selectedId} preview={preview}
          recentFusedId={recentFusedId} spaceNames={spacesById} searching={filtered}
          onPick={(star, shift) => {
            if (star) show(star.item, shift);
            else if (!fusionPickMode) onClearSelection();
          }}
          immersive={immersive} onImmersive={() => { onInspect(null); setImmersive(!immersive); }} />
        {(filtered || failed || loading || !nodes.length) && <div className="sky-notice" role="status">
          {loading || failed || !results.length ? message :
            (kind !== "all" ? kinds[kind].label + " · " : "") + count(results.length) + " 条记忆"}
          {failed ? <button onClick={onRetry}>重试</button> :
            filtered && <button aria-label="清除筛选" onClick={clear}><X /></button>}
        </div>}
        {choosing && <div className="sky-dock">
          <GitMerge /><span role="status">{fusionPickNote || (picked.size ? "已选 " + picked.size + " 条" : "同空间选 2–32 条")}</span>
          <button disabled={picked.size < 2} onClick={() => onOpenFusionModal(fusionDraftIds)}>预览融合</button>
          <button onClick={() => { onClearFusionDraft(); onSetFusionPickMode(false); }}>取消</button>
        </div>}
      </main>

      {inspectorOpen ? children : <aside className="sky-right">
        <section className="sky-pane sky-log">
          <h2><Clock3 />{title}<button onClick={() => inspect("list")} title="打开记忆索引">全部 <ArrowUpRight /></button></h2>
          <div className="sky-feed" ref={feed} style={{ gridTemplateRows: "repeat(" + limit + ", minmax(0, 1fr))" }}>
            {(!results.length || loading || failed) && <div className="sky-empty"><Compass />{message}</div>}
            {!loading && !failed && results.slice(0, limit).map(m => {
              const tint = kinds[getClusterKey(m)].color;
              return <button key={m.memory_id} className={picked.has(m.memory_id) ? "is-picked" : ""}
                style={{ "--tint": tint } as React.CSSProperties}
                onPointerEnter={() => setPreview(m.memory_id)} onPointerLeave={() => setPreview(null)}
                onFocus={() => setPreview(m.memory_id)} onBlur={() => setPreview(null)}
                onClick={e => show(m, e.shiftKey)}>
                <span><em>{getKindLabel(m)}</em><time>{time(m.recorded_at)}</time></span>
                <p>{m.summary || m.verbatim_quote}</p>
              </button>;
            })}
          </div>
        </section>
        <section className="sky-pane sky-suggestions">
          <h2><Sparkles />融合发现 <button onClick={() => inspect("suggestions")} title="查看融合建议">{suggestions.length} 组<ChevronRight /></button></h2>
          {suggestions.length ? suggestions.slice(0, 2).map(s => <button className="sky-recommendation" key={s.id}
            onClick={() => { inspect("suggestions"); requestAnimationFrame(() => document.getElementById("suggest-" + s.id)?.scrollIntoView({ block: "start" })); }} title={s.reason}>
            <GitMerge /><span>{s.topic}</span><small>{s.memory_ids.length} 条</small>
          </button>) : <p>暂无融合建议</p>}
        </section>
      </aside>}
    </div>
    {review && !failed && <MemoryReview initial={review} nodes={nodes} spaces={spaces} close={() => setReview(null)} />}
  </div>;
}
