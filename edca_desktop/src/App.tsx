import {BriefNotice} from "./DailyPage";
import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  Check,
  Edit3,
  GitMerge,
  PanelRightClose,
  Pin,
  Plus,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import {
  CURATION_STATUS_LABELS,
  edcaApi,
  type FusionSubmission,
  FusionSuggestion,
  GraphEdge,
  type GraphMatch,
  initEndpoint,
  MemoryItem,
  RECOMMENDED_CATEGORIES,
} from "./api/edcaClient";
import { KindFilter, MemoryStarfield, getClusterKey, getKindLabel } from "./components/MemoryStarfield";
import { MemoryIndex, initialIndex } from "./components/MemoryIndex";
import { FusionLineage } from "./components/FusionLineage";
import { assessmentLabel, fusionSelection, fusionSpaces, isFusionSource, MAX_FUSION_SOURCES } from "./components/fusion";
import { kinds } from "./components/constellation";
import type { SettingsToolKey } from "./pages/SettingsPage";
import { SkydiveControl } from "./skydive/SkydiveControl";
import { reloadAssistant, type SettingsTarget } from "./skydive/state";

const ConflictReview = lazy(() => import("./components/ConflictReview").then(m => ({ default: m.ConflictReview })));
const FusionModal = lazy(() => import("./components/FusionModal").then((m) => ({ default: m.FusionModal })));
const FusionWorkbenchPage = lazy(() => import("./pages/FusionWorkbenchPage").then((m) => ({ default: m.FusionWorkbenchPage })));
const ConnectionsPage = lazy(() => import("./pages/ConnectionsPage").then((m) => ({ default: m.ConnectionsPage })));
const DeviceLinkPage = lazy(() => import("./pages/DeviceLinkPage").then((m) => ({ default: m.DeviceLinkPage })));
const ToolLibrary = lazy(() => import("./pages/ToolLibrary"));
const WorkflowPage = lazy(() => import("./pages/WorkflowPage"));
const ToolsPage = lazy(() => import("./pages/ToolsPage"));
const GroupChatPage = lazy(() => import("./pages/GroupChatPage").then((m) => ({ default: m.GroupChatPage })));
const ExperienceCenter = lazy(() => import("./pages/ExperienceCenter").then(m=>({default:m.ExperienceCenter})));

const UsagePage = lazy(() => import("./pages/UsagePage").then((m) => ({ default: m.UsagePage })));
const SessionsPage = lazy(() => import("./pages/SessionsPage").then((m) => ({ default: m.SessionsPage })));
const SettingsPage = lazy(() => import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage })));
const CuratorPage = lazy(() => import("./pages/CuratorPage").then((m) => ({ default: m.CuratorPage })));
const ReCuratePage = lazy(() => import("./pages/ReCuratePage").then((m) => ({ default: m.ReCuratePage })));

const LazyFallback: React.FC = () => (
  <div className="obs-lazy-fallback" role="status" aria-live="polite">
    <div className="obs-lazy-orb" />
    <span>正在加载视图…</span>
  </div>
);

const TOP_NAV = [
  ["starfield", "记忆星空"],
  ["groups", "群聊协作"],
  ["workflows", "工作流"],
  ["tools", "工具库"],
  ["experience", "经验中心"],
  ["usage", "用量统计"],
  ["device-link", "设备互联"],
  ["connections", "连接"],
  ["settings", "设置"],
] as const;

type NavKey = (typeof TOP_NAV)[number][0];

const SETTINGS_TOOL_META: Record<SettingsToolKey, { title: string; hint: string }> = {
  fusion: {
    title: "融合工坊",
    hint: "核对同一空间的来源，保存可追溯的摘要。",
  },
  sessions: {
    title: "已归档会话（原文底稿）",
    hint: "查看已脱敏的原始对话全文，支持搜索原话、单句存记忆、排除或级联删除。",
  },
  curate: {
    title: "大模型离线整理",
    hint: "日常新对话已由 Agent 实时写入；此处用于将导入旧会话、漏记对话或外部粘贴内容交由大模型补提炼。",
  },
  recurate: {
    title: "历史记忆批量重整",
    hint: "批量重写旧记忆的语义关键词、九大分类与核心实体，支持差异预览与一键回滚。",
  },
};

