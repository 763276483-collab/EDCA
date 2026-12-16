import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  GitMerge,
  Layers,
  Pin,
  Plus,
  Search,
  Sparkles,
  Trash2,
} from "lucide-react";
import {
  edcaApi,
  FusionSuggestion,
  GraphEdge,
  initEndpoint,
  MemoryItem,
} from "./api/edcaClient";
import { MemoryStarfield, getKindLabel } from "./components/MemoryStarfield";
import { FusionModal } from "./components/FusionModal";
import { FusionWorkbenchPage } from "./pages/FusionWorkbenchPage";
import { ConnectionsPage } from "./pages/ConnectionsPage";
import { SessionsPage } from "./pages/SessionsPage";
import { SettingsPage } from "./pages/SettingsPage";
import { CuratorPage } from "./pages/CuratorPage";

const TOP_NAV = [
  ["starfield", "星海图谱"],
  ["fusion", "融合工坊"],
  ["sessions", "会话整理"],
  ["connections", "连接"],
  ["settings", "设置"],
] as const;

type NavKey = (typeof TOP_NAV)[number][0];

export const App: React.FC = () => {
  const [nav, setNav] = useState<NavKey>("starfield");
  const [sessionSubTab, setSessionSubTab] = useState<"sessions" | "curate">("sessions");
  const [initialSession, setInitialSession] = useState<string | undefined>(undefined);

  const [health, setHealth] = useState<any>(null);
  const [spaces, setSpaces] = useState<Array<{ space_id: string; name: string }>>([
    { space_id: "personal", name: "个人生活" },
  ]);
  const [activeSpace, setActiveSpace] = useState("all");
  const [query, setQuery] = useState("");

  // Graph state
  const [nodes, setNodes] = useState<MemoryItem[]>([]);
  const [edges, setEdges] = useState<GraphEdge[]>([]);
  const [suggestions, setSuggestions] = useState<FusionSuggestion[]>([]);
  const [selected, setSelected] = useState<MemoryItem | null>(null);

  // Inspector panel state
  const [inspectorTab, setInspectorTab] = useState<"detail" | "list" | "suggestions">("detail");
  const [listFilter, setListFilter] = useState<"all" | "fused" | "pinned" | "pending_confirm">("all");
  const [showWhy, setShowWhy] = useState(false);
  const [revising, setRevising] = useState(false);
  const [reviseText, setReviseText] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<MemoryItem | null>(null);

  // Memory Fusion interactive state
  const [fusionPickMode, setFusionPickMode] = useState(false);
  const [fusionDraftIds, setFusionDraftIds] = useState<string[]>([]);
  const [fusionModalConfig, setFusionModalConfig] = useState<{
    sourceIds: string[];
    topic?: string;
    summary?: string;
  } | null>(null);
  const [recentFusedId, setRecentFusedId] = useState<string | null>(null);

  // Quick Add Memory modal
  const [showAddModal, setShowAddModal] = useState(false);
  const [newMemText, setNewMemText] = useState("");
  const [newMemSpace, setNewMemSpace] = useState("personal");
  const [newMemKind, setNewMemKind] = useState("fact");

  const applyTheme = useCallback((t: string) => {
    const resolved = t === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", resolved);
  }, []);

  const refreshGraph = useCallback(
    async (spaceOverride?: string, queryOverride?: string) => {
      const sp = spaceOverride ?? activeSpace;
      const q = queryOverride ?? query;
      const g = await edcaApi.getMemoryGraph({ space: sp, q });
      setNodes(g.nodes);
      setEdges(g.edges);
      setSuggestions(g.suggestions);
      if (g.spaces.length > 0) setSpaces(g.spaces);
      setSelected((prev) => {
        if (!prev) return g.nodes[0] || null;
        return g.nodes.find((n) => n.memory_id === prev.memory_id) || g.nodes[0] || null;
      });
    },
    [activeSpace, query]
  );

  const refreshAll = useCallback(async () => {
    const [h, st] = await Promise.all([edcaApi.health(), edcaApi.getSettings()]);
    setHealth(h);
    applyTheme(st.settings?.theme || "dark");
    await refreshGraph();
  }, [applyTheme, refreshGraph]);

  useEffect(() => {
    initEndpoint()
      .then(refreshAll)
      .catch(() => {});
  }, []);

  useEffect(() => {
    refreshGraph(activeSpace, query).catch(() => {});
  }, [activeSpace, query, refreshGraph]);

  const spaceNameMap = useMemo(() => new Map(spaces.map((s) => [s.space_id, s.name])), [spaces]);
  const nodeMap = useMemo(() => new Map(nodes.map((n) => [n.memory_id, n])), [nodes]);

  const neighborNodes = useMemo(() => {
    if (!selected) return [];
    const seen = new Map<string, { node: MemoryItem; kind: GraphEdge["kind"]; shared: string[] }>();
    for (const e of edges) {
      if (e.source === selected.memory_id && nodeMap.has(e.target)) {
        seen.set(e.target, { node: nodeMap.get(e.target)!, kind: e.kind, shared: e.shared_terms });
      } else if (e.target === selected.memory_id && nodeMap.has(e.source)) {
        seen.set(e.source, { node: nodeMap.get(e.source)!, kind: e.kind, shared: e.shared_terms });
      }
    }
    return Array.from(seen.values()).slice(0, 6);
  }, [selected, edges, nodeMap]);

  const filteredListNodes = useMemo(() => {
    return nodes.filter((n) => {
      if (listFilter === "fused") return Boolean(n.is_fused || n.kind === "fused" || n.fusion);
      if (listFilter === "pinned") return n.pinned;
      if (listFilter === "pending_confirm") return n.status === "pending_confirm";
      return true;
    });
  }, [nodes, listFilter]);

  const toggleFusionPick = (id: string) => {
    setFusionDraftIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const openFusionModal = (ids?: string[], preset?: { topic?: string; summary?: string }) => {
    const targetIds = ids && ids.length >= 2 ? ids : fusionDraftIds;
    if (targetIds.length < 2) return;
    setFusionModalConfig({
      sourceIds: targetIds,
      topic: preset?.topic,
      summary: preset?.summary,
    });
  };

  const handleConfirmFusion = async (payload: {
    source_ids: string[];
    topic: string;
    summary: string;
    space_id: string;
    strategy: "merge_keep_sources" | "supersede_sources";
  }) => {
    const res = await edcaApi.fuseMemories(payload);
    setFusionModalConfig(null);
    setFusionDraftIds([]);
    setFusionPickMode(false);
    setRecentFusedId(res.memory.memory_id);
    await refreshGraph();
    setSelected(res.memory);
    setInspectorTab("detail");
    setNav("starfield");
  };

  const handleJumpToStar = (memoryId: string) => {
    const target = nodeMap.get(memoryId);
    if (target) {
      setSelected(target);
      setInspectorTab("detail");
      setNav("starfield");
    }
  };

  const handleSaveNewMemory = async () => {
    if (!newMemText.trim()) return;
    const res = await edcaApi.addMemory(newMemSpace, newMemText.trim(), newMemKind);
    setNewMemText("");
    setShowAddModal(false);
    await refreshGraph();
    if (res.memory) {
      setSelected(res.memory);
      setInspectorTab("detail");
      setNav("starfield");
    }
  };

  const modalSourceMemories = useMemo(() => {
    if (!fusionModalConfig) return [];
    return fusionModalConfig.sourceIds
      .map((id) => nodeMap.get(id))
      .filter((m): m is MemoryItem => Boolean(m));
  }, [fusionModalConfig, nodeMap]);

  return (
    <div className="obs-root">
      {/* Strict 3-Zone Top Navigation Bar */}
      <header className="obs-topbar">
        <button className="obs-brand" onClick={() => setNav("starfield")}>
          <img src="/icon.svg" alt="EDCA" width={24} height={24} style={{ borderRadius: 6, flexShrink: 0 }} />
          <span>EDCA</span>
        </button>

        <nav className="obs-nav" aria-label="主导航">
          {TOP_NAV.map(([key, label]) => (
            <button
              key={key}
              className={`obs-nav-link ${nav === key ? "active" : ""}`}
              onClick={() => {
                setNav(key);
                setDeleteTarget(null);
                if (key === "starfield" || key === "fusion") {
                  void refreshGraph();
                }
              }}
            >
              {label}
            </button>
          ))}
        </nav>

        <div className="obs-topbar-action">
          <button
            className="btn btn-primary"
            style={{ height: 34, fontSize: 13 }}
            onClick={() => {
              setNewMemSpace(activeSpace === "all" ? spaces[0]?.space_id || "personal" : activeSpace);
              setShowAddModal(true);
            }}
          >
            <Plus size={15} />
            记录记忆
          </button>
        </div>
      </header>

      <div className="obs-workspace">
        {/* VIEW 1: Neural Memory Starfield & Observatory Inspector */}
        {nav === "starfield" && (
          <div className="starfield-layout">
            <MemoryStarfield
              nodes={nodes}
              edges={edges}
              suggestions={suggestions}
              spaces={spaces}
              selectedId={selected?.memory_id || null}
              fusionDraftIds={fusionDraftIds}
              fusionPickMode={fusionPickMode}
              recentFusedId={recentFusedId}
              searchQuery={query}
              onSelectNode={(node) => {
                setSelected(node);
                setInspectorTab("detail");
                setShowWhy(false);
                setRevising(false);
                setDeleteTarget(null);
              }}
              onToggleFusionPick={toggleFusionPick}
              onSetFusionPickMode={setFusionPickMode}
              onOpenFusionModal={openFusionModal}
              onClearFusionDraft={() => setFusionDraftIds([])}
            />

            {/* Right Observatory Inspector */}
            <aside className="obs-inspector" aria-label="记忆检验与融合面板">
              <div className="obs-inspector-head">
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <div style={{ position: "relative", flex: 1, minWidth: 0 }}>
                    <Search
                      size={14}
                      style={{
                        position: "absolute",
                        left: 11,
                        top: "50%",
                        transform: "translateY(-50%)",
                        color: "var(--ink-muted)",
                        pointerEvents: "none",
                      }}
                    />
                    <input
                      className="search-input"
                      style={{ width: "100%", paddingLeft: 32, height: 36 }}
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      placeholder="搜一句话、线索或人名..."
                    />
                  </div>
                </div>

                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <select
                    className="space-select"
                    style={{ flex: 1, height: 34 }}
                    value={activeSpace}
                    onChange={(e) => setActiveSpace(e.target.value)}
                    aria-label="切换记忆空间"
                  >
                    <option value="all">全部空间（{nodes.length}）</option>
                    {spaces.map((s) => (
                      <option key={s.space_id} value={s.space_id}>
                        {s.name}
                      </option>
                    ))}
                  </select>
                  <button
                    className="btn"
                    style={{ height: 34, fontSize: 12, padding: "0 10px" }}
                    onClick={async () => {
                      await edcaApi.setPause(health?.is_paused ? "resume" : "manual");
                      await refreshAll();
                    }}
                  >
                    {health?.is_paused ? "恢复记录" : "暂停记录"}
                  </button>
                </div>

                <div className="tab-group" style={{ width: "100%", display: "grid", gridTemplateColumns: "1fr 1fr 1fr" }}>
                  <button
                    className={`tab-btn ${inspectorTab === "detail" ? "active" : ""}`}
                    onClick={() => setInspectorTab("detail")}
                  >
                    节点详情
                  </button>
                  <button
                    className={`tab-btn ${inspectorTab === "list" ? "active" : ""}`}
                    onClick={() => setInspectorTab("list")}
                  >
                    记忆索引
                  </button>
                  <button
                    className={`tab-btn ${inspectorTab === "suggestions" ? "active" : ""}`}
                    onClick={() => setInspectorTab("suggestions")}
                  >
                    融合发现 ({suggestions.length})
                  </button>
                </div>
              </div>

              <div className="obs-inspector-scroll">
                {inspectorTab === "detail" &&
                  (selected ? (
                    <>
                      <div>
                        <div className="meta-line" style={{ marginBottom: 8 }}>
                          <span style={{ color: selected.is_fused ? "var(--accent)" : "var(--ink-secondary)", fontWeight: 600 }}>
                            {getKindLabel(selected)}
                          </span>
                          <span className="meta-sep">·</span>
                          <span>{spaceNameMap.get(selected.space_id) || selected.space_id}</span>
                          <span className="meta-sep">·</span>
                          <span>{selected.source_agent}</span>
                          <span className="meta-sep">·</span>
                          <span className="mono">{selected.recorded_at.slice(0, 10)}</span>
                        </div>
                        <h3 style={{ margin: 0, fontSize: 16, fontWeight: 600, lineHeight: 1.5 }}>
                          {selected.pinned ? "★ " : ""}
                          {selected.summary}
                        </h3>
                      </div>

                      <div className="quote-box">
                        <div className="obs-section-title" style={{ marginBottom: 6 }}>
                          <span>原话出处</span>
                          <span className="mono">{selected.recorded_at.slice(0, 16).replace("T", " ")}</span>
                        </div>
                        <div>{selected.verbatim_quote}</div>
                      </div>

                      {selected.keywords.length > 0 && (
                        <div className="meta-line">
                          <span style={{ color: "var(--ink-secondary)" }}>语义线索：</span>
                          <span>{selected.keywords.join(" · ")}</span>
                        </div>
                      )}

                      {/* Fusion Lineage Section (if fused memory) */}
                      {selected.fusion && selected.fusion.sources.length > 0 && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                          <div className="obs-section-title">
                            <span style={{ display: "inline-flex", alignItems: "center", gap: 6, color: "var(--accent)" }}>
                              <Layers size={13} />
                              融合谱系（来自 {selected.fusion.sources.length} 条原话）
                            </span>
                            <span className="mono">{selected.fusion.fused_at.slice(0, 10)}</span>
                          </div>
                          {selected.fusion.sources.map((src) => (
                            <div
                              key={src.memory_id}
                              className="lineage-item"
                              onClick={() => handleJumpToStar(src.memory_id)}
                            >
                              <div className="meta-line" style={{ marginBottom: 3 }}>
                                <span>{src.source_agent}</span>
                                <span className="meta-sep">·</span>
                                <span className="mono">{src.recorded_at.slice(0, 10)}</span>
                              </div>
                              <div style={{ fontSize: 12.5, color: "var(--ink-primary)", lineHeight: 1.5 }}>
                                {src.verbatim_quote}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}

                      {/* Revision History */}
                      {selected.previous_version && (
                        <div className="quote-box" style={{ opacity: 0.85 }}>
                          <div className="obs-section-title" style={{ marginBottom: 4 }}>
                            <span>此前计划 / 旧版本</span>
                            <span className="mono">{selected.previous_version.recorded_at.slice(0, 10)}</span>
                          </div>
                          <div style={{ fontSize: 13, color: "var(--ink-secondary)", textDecoration: "line-through" }}>
                            {selected.previous_version.summary}
                          </div>
                        </div>
                      )}

                      {/* Primary Node Actions */}
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                        <button
                          className={`btn ${fusionDraftIds.includes(selected.memory_id) ? "btn-primary" : ""}`}
                          style={{ height: 32, fontSize: 12.5 }}
                          onClick={() => {
                            toggleFusionPick(selected.memory_id);
                            setFusionPickMode(true);
                          }}
                        >
                          <GitMerge size={13} />
                          {fusionDraftIds.includes(selected.memory_id) ? "已选入融合" : "选入融合"}
                        </button>
                        <button
                          className="btn"
                          style={{ height: 32, fontSize: 12.5 }}
                          onClick={async () => {
                            await edcaApi.pinMemory(
                              selected.memory_id,
                              !selected.pinned,
                              selected.status === "pending_confirm"
                            );
                            await refreshGraph();
                          }}
                        >
                          <Pin size={13} />
                          {selected.pinned ? "取消固定" : "固定"}
                        </button>
                        <button
                          className="btn"
                          style={{ height: 32, fontSize: 12.5 }}
                          onClick={() => {
                            setRevising(true);
                            setReviseText(selected.summary);
                          }}
                        >
                          修正
                        </button>
                        <button
                          className="btn btn-danger"
                          style={{ height: 32, fontSize: 12.5 }}
                          onClick={() => setDeleteTarget(selected)}
                        >
                          <Trash2 size={13} />
                          删除
                        </button>
                      </div>

                      {revising && (
                        <div className="quote-box" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                          <textarea
                            rows={3}
                            value={reviseText}
                            onChange={(e) => setReviseText(e.target.value)}
                            style={{
                              width: "100%",
                              padding: 8,
                              borderRadius: 6,
                              border: "1px solid var(--border-strong)",
                              background: "var(--bg-panel)",
                              color: "var(--ink-primary)",
                              fontSize: 13,
                            }}
                          />
                          <div style={{ display: "flex", gap: 8 }}>
                            <button
                              className="btn btn-primary"
                              style={{ height: 30, fontSize: 12 }}
                              onClick={async () => {
                                const r = await edcaApi.reviseMemory(selected.memory_id, reviseText);
                                setRevising(false);
                                await refreshGraph();
                                if (r.memory) setSelected(r.memory);
                              }}
                            >
                              保存新版本
                            </button>
                            <button className="btn" style={{ height: 30, fontSize: 12 }} onClick={() => setRevising(false)}>
                              取消
                            </button>
                          </div>
                        </div>
                      )}

                      {deleteTarget && (
                        <div className="quote-box" style={{ borderColor: "var(--status-err)", display: "flex", flexDirection: "column", gap: 8 }}>
                          <strong style={{ color: "var(--status-err)", fontSize: 13 }}>确认删除方式</strong>
                          <div style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
                            仅移除记忆会保留原始消息并阻止再生成；同时删除原文会彻底抹除对应对话记录。
                          </div>
                          <button
                            className="btn"
                            style={{ height: 32, fontSize: 12 }}
                            onClick={async () => {
                              await edcaApi.deleteMemory(deleteTarget.memory_id, "memory_only");
                              setDeleteTarget(null);
                              setSelected(null);
                              await refreshGraph();
                            }}
                          >
                            仅移除记忆（保留原文）
                          </button>
                          <button
                            className="btn btn-danger"
                            style={{ height: 32, fontSize: 12 }}
                            onClick={async () => {
                              await edcaApi.deleteMemory(deleteTarget.memory_id, "memory_and_source");
                              setDeleteTarget(null);
                              setSelected(null);
                              await refreshGraph();
                            }}
                          >
                            同时删除原文并禁止再生成
                          </button>
                          <button className="btn btn-ghost" style={{ height: 28, fontSize: 12 }} onClick={() => setDeleteTarget(null)}>
                            取消
                          </button>
                        </div>
                      )}

                      {/* Associative Neighbors in Graph */}
                      {neighborNodes.length > 0 && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                          <div className="obs-section-title">
                            <span>关联记忆星辰（{neighborNodes.length}）</span>
                          </div>
                          {neighborNodes.map(({ node, kind, shared }) => (
                            <div
                              key={node.memory_id}
                              className="lineage-item"
                              onClick={() => setSelected(node)}
                            >
                              <div className="meta-line" style={{ marginBottom: 3 }}>
                                <span style={{ color: kind === "fusion" ? "var(--accent)" : "var(--ink-secondary)" }}>
                                  {kind === "fusion" ? "融合关联" : kind === "cross_agent" ? "跨端语义" : "概念关联"}
                                </span>
                                {shared.length > 0 && (
                                  <>
                                    <span className="meta-sep">·</span>
                                    <span>{shared.slice(0, 3).join(" / ")}</span>
                                  </>
                                )}
                              </div>
                              <div style={{ fontSize: 12.5, lineHeight: 1.5 }}>{node.summary}</div>
                            </div>
                          ))}
                        </div>
                      )}

                      {/* Cross-Agent Delivery Audit */}
                      {selected.deliveries.length > 0 && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                          <button
                            className="btn"
                            style={{ width: "100%", justifyContent: "space-between", height: 34 }}
                            onClick={() => setShowWhy((v) => !v)}
                          >
                            <span>跨 Agent 交付记录（{selected.deliveries.length} 次）</span>
                            <span style={{ color: "var(--ink-muted)" }}>{showWhy ? "收起" : "展开"}</span>
                          </button>
                          {showWhy &&
                            selected.deliveries.map((d) => (
                              <div key={d.delivery_id} className="quote-box" style={{ padding: "10px 12px", fontSize: 12.5 }}>
                                <div className="meta-line" style={{ marginBottom: 4 }}>
                                  <strong style={{ color: "var(--ink-primary)" }}>{d.agent_type}</strong>
                                  <span className="meta-sep">·</span>
                                  <span className="mono">{d.delivered_at.slice(5, 16).replace("T", " ")}</span>
                                </div>
                                <div style={{ color: "var(--ink-secondary)" }}>触发问题：{d.query_preview}</div>
                              </div>
                            ))}
                        </div>
                      )}
                    </>
                  ) : (
                    <div style={{ padding: "40px 12px", textAlign: "center", color: "var(--ink-muted)" }}>
                      点击左侧星海中的任意记忆节点，即可查看原话出处、关联网络与融合谱系。
                    </div>
                  ))}

                {inspectorTab === "list" && (
                  <>
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                      {(
                        [
                          ["all", "全部"],
                          ["fused", "已融合"],
                          ["pinned", "已固定"],
                          ["pending_confirm", "待确认"],
                        ] as const
                      ).map(([k, lbl]) => (
                        <button
                          key={k}
                          className={`tab-btn ${listFilter === k ? "active" : ""}`}
                          style={{ border: "1px solid var(--border-hairline)" }}
                          onClick={() => setListFilter(k)}
                        >
                          {lbl}
                        </button>
                      ))}
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                      {filteredListNodes.map((m) => (
                        <div
                          key={m.memory_id}
                          className={`lineage-item ${selected?.memory_id === m.memory_id ? "selected" : ""}`}
                          style={{
                            borderColor: selected?.memory_id === m.memory_id ? "var(--accent)" : undefined,
                          }}
                          onClick={() => {
                            setSelected(m);
                            setInspectorTab("detail");
                          }}
                        >
                          <div className="meta-line" style={{ marginBottom: 4 }}>
                            <span style={{ color: m.is_fused ? "var(--accent)" : "var(--ink-secondary)" }}>
                              {getKindLabel(m)}
                            </span>
                            <span className="meta-sep">·</span>
                            <span>{m.source_agent}</span>
                            <span className="meta-sep">·</span>
                            <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                          </div>
                          <div style={{ fontSize: 13, fontWeight: 500, lineHeight: 1.5 }}>{m.summary}</div>
                        </div>
                      ))}
                    </div>
                  </>
                )}

                {inspectorTab === "suggestions" && (
                  <>
                    <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
                      系统根据语义重叠度与跨端线索自动发现可融合的记忆簇，融合后会在星海中心生成带完整原话谱系的新主星。
                    </div>
                    {suggestions.length === 0 ? (
                      <div style={{ padding: "32px 12px", textAlign: "center", color: "var(--ink-muted)" }}>
                        暂无新的自动融合推荐。你可以在星海右上角点击「圈选融合」自由选择任意 2 条记忆。
                      </div>
                    ) : (
                      suggestions.map((sug) => (
                        <div key={sug.id} className="suggestion-card">
                          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                            <Sparkles size={14} color="var(--accent)" />
                            <strong style={{ fontSize: 13.5 }}>{sug.topic}</strong>
                          </div>
                          <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.55 }}>{sug.reason}</div>
                          <div style={{ display: "flex", gap: 8, marginTop: 4 }}>
                            <button
                              className="btn btn-primary"
                              style={{ height: 30, fontSize: 12, flex: 1 }}
                              onClick={() =>
                                openFusionModal(sug.memory_ids, {
                                  topic: sug.topic,
                                  summary: sug.proposed_summary,
                                })
                              }
                            >
                              <GitMerge size={13} />
                              立即融合（{sug.memory_ids.length} 条）
                            </button>
                            <button
                              className="btn"
                              style={{ height: 30, fontSize: 12 }}
                              onClick={() => {
                                setFusionDraftIds(sug.memory_ids);
                                setFusionPickMode(true);
                              }}
                            >
                              在星海预览
                            </button>
                          </div>
                        </div>
                      ))
                    )}
                  </>
                )}
              </div>
            </aside>
          </div>
        )}

        {/* VIEW 2: Memory Fusion Workbench */}
        {nav === "fusion" && (
          <FusionWorkbenchPage
            nodes={nodes}
            suggestions={suggestions}
            spaces={spaces}
            onOpenFusionModal={openFusionModal}
            onJumpToStar={handleJumpToStar}
          />
        )}

        {/* VIEW 3: Sessions & LLM Curation */}
        {nav === "sessions" && (
          <div style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0, overflow: "hidden" }}>
            <div
              style={{
                padding: "10px 28px",
                background: "var(--bg-panel)",
                borderBottom: "1px solid var(--border-hairline)",
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 12,
              }}
            >
              <div className="tab-group">
                <button
                  className={`tab-btn ${sessionSubTab === "sessions" ? "active" : ""}`}
                  onClick={() => setSessionSubTab("sessions")}
                >
                  已归档会话
                </button>
                <button
                  className={`tab-btn ${sessionSubTab === "curate" ? "active" : ""}`}
                  onClick={() => setSessionSubTab("curate")}
                >
                  大模型整理
                </button>
              </div>
              <select
                className="space-select"
                style={{ width: 180, height: 32 }}
                value={activeSpace}
                onChange={(e) => setActiveSpace(e.target.value)}
                disabled={sessionSubTab === "curate"}
              >
                <option value="all">全部空间</option>
                {spaces.map((s) => (
                  <option key={s.space_id} value={s.space_id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </div>
            {sessionSubTab === "sessions" ? (
              <SessionsPage
                key={activeSpace}
                space={activeSpace}
                onCurate={(space, id) => {
                  setActiveSpace(space);
                  setInitialSession(id);
                  setSessionSubTab("curate");
                }}
              />
            ) : (
              <CuratorPage
                key={health?.active_db_mode}
                initialSession={initialSession}
                activeSpace={activeSpace}
                paused={!!(health?.is_paused || health?.private_mode)}
                spaces={spaces}
                onSaved={(space) => {
                  setActiveSpace(space);
                  setInitialSession(undefined);
                }}
                onOpen={() => {
                  setNav("starfield");
                  void refreshGraph();
                }}
              />
            )}
          </div>
        )}

        {/* VIEW 4: Connections */}
        {nav === "connections" && <ConnectionsPage />}

        {/* VIEW 5: Settings */}
        {nav === "settings" && <SettingsPage onThemeChange={applyTheme} />}
      </div>

      {/* Memory Fusion Modal */}
      {fusionModalConfig && modalSourceMemories.length >= 2 && (
        <FusionModal
          sourceMemories={modalSourceMemories}
          spaces={spaces}
          initialTopic={fusionModalConfig.topic}
          initialSummary={fusionModalConfig.summary}
          onClose={() => setFusionModalConfig(null)}
          onConfirm={handleConfirmFusion}
        />
      )}

      {/* Quick Add Memory Modal */}
      {showAddModal && (
        <div className="modal-backdrop" onClick={() => setShowAddModal(false)}>
          <div
            className="modal-dialog"
            style={{ width: "min(560px, 94vw)" }}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-label="记录新记忆"
          >
            <div className="modal-header">
              <div>
                <strong style={{ fontSize: 16.5 }}>记录一条新记忆</strong>
                <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", marginTop: 3 }}>
                  保存后将自动提取语义线索，并点亮在星海图谱中建立关联。
                </div>
              </div>
              <button className="modal-close-btn" aria-label="关闭" onClick={() => setShowAddModal(false)}>
                ×
              </button>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
                  归属空间
                  <select className="space-select" value={newMemSpace} onChange={(e) => setNewMemSpace(e.target.value)}>
                    {spaces.map((s) => (
                      <option key={s.space_id} value={s.space_id}>
                        {s.name}
                      </option>
                    ))}
                  </select>
                </label>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
                  记忆类型
                  <select className="space-select" value={newMemKind} onChange={(e) => setNewMemKind(e.target.value)}>
                    <option value="decision">项目决定</option>
                    <option value="fact">事实知识</option>
                    <option value="experience">经历片段</option>
                    <option value="preference">偏好态度</option>
                    <option value="plan">计划目标</option>
                  </select>
                </label>
              </div>
              <textarea
                rows={4}
                value={newMemText}
                onChange={(e) => setNewMemText(e.target.value)}
                placeholder="记下一条决定、偏好、经历或项目结论..."
                style={{
                  width: "100%",
                  padding: "10px 12px",
                  borderRadius: 8,
                  border: "1px solid var(--border-hairline)",
                  background: "var(--bg-app)",
                  color: "var(--ink-primary)",
                  fontSize: 13.5,
                  lineHeight: 1.65,
                }}
              />
              <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                <button className="btn" onClick={() => setShowAddModal(false)}>
                  取消
                </button>
                <button className="btn btn-primary" disabled={!newMemText.trim()} onClick={handleSaveNewMemory}>
                  保存到星海
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
