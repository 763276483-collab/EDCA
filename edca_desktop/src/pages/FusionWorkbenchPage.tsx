import React, { useMemo, useState } from "react";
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
    <main className="edca-main">
      <div className="edca-topbar">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
          <div>
            <h2 style={{ margin: 0, fontSize: 19, fontWeight: 600 }}>记忆融合工坊</h2>
            <div style={{ fontSize: 13, color: "var(--ink-secondary)", marginTop: 3 }}>
              把分散在不同 AI 客户端中关于同一主题的多条零散记忆，合并成一条带完整原话谱系的综合记忆，减少重复并提升检索准确度。
            </div>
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

      <div className="timeline-scroll" style={{ maxWidth: 1120, width: "100%", margin: "0 auto" }}>
        {tab === "lineages" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
            {fusedNodes.length === 0 ? (
              <div style={{ padding: "56px 16px", textAlign: "center", color: "var(--ink-muted)" }}>
                尚未生成融合记忆。可前往「待融合发现」或「手动组合融合」开始第一次记忆融合。
              </div>
            ) : (
              fusedNodes.map((fm) => (
                <article
                  key={fm.memory_id}
                  style={{
                    border: "1px solid var(--border-hairline)",
                    borderRadius: 12,
                    background: "var(--bg-panel)",
                    padding: 20,
                    display: "grid",
                    gridTemplateColumns: "minmax(0, 1.15fr) 36px minmax(0, 1fr)",
                    gap: 16,
                    alignItems: "center",
                  }}
                >
                  {/* Source memories feeding into fusion */}
                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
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
                        <div style={{ fontSize: 13, color: "var(--ink-primary)", lineHeight: 1.55 }}>{src.summary}</div>
                      </div>
                    ))}
                  </div>

                  {/* Convergence Indicator */}
                  <div style={{ display: "flex", flexDirection: "column", alignItems: "center", color: "var(--accent)", gap: 6 }}>
                    <GitMerge size={18} />
                    <ArrowRight size={15} />
                  </div>

                  {/* Synthesized Fused Memory */}
                  <div
                    style={{
                      padding: 16,
                      borderRadius: 10,
                      border: "1px solid rgba(94, 234, 212, 0.28)",
                      background: "rgba(94, 234, 212, 0.05)",
                      display: "flex",
                      flexDirection: "column",
                      gap: 10,
                    }}
                  >
                    <div className="meta-line" style={{ color: "var(--accent)" }}>
                      <Layers size={13} />
                      <strong style={{ fontWeight: 600 }}>{fm.fusion?.topic || "融合记忆"}</strong>
                      <span className="meta-sep">·</span>
                      <span className="mono">{fm.recorded_at.slice(0, 10)}</span>
                    </div>
                    <div style={{ fontSize: 15, fontWeight: 600, lineHeight: 1.6, color: "var(--ink-primary)" }}>
                      {fm.summary}
                    </div>
                    {fm.fusion?.shared_clues && fm.fusion.shared_clues.length > 0 && (
                      <div className="meta-line">
                        <span>共享线索：{fm.fusion.shared_clues.join(" · ")}</span>
                      </div>
                    )}
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 4 }}>
                      <span className="meta-line">
                        {fm.deliveries.length > 0 ? `已跨端交付 ${fm.deliveries.length} 次` : "已进入热检索索引"}
                      </span>
                      <button className="btn" style={{ height: 30, fontSize: 12 }} onClick={() => onJumpToStar(fm.memory_id)}>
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
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            {suggestions.length === 0 ? (
              <div style={{ padding: "56px 16px", textAlign: "center", color: "var(--ink-muted)" }}>
                当前空间的强关联碎片均已完成融合，你也可以切换到「手动组合融合」自由合并任意记忆。
              </div>
            ) : (
              suggestions.map((sug) => {
                const items = sug.memory_ids
                  .map((id) => nodeMap.get(id))
                  .filter((m): m is MemoryItem => Boolean(m));
                return (
                  <article key={sug.id} className="disclosure-card" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12, flexWrap: "wrap" }}>
                      <div>
                        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                          <Sparkles size={15} color="var(--accent)" />
                          <strong style={{ fontSize: 15.5 }}>{sug.topic}</strong>
                          <span className="meta-line">
                            <span className="meta-sep">·</span>
                            <span>{spaceNameMap.get(sug.space_id) || sug.space_id}</span>
                          </span>
                        </div>
                        <div style={{ fontSize: 13, color: "var(--ink-secondary)", marginTop: 4 }}>{sug.reason}</div>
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
                    <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))", gap: 10 }}>
                      {items.map((m) => (
                        <div key={m.memory_id} className="quote-box" style={{ padding: "10px 12px" }}>
                          <div className="meta-line" style={{ marginBottom: 4 }}>
                            <span>{getKindLabel(m)}</span>
                            <span className="meta-sep">·</span>
                            <span>{m.source_agent}</span>
                            <span className="meta-sep">·</span>
                            <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                          </div>
                          <div style={{ fontSize: 13 }}>{m.summary}</div>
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
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
              <input
                className="search-input"
                style={{ maxWidth: 380 }}
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="筛选要合并的源记忆关键词或摘要..."
              />
              <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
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

            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(310px, 1fr))", gap: 10 }}>
              {candidateNodes.map((m) => {
                const chosen = pickedIds.includes(m.memory_id);
                return (
                  <button
                    key={m.memory_id}
                    type="button"
                    onClick={() => togglePick(m.memory_id)}
                    style={{
                      textAlign: "left",
                      padding: "14px 16px",
                      borderRadius: 10,
                      border: `1px solid ${chosen ? "var(--accent)" : "var(--border-hairline)"}`,
                      background: chosen ? "var(--bg-selected)" : "var(--bg-panel)",
                      color: "var(--ink-primary)",
                      cursor: "pointer",
                      display: "flex",
                      flexDirection: "column",
                      gap: 6,
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                      <div className="meta-line">
                        <span>{getKindLabel(m)}</span>
                        <span className="meta-sep">·</span>
                        <span>{spaceNameMap.get(m.space_id) || m.space_id}</span>
                        <span className="meta-sep">·</span>
                        <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                      </div>
                      {chosen && <Check size={15} color="var(--accent)" />}
                    </div>
                    <div style={{ fontSize: 13.5, fontWeight: 600, lineHeight: 1.5 }}>{m.summary}</div>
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