export const App: React.FC = () => {
  const [studyOpen, setStudyOpen] = useState(false);
  const [nav, setNav] = useState<NavKey>(window.location.hash === "#tools" ? "tools" : window.location.hash === "#workflows" ? "workflows" : "starfield");
  const workflowDirty = useRef(false);
  const leaveWorkflow = useCallback(() => {
    if (!workflowDirty.current) return true;
    if (!window.confirm("离开会丢失尚未保存的工作流修改，确定离开？")) return false;
    workflowDirty.current = false;
    return true;
  }, []);
  const [settingsTool, setSettingsTool] = useState<SettingsToolKey | null>(null);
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
  const [graphSuggestions, setSuggestions] = useState<FusionSuggestion[]>([]);
  const [selection, setSelected] = useState<MemoryItem | null>(null);
  const [detail, setDetail] = useState<{ node: MemoryItem; row?: MemoryItem; error?: string } | null>(null);
  const [detailAttempt, retryDetail] = useState(0);
  const selected = (detail && detail.node === selection && detail.row) || selection;

  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [fusionView, setFusionView] = useState(false);
  const [graphState, setGraphState] = useState<"loading" | "ready" | "error">("loading");
  const [connected, setConnected] = useState(false);
  const graphRequest = useRef(0);
  const graphAbort = useRef<AbortController | null>(null);
  const hasLoadedGraph = useRef(false);
  const graphRevision = useRef("");
  const [matches, setMatches] = useState<Map<string, GraphMatch>>(new Map());
  const skipInitialScopeFetch = useRef(false);
  const scope = useRef({ space: activeSpace, q: query });
  // Inspector panel
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [inspectorTab, setInspectorTab] = useState<"detail" | "list" | "suggestions">("detail");
  const [indexState, setIndexState] = useState(initialIndex);
  const [showWhy, setShowWhy] = useState(false);
  const [revising, setRevising] = useState<{ id: string; revision: string } | null>(null);
  const mutationId = useRef(0);
  const [mutating, setMutating] = useState(false);
  const [actionError, setActionError] = useState("");
  const [reviseText, setReviseText] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<MemoryItem | null>(null);
  const selectedFusion = selected && (!!selected.fusion || getClusterKey(selected) === "fused");
  const removingFusion = deleteTarget && (!!deleteTarget.fusion || getClusterKey(deleteTarget) === "fused");

  // Inline semantic tags & metadata editor
  const [editingMeta, setEditingMeta] = useState(false);
  const [editKeywords, setEditKeywords] = useState<string[]>([]);
  const [newTagInput, setNewTagInput] = useState("");
  const [editCategory, setEditCategory] = useState("其他事实");
  const [editImportance, setEditImportance] = useState("0.7");
  const [editEntitiesText, setEditEntitiesText] = useState("");
  const [metaSaving, setMetaSaving] = useState(false);
  const [metaError, setMetaError] = useState("");

  // Memory Fusion interactive state
  const [fusionPickMode, setFusionPickMode] = useState(false);
  const [draft, setDraft] = useState({ ids: [] as string[], note: "" });
  const fusionDraftIds = draft.ids;
  const setFusionDraftIds = (ids: string[]) => setDraft({ ids, note: "" });
  const [comparison, setComparison] = useState<{ space: string; memory: string } | null>(null);
  const canCompare = !!health && health.device_role !== "client" && health.active_db_mode !== "demo";
  const [fusionModalIds, setFusionModalIds] = useState<string[] | null>(null);
  const [recentFusedId, setRecentFusedId] = useState<string | null>(null);

  // Quick Add Memory modal
  const [showAddModal, setShowAddModal] = useState(false);
  const [newMemText, setNewMemText] = useState("");
  const [newMemSpace, setNewMemSpace] = useState("personal");
  const [newMemKind, setNewMemKind] = useState("fact");
  const [newMemCategory, setNewMemCategory] = useState("其他事实");
  const [newMemTags, setNewMemTags] = useState("");

  const [settingsJump, setSettingsJump] = useState<{ target: SettingsTarget } | null>(null);
  const openSkydiveSettings = useCallback((target: SettingsTarget) => {
    if (!leaveWorkflow()) return;
    setStudyOpen(false);
    setNav("settings");
    setSettingsTool(null);
    setSettingsJump({target});
  }, [leaveWorkflow]);

  const [theme, applyTheme] = useState<string | null>(null);
  React.useLayoutEffect(() => {
    if (!theme) return;
    const system = window.matchMedia("(prefers-color-scheme: light)");
    const sync = () => {
      const light = theme === "light" || (theme === "system" && system.matches);
      document.documentElement.dataset.theme = light ? "light" : "dark";
    };
    sync();
    try { localStorage.setItem("edca.appearance", theme); } catch { /* Storage may be disabled. */ }
    if (theme !== "system") return;
    system.addEventListener("change", sync);
    return () => system.removeEventListener("change", sync);
  }, [theme]);

  const changingHost = useRef(false);
  const clearMemoryView = useCallback((reset: boolean) => {
    graphRequest.current++;
    graphAbort.current?.abort();
    graphRevision.current = "";
    hasLoadedGraph.current = false;
    setMatches(new Map());
    setNodes([]); setEdges([]); setSuggestions([]); setSelected(null);
    setDetail(null); setDeleteTarget(null); setRevising(null); setReviseText("");
    mutationId.current++; setMutating(false); setActionError("");
    setInspectorOpen(false); setInspectorTab("detail"); setShowWhy(false);
    setIndexState(initialIndex); setEditingMeta(false); setEditKeywords([]);
    setNewTagInput(""); setEditEntitiesText(""); setMetaError("");
    setDraft({ ids: [], note: "" }); setFusionPickMode(false);
    setFusionModalIds(null); setRecentFusedId(null); setComparison(null);
    setKindFilter("all"); setFusionView(false);
    if (reset) {
      setSpaces([]);
      setShowAddModal(false); setNewMemText(""); setNewMemTags(""); setNewMemSpace("personal");
      // Replace the ref in the same tick. React may render the old scope
      // until the next commit, even after the backend has switched hosts.
      scope.current = { space: "all", q: "" };
      setQuery(""); setActiveSpace("all");
    }
  }, []);

  const refreshGraph = useCallback(async (opts?: { silent?: boolean, afterRevision?: {oldId: string, newId: string, ticket: number} }) => {
    if (changingHost.current) return;
    const params = scope.current;
    const request = ++graphRequest.current;
    graphAbort.current?.abort();
    const ctrl = new AbortController();
    graphAbort.current = ctrl;
    if (!opts?.silent) setGraphState("loading");
    try {
      const g = await edcaApi.refreshMemoryGraph(params, graphRevision.current, ctrl.signal);
      if (request !== graphRequest.current || params !== scope.current) return;
      if ("matches" in g) {
        if (!graphRevision.current || g.revision !== graphRevision.current) throw new Error("graph_revision_mismatch");
        setMatches(new Map(g.matches.map(m => [m.memory_id, m])));
        setGraphState("ready");
        return;
      }
      hasLoadedGraph.current = true;
      graphRevision.current = g.stats.revision || "";
      setMatches(new Map(g.nodes.filter(n => n.match_score).map(n => [n.memory_id, {
        memory_id: n.memory_id, match_score: n.match_score || 0, match_clues: n.match_clues || [],
      }])));
      setNodes(g.nodes);
      setEdges(g.edges);
      setSuggestions(g.suggestions);
      setSpaces(g.spaces);
      const move = opts?.afterRevision;
      const activeEdit = move && move.ticket === mutationId.current ? move : undefined;
      setSelected(prev => {
        if (!prev) return null;
        const id = activeEdit?.oldId === prev.memory_id ? activeEdit.newId : prev.memory_id;
        return g.nodes.find(n => n.memory_id === id) ?? null;
      });
      setGraphState("ready");
      return g.nodes;
    } catch (err: any) {
      if (err?.name === "AbortError" || ctrl.signal.aborted) return;
      if (request !== graphRequest.current || params !== scope.current) return;
      const denied = [401, 403, 409].includes(err?.status) || err?.code === "scope_changed";
      if (denied || !opts?.silent) {
        clearMemoryView(denied);
        setGraphState("error");
      }
    }
  }, [clearMemoryView]);

  const refreshStatus = useCallback(async () => {
    const [h, st] = await Promise.all([edcaApi.health(), edcaApi.getSettings()]);
    setHealth(h);
    applyTheme(st.settings?.theme || "dark");
  }, [applyTheme]);

  const refreshAll = useCallback(async () => {
    await Promise.all([refreshStatus(), refreshGraph()]);
  }, [refreshStatus, refreshGraph]);

  const onDeviceChanged = useCallback((phase: "start" | "ready" | "sync") => {
    if (phase === "start") {
      changingHost.current = true;
      clearMemoryView(true);
      setGraphState("loading");
      return;
    }
    if (phase === "ready") changingHost.current = false;
    void refreshGraph();
    void refreshStatus().catch(() => setHealth(null));
  }, [clearMemoryView, refreshGraph, refreshStatus]);

  const connect = useCallback(async () => {
    setGraphState("loading");
    try {
      await initEndpoint();
      skipInitialScopeFetch.current = true;
      setConnected(true);
      await Promise.all([refreshStatus(), refreshGraph()]);
    } catch {
      setHealth(null);
      setGraphState("error");
    }
  }, [refreshStatus, refreshGraph]);

  useEffect(() => { void connect(); }, [connect]);

  useEffect(() => {
    const w = window as unknown as {
      __EDCA_TRAY_ACTION__?: (mode: "15m" | "manual" | "private" | "resume" | "desktop_longlong") => void;
    };
    w.__EDCA_TRAY_ACTION__ = (mode) => {
      if (mode === "desktop_longlong") {
        openSkydiveSettings("skydive-settings");
        void edcaApi.skydiveToggle(true).then(() => reloadAssistant()).catch(() => {
          window.dispatchEvent(new CustomEvent("edca:skydive-open"));
        });
        return;
      }
      edcaApi
        .setPause(mode)
        .then(() => refreshAll())
        .catch(() => {});
    };
    return () => {
      delete w.__EDCA_TRAY_ACTION__;
    };
  }, [refreshAll, openSkydiveSettings]);

  useEffect(() => {
    const switched = activeSpace !== scope.current.space;
    const prevQ = scope.current.q;
    // The initial request still owns this scope when only "connected" changes.
    if (switched || prevQ !== query.trim()) {
      scope.current = { space: activeSpace, q: query.trim() };
    }
    if (switched) clearMemoryView(false);
    if (!connected) return;
    if (skipInitialScopeFetch.current && !switched && prevQ === scope.current.q) {
      skipInitialScopeFetch.current = false;
      return;
    }
    skipInitialScopeFetch.current = false;
    setGraphState("loading");
    // MemorySearch only publishes a settled draft, Enter, or an explicit clear.
    void refreshGraph();
    return () => { graphRequest.current++; graphAbort.current?.abort(); };
  }, [activeSpace, query, connected, refreshGraph, clearMemoryView]);

  useEffect(() => {
    setDetail(null);
    if (nav !== "starfield" || !inspectorOpen || inspectorTab !== "detail" || !selection?.detail_deferred) return;
    const ctrl = new AbortController();
    void edcaApi.memoryDetail(selection.memory_id, ctrl.signal).then(({ memories }) => {
      if (ctrl.signal.aborted) return;
      const row = memories?.length === 1 ? memories[0] : null;
      if (!row || row.memory_id !== selection.memory_id || row.space_id !== selection.space_id ||
          !selection.revision || row.revision !== selection.revision) {
        // Deletion, changed permissions, or edits between the graph and the
        // on-demand detail. An old node is not authority to present a quote.
        graphRevision.current = "";
        setSelected(prev => prev === selection ? null : prev);
        void refreshGraph();
        return;
      }
      setDetail({ node: selection, row: { ...selection, ...row, deliveries: row.deliveries ?? [],
        detail_deferred: false } });
    }).catch(err => {
      if (ctrl.signal.aborted) return;
      if ([401, 403, 409].includes(err?.status)) {
        clearMemoryView(true); setGraphState("error");
      } else {
        setDetail({ node: selection, error: "原文暂时不可用" });
      }
    });
    return () => ctrl.abort();
  }, [selection, inspectorTab, inspectorOpen, nav, detailAttempt, clearMemoryView, refreshGraph]);

  // A secondary computer may have had its grant revoked while out of focus.
  useEffect(() => {
    if (health?.device_role !== "client" || !connected ||
        (nav !== "starfield" && !(nav === "settings" && settingsTool === "fusion"))) return;
    const recheck = () => { if (!document.hidden) void refreshGraph({ silent: hasLoadedGraph.current }); };
    window.addEventListener("focus", recheck);
    return () => window.removeEventListener("focus", recheck);
  }, [health?.device_role, connected, nav, settingsTool, refreshGraph]);

  const spaceNameMap = useMemo(() => new Map(spaces.map((s) => [s.space_id, s.name])), [spaces]);
  const nodeMap = useMemo(() => new Map(nodes.map((n) => [n.memory_id, n])), [nodes]);
  const allowedFusionSpaces = useMemo(() => fusionSpaces(spaces), [spaces]);
  const suggestions = useMemo(() => graphSuggestions.filter(s =>
    allowedFusionSpaces.has(s.space_id) && fusionSelection(s.memory_ids, nodeMap, s.space_id).length > 0
  ), [graphSuggestions, allowedFusionSpaces, nodeMap]);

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

  const graphResults = useMemo(() => {
    const fusionIds = new Set(fusionDraftIds);
    if (fusionView) {
      for (const s of suggestions) for (const id of s.memory_ids) fusionIds.add(id);
      for (const e of edges) if (e.kind === "fusion") { fusionIds.add(e.source); fusionIds.add(e.target); }
    }
    const searching = !!query.trim();
    return nodes.filter(n => {
      const key = getClusterKey(n);
      if (kindFilter !== "all" && key !== kindFilter) return false;
      if (fusionView && key !== "fused" && !fusionIds.has(n.memory_id)) return false;
      return !searching || (graphState === "ready" && matches.has(n.memory_id));
    }).sort((a, b) => (searching ? (matches.get(b.memory_id)?.match_score || 0) - (matches.get(a.memory_id)?.match_score || 0) : 0) ||
      b.recorded_at.localeCompare(a.recorded_at));
  }, [nodes, kindFilter, query, fusionView, edges, suggestions, fusionDraftIds, graphState, matches]);

  useEffect(() => {
    setIndexState(state => state.page === 0 ? state : {...state, page:0});
  }, [kindFilter, fusionView, activeSpace]);

  useEffect(() => {
    mutationId.current++;
    setMutating(false);
    setRevising(null);
    setReviseText("");
    setActionError("");
  }, [selection?.memory_id]);

  const changeSelected = async (action: "pin" | "confirm" | "revise") => {
    if (!selected || mutating || changingHost.current) return;
    if (action === "revise" && (!revising || revising.id !== selected.memory_id ||
        revising.revision !== selected.revision || !reviseText.trim())) return;
    const originalScope = scope.current;
    const ticket = ++mutationId.current;
    setMutating(true);
    setActionError("");
    try {
      const result = action === "revise"
        ? await edcaApi.reviseMemory(selected.memory_id, reviseText.trim(), selected.revision)
        : await edcaApi.pinMemory(selected.memory_id, action === "pin" ? !selected.pinned : undefined,
            action === "confirm", selected.revision);
      if (ticket !== mutationId.current || scope.current !== originalScope || changingHost.current) {
        if (scope.current === originalScope && !changingHost.current) void refreshGraph({ silent: true });
        return;
      }
      setRevising(null);
      setReviseText("");
      graphRevision.current = "";
      await refreshGraph(action === "revise" ? {
        afterRevision: { oldId: selected.memory_id, newId: result.memory.memory_id, ticket },
      } : undefined);
    } catch (err: any) {
      if (ticket === mutationId.current) {
        setActionError(err?.status === 409 ? "记录或关联已变化，请重新核对。" : "未能保存，请检查连接后重试。");
        if (err?.status === 409) void refreshGraph({ silent: true });
      }
    } finally {
      if (ticket === mutationId.current) setMutating(false);
    }
  };

  const inspectNode = (node: MemoryItem) => {
    setSelected(node);
    setInspectorTab("detail");
    setInspectorOpen(true);
    setShowWhy(false);
    setRevising(null);
    setEditingMeta(false);
    setDeleteTarget(null);
  };

  const startEditMeta = (mem: MemoryItem) => {
    setEditKeywords([...(mem.keywords || [])]);
    setNewTagInput("");
    setEditCategory(mem.category || getKindLabel(mem));
    setEditImportance(mem.importance != null ? String(mem.importance) : "0.7");
    setEditEntitiesText((mem.entities || []).join(", "));
    setMetaError("");
    setEditingMeta(true);
  };

  const handleAddEditTag = () => {
    const clean = newTagInput.trim();
    if (!clean) return;
    if (editKeywords.length >= 8) {
      setMetaError("语义标签最多保留 8 个，请先移除不需要的标签。");
      return;
    }
    if (editKeywords.some((k) => k.toLowerCase() === clean.toLowerCase())) {
      setNewTagInput("");
      return;
    }
    setEditKeywords((prev) => [...prev, clean]);
    setNewTagInput("");
    setMetaError("");
  };

  const handleSaveEditMeta = async () => {
    if (!selected || selectedFusion) return;
    setMetaSaving(true);
    setMetaError("");
    try {
      const imp = Number.parseFloat(editImportance);
      const entities = editEntitiesText
        .split(/[,，、;；]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .slice(0, 8);
      const res = await edcaApi.updateMemoryMetadata(selected.memory_id, {
        keywords: editKeywords,
        category: editCategory,
        importance: Number.isFinite(imp) ? Math.max(0, Math.min(1, imp)) : null,
        entities,
        curation_status: "user_confirmed",
      });
      setEditingMeta(false);
      const fresh = await refreshGraph();
      if (fresh && res.memory) setSelected(fresh.find(m => m.memory_id === res.memory.memory_id) ?? null);
    } catch (err) {
      setMetaError(err instanceof Error ? err.message : "保存语义标签失败");
    } finally {
      setMetaSaving(false);
    }
  };

  const toggleFusionPick = (id: string) => {
    setDraft(({ ids }) => {
      if (ids.includes(id)) return { ids: ids.filter(x => x !== id), note: "" };
      const m = nodeMap.get(id);
      if (!isFusionSource(m) || !allowedFusionSpaces.has(m.space_id)) {
        return { ids, note: "请选择有效的原始记录" };
      }
      if (ids.length && m.space_id !== nodeMap.get(ids[0])?.space_id) {
        return { ids, note: "只能选择同一空间" };
      }
      if (ids.length >= MAX_FUSION_SOURCES) return { ids, note: "最多选择 32 条" };
      return { ids: [...ids, id], note: "" };
    });
  };

  const openFusionModal = (ids = fusionDraftIds) => setFusionModalIds(ids);
  const handleConfirmFusion = async (payload: FusionSubmission) => {
    const res = await edcaApi.fuseMemories(payload);
    setFusionModalIds(null);
    setFusionDraftIds([]);
    setFusionPickMode(false);
    setRecentFusedId(res.memory.memory_id);
    // Re-resolve from the visible graph after saving. A stale response alone
    // cannot reveal a source if its access was revoked during submission.
    const fresh = await refreshGraph();
    const saved = fresh?.find(m => m.memory_id === res.memory.memory_id && m.space_id === payload.space_id);
    if (saved) {
      inspectNode(saved);
      setNav("starfield");
    }
  };

  const handleJumpToStar = (memoryId: string) => {
    const target = nodeMap.get(memoryId);
    if (target) {
      inspectNode(target);
      setNav("starfield");
    }
  };

  const handleSaveNewMemory = async () => {
    if (!newMemText.trim()) return;
    const parsedTags = newMemTags
      .split(/[,，、;；]+/)
      .map((s) => s.trim())
      .filter(Boolean)
      .slice(0, 8);
    const res = await edcaApi.addMemory(
      newMemSpace,
      newMemText.trim(),
      newMemKind,
      parsedTags.length > 0 ? parsedTags : undefined,
      { category: newMemCategory }
    );
    setNewMemText("");
    setNewMemTags("");
    setShowAddModal(false);
    const fresh = await refreshGraph();
    const saved = fresh?.find(m => m.memory_id === res.memory?.memory_id && m.space_id === newMemSpace);
    if (saved && nav !== "workflows") {
      inspectNode(saved);
      setNav("starfield");
    }
  };

  const modalSourceMemories = useMemo(() => fusionModalIds
    ? fusionSelection(fusionModalIds, nodeMap) : [], [fusionModalIds, nodeMap]);

  return (
    <div className="obs-root">
      {/* Strict 3-Zone Top Navigation Bar */}
      <header className="obs-topbar">
        <button className="obs-brand" onClick={() => {
          if (!leaveWorkflow()) return;
          setNav("starfield"); void refreshGraph({ silent: hasLoadedGraph.current });
        }}>
          <img src="/icon.svg" alt="EDCA" width={28} height={28} style={{ borderRadius: 8, flexShrink: 0 }} />
          <span>EDCA</span>
          <span className="obs-brand-tag">R6</span>
        </button>

        <nav className="obs-nav" aria-label="主导航">
          {TOP_NAV.map(([key, label]) => (
            <button
              key={key}
              className={`obs-nav-link ${nav === key ? "active" : ""}`}
              aria-current={nav === key ? "page" : undefined}
              onClick={() => {
                if (key !== nav && !leaveWorkflow()) return;
                setStudyOpen(false);
                setNav(key);
                if (key === "settings") { setSettingsTool(null); setSettingsJump(null); }
                setDeleteTarget(null);
                if (key === "starfield") {
                  void refreshGraph({ silent: hasLoadedGraph.current });
                }
              }}
            >
              {label}
            </button>
          ))}
        </nav>

        <div className="obs-topbar-action">
          <SkydiveControl connected={connected} settings={nav === "settings" && !settingsTool}
            onSettings={openSkydiveSettings} />
          {health?.device_role === "client" ? (
            <button
              type="button"
              className="obs-status-badge"
              style={{ cursor: "pointer", borderColor: "var(--accent)", color: "var(--accent)" }}
              title="当前为副电脑模式，点击切换角色或查看主电脑连接状态"
              onClick={() => { if (leaveWorkflow()) setNav("device-link"); }}
            >
              <span className="obs-status-dot" />
              {health?.remote_target_host ? `副电脑 → ${health.remote_target_host}` : "副电脑模式（待选主电脑）"}
            </button>
          ) : (
            <span
              className="obs-status-badge"
              title={!health ? "未获取服务状态" : health.is_paused ? "已暂停写入新记忆，可随时恢复" : "本机记忆服务运行中"}
            >
              <span className={`obs-status-dot ${!health || health.is_paused ? "paused" : ""}`} />
              {!health ? (graphState === "error" ? "连接失败" : "连接中") : health.is_paused ? "已暂停记录" : "本机运行中"}
            </span>
          )}
          <button
            className="btn btn-primary obs-add"
            aria-label="记录记忆" title="记录记忆"
            style={{ height: 34, fontSize: 13 }}
            onClick={() => {
              setNewMemSpace(activeSpace === "all" ? spaces[0]?.space_id || "personal" : activeSpace);
              setShowAddModal(true);
            }}
          >
            <Plus size={15} />
            <span className="obs-add-text">记录记忆</span>
          </button>
        </div>
      </header>
      {health&&<BriefNotice show={nav!=="experience"} open={()=>{if(leaveWorkflow())setNav("experience")}}/>}

      <div className="obs-workspace">
        {/* Memory map and the selected memory inspector */}
        {nav === "starfield" && (
          <MemoryStarfield
              nodes={nodes}
              edges={edges}
              suggestions={suggestions}
              spaces={spaces}
              selectedId={selected?.memory_id || null}
              fusionDraftIds={fusionDraftIds}
              fusionPickNote={draft.note}
              fusionPickMode={fusionPickMode}
              recentFusedId={recentFusedId}
              searchQuery={query}
              inspectorOpen={inspectorOpen}
              graphState={graphState}
              onRetry={() => { void (connected ? refreshGraph() : connect()); }}
              kind={kindFilter}
              setKind={value => { setKindFilter(value); setSelected(null); if (inspectorOpen) setInspectorTab("list"); }}
              results={graphResults}
              fusionView={fusionView}
              setFusionView={value => { setFusionView(value); setSelected(null); if (inspectorOpen) setInspectorTab("list"); }}
              activeSpace={activeSpace}
              onSpace={setActiveSpace}
              onSearch={value => {
                setQuery(value);
                setSelected(null);
                if (inspectorOpen) { setInspectorTab("list"); setIndexState(initialIndex); }
              }}
              paused={!!health?.is_paused}
              onTogglePause={async () => {
                await edcaApi.setPause(health?.is_paused ? "resume" : "manual");
                await refreshAll();
              }}
              onCompare={canCompare ? () => setComparison({ space: activeSpace, memory: "" }) : undefined}
              onInspect={tab => {
                if (tab) { setInspectorTab(tab); setIndexState(initialIndex); }
                setInspectorOpen(!!tab);
                setSelected(null);
              }}
              onSelectNode={inspectNode}
              onClearSelection={() => {
                setSelected(null);
                if (inspectorTab === "detail") setInspectorOpen(false);
              }}
              onToggleFusionPick={toggleFusionPick}
              onSetFusionPickMode={setFusionPickMode}
              onOpenFusionModal={openFusionModal}
              onClearFusionDraft={() => setFusionDraftIds([])}
            >
            <aside className="obs-inspector sky-pane" aria-label="记忆检验与融合面板">
              <div className="obs-inspector-head">
                <div className="sky-inspector-title">
                  <strong>记忆管理</strong>
                  <button type="button" onClick={() => { setInspectorOpen(false); setSelected(null); }}
                    title="收起面板" aria-label="收起记忆列表面板"><PanelRightClose size={16} /></button>
                </div>
                <div className="tab-group" style={{ width: "100%", display: "grid", gridTemplateColumns: "1fr 1fr 1.22fr" }}>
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

              <div className="obs-inspector-scroll" key={inspectorTab === "detail" ? selected?.memory_id : inspectorTab}>
                {inspectorTab === "detail" &&
                  (selected ? (
                    <>
                      <div>
                        <div className="meta-line" style={{ marginBottom: 8 }}>
                          <span className="chip chip-accent">
                            <span className="cluster-dot" style={{ background: kinds[getClusterKey(selected)].color }} />
                            {selected.category || getKindLabel(selected)}
                          </span>
                          <span className="chip">{spaceNameMap.get(selected.space_id) || selected.space_id}</span>
                          <span className="chip">{selectedFusion ? "融合摘要" : selected.source_agent || "来源未知"}</span>
                          {selected.modality === "planned" && <span className="chip">计划</span>}
                          {selected.modality === "speculated" && <span className="chip">推测</span>}
                          {selected.has_unresolved_conflict && (canCompare ?
                            <button className="chip sky-compare-node" type="button"
                              onClick={() => setComparison({ space: activeSpace, memory: selected.memory_id })}>
                              核对冲突 ↗
                            </button> : <span className="chip">请在主电脑核对冲突</span>)}
                          {selected.status === "pending_confirm" && <span className="chip">待确认</span>}
                          <span className="mono" style={{ color: "var(--ink-muted)" }}>{selected.recorded_at.slice(0, 10)}</span>
                        </div>
                        <div className="meta-line" style={{ marginBottom: 8, fontSize: 11.5 }}>
                          {selected.effective_at && selected.effective_at !== selected.recorded_at && (
                            <span>{selected.effective_at.slice(0, 16).replace("T", " ")} 生效</span>
                          )}
                          {selected.valid_to && <span>截至 {selected.valid_to.slice(0, 16).replace("T", " ")}</span>}
                          <span>
                            {selected.curation_status_label ||
                              (selected.curation_status && CURATION_STATUS_LABELS[selected.curation_status]) ||
                              "待语义整理"}
                          </span>
                          {selected.importance != null && (
                            <>
                              <span className="meta-sep">·</span>
                              <span className="mono">重要度 {Math.round(selected.importance * 100)}%</span>
                            </>
                          )}
                          {!selectedFusion && selected.confidence != null && (
                            <>
                              <span className="meta-sep">·</span>
                              <span className="mono">置信度 {Math.round(selected.confidence * 100)}%</span>
                            </>
                          )}
                        </div>
                        <h3 className="detail-title">
                          {selected.pinned ? "★ " : ""}
                          {selected.summary}
                        </h3>
                      </div>

                      {selectedFusion ? (
                        <div className="quote-box">
                          <div className="obs-section-title" style={{ marginBottom: 6 }}>核对原记录</div>
                          <div>修改摘要前，请先核对来源。需要重写时，删除这条摘要后再用原记录融合。</div>
                        </div>
                      ) : (
                        <div className="quote-box">
                          <div className="obs-section-title" style={{ marginBottom: 6 }}>
                            <span>原话出处</span>
                            <span className="mono">{selected.recorded_at.slice(0, 16).replace("T", " ")}</span>
                          </div>
                          {selected.detail_deferred ? (
                            detail?.node === selected && detail.error
                              ? <div role="alert">{detail.error} <button type="button" className="btn"
                                  onClick={() => retryDetail(n => n + 1)}>重试</button></div>
                              : <div role="status">正在核对原文…</div>
                          ) : <div>{selected.verbatim_quote}</div>}
                        </div>
                      )}

                      {selected.entities && selected.entities.length > 0 && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                          <div className="obs-section-title">
                            <span>核心实体</span>
                          </div>
                          <div className="chip-row">
                            {selected.entities.map((e) => (
                              <span key={e} className="chip chip-violet">{e}</span>
                            ))}
                          </div>
                        </div>
                      )}

                      {/* Semantic Tags Display & Inline Editor */}
                      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                        <div className="obs-section-title">
                          <span>语义标签</span>
                          {!editingMeta && !selectedFusion && (
                            <button
                              className="btn btn-ghost"
                              style={{ height: 24, padding: "0 6px", fontSize: 11.5 }}
                              onClick={() => startEditMeta(selected)}
                            >
                              <Edit3 size={12} />
                              编辑标签
                            </button>
                          )}
                        </div>
                        {!editingMeta || selectedFusion ? (
                          selected.keywords.length > 0 ? (
                            <div className="chip-row">
                              {selected.keywords.map((k) => (
                                <span key={k} className="chip">{k}</span>
                              ))}
                            </div>
                          ) : (
                            <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>
                              暂未生成语义标签，可点击右上角「编辑标签」，或前往「设置 → 历史记忆批量重整」。
                            </div>
                          )
                        ) : (
                          <div className="quote-box" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                            <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                              {editKeywords.map((tag) => (
                                <span key={tag} className="chip chip-accent">
                                  {tag}
                                  <button
                                    type="button"
                                    className="chip-remove"
                                    aria-label={`移除标签 ${tag}`}
                                    onClick={() => setEditKeywords((prev) => prev.filter((k) => k !== tag))}
                                  >
                                    <X size={12} />
                                  </button>
                                </span>
                              ))}
                            </div>
                            <div style={{ display: "flex", gap: 6 }}>
                              <input
                                className="search-input"
                                style={{ flex: 1, height: 30, fontSize: 12 }}
                                value={newTagInput}
                                onChange={(e) => setNewTagInput(e.target.value)}
                                onKeyDown={(e) => {
                                  if (e.key === "Enter") {
                                    e.preventDefault();
                                    handleAddEditTag();
                                  }
                                }}
                                placeholder="输入新语义标签后回车（最多 8 个）"
                              />
                              <button className="btn" style={{ height: 30, fontSize: 12 }} onClick={handleAddEditTag}>
                                添加
                              </button>
                            </div>
                            <div style={{ display: "grid", gridTemplateColumns: "1fr 90px", gap: 8 }}>
                              <select
                                className="space-select"
                                style={{ height: 30, fontSize: 12 }}
                                value={editCategory}
                                onChange={(e) => setEditCategory(e.target.value)}
                              >
                                {RECOMMENDED_CATEGORIES.map((c) => (
                                  <option key={c} value={c}>
                                    {c}
                                  </option>
                                ))}
                              </select>
                              <input
                                className="search-input mono"
                                style={{ height: 30, fontSize: 12 }}
                                value={editImportance}
                                onChange={(e) => setEditImportance(e.target.value)}
                                title="重要度 (0~1)"
                                placeholder="0.7"
                              />
                            </div>
                            <input
                              className="search-input"
                              style={{ height: 30, fontSize: 12 }}
                              value={editEntitiesText}
                              onChange={(e) => setEditEntitiesText(e.target.value)}
                              placeholder="核心实体（逗号分隔，如 EDCA v0.9, Gemini Decision 2）"
                            />
                            {metaError && <div style={{ fontSize: 12, color: "var(--status-err)" }}>{metaError}</div>}
                            <div style={{ display: "flex", gap: 8 }}>
                              <button
                                className="btn btn-primary"
                                style={{ height: 28, fontSize: 12 }}
                                disabled={metaSaving}
                                onClick={handleSaveEditMeta}
                              >
                                <Check size={12} />
                                {metaSaving ? "保存中..." : "保存标签"}
                              </button>
                              <button
                                className="btn"
                                style={{ height: 28, fontSize: 12 }}
                                onClick={() => setEditingMeta(false)}
                              >
                                取消
                              </button>
                            </div>
                          </div>
                        )}
                      </div>

                      {selectedFusion && allowedFusionSpaces.has(selected.space_id) && (
                        <FusionLineage key={selected.memory_id} memory={selected} nodes={nodeMap} onJump={handleJumpToStar} />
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
                        {!selectedFusion && (
                          <button
                            className={`btn ${fusionDraftIds.includes(selected.memory_id) ? "btn-primary" : ""}`}
                            disabled={mutating || !!revising || !isFusionSource(selected) || !allowedFusionSpaces.has(selected.space_id)}
                            style={{ height: 32, fontSize: 12.5 }}
                            onClick={() => {
                              toggleFusionPick(selected.memory_id);
                              setFusionPickMode(true);
                            }}
                          >
                            <GitMerge size={13} />
                            {fusionDraftIds.includes(selected.memory_id) ? "已选入融合" : "选入融合"}
                          </button>
                        )}
                        <button
                          className="btn"
                          style={{ height: 32, fontSize: 12.5 }}
                          disabled={mutating || !!revising}
                          title="固定只调整展示位置，不会确认内容"
                          onClick={() => void changeSelected("pin")}
                        >
                          <Pin size={13} />
                          {selected.pinned ? "取消固定" : "固定"}
                        </button>
                        {!selectedFusion && selected.status === "pending_confirm" && !selected.has_unresolved_conflict && (
                          <button className="btn" disabled={mutating || !!revising || selected.detail_deferred}
                            style={{ height: 32, fontSize: 12.5 }} onClick={() => void changeSelected("confirm")}>
                            确认内容
                          </button>
                        )}
                        {!selectedFusion && ["active", "pending_confirm"].includes(selected.status) && (
                          <button
                            className="btn"
                            style={{ height: 32, fontSize: 12.5 }}
                            disabled={mutating || !!revising || !selected.revision || selected.detail_deferred}
                            onClick={() => {
                              setActionError("");
                              setRevising({ id: selected.memory_id, revision: selected.revision! });
                              setReviseText(selected.summary);
                            }}
                          >
                            修正
                          </button>
                        )}
                        <button
                          className="btn btn-danger"
                          style={{ height: 32, fontSize: 12.5 }}
                          disabled={mutating || !!revising}
                          onClick={() => setDeleteTarget(selected)}
                        >
                          <Trash2 size={13} />
                          {selectedFusion ? "删除摘要" : "删除"}
                        </button>
                      </div>

                      {actionError && <div role="alert" style={{ color: "var(--status-err)" }}>{actionError}</div>}
                      {revising?.id === selected.memory_id && !selectedFusion && (
                        <div className="quote-box" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                          {selected.has_unresolved_conflict && <small>仅修正这一条。其他记忆不变，冲突会保留到你重新核对。</small>}
                          {revising.revision !== selected.revision && <small role="alert">内容已变化，请取消后重新打开修正。</small>}
                          <textarea
                            rows={3}
                            autoFocus
                            aria-label="修正记忆内容"
                            disabled={mutating}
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
                              disabled={mutating || !reviseText.trim() || revising.revision !== selected.revision}
                              onClick={() => void changeSelected("revise")}
                            >
                              保存新版本
                            </button>
                            <button className="btn" style={{ height: 30, fontSize: 12 }} disabled={mutating} onClick={() => { setRevising(null); setReviseText(""); setActionError(""); }}>
                              取消
                            </button>
                          </div>
                        </div>
                      )}

                      {deleteTarget && (
                        <div className="quote-box" style={{ borderColor: "var(--status-err)", display: "flex", flexDirection: "column", gap: 8 }}>
                          <strong style={{ color: "var(--status-err)", fontSize: 13 }}>
                            {removingFusion ? "删除这条融合摘要？" : "确认删除方式"}
                          </strong>
                          <div style={{ fontSize: 12, color: "var(--ink-secondary)" }}>
                            {removingFusion ? "原记录会保留。此前收起的重复来源会恢复显示。"
                              : "仅移除记忆会保留原始消息并阻止再生成。同时删除原文会彻底抹除对应对话记录。"}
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
                            {removingFusion ? "仅删除摘要" : "仅移除记忆（保留原文）"}
                          </button>
                          {!removingFusion && (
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
                          )}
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
                              onClick={() => inspectNode(node)}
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
                      {!!selected.deliveries?.length && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                          <button
                            className="btn"
                            style={{ width: "100%", justifyContent: "space-between", height: 34 }}
                            onClick={() => setShowWhy((v) => !v)}
                          >
                            <span>最近的记忆引用（{selected.deliveries.length} 次）</span>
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
                    <div className="empty">
                      <div className="empty-icon"><Sparkles size={22} /></div>
                      <div className="empty-title">尚未选中星辰</div>
                      <div className="empty-hint">点击左侧星图中的任意记忆节点，即可查看原话出处、关联网络与融合谱系。</div>
                    </div>
                  ))}

                {inspectorTab === "list" && (
                  <MemoryIndex results={graphResults} matches={matches} query={query.trim()} phase={graphState}
                    state={indexState} update={setIndexState} selectedId={selected?.memory_id} inspect={inspectNode} />
                )}

                {inspectorTab === "suggestions" && (
                  <>
                    <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
                      先核对来源和内容，再决定是否保存。
                    </div>
                    {suggestions.length === 0 ? (
                      <div className="empty">
                        <div className="empty-icon"><GitMerge size={22} /></div>
                        <div className="empty-title">暂无自动融合推荐</div>
                        <div className="empty-hint">可用「圈选融合」选择同一空间内的 2 至 32 条记录。</div>
                      </div>
                    ) : (
                      suggestions.map((sug) => (
                        <div id={"suggest-" + sug.id} key={sug.id} className="suggestion-card">
                          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                            <Sparkles size={14} color="var(--accent)" />
                            <strong style={{ fontSize: 13.5 }}>{sug.topic}</strong>
                          </div>
                          <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.55 }}>
                            {assessmentLabel(sug.assessment)} · {sug.assessment?.reason || sug.reason}
                          </div>
                          <div style={{ display: "flex", gap: 8, marginTop: 4 }}>
                            <button
                              className="btn btn-primary"
                              style={{ height: 30, fontSize: 12, flex: 1 }}
                              onClick={() => openFusionModal(sug.memory_ids)}
                            >
                              <GitMerge size={13} />
                              预览融合（{sug.memory_ids.length} 条）
                            </button>
                            <button
                              className="btn"
                              style={{ height: 30, fontSize: 12 }}
                              onClick={() => {
                                setInspectorOpen(false);
                                setSelected(null);
                                setFusionDraftIds(sug.memory_ids);
                                setFusionPickMode(true);
                              }}
                            >
                              在星图预览
                            </button>
                          </div>
                        </div>
                      ))
                    )}
                  </>
                )}
              </div>
            </aside>
          </MemoryStarfield>
        )}

        {/* VIEW 2+: Lazy-loaded Secondary Views */}
        {nav !== "starfield" && (
          <Suspense fallback={<LazyFallback />}>
            {/* VIEW 2: Multi-Agent Group Chat */}
            {nav === "tools" && (studyOpen
              ? <ToolsPage onBack={() => setStudyOpen(false)} />
              : <ToolLibrary onStudy={() => setStudyOpen(true)} />)}
            {nav === "groups" && <GroupChatPage spaces={spaces} />}
            {nav === "workflows" && <WorkflowPage spaces={spaces} dirty={workflowDirty}
              disabled={!!(health?.private_mode || health?.is_paused || health?.active_db_mode === "demo")}
              localHost={health?.device_role === "host"} onMemory={() => void refreshGraph({silent:true})} />}

            {/* VIEW 2.2: Standalone Cross-Project Experience Distillation */}
            {nav === "experience" && (
              <ExperienceCenter
                spaces={spaces}
                onMemoriesChanged={() => {
                  void refreshGraph({ silent: hasLoadedGraph.current });
                }}
              />
            )}

            {/* VIEW 2.3: Unified Local Token & Cost Usage Analytics */}
            {nav === "usage" && <UsagePage />}

            {/* VIEW 2.5: Desktop Device Link (Embedded Tailscale, Host & Client Dual-Role) */}
            {nav === "device-link" && (
              <DeviceLinkPage
                onRoleChanged={onDeviceChanged}
                onOpenConnections={() => setNav("connections")}
              />
            )}

            {/* VIEW 3: Connections */}
            {nav === "connections" && <ConnectionsPage />}

            {/* VIEW 3: Settings Hub & Nested Maintenance Tools */}
            {nav === "settings" &&
              (settingsTool === null ? (
                <SettingsPage
                  jump={settingsJump}
                  onThemeChange={applyTheme}
                  fusionSuggestionCount={suggestions.length}
                  totalMemoriesCount={nodes.length}
                  onOpenTool={(tool) => {
                    setSettingsTool(tool);
                    if (tool === "fusion") void refreshGraph({ silent: hasLoadedGraph.current });
                  }}
                />
              ) : (
                <div style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0, overflow: "hidden" }}>
                  <div className="settings-subview-bar">
                    <div className="settings-subview-left">
                      <button
                        className="btn"
                        style={{ height: 32, padding: "0 11px", fontSize: 12.5 }}
                        onClick={() => {
                          setSettingsTool(null);
                          setInitialSession(undefined);
                        }}
                      >
                        <ArrowLeft size={14} />
                        返回设置
                      </button>
                      <div className="settings-subview-meta">
                        <span className="settings-subview-title">{SETTINGS_TOOL_META[settingsTool].title}</span>
                        <span className="settings-subview-hint">{SETTINGS_TOOL_META[settingsTool].hint}</span>
                      </div>
                    </div>

                    <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                      <div className="tab-group">
                        {(
                          [
                            ["fusion", "融合工坊"],
                            ["sessions", "已归档会话"],
                            ["curate", "大模型离线整理"],
                            ["recurate", "历史批量重整"],
                          ] as const
                        ).map(([k, lbl]) => (
                          <button
                            key={k}
                            className={`tab-btn ${settingsTool === k ? "active" : ""}`}
                            onClick={() => {
                              setSettingsTool(k);
                              if (k === "fusion") void refreshGraph({ silent: hasLoadedGraph.current });
                            }}
                          >
                            {lbl}
                          </button>
                        ))}
                      </div>
                      {settingsTool === "sessions" && (
                        <select
                          className="space-select"
                          style={{ width: 150, height: 32 }}
                          value={activeSpace}
                          onChange={(e) => setActiveSpace(e.target.value)}
                        >
                          <option value="all">全部空间</option>
                          {spaces.map((s) => (
                            <option key={s.space_id} value={s.space_id}>
                              {s.name}
                            </option>
                          ))}
                        </select>
                      )}
                    </div>
                  </div>

                  {settingsTool === "fusion" && (
                    <FusionWorkbenchPage
                      nodes={nodes}
                      suggestions={suggestions}
                      spaces={spaces}
                      activeSpace={activeSpace}
                      onChangeSpace={setActiveSpace}
                      graphState={graphState}
                      onRetry={() => { void (connected ? refreshGraph() : connect()); }}
                      onOpenFusionModal={openFusionModal}
                      onJumpToStar={handleJumpToStar}
                    />
                  )}

                  {settingsTool === "sessions" && (
                    <SessionsPage
                      key={activeSpace}
                      space={activeSpace}
                      onCurate={(space, id) => {
                        setActiveSpace(space);
                        setInitialSession(id);
                        setSettingsTool("curate");
                      }}
                    />
                  )}

                  {settingsTool === "curate" && (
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
                        setSettingsTool(null);
                        setNav("starfield");
                        void refreshGraph();
                      }}
                    />
                  )}

                  {settingsTool === "recurate" && (
                    <ReCuratePage
                      spaces={spaces}
                      activeSpace={activeSpace}
                      paused={!!(health?.is_paused || health?.private_mode)}
                      onApplied={() => void refreshGraph()}
                    />
                  )}
                </div>
              ))}
          </Suspense>
        )}
      </div>

      {comparison && canCompare && nav === "starfield" && comparison.space === activeSpace && (
        <Suspense fallback={<LazyFallback />}>
          <ConflictReview space={comparison.space} memory={comparison.memory}
            close={() => setComparison(null)} refresh={() => { void refreshGraph({ silent: true }); }} />
        </Suspense>
      )}

      {/* Memory Fusion Modal */}
      {fusionModalIds && (
        <Suspense fallback={<LazyFallback />}>
          <FusionModal
            sourceMemories={modalSourceMemories}
            spaces={spaces}
            onClose={(refresh) => {
              setFusionModalIds(null);
              if (refresh) void refreshGraph();
            }}
            onConfirm={handleConfirmFusion}
          />
        </Suspense>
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
                <strong style={{ fontSize: 16.5, display: "flex", alignItems: "center", gap: 8 }}>
                  <Plus size={17} style={{ color: "var(--accent)" }} />
                  记录一条新记忆
                </strong>
                <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", marginTop: 3 }}>
                  保存后将生成本机语义向量并在星海图谱中建立关联，可供所有已授权 AI 跨端检索。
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
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
                  记忆分类
                  <select className="space-select" value={newMemCategory} onChange={(e) => setNewMemCategory(e.target.value)}>
                    {RECOMMENDED_CATEGORIES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </label>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
                  语义标签（可选，逗号分隔）
                  <input
                    className="search-input"
                    style={{ height: 36, fontSize: 12.5 }}
                    value={newMemTags}
                    onChange={(e) => setNewMemTags(e.target.value)}
                    placeholder="例如：EDCA, 版本测试, 暂缓升级"
                  />
                </label>
              </div>
              <textarea
                className="textarea"
                rows={4}
                value={newMemText}
                onChange={(e) => setNewMemText(e.target.value)}
                placeholder="记下一条决定、偏好、经历或项目结论..."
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
