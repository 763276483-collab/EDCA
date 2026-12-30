import React, { useDeferredValue, useMemo, useState } from "react";
import {
  ArrowUpRight, Check, ChevronLeft, ChevronRight, Folder, GitMerge, History,
  ListChecks, RefreshCw, Search, Sparkles, X,
} from "lucide-react";
import type { FusionSuggestion, MemoryItem } from "../api/edcaClient";
import { getClusterKey, getKindLabel } from "../components/constellation";
import { FusionLineage } from "../components/FusionLineage";
import {
  assessmentLabel, fusionSelection, fusionSpaces, isFusionSource, MAX_FUSION_SOURCES,
  sourceName, type FusionSpace,
} from "../components/fusion";
import "../styles/pages-fusion.css";

interface FusionWorkbenchPageProps {
  nodes: MemoryItem[];
  suggestions: FusionSuggestion[];
  spaces: FusionSpace[];
  activeSpace?: string;
  onChangeSpace?: (id: string) => void;
  graphState?: "loading" | "ready" | "error";
  onRetry?: () => void;
  onOpenFusionModal: (ids: string[], preset?: { topic?: string; summary?: string }) => void;
  onJumpToStar: (memoryId: string) => void;
}

const PAGE_SIZE = 48;
type Tab = "suggestions" | "manual" | "history";

