import {BriefNotice} from "./DailyPage";
import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  Check,
  Edit3,
  GitMerge,
  Layers,
  PanelRightClose,
  Pin,
  Plus,
  Search,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import {
  CURATION_STATUS_LABELS,
  edcaApi,
  FusionSuggestion,
  GraphEdge,
  initEndpoint,
  MemoryItem,
  RECOMMENDED_CATEGORIES,
} from "./api/edcaClient";
import { KindFilter, MemoryStarfield, getClusterKey, getKindLabel } from "./components/MemoryStarfield";
import { kinds } from "./components/constellation";
import type { SettingsToolKey } from "./pages/SettingsPage";

const FusionModal = lazy(() => import("./components/FusionModal").then((m) => ({ default: m.FusionModal })));
const FusionWorkbenchPage = lazy(() => import("./pages/FusionWorkbenchPage").then((m) => ({ default: m.FusionWorkbenchPage })));
const ConnectionsPage = lazy(() => import("./pages/ConnectionsPage").then((m) => ({ default: m.ConnectionsPage })));
const DeviceLinkPage = lazy(() => import("./pages/DeviceLinkPage").then((m) => ({ default: m.DeviceLinkPage })));
const ToolLibrary = lazy(() => import("./pages/ToolLibrary"));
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
    hint: "把分散在不同 AI 中的同类记忆合并成一条带完整原话谱系的综合记忆。",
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
  const [nav, setNav] = useState<NavKey>(window.location.hash === "#tools" ? "tools" : "starfield");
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
  const [suggestions, setSuggestions] = useState<FusionSuggestion[]>([]);
  const [selected, setSelected] = useState<MemoryItem | null>(null);

  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [fusionView, setFusionView] = useState(false);
  const [graphState, setGraphState] = useState<"loading" | "ready" | "error">("loading");
  const [connected, setConnected] = useState(false);
  const graphRequest = useRef(0);
  const graphAbort = useRef<AbortController | null>(null);
  const hasLoadedGraph = useRef(false);
  const skipInitialScopeFetch = useRef(false);
  const scope = useRef({ space: activeSpace, q: query });
  // Inspector panel
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [inspectorTab, setInspectorTab] = useState<"detail" | "list" | "suggestions">("detail");
  const [listFilter, setListFilter] = useState<"all" | "fused" | "pinned" | "pending_semantic" | "pending_confirm">("all");
  const [showWhy, setShowWhy] = useState(false);
  const [revising, setRevising] = useState(false);
  const [reviseText, setReviseText] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<MemoryItem | null>(null);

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
  const [newMemCategory, setNewMemCategory] = useState("其他事实");
  const [newMemTags, setNewMemTags] = useState("");

  // Skydive top-bar 1-click toggle state
  const [skydiveActive, setSkydiveActive] = useState(false);
  const [skydiveHotkey, setSkydiveHotkey] = useState("F8");
  const [skydiveModelLabel, setSkydiveModelLabel] = useState("本地规则（离线）");
  const [skydiveBusy, setSkydiveBusy] = useState(false);
  const [skydiveBanner, setSkydiveBanner] = useState<string>("");
  const skydiveRefreshId = useRef(0);
  const [skydiveMic, setSkydiveMic] = useState(false);

  const refreshSkydive = useCallback(async () => {
    const id = ++skydiveRefreshId.current;
    try {
      const st = await edcaApi.getDesktopAssistantStatus();
      if (id !== skydiveRefreshId.current) return;
      setSkydiveActive(Boolean(st?.skydive?.active));
      setSkydiveMic(Boolean(st?.skydive?.mic_enabled));
      if (!st?.skydive?.active) setSkydiveBanner(prev => prev.startsWith("Skydive 已开启") ? "" : prev);
      setSkydiveHotkey(st?.ptt_hotkey || "F8");
      setSkydiveModelLabel(st?.model?.display_label || st?.skydive?.model?.display_label || "本地规则（离线）");
    } catch {
      // keep previous UI state on transient error
    }
  }, []);

  const handleToggleSkydive = async () => {
    if (skydiveBusy) return;
    setSkydiveBusy(true);
    const next = !skydiveActive;
    ++skydiveRefreshId.current;
    try {
      const res = await edcaApi.skydiveToggle(next);
      ++skydiveRefreshId.current;
      const isNowOn = Boolean(res?.active ?? next);
      setSkydiveMic(Boolean(res?.status?.mic_enabled));
      setSkydiveActive(isNowOn);
      if (res?.assistant_status?.ptt_hotkey) {
        setSkydiveHotkey(res.assistant_status.ptt_hotkey);
      }
      const mLabel = res?.assistant_status?.model?.display_label || skydiveModelLabel || "本地规则（离线）";
      if (res?.assistant_status?.model?.display_label) {
        setSkydiveModelLabel(res.assistant_status.model.display_label);
      }
      window.dispatchEvent(new CustomEvent("edca:skydive-change"));
      if (isNowOn) {
        const hk = res?.assistant_status?.ptt_hotkey || skydiveHotkey || "F8";
        setSkydiveBanner(
          res?.status?.mic_enabled === false
            ? "Skydive 已开启，麦克风不可用。请使用悬浮打字条或在设置中检查语音模型。"
            : res?.hotkey_conflict
            ? `Skydive 已开启，但热键 ${hk} 冲突，请点右侧「热键与设置」更换。`
            : res?.status?.continuous_voice
            ? "Skydive 已开启连续说话。可在设置中关闭连续收音，按 Ctrl+Alt+Esc 中断操作。"
            : `Skydive 已开启 · 当前模型：${mLabel} · 按住 ${hk} 说话、松开执行，Ctrl+Alt+Esc 随时中断。`
        );
      } else {
        setSkydiveBanner("");
      }
    } catch {
      setSkydiveBanner("Skydive 状态切换失败，请检查本机后台。");
      void refreshSkydive();
    } finally {
      setSkydiveBusy(false);
    }
  };

  const handleQuickStopSkydive = async () => {
    if (skydiveBusy) return;
    setSkydiveBusy(true);
    try {
      await edcaApi.skydiveStop("topbar_stop", false);
      setSkydiveBanner("已立即停止当前 Skydive 动作队列（不自动恢复）。");
    } finally {
      setSkydiveBusy(false);
    }
  };

  const handlePreviewSkydiveTyping = async () => {
    try {
      await edcaApi.skydivePreviewEffect();
    } catch {
      setSkydiveBanner("屏幕打字预览启动失败，请确认 Skydive 已开启。");
    }
  };

  const handleOpenSkydiveInputBar = async () => {
    try {
      await edcaApi.skydiveInputBar({ visible: true, focus: true });
    } catch {
      setSkydiveBanner("悬浮打字条打开失败，请确认 Skydive 已开启。");
    }
  };

  const applyTheme = useCallback((t: string) => {
    const resolved = t === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", resolved);
  }, []);

  const refreshGraph = useCallback(async (opts?: { silent?: boolean }) => {
    const params = scope.current;
    const request = ++graphRequest.current;
    graphAbort.current?.abort();
    const ctrl = new AbortController();
    graphAbort.current = ctrl;
    if (!opts?.silent) setGraphState("loading");
    try {
      const g = await edcaApi.getMemoryGraph(params, ctrl.signal);
      if (request !== graphRequest.current || params !== scope.current) return;
      hasLoadedGraph.current = true;
      setNodes(g.nodes);
      setEdges(g.edges);
      setSuggestions(g.suggestions);
      if (g.spaces.length > 0) setSpaces(g.spaces);
      setSelected(prev => prev ? g.nodes.find(n => n.memory_id === prev.memory_id) || null : null);
      setGraphState("ready");
    } catch (err: any) {
      if (err?.name === "AbortError" || ctrl.signal.aborted) return;
      if (request !== graphRequest.current || params !== scope.current) return;
      if (!opts?.silent) {
        setGraphState("error");
        setNodes([]); setEdges([]); setSuggestions([]); setSelected(null);
      }
    }
  }, []);

  const refreshStatus = useCallback(async () => {
    const [h, st] = await Promise.all([edcaApi.health(), edcaApi.getSettings()]);
    setHealth(h);
    applyTheme(st.settings?.theme || "dark");
    void refreshSkydive();
  }, [applyTheme, refreshSkydive]);

  const refreshAll = useCallback(async () => {
    await Promise.all([refreshStatus(), refreshGraph()]);
  }, [refreshStatus, refreshGraph]);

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
    const onSync = () => { void refreshSkydive(); };
    const onFocus = () => { if (!document.hidden && !skydiveBusy) onSync(); };
    window.addEventListener("edca:skydive-change", onSync);
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("edca:skydive-change", onSync);
      window.removeEventListener("focus", onFocus);
    };
  }, [refreshSkydive, skydiveBusy]);

  useEffect(() => {
    const w = window as unknown as {
      __EDCA_TRAY_ACTION__?: (mode: "15m" | "manual" | "private" | "resume" | "desktop_longlong") => void;
    };
    w.__EDCA_TRAY_ACTION__ = (mode) => {
      if (mode === "desktop_longlong") {
        setNav("settings");
        setSettingsTool(null);
        setTimeout(() => {
          document.getElementById("skydive-settings")?.scrollIntoView({ block: "nearest" });
        }, 60);
        void edcaApi.skydiveToggle(true).then(() => {
          void refreshSkydive();
          window.dispatchEvent(new CustomEvent("edca:skydive-change"));
        }).catch(() => {});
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
  }, [refreshAll]);

  useEffect(() => {
    const switched = activeSpace !== scope.current.space;
    const prevQ = scope.current.q;
    // The initial request still owns this scope when only "connected" changes.
    if (switched || prevQ !== query.trim()) {
      scope.current = { space: activeSpace, q: query.trim() };
    }
    if (switched) {
      setNodes([]); setEdges([]); setSuggestions([]); setSelected(null);
      setFusionDraftIds([]); setFusionPickMode(false); setInspectorOpen(false);
      setKindFilter("all"); setFusionView(false);
    }
    if (!connected) return;
    if (skipInitialScopeFetch.current && !switched && prevQ === scope.current.q) {
      skipInitialScopeFetch.current = false;
      return;
    }
    skipInitialScopeFetch.current = false;
    setGraphState("loading");
    const timer = window.setTimeout(() => { void refreshGraph(); }, query.trim() && !switched ? 220 : 0);
    return () => { window.clearTimeout(timer); graphRequest.current++; graphAbort.current?.abort(); };
  }, [activeSpace, query, connected, refreshGraph]);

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
      return !searching || (graphState === "ready" && (n.match_score || 0) > 0);
    }).sort((a, b) => (searching ? (b.match_score || 0) - (a.match_score || 0) : 0) ||
      b.recorded_at.localeCompare(a.recorded_at));
  }, [nodes, kindFilter, query, fusionView, edges, suggestions, fusionDraftIds, graphState]);

  const filteredListNodes = useMemo(() => {
    return graphResults.filter((n) => {
      if (listFilter === "fused") return Boolean(n.is_fused || n.kind === "fused" || n.fusion);
      if (listFilter === "pinned") return n.pinned;
      if (listFilter === "pending_semantic") {
        return n.curation_status === "pending_semantic" || n.curation_status === "local_auto";
      }
      if (listFilter === "pending_confirm") return n.status === "pending_confirm";
      return true;
    });
  }, [graphResults, listFilter]);

  const inspectNode = (node: MemoryItem) => {
    setSelected(node);
    setInspectorTab("detail");
    setInspectorOpen(true);
    setShowWhy(false);
    setRevising(false);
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
    if (!selected) return;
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
      await refreshGraph();
      if (res.memory) setSelected(res.memory);
    } catch (err) {
      setMetaError(err instanceof Error ? err.message : "保存语义标签失败");
    } finally {
      setMetaSaving(false);
    }
  };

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
    inspectNode(res.memory);
    setNav("starfield");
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
    await refreshGraph();
    if (res.memory) {
      inspectNode(res.memory);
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
          <img src="/icon.svg" alt="EDCA" width={28} height={28} style={{ borderRadius: 8, flexShrink: 0 }} />
          <span>EDCA</span>
          <span className="obs-brand-tag">R6</span>
        </button>

        <nav className="obs-nav" aria-label="主导航">
          {TOP_NAV.map(([key, label]) => (
            <button
              key={key}
              className={`obs-nav-link ${nav === key ? "active" : ""}`}
              onClick={() => {
                setStudyOpen(false);
                setNav(key);
                if (key === "settings") setSettingsTool(null);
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

        <div className="obs-topbar-action" style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <div className={`obs-skydive-pill ${skydiveActive ? "active" : ""}`}>
            <button
              type="button"
              className="obs-skydive-toggle"
              aria-label="Skydive 语音操控开关"
              aria-pressed={skydiveActive}
              disabled={skydiveBusy}
              title={
                skydiveActive
                  ? `Skydive 运行中 · 模型：${skydiveModelLabel}（按住 ${skydiveHotkey} 说话，点击关闭）`
                  : `一键开启 Skydive 屏幕语音操控 · 当前模型：${skydiveModelLabel}`
              }
              onClick={() => void handleToggleSkydive()}
            >
              <span className="obs-skydive-orb" />
              <span>Skydive</span>
              {skydiveActive && <span className="obs-skydive-kbd">{skydiveMic ? skydiveHotkey : "文字"}</span>}
              <span className="obs-skydive-switch" aria-hidden="true" />
            </button>
            {skydiveActive && (
              <button
                type="button"
                className="obs-skydive-stop"
                disabled={skydiveBusy}
                title="立即停止当前动作 (Ctrl+Alt+Esc)"
                onClick={() => void handleQuickStopSkydive()}
              >
                停止
              </button>
            )}
          </div>
          {health?.device_role === "client" ? (
            <button
              type="button"
              className="obs-status-badge"
              style={{ cursor: "pointer", borderColor: "var(--accent)", color: "var(--accent)" }}
              title="当前为副电脑模式，点击切换角色或查看主电脑连接状态"
              onClick={() => setNav("device-link")}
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
      {skydiveBanner && (
        <div className="obs-skydive-banner" role="status">
          <span>{skydiveBanner}</span>
          <div className="obs-skydive-banner-actions">
            {skydiveActive && (
              <>
                <button type="button" className="obs-skydive-banner-btn" onClick={() => void handleOpenSkydiveInputBar()}>
                  打开悬浮打字条
                </button>
                <button type="button" className="obs-skydive-banner-btn" onClick={() => void handlePreviewSkydiveTyping()}>
                  体验屏幕打字
                </button>
              </>
            )}
            <button
              type="button"
              className="obs-skydive-banner-btn"
              onClick={() => {
                setNav("settings");
                setSettingsTool(null);
                setTimeout(() => document.getElementById("skydive-model-config")?.scrollIntoView({ behavior: "smooth" }), 80);
              }}
            >
              切换模型（{skydiveModelLabel}）
            </button>
            <button
              type="button"
              className="obs-skydive-banner-btn"
              onClick={() => {
                setNav("settings");
                setSettingsTool(null);
                setTimeout(() => document.getElementById("skydive-settings")?.scrollIntoView({ behavior: "smooth" }), 80);
              }}
            >
              热键与设置
            </button>
            <button
              type="button"
              className="obs-skydive-banner-btn"
              aria-label="关闭提示"
              onClick={() => setSkydiveBanner("")}
            >
              ×
            </button>
          </div>
        </div>
      )}
      {health&&<BriefNotice show={nav!=="experience"} open={()=>setNav("experience")}/>}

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
                if (inspectorOpen) { setInspectorTab("list"); setListFilter("all"); }
              }}
              paused={!!health?.is_paused}
              onTogglePause={async () => {
                await edcaApi.setPause(health?.is_paused ? "resume" : "manual");
                await refreshAll();
              }}
              onInspect={tab => {
                if (tab) { setInspectorTab(tab); setListFilter("all"); }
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
                          <span className="chip">{selected.source_agent}</span>
                          <span className="mono" style={{ color: "var(--ink-muted)" }}>{selected.recorded_at.slice(0, 10)}</span>
                        </div>
                        <div className="meta-line" style={{ marginBottom: 8, fontSize: 11.5 }}>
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
                          {selected.confidence != null && (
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

                      <div className="quote-box">
                        <div className="obs-section-title" style={{ marginBottom: 6 }}>
                          <span>原话出处</span>
                          <span className="mono">{selected.recorded_at.slice(0, 16).replace("T", " ")}</span>
                        </div>
                        <div>{selected.verbatim_quote}</div>
                      </div>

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
                          {!editingMeta && (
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
                        {!editingMeta ? (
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
                    <div className="empty">
                      <div className="empty-icon"><Sparkles size={22} /></div>
                      <div className="empty-title">尚未选中星辰</div>
                      <div className="empty-hint">点击左侧星图中的任意记忆节点，即可查看原话出处、关联网络与融合谱系。</div>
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
                          ["pending_semantic", "待整理"],
                          ["pending_confirm", "待确认"],
                        ] as const
                      ).map(([k, lbl]) => (
                        <button
                          key={k}
                          className={`filter-chip ${listFilter === k ? "active" : ""}`}
                          onClick={() => setListFilter(k)}
                        >
                          {lbl}
                        </button>
                      ))}
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
                      {filteredListNodes.length === 0 && (
                        <div className="empty">
                          <div className="empty-icon"><Search size={22} /></div>
                          <div className="empty-title">暂无记忆</div>
                          <div className="empty-hint">当前筛选条件下没有匹配的记忆，试试切换筛选或清空搜索词。</div>
                        </div>
                      )}
                      {filteredListNodes.map((m) => (
                        <div
                          key={m.memory_id}
                          className={`memory-row ${selected?.memory_id === m.memory_id ? "selected" : ""}`}
                          role="button"
                          tabIndex={0}
                          onKeyDown={e => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              inspectNode(m);
                            }
                          }}
                          onClick={() => inspectNode(m)}
                        >
                          <div className="memory-row-head">
                            <span className="cluster-dot" style={{ background: kinds[getClusterKey(m)].color }} />
                            <div className="memory-summary clamp-2">{m.summary}</div>
                          </div>
                          <div className="memory-meta">
                            <span>{getKindLabel(m)}</span>
                            <span className="meta-sep">·</span>
                            <span>{m.source_agent}</span>
                            <span className="meta-sep">·</span>
                            <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                            {m.pinned && <span className="chip chip-warn">已固定</span>}
                            {m.is_fused && <span className="chip chip-accent">融合</span>}
                          </div>
                        </div>
                      ))}
                    </div>
                  </>
                )}

                {inspectorTab === "suggestions" && (
                  <>
                    <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
                      根据同一空间内的共同标签推荐。融合前可以预览内容和来源。
                    </div>
                    {suggestions.length === 0 ? (
                      <div className="empty">
                        <div className="empty-icon"><GitMerge size={22} /></div>
                        <div className="empty-title">暂无自动融合推荐</div>
                        <div className="empty-hint">你可以在星图右上角点击「圈选融合」自由选择任意 2 条记忆。</div>
                      </div>
                    ) : (
                      suggestions.map((sug) => (
                        <div id={"suggest-" + sug.id} key={sug.id} className="suggestion-card">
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
                onRoleChanged={() => {
                  void refreshAll();
                }}
                onOpenConnections={() => setNav("connections")}
              />
            )}

            {/* VIEW 3: Connections */}
            {nav === "connections" && <ConnectionsPage />}

            {/* VIEW 3: Settings Hub & Nested Maintenance Tools */}
            {nav === "settings" &&
              (settingsTool === null ? (
                <SettingsPage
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

      {/* Memory Fusion Modal */}
      {fusionModalConfig && modalSourceMemories.length >= 2 && (
        <Suspense fallback={null}>
          <FusionModal
            sourceMemories={modalSourceMemories}
            spaces={spaces}
            initialTopic={fusionModalConfig.topic}
            initialSummary={fusionModalConfig.summary}
            onClose={() => setFusionModalConfig(null)}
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
