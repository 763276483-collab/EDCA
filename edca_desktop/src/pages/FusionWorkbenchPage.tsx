import React, { useMemo, useState } from "react";
import "../styles/pages-fusion.css";
import { ArrowRight, Check, GitMerge, Layers, Sparkles } from "lucide-react";
import { FusionSuggestion, MemoryItem } from "../api/edcaClient";
import { getKindLabel } from "../components/MemoryStarfield";

interface FusionWorkbenchPageProps {
  nodes: MemoryItem[];
  suggestions: FusionSuggestion[];
  spaces: Array<{ space_id: string; name: string }>;
  onOpenFusionModal: (ids: string[], preset?: { topic?: string; summary?: string }) => void;
  onJumpToStar: (memoryId: string) => void;
}

export const FusionWorkbenchPage: React.FC<FusionWorkbenchPageProps> = ({
  nodes,
  suggestions,
  spaces,
  onOpenFusionModal,
  onJumpToStar,
}) => {
  const [tab, setTab] = useState<"lineages" | "suggestions" | "manual">("lineages");
  const [pickedIds, setPickedIds] = useState<string[]>([]);
  const [filterText, setFilterText] = useState("");

  const spaceNameMap = useMemo(() => new Map(spaces.map((s) => [s.space_id, s.name])), [spaces]);
  const nodeMap = useMemo(() => new Map(nodes.map((n) => [n.memory_id, n])), [nodes]);

  const fusedNodes = useMemo(
    () => nodes.filter((n) => n.is_fused || n.kind === "fused" || (n.fusion && n.fusion.sources.length > 0)),
    [nodes]
  );

  const candidateNodes = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    return nodes
      .filter((n) => !n.is_fused && n.kind !== "fused")
      .filter(
        (n) =>
          !q ||
          n.summary.toLowerCase().includes(q) ||
          n.verbatim_quote.toLowerCase().includes(q) ||
          n.keywords.some((k) => k.toLowerCase().includes(q))
      );
  }, [nodes, filterText]);

  const togglePick = (id: string) => {
    setPickedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  return (
    <main className="edca-main fus-page">
      <div className="edca-topbar">
        <div className="fus-head">
          <div>
            <h2 className="page-title fus-title">记忆融合工坊</h2>
            <p className="fus-sub">
              把分散在不同 AI 客户端中关于同一主题的多条零散记忆，合并成一条带完整原话谱系的综合记忆，减少重复并提升检索准确度。
            </p>
          </div>
          <div className="tab-group" role="tablist">
            <button className={`tab-btn ${tab === "lineages" ? "active" : ""}`} onClick={() => setTab("lineages")}>
              已融合谱系（{fusedNodes.length}）
            </button>
            <button className={`tab-btn ${tab === "suggestions" ? "active" : ""}`} onClick={() => setTab("suggestions")}>
              待融合发现（{suggestions.length}）
            </button>
            <button className={`tab-btn ${tab === "manual" ? "active" : ""}`} onClick={() => setTab("manual")}>
              手动组合融合
            </button>
          </div>
        </div>
      </div>

      <div className="timeline-scroll fus-scroll">
        {tab === "lineages" && (
          <div className="fus-list">
            {fusedNodes.length === 0 ? (
              <div className="empty">
                <div className="empty-title">尚未生成融合记忆</div>
                <div className="empty-hint">可前往「待融合发现」或「手动组合融合」开始第一次记忆融合。</div>
              </div>
            ) : (
              fusedNodes.map((fm) => (
                <article key={fm.memory_id} className="fus-lineage">
                  {/* Source memories feeding into fusion */}
                  <div className="fus-sources">
                    <div className="obs-section-title">
                      <span>源记忆碎片（{fm.fusion?.sources.length || 0} 条）</span>
                      <span className="mono">{spaceNameMap.get(fm.space_id) || fm.space_id}</span>
                    </div>
                    {(fm.fusion?.sources || []).map((src) => (
                      <div
                        key={src.memory_id}
                        className="lineage-item"
                        onClick={() => onJumpToStar(src.memory_id)}
                        title="点击在星海图谱中定位此源记忆"
                      >
                        <div className="meta-line" style={{ marginBottom: 4 }}>
                          <span>{src.source_agent}</span>
                          <span className="meta-sep">·</span>
                          <span className="mono">{src.recorded_at.slice(0, 10)}</span>
                        </div>
                        <div className="fus-source-text">{src.summary}</div>
                      </div>
                    ))}
                  </div>

                  {/* Convergence Indicator */}
                  <div className="fus-converge">
                    <GitMerge size={18} />
                    <ArrowRight size={15} />
                  </div>

                  {/* Synthesized Fused Memory */}
                  <div className="fus-result">
                    <div className="meta-line fus-result-topic">
                      <Layers size={13} />
                      <strong>{fm.fusion?.topic || "融合记忆"}</strong>
                      <span className="meta-sep">·</span>
                      <span className="mono">{fm.recorded_at.slice(0, 10)}</span>
                    </div>
                    <div className="fus-result-summary">{fm.summary}</div>
                    {fm.fusion?.shared_clues && fm.fusion.shared_clues.length > 0 && (
                      <div className="meta-line">
                        <span>共享线索：{fm.fusion.shared_clues.join(" · ")}</span>
                      </div>
                    )}
                    <div className="fus-result-foot">
                      <span className="meta-line">
                        {fm.deliveries.length > 0 ? `已跨端交付 ${fm.deliveries.length} 次` : "已进入热检索索引"}
                      </span>
                      <button className="btn btn-sm" onClick={() => onJumpToStar(fm.memory_id)}>
                        在星海中定位
                      </button>
                    </div>
                  </div>
                </article>
              ))
            )}
          </div>
        )}

        {tab === "suggestions" && (
          <div className="fus-list">
            {suggestions.length === 0 ? (
              <div className="empty">
                <div className="empty-title">没有待融合的发现</div>
                <div className="empty-hint">当前空间的强关联碎片均已完成融合，你也可以切换到「手动组合融合」自由合并任意记忆。</div>
              </div>
            ) : (
              suggestions.map((sug) => {
                const items = sug.memory_ids
                  .map((id) => nodeMap.get(id))
                  .filter((m): m is MemoryItem => Boolean(m));
                return (
                  <article key={sug.id} className="disclosure-card fus-suggestion">
                    <div className="fus-suggestion-head">
                      <div>
                        <div className="fus-suggestion-title">
                          <Sparkles size={15} color="var(--accent)" />
                          <strong>{sug.topic}</strong>
                          <span className="meta-line">
                            <span className="meta-sep">·</span>
                            <span>{spaceNameMap.get(sug.space_id) || sug.space_id}</span>
                          </span>
                        </div>
                        <div className="fus-suggestion-reason">{sug.reason}</div>
                      </div>
                      <button
                        className="btn btn-primary"
                        onClick={() =>
                          onOpenFusionModal(sug.memory_ids, {
                            topic: sug.topic,
                            summary: sug.proposed_summary,
                          })
                        }
                      >
                        <GitMerge size={14} />
                        审核并融合（{items.length} 条）
                      </button>
                    </div>
                    <div className="fus-grid">
                      {items.map((m) => (
                        <div key={m.memory_id} className="quote-box">
                          <div className="meta-line" style={{ marginBottom: 4 }}>
                            <span>{getKindLabel(m)}</span>
                            <span className="meta-sep">·</span>
                            <span>{m.source_agent}</span>
                            <span className="meta-sep">·</span>
                            <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                          </div>
                          <div className="fus-quote-text">{m.summary}</div>
                        </div>
                      ))}
                    </div>
                  </article>
                );
              })
            )}
          </div>
        )}

        {tab === "manual" && (
          <div className="fus-list">
            <div className="fus-toolbar">
              <input
                className="search-input"
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="筛选要合并的源记忆关键词或摘要..."
              />
              <div className="fus-toolbar-actions">
                <span className="meta-line">已勾选 {pickedIds.length} 条源记忆</span>
                {pickedIds.length > 0 && (
                  <button className="btn btn-ghost" onClick={() => setPickedIds([])}>
                    清空
                  </button>
                )}
                <button
                  className="btn btn-primary"
                  disabled={pickedIds.length < 2}
                  onClick={() => {
                    onOpenFusionModal(pickedIds);
                    setPickedIds([]);
                  }}
                >
                  <GitMerge size={14} />
                  融合已选（{pickedIds.length}）
                </button>
              </div>
            </div>

            <div className="fus-pick-grid">
              {candidateNodes.map((m) => {
                const chosen = pickedIds.includes(m.memory_id);
                return (
                  <button
                    key={m.memory_id}
                    type="button"
                    onClick={() => togglePick(m.memory_id)}
                    aria-pressed={chosen}
                    className={`fus-pick ${chosen ? "chosen" : ""}`}
                  >
                    <div className="fus-pick-head">
                      <div className="meta-line">
                        <span>{getKindLabel(m)}</span>
                        <span className="meta-sep">·</span>
                        <span>{spaceNameMap.get(m.space_id) || m.space_id}</span>
                        <span className="meta-sep">·</span>
                        <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                      </div>
                      {chosen && <Check size={15} color="var(--accent)" />}
                    </div>
                    <div className="fus-pick-summary">{m.summary}</div>
                    <div className="meta-line" style={{ color: "var(--ink-muted)" }}>
                      <span>{m.source_agent}</span>
                      {m.keywords.length > 0 && (
                        <>
                          <span className="meta-sep">·</span>
                          <span>{m.keywords.slice(0, 4).join(" / ")}</span>
                        </>
                      )}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </main>
  );
};