export const FusionWorkbenchPage: React.FC<FusionWorkbenchPageProps> = ({
  nodes, suggestions, spaces, activeSpace = "all", onChangeSpace, graphState = "ready",
  onRetry, onOpenFusionModal, onJumpToStar,
}) => {
  const [view, setView] = useState<Tab>();
  const [page, setPage] = useState(0);
  const [picked, setPicked] = useState<string[]>([]);
  const [search, setSearch] = useState("");
  const [onlyPicked, setOnlyPicked] = useState(false);
  const query = useDeferredValue(search.trim().toLowerCase());
  const names = useMemo(() => fusionSpaces(spaces), [spaces]);

  const { index, history, available, proposals } = useMemo(() => {
    const index = new Map<string, MemoryItem>();
    const history: MemoryItem[] = [];
    const available: MemoryItem[] = [];
    for (const m of nodes) {
      if (!names.has(m.space_id) || (activeSpace !== "all" && m.space_id !== activeSpace)) continue;
      if (m.status !== "active") continue;
      index.set(m.memory_id, m);
      if (getClusterKey(m) === "fused") history.push(m);
      else if (isFusionSource(m)) available.push(m);
    }
    const proposals = suggestions.flatMap(s => {
      const items = fusionSelection(s.memory_ids, index, s.space_id);
      return items.length ? [{ suggestion: s, items }] : [];
    });
    return { index, history, available, proposals };
  }, [nodes, suggestions, names, activeSpace]);

  const tab = view ?? (proposals.length || !history.length ? "suggestions" : "history");
  const scope = index.get(picked[0])?.space_id;
  const stale = picked.some(id => !isFusionSource(index.get(id)) || index.get(id)?.space_id !== scope);
  const chosen = new Set(picked);
  const candidates = useMemo(() => {
    if (onlyPicked) return picked.map(id => index.get(id)).filter(isFusionSource);
    if (!query) return available;
    return available.filter(m => m.summary.toLowerCase().includes(query) ||
      m.keywords.some(k => k.toLowerCase().includes(query)) ||
      m.entities?.some(e => e.toLowerCase().includes(query)));
  }, [onlyPicked, picked, index, query, available]);

  const total = tab === "manual" ? candidates.length : tab === "history" ? history.length : proposals.length;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const current = Math.min(page, pages - 1);
  const offset = current * PAGE_SIZE;
  const openTab = (next: Tab) => { setView(next); setPage(0); };
  const clear = () => { setPicked([]); setOnlyPicked(false); setPage(0); };
  const toggle = (m: MemoryItem) => {
    if (chosen.has(m.memory_id)) {
      if (picked.length === 1) setOnlyPicked(false);
      setPicked(picked.filter(id => id !== m.memory_id));
    } else if (!stale && (!scope || scope === m.space_id) && picked.length < MAX_FUSION_SOURCES) {
      setPicked([...picked, m.memory_id]);
    }
  };

  return (
    <main className="edca-main fus-page" aria-label="记忆融合">
      <div className="fus-top">
        <div className="fus-top-inner">
          <div className="fus-tabs" role="group" aria-label="融合视图">
            <button aria-pressed={tab === "suggestions"} onClick={() => openTab("suggestions")}>
              <Sparkles />融合建议 <span>{proposals.length}</span>
            </button>
            <button aria-pressed={tab === "manual"} onClick={() => openTab("manual")}>
              <ListChecks />手动选择
            </button>
            <button aria-pressed={tab === "history"} onClick={() => openTab("history")}>
              <History />已融合 <span>{history.length}</span>
            </button>
          </div>
          {onChangeSpace && <select className="space-select" value={activeSpace} aria-label="融合空间"
            onChange={e => { clear(); onChangeSpace(e.target.value); }}>
            <option value="all">全部空间</option>
            {Array.from(names, ([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select>}
        </div>
      </div>

      {graphState !== "ready" ? (
        <div className="fus-empty" role="status">
          {graphState === "error" ? <>
            暂时无法读取记忆
            {onRetry && <button className="btn" onClick={onRetry}><RefreshCw size={14} />重试</button>}
          </> : "正在读取记忆…"}
        </div>
      ) : <>
        <div className="fus-overview">
          {tab === "manual" && (
            <div className="fus-controls">
              <label className="fus-search">
                <Search size={15} aria-hidden />
                <input type="search" aria-label="搜索来源" placeholder="搜索摘要、标签或实体"
                  value={search} disabled={onlyPicked}
                  onChange={e => { setSearch(e.target.value); setPage(0); }} />
              </label>
              <div className="fus-actions">
                <button className="btn btn-ghost btn-sm" disabled={!picked.length}
                  aria-pressed={onlyPicked} onClick={() => { setOnlyPicked(!onlyPicked); setPage(0); }}>
                  {onlyPicked ? "查看全部" : "只看已选"} · {picked.length}/{MAX_FUSION_SOURCES}
                </button>
                {picked.length > 0 && <button type="button" className="btn btn-ghost btn-sm" onClick={clear}>
                  <X size={13} />清空
                </button>}
                <button className="btn btn-primary" disabled={picked.length < 2 || stale}
                  onClick={() => onOpenFusionModal(picked)}>
                  <GitMerge size={14} />预览融合
                </button>
              </div>
            </div>
          )}
          <div className="fus-guide">
            <span role="status">{tab === "suggestions" ? "先核对来源，再决定是否保存。同源或重复的记录会折算权重。"
              : tab === "history" ? "点击摘要下方的「查看来源」核对记录。来源被更改或撤销后，摘要将失效。"
              : stale ? "所选来源已变化，请清空后重新选择。"
              : picked.length === MAX_FUSION_SOURCES ? "已选满 32 条。取消一条后可继续添加。"
              : scope ? "已限定「" + names.get(scope) + "」空间，清空后可改选其他空间。"
              : "选择同一空间的 2 至 32 条有效记忆。已融合和待确认的记录无法再次选入。"}</span>
            {pages > 1 && <div className="fus-pager">
              <span>{offset + 1}–{Math.min(total, offset + PAGE_SIZE)} / {total}</span>
              <button type="button" aria-label="上一页" disabled={!current} onClick={() => setPage(current - 1)}><ChevronLeft size={15} /></button>
              <button type="button" aria-label="下一页" disabled={current + 1 >= pages} onClick={() => setPage(current + 1)}><ChevronRight size={15} /></button>
            </div>}
          </div>
        </div>
        <div className="timeline-scroll fus-scroll" key={[tab, current, query, onlyPicked].join("/")}>
          {!total ? (
            <div className="fus-empty">
              <GitMerge size={26} />
              <strong>{tab === "suggestions" ? "暂无融合建议"
                : tab === "history" ? "还没有融合摘要"
                : query ? "没有找到匹配的记忆" : "当前没有可选来源"}</strong>
              {tab !== "manual" && <button className="btn" onClick={() => openTab("manual")}>
                <ListChecks size={15} />手动选择来源
              </button>}
              {tab === "manual" && query && <button className="btn" onClick={() => setSearch("")}>清除搜索</button>}
            </div>
          ) : tab === "suggestions" ? (
            <div className="fus-grid fus-proposals">
              {proposals.slice(offset, offset + PAGE_SIZE).map(({ suggestion: s, items }) => {
                const a = s.assessment;
                const review = a?.state === "review" || a?.reason_code === "replay";
                return (
                  <article key={s.id} className="fus-card">
                    <div className="fus-card-head">
                      <span className="fus-state" data-review={review || (a && !a.allowed)}>{assessmentLabel(a)}</span>
                      <span><Folder size={13} />{names.get(s.space_id)}</span>
                    </div>
                    <h3>{s.topic}</h3>
                    <p className="fus-reason">{a?.reason || s.reason}</p>
                    <div className="fus-examples">
                      {items.slice(0, 3).map(m => <div key={m.memory_id}>
                        <span>{sourceName(m.source_agent)} · {m.recorded_at.slice(0, 10)}</span>
                        <p>{m.summary}</p>
                      </div>)}
                    </div>
                    <div className="fus-card-foot">
                      <span>{items.length} 条记忆{a && a.evidence_groups > 0 && " · 出处分组 " + a.evidence_groups}</span>
                      <button className="btn btn-primary" onClick={() => onOpenFusionModal(s.memory_ids)}>
                        {review || (a && !a.allowed) ? "核对来源" : "预览融合"}<ChevronRight size={14} />
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          ) : tab === "history" ? (
            <div className="fus-grid">
              {history.slice(offset, offset + PAGE_SIZE).map(m => (
                <article className="fus-card" key={m.memory_id}>
                  <div className="fus-card-head">
                    <span><Folder size={13} />{names.get(m.space_id)} · {m.recorded_at.slice(0, 10)}</span>
                    <button className="btn btn-ghost btn-sm" onClick={() => onJumpToStar(m.memory_id)}>
                      星图定位<ArrowUpRight size={14} />
                    </button>
                  </div>
                  <h3>{m.fusion?.topic || "融合摘要"}</h3>
                  <p className="fus-saved">{m.summary}</p>
                  <FusionLineage memory={m} nodes={index} onJump={onJumpToStar} />
                </article>
              ))}
            </div>
          ) : (
            <div className="fus-pick-grid">
              {candidates.slice(offset, offset + PAGE_SIZE).map(m => {
                const selected = chosen.has(m.memory_id);
                const unavailable = !selected && (stale || (!!scope && scope !== m.space_id) || picked.length >= MAX_FUSION_SOURCES);
                return (
                  <button type="button" key={m.memory_id} className="fus-pick" aria-pressed={selected}
                    disabled={unavailable} onClick={() => toggle(m)}>
                    <span className="fus-pick-head">
                      <span>{names.get(m.space_id)} · {getKindLabel(m)}</span>
                      <span className="fus-check">{selected && <Check size={13} />}</span>
                    </span>
                    <span className="fus-pick-body">{m.summary}</span>
                    <span className="fus-pick-foot">{sourceName(m.source_agent)} · {m.recorded_at.slice(0, 10)}</span>
                  </button>
                );
              })}
            </div>
          )}
        </div>
      </>}
    </main>
  );
};
