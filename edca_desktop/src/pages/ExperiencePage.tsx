import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  BookOpen,
  Check,
  CheckCircle2,
  Clock,
  FolderSearch,
  Loader2,
  RefreshCw,
  Search,
  Sparkles,
  Square,
  Trash2,
  X,
} from "lucide-react";
import {
  edcaApi,
  ExperienceConfig,
  ExperienceDraftCard,
  ExperienceMemoryItem,
  ExperienceRun,
  ExperienceSourceCatalogItem,
  ExperienceSourceItem,
  GroupAgentSpec,
  GroupModelOption,
} from "../api/edcaClient";

interface ExperiencePageProps {
  spaces: Array<{ space_id: string; name: string }>;
  onMemoriesChanged?: () => void;
}

const STATUS_BADGE: Record<string, { label: string; color: string }> = {
  running: { label: "总结中", color: "var(--accent)" },
  pending_review: { label: "待确认入库", color: "var(--status-warn, #f59e0b)" },
  completed: { label: "已完成", color: "var(--status-ok, #34d399)" },
  skipped_no_changes: { label: "无新变更已跳过", color: "var(--ink-muted)" },
  discarded: { label: "已忽略草稿", color: "var(--ink-muted)" },
  failed: { label: "失败", color: "var(--status-err, #f87171)" },
};

function fmtTime(iso?: string): string {
  if (!iso) return "—";
  return iso.replace("T", " ").slice(0, 16);
}

export const ExperiencePage: React.FC<ExperiencePageProps> = ({ spaces, onMemoriesChanged }) => {
  const [loading, setLoading] = useState(true);
  const [config, setConfig] = useState<ExperienceConfig | null>(null);
  const [catalog, setCatalog] = useState<ExperienceSourceCatalogItem[]>([]);
  const [runs, setRuns] = useState<ExperienceRun[]>([]);
  const [experiences, setExperiences] = useState<ExperienceMemoryItem[]>([]);
  const [running, setRunning] = useState(false);

  // Agents & Models (reused from group chat API)
  const [agents, setAgents] = useState<GroupAgentSpec[]>([]);
  const [models, setModels] = useState<GroupModelOption[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);

  // Specific local sessions picker
  const [recentSources, setRecentSources] = useState<ExperienceSourceItem[]>([]);
  const [sourcesLoading, setSourcesLoading] = useState(false);
  const [selectedSourceIds, setSelectedSourceIds] = useState<string[]>([]);
  const [showSessionPicker, setShowSessionPicker] = useState(false);

  // Draft review selection state (keyed by run_id -> card_id -> checked)
  const [draftChecked, setDraftChecked] = useState<Record<string, boolean>>({});
  const [applyingRunId, setApplyingRunId] = useState<string | null>(null);

  // Right pane tabs & search
  const [rightTab, setRightTab] = useState<"playbook" | "runs">("playbook");
  const [expSearch, setExpSearch] = useState("");

  // Save/action feedback
  const [savingCfg, setSavingCfg] = useState(false);
  const [toast, setToast] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const showToast = useCallback((kind: "ok" | "err", text: string) => {
    setToast({ kind, text });
    window.setTimeout(() => {
      setToast((prev) => (prev?.text === text ? null : prev));
    }, 4500);
  }, []);

  const loadOverview = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const ov = await edcaApi.experienceOverview();
      setConfig(ov.config);
      setCatalog(ov.source_catalog || []);
      setRuns(ov.runs || []);
      setExperiences(ov.experiences || []);
      setRunning(Boolean(ov.running));
      // Initialize checked state for pending review runs
      const pending = (ov.runs || []).find((r) => r.status === "pending_review");
      if (pending && pending.draft_items?.length) {
        setDraftChecked((prev) => {
          const next = { ...prev };
          for (const c of pending.draft_items) {
            if (!(c.card_id in next)) {
              next[c.card_id] = c.selected !== false;
            }
          }
          return next;
        });
      }
    } catch (e: any) {
      if (!silent) showToast("err", `加载经验总结模块失败：${e?.message || e}`);
    } finally {
      if (!silent) setLoading(false);
    }
  }, [showToast]);

  const loadAgents = useCallback(async () => {
    try {
      const res = await edcaApi.groupProbeAgents();
      setAgents(res.agents || []);
    } catch {
      // ignore
    }
  }, []);

  const loadModels = useCallback(async (atype: string) => {
    if (!atype) return;
    setModelsLoading(true);
    try {
      const res = await edcaApi.groupListModels(atype as any);
      setModels(res.models || []);
    } catch {
      setModels([]);
    } finally {
      setModelsLoading(false);
    }
  }, []);

  const loadRecentSources = useCallback(async (lookback = 168, srcList?: string[]) => {
    setSourcesLoading(true);
    try {
      const res = await edcaApi.experienceListSources({
        lookback_hours: lookback,
        limit: 50,
        sources: srcList,
      });
      setRecentSources(res.items || []);
    } catch {
      setRecentSources([]);
    } finally {
      setSourcesLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadOverview(false);
    void loadAgents();
  }, [loadOverview, loadAgents]);

  useEffect(() => {
    if (config?.agent_type) {
      void loadModels(config.agent_type);
    }
  }, [config?.agent_type, loadModels]);

  // Poll while a run is active
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      void loadOverview(true);
    }, 2500);
    return () => window.clearInterval(timer);
  }, [running, loadOverview]);

  const pendingRun = useMemo(
    () => runs.find((r) => r.status === "pending_review" && (r.draft_items?.length || 0) > 0) || null,
    [runs]
  );

  const filteredExperiences = useMemo(() => {
    const q = expSearch.trim().toLowerCase();
    if (!q) return experiences;
    return experiences.filter((m) =>
      [m.summary, m.verbatim_quote, ...(m.keywords || []), ...(m.entities || [])]
        .join(" ")
        .toLowerCase()
        .includes(q)
    );
  }, [experiences, expSearch]);

  const handleSaveConfig = async (patch?: Partial<ExperienceConfig>) => {
    if (!config) return;
    setSavingCfg(true);
    try {
      const payload = patch ? { ...config, ...patch } : config;
      const res = await edcaApi.experienceUpdateConfig(payload);
      setConfig(res.config);
      showToast("ok", "经验总结与定时配置已保存");
    } catch (e: any) {
      showToast("err", `保存失败：${e?.message || e}`);
    } finally {
      setSavingCfg(false);
    }
  };

  const toggleSource = (srcId: string) => {
    if (!config) return;
    const exists = config.sources.includes(srcId);
    const next = exists ? config.sources.filter((s) => s !== srcId) : [...config.sources, srcId];
    setConfig({ ...config, sources: next });
  };

  const handleRunNow = async () => {
    if (!config) return;
    if (config.sources.length === 0 && selectedSourceIds.length === 0) {
      showToast("err", "请至少勾选一个数据来源或具体会话");
      return;
    }
    try {
      // Persist current config before launching
      const saved = await edcaApi.experienceUpdateConfig(config);
      setConfig(saved.config);
      const res = await edcaApi.experienceStartRun({
        agent_type: saved.config.agent_type,
        model_override: saved.config.model_override,
        space_id: saved.config.space_id,
        sources: saved.config.sources,
        lookback_hours: saved.config.lookback_hours,
        incremental_only: selectedSourceIds.length > 0 ? false : saved.config.incremental_only,
        save_mode: saved.config.manual_save_mode,
        selected_item_ids: selectedSourceIds.length > 0 ? selectedSourceIds : undefined,
        custom_focus: saved.config.custom_focus,
      });
      if (!res.ok) {
        showToast("err", res.error || "启动经验总结失败");
        return;
      }
      setRunning(true);
      showToast(
        "ok",
        selectedSourceIds.length > 0
          ? `已启动定向经验复盘（${selectedSourceIds.length} 个会话）`
          : "已启动跨项目经验总结，完成后会自动刷新"
      );
      void loadOverview(true);
    } catch (e: any) {
      showToast("err", `启动失败：${e?.message || e}`);
    }
  };

  const handleCancelRun = async () => {
    try {
      await edcaApi.experienceCancelRun();
      showToast("ok", "已发送停止指令");
      void loadOverview(true);
    } catch (e: any) {
      showToast("err", `停止失败：${e?.message || e}`);
    }
  };

  const handleApplyDrafts = async (run: ExperienceRun) => {
    const picked: ExperienceDraftCard[] = (run.draft_items || []).filter(
      (c) => draftChecked[c.card_id] !== false
    );
    setApplyingRunId(run.run_id);
    try {
      const res = await edcaApi.experienceApplyDrafts(run.run_id, picked);
      if (!res.ok) {
        showToast("err", res.error || "入库失败");
        return;
      }
      showToast("ok", `已确认入库 ${res.saved_count} 条「项目经验」记忆`);
      await loadOverview(true);
      onMemoriesChanged?.();
    } catch (e: any) {
      showToast("err", `入库失败：${e?.message || e}`);
    } finally {
      setApplyingRunId(null);
    }
  };

  const handleDiscardDrafts = async (runId: string) => {
    setApplyingRunId(runId);
    try {
      await edcaApi.experienceDiscardDrafts(runId);
      showToast("ok", "已放弃本次草稿");
      await loadOverview(true);
    } catch (e: any) {
      showToast("err", `操作失败：${e?.message || e}`);
    } finally {
      setApplyingRunId(null);
    }
  };

  const handleDeleteExperience = async (memId: string) => {
    try {
      await edcaApi.deleteMemory(memId, "memory_only");
      setExperiences((prev) => prev.filter((x) => x.memory_id !== memId));
      onMemoriesChanged?.();
      showToast("ok", "已移除该条项目经验");
    } catch (e: any) {
      showToast("err", `删除失败：${e?.message || e}`);
    }
  };

  if (loading || !config) {
    return (
      <div style={{ flex: 1, display: "flex", alignItems: "center", justifyContent: "center", color: "var(--ink-muted)", gap: 8 }}>
        <Loader2 size={18} className="spin" />
        <span>正在加载项目经验总结中心...</span>
      </div>
    );
  }

  const installedAgents = agents.filter((a) => a.installed);

  return (
    <div style={{ flex: 1, overflowY: "auto", background: "var(--bg-canvas)" }}>
      <div style={{ maxWidth: 1280, margin: "0 auto", padding: "20px 24px 40px", display: "flex", flexDirection: "column", gap: 18 }}>
        {/* Header Bar */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 14,
            padding: "16px 20px",
            borderRadius: 14,
            background: "var(--bg-surface)",
            border: "1px solid var(--border-hairline)",
          }}
        >
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
              <BookOpen size={20} color="var(--accent)" />
              <h2 style={{ margin: 0, fontSize: 18, fontWeight: 700, color: "var(--ink-primary)" }}>
                跨项目经验总结
              </h2>
              <span
                style={{
                  fontSize: 11.5,
                  padding: "2px 9px",
                  borderRadius: 999,
                  background: "rgba(56, 189, 248, 0.14)",
                  color: "var(--accent)",
                  border: "1px solid rgba(56, 189, 248, 0.3)",
                }}
              >
                检索加权已开启
              </span>
              <span
                style={{
                  fontSize: 11.5,
                  padding: "2px 9px",
                  borderRadius: 999,
                  background: config.schedule_enabled ? "rgba(52, 211, 153, 0.14)" : "var(--bg-elevated)",
                  color: config.schedule_enabled ? "var(--status-ok, #34d399)" : "var(--ink-muted)",
                  border: "1px solid var(--border-hairline)",
                }}
              >
                {config.schedule_enabled
                  ? config.schedule_type === "daily"
                    ? `定时开启 · 每日 ${config.daily_time}`
                    : `定时开启 · 每 ${config.interval_hours} 小时`
                  : "定时未开启"}
              </span>
            </div>
            <div style={{ fontSize: 12.5, color: "var(--ink-secondary)" }}>
              复用本机已接入的 Agent，自动扫描 Codex / Antigravity / Claude / 群聊等非群聊与历史会话，只提炼可复用的「场景 → 根因 → 解法/避坑」存入「项目经验」。
            </div>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <button
              className="btn"
              style={{ height: 36, fontSize: 12.5 }}
              onClick={() => void loadOverview(false)}
              title="刷新数据"
            >
              <RefreshCw size={14} />
              刷新
            </button>
            {running ? (
              <button className="btn btn-danger" style={{ height: 36, fontSize: 13 }} onClick={handleCancelRun}>
                <Square size={13} />
                停止总结中...
              </button>
            ) : (
              <button className="btn btn-primary" style={{ height: 36, fontSize: 13, padding: "0 16px" }} onClick={handleRunNow}>
                <Sparkles size={14} />
                {selectedSourceIds.length > 0 ? `总结已选会话（${selectedSourceIds.length}）` : "立即总结经验"}
              </button>
            )}
          </div>
        </div>

        {toast && (
          <div
            style={{
              padding: "10px 14px",
              borderRadius: 10,
              fontSize: 13,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              background: toast.kind === "ok" ? "rgba(52, 211, 153, 0.12)" : "rgba(248, 113, 113, 0.12)",
              border: `1px solid ${toast.kind === "ok" ? "rgba(52, 211, 153, 0.35)" : "rgba(248, 113, 113, 0.35)"}`,
              color: toast.kind === "ok" ? "var(--status-ok, #34d399)" : "var(--status-err, #f87171)",
            }}
          >
            <span>{toast.text}</span>
            <button className="btn btn-ghost" style={{ height: 24, padding: "0 6px" }} onClick={() => setToast(null)}>
              <X size={13} />
            </button>
          </div>
        )}

        {/* Main 2-Column Content */}
        <div style={{ display: "grid", gridTemplateColumns: "minmax(340px, 430px) minmax(0, 1fr)", gap: 18, alignItems: "start" }}>
          {/* LEFT: Agent + Schedule + Sources Configuration */}
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            {/* Card 1: Agent & Model */}
            <section
              style={{
                padding: 16,
                borderRadius: 14,
                background: "var(--bg-surface)",
                border: "1px solid var(--border-hairline)",
                display: "flex",
                flexDirection: "column",
                gap: 12,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <strong style={{ fontSize: 14, color: "var(--ink-primary)" }}>1. 执行 Agent 与目标空间</strong>
                <span style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>只读安全模式</span>
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>执行 Agent</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={config.agent_type}
                    onChange={(e) => setConfig({ ...config, agent_type: e.target.value, model_override: "" })}
                  >
                    {(installedAgents.length > 0 ? installedAgents : [
                      { agent_type: "codex", display_name: "Codex" },
                      { agent_type: "antigravity", display_name: "Antigravity" },
                      { agent_type: "dsh", display_name: "DeepSeek Harness" },
                    ]).map((a) => (
                      <option key={a.agent_type} value={a.agent_type}>
                        {a.display_name}
                      </option>
                    ))}
                  </select>
                </label>

                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>模型选择 {modelsLoading ? "（加载中...）" : ""}</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={config.model_override}
                    onChange={(e) => setConfig({ ...config, model_override: e.target.value })}
                  >
                    <option value="">默认模型</option>
                    {models.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>存入记忆空间</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={config.space_id}
                    onChange={(e) => setConfig({ ...config, space_id: e.target.value })}
                  >
                    {spaces.map((s) => (
                      <option key={s.space_id} value={s.space_id}>
                        {s.name} ({s.space_id})
                      </option>
                    ))}
                  </select>
                </label>

                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>单次最多提炼条数</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={String(config.max_cards_per_run)}
                    onChange={(e) => setConfig({ ...config, max_cards_per_run: Number(e.target.value) })}
                  >
                    {[3, 5, 8, 10].map((n) => (
                      <option key={n} value={n}>
                        最多 {n} 条
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                <span>可选关注重点（如：前端性能、跨端通信、踩坑排查）</span>
                <input
                  className="search-input"
                  style={{ width: "100%", height: 34, paddingLeft: 10 }}
                  placeholder="留空则按通用工程复盘标准提炼"
                  value={config.custom_focus}
                  onChange={(e) => setConfig({ ...config, custom_focus: e.target.value })}
                />
              </label>
            </section>

            {/* Card 2: Schedule & Save Mode */}
            <section
              style={{
                padding: 16,
                borderRadius: 14,
                background: "var(--bg-surface)",
                border: "1px solid var(--border-hairline)",
                display: "flex",
                flexDirection: "column",
                gap: 12,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <div style={{ display: "flex", alignItems: "center", gap: 7 }}>
                  <Clock size={15} color="var(--accent)" />
                  <strong style={{ fontSize: 14, color: "var(--ink-primary)" }}>2. 定时总结与入库策略</strong>
                </div>
                <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12.5, cursor: "pointer", color: "var(--ink-primary)" }}>
                  <input
                    type="checkbox"
                    checked={config.schedule_enabled}
                    onChange={(e) => setConfig({ ...config, schedule_enabled: e.target.checked })}
                  />
                  <span>开启定时</span>
                </label>
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>定时周期</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={config.schedule_type}
                    onChange={(e) => setConfig({ ...config, schedule_type: e.target.value as any })}
                  >
                    <option value="daily">每天固定时间</option>
                    <option value="interval">每隔 N 小时</option>
                  </select>
                </label>

                {config.schedule_type === "daily" ? (
                  <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                    <span>每天几点执行</span>
                    <input
                      type="time"
                      className="search-input"
                      style={{ width: "100%", height: 34, paddingLeft: 10 }}
                      value={config.daily_time || "23:00"}
                      onChange={(e) => setConfig({ ...config, daily_time: e.target.value })}
                    />
                  </label>
                ) : (
                  <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                    <span>间隔小时数</span>
                    <select
                      className="space-select"
                      style={{ width: "100%", height: 34 }}
                      value={String(config.interval_hours)}
                      onChange={(e) => setConfig({ ...config, interval_hours: Number(e.target.value) })}
                    >
                      {[2, 4, 6, 12, 24, 48, 72].map((h) => (
                        <option key={h} value={h}>
                          每 {h} 小时
                        </option>
                      ))}
                    </select>
                  </label>
                )}
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>手动总结入库方式</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={config.manual_save_mode}
                    onChange={(e) => setConfig({ ...config, manual_save_mode: e.target.value as any })}
                  >
                    <option value="preview">先预览草稿再入库</option>
                    <option value="auto_save">自动去重直接入库</option>
                  </select>
                </label>

                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>定时总结入库方式</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={config.schedule_save_mode}
                    onChange={(e) => setConfig({ ...config, schedule_save_mode: e.target.value as any })}
                  >
                    <option value="auto_save">自动去重入库并通知</option>
                    <option value="preview">生成草稿待我确认</option>
                  </select>
                </label>
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10, alignItems: "center" }}>
                <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
                  <span>回溯时间窗</span>
                  <select
                    className="space-select"
                    style={{ width: "100%", height: 34 }}
                    value={String(config.lookback_hours)}
                    onChange={(e) => setConfig({ ...config, lookback_hours: Number(e.target.value) })}
                  >
                    <option value="24">最近 24 小时</option>
                    <option value="72">最近 3 天</option>
                    <option value="168">最近 7 天</option>
                    <option value="720">最近 30 天</option>
                  </select>
                </label>

                <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, color: "var(--ink-secondary)", paddingTop: 18, cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    checked={config.incremental_only}
                    onChange={(e) => setConfig({ ...config, incremental_only: e.target.checked })}
                  />
                  <span>仅增量扫描新会话（防重复耗额度）</span>
                </label>
              </div>

              <div
                style={{
                  fontSize: 11.5,
                  color: "var(--ink-muted)",
                  padding: "8px 10px",
                  borderRadius: 8,
                  background: "var(--bg-elevated)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 3,
                }}
              >
                <div>下次定时执行：{config.schedule_enabled ? fmtTime(config.next_run_at) : "未开启"}</div>
                <div>上次增量水位：{fmtTime(config.last_watermark)}（累计运行 {config.run_count} 次）</div>
              </div>

              <button
                className="btn"
                style={{ height: 34, fontSize: 12.5, justifyContent: "center" }}
                disabled={savingCfg}
                onClick={() => void handleSaveConfig()}
              >
                <Check size={14} />
                {savingCfg ? "保存中..." : "保存以上配置"}
              </button>
            </section>

            {/* Card 3: Sources & Optional Session Picker */}
            <section
              style={{
                padding: 16,
                borderRadius: 14,
                background: "var(--bg-surface)",
                border: "1px solid var(--border-hairline)",
                display: "flex",
                flexDirection: "column",
                gap: 12,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <strong style={{ fontSize: 14, color: "var(--ink-primary)" }}>3. 数据来源范围</strong>
                <span style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>已选 {config.sources.length} 项</span>
              </div>

              <div style={{ display: "flex", flexWrap: "wrap", gap: 7 }}>
                {catalog.map((src) => {
                  const active = config.sources.includes(src.id);
                  return (
                    <button
                      key={src.id}
                      type="button"
                      title={src.desc}
                      onClick={() => toggleSource(src.id)}
                      style={{
                        padding: "5px 10px",
                        borderRadius: 999,
                        fontSize: 12,
                        cursor: "pointer",
                        border: active ? "1px solid var(--accent)" : "1px solid var(--border-hairline)",
                        background: active ? "rgba(56, 189, 248, 0.14)" : "var(--bg-elevated)",
                        color: active ? "var(--accent)" : "var(--ink-secondary)",
                      }}
                    >
                      {active ? "✓ " : ""}
                      {src.label}
                    </button>
                  );
                })}
              </div>

              <div style={{ borderTop: "1px solid var(--border-hairline)", paddingTop: 10 }}>
                <button
                  className="btn"
                  style={{ width: "100%", height: 32, fontSize: 12, justifyContent: "space-between" }}
                  onClick={() => {
                    const next = !showSessionPicker;
                    setShowSessionPicker(next);
                    if (next) void loadRecentSources(config.lookback_hours, config.sources);
                  }}
                >
                  <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <FolderSearch size={14} />
                    定向勾选特定会话复盘（可选）
                  </span>
                  <span style={{ color: "var(--ink-muted)" }}>
                    {selectedSourceIds.length > 0 ? `已选 ${selectedSourceIds.length} 个` : showSessionPicker ? "收起" : "展开"}
                  </span>
                </button>

                {showSessionPicker && (
                  <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 8 }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 11.5, color: "var(--ink-muted)" }}>
                      <span>勾选后点顶部按钮将只复盘所选会话</span>
                      <div style={{ display: "flex", gap: 8 }}>
                        {selectedSourceIds.length > 0 && (
                          <button
                            className="btn btn-ghost"
                            style={{ height: 22, fontSize: 11, padding: "0 6px" }}
                            onClick={() => setSelectedSourceIds([])}
                          >
                            清空选择
                          </button>
                        )}
                        <button
                          className="btn btn-ghost"
                          style={{ height: 22, fontSize: 11, padding: "0 6px" }}
                          onClick={() => void loadRecentSources(config.lookback_hours, config.sources)}
                        >
                          重新扫描
                        </button>
                      </div>
                    </div>

                    {sourcesLoading ? (
                      <div style={{ fontSize: 12, color: "var(--ink-muted)", padding: 10 }}>正在扫描本机近期会话...</div>
                    ) : recentSources.length === 0 ? (
                      <div style={{ fontSize: 12, color: "var(--ink-muted)", padding: 10 }}>当前时间窗内未发现匹配的本地会话。</div>
                    ) : (
                      <div style={{ maxHeight: 240, overflowY: "auto", display: "flex", flexDirection: "column", gap: 6 }}>
                        {recentSources.map((item) => {
                          const checked = selectedSourceIds.includes(item.item_id);
                          return (
                            <label
                              key={item.item_id}
                              style={{
                                display: "flex",
                                alignItems: "flex-start",
                                gap: 8,
                                padding: "7px 9px",
                                borderRadius: 8,
                                cursor: "pointer",
                                background: checked ? "rgba(56, 189, 248, 0.1)" : "var(--bg-elevated)",
                                border: `1px solid ${checked ? "var(--accent)" : "var(--border-hairline)"}`,
                                fontSize: 12,
                              }}
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() =>
                                  setSelectedSourceIds((prev) =>
                                    checked ? prev.filter((x) => x !== item.item_id) : [...prev, item.item_id]
                                  )
                                }
                              />
                              <div style={{ minWidth: 0, flex: 1 }}>
                                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                                  <span style={{ color: "var(--accent)", fontSize: 11 }}>{item.source_label}</span>
                                  {item.is_new && (
                                    <span style={{ fontSize: 10, padding: "0 5px", borderRadius: 999, background: "rgba(52, 211, 153, 0.16)", color: "var(--status-ok, #34d399)" }}>
                                      新
                                    </span>
                                  )}
                                  <span style={{ color: "var(--ink-muted)", fontSize: 11 }}>{fmtTime(item.updated_at)}</span>
                                </div>
                                <div style={{ color: "var(--ink-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                                  {item.title}
                                </div>
                              </div>
                            </label>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </section>
          </div>

          {/* RIGHT: Draft Review + Experience Playbook + Run Logs */}
          <div style={{ display: "flex", flexDirection: "column", gap: 16, minWidth: 0 }}>
            {/* Pending Review Drafts Banner */}
            {pendingRun && (
              <section
                style={{
                  padding: 16,
                  borderRadius: 14,
                  background: "var(--bg-surface)",
                  border: "1px solid var(--status-warn, #f59e0b)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 12,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <Sparkles size={16} color="var(--status-warn, #f59e0b)" />
                    <strong style={{ fontSize: 14.5, color: "var(--ink-primary)" }}>
                      待确认入库的项目经验草稿（{pendingRun.draft_items.length} 条）
                    </strong>
                  </div>
                  <span style={{ fontSize: 12, color: "var(--ink-muted)" }}>
                    来自 {pendingRun.scanned_sessions} 个来源 · {fmtTime(pendingRun.created_at)}
                  </span>
                </div>

                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  {pendingRun.draft_items.map((card) => {
                    const checked = draftChecked[card.card_id] !== false;
                    return (
                      <div
                        key={card.card_id}
                        style={{
                          padding: "12px 14px",
                          borderRadius: 10,
                          background: checked ? "var(--bg-elevated)" : "transparent",
                          border: `1px solid ${checked ? "var(--accent)" : "var(--border-hairline)"}`,
                          opacity: checked ? 1 : 0.6,
                          display: "flex",
                          gap: 10,
                          alignItems: "flex-start",
                        }}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(e) => setDraftChecked((prev) => ({ ...prev, [card.card_id]: e.target.checked }))}
                          style={{ marginTop: 3 }}
                        />
                        <div style={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: 5 }}>
                          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                            <strong style={{ fontSize: 13.5, color: "var(--ink-primary)" }}>{card.title}</strong>
                            {card.source_hint && (
                              <span style={{ fontSize: 11, color: "var(--ink-muted)" }}>{card.source_hint}</span>
                            )}
                          </div>
                          <div style={{ fontSize: 12.5, lineHeight: 1.6, color: "var(--ink-secondary)" }}>{card.summary}</div>
                          {card.keywords?.length > 0 && (
                            <div style={{ display: "flex", gap: 5, flexWrap: "wrap" }}>
                              {card.keywords.map((kw) => (
                                <span
                                  key={kw}
                                  style={{
                                    fontSize: 11,
                                    padding: "1px 7px",
                                    borderRadius: 999,
                                    background: "rgba(56, 189, 248, 0.12)",
                                    color: "var(--accent)",
                                  }}
                                >
                                  #{kw}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>

                <div style={{ display: "flex", justifyContent: "flex-end", gap: 10 }}>
                  <button
                    className="btn"
                    style={{ height: 34, fontSize: 12.5 }}
                    disabled={applyingRunId === pendingRun.run_id}
                    onClick={() => void handleDiscardDrafts(pendingRun.run_id)}
                  >
                    放弃草稿
                  </button>
                  <button
                    className="btn btn-primary"
                    style={{ height: 34, fontSize: 12.5 }}
                    disabled={applyingRunId === pendingRun.run_id}
                    onClick={() => void handleApplyDrafts(pendingRun)}
                  >
                    <CheckCircle2 size={14} />
                    {applyingRunId === pendingRun.run_id
                      ? "正在写入记忆库..."
                      : `确认入库已选（${pendingRun.draft_items.filter((c) => draftChecked[c.card_id] !== false).length} 条）`}
                  </button>
                </div>
              </section>
            )}

            {/* Right Tabs Container */}
            <section
              style={{
                padding: 16,
                borderRadius: 14,
                background: "var(--bg-surface)",
                border: "1px solid var(--border-hairline)",
                display: "flex",
                flexDirection: "column",
                gap: 14,
                minHeight: 420,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 10 }}>
                <div className="tab-group">
                  <button
                    className={`tab-btn ${rightTab === "playbook" ? "active" : ""}`}
                    onClick={() => setRightTab("playbook")}
                  >
                    已沉淀的项目经验（{experiences.length}）
                  </button>
                  <button
                    className={`tab-btn ${rightTab === "runs" ? "active" : ""}`}
                    onClick={() => setRightTab("runs")}
                  >
                    运行与定时日志（{runs.length}）
                  </button>
                </div>

                {rightTab === "playbook" && (
                  <div style={{ position: "relative", width: 240 }}>
                    <Search size={13} style={{ position: "absolute", left: 10, top: "50%", transform: "translateY(-50%)", color: "var(--ink-muted)" }} />
                    <input
                      className="search-input"
                      style={{ width: "100%", height: 32, paddingLeft: 30, fontSize: 12.5 }}
                      placeholder="搜索经验、标签、踩坑..."
                      value={expSearch}
                      onChange={(e) => setExpSearch(e.target.value)}
                    />
                  </div>
                )}
              </div>

              {rightTab === "playbook" ? (
                filteredExperiences.length === 0 ? (
                  <div style={{ padding: "52px 16px", textAlign: "center", color: "var(--ink-muted)", fontSize: 13, lineHeight: 1.8 }}>
                    {experiences.length === 0 ? (
                      <>
                        还没有沉淀的「项目经验」记忆。<br />
                        点击右上角 <strong>「立即总结经验」</strong>，或开启左侧定时总结，系统会自动从本机 Codex / Antigravity / 群聊等会话中提炼可复用的避坑与工程经验。
                      </>
                    ) : (
                      "没有匹配当前搜索词的项目经验。"
                    )}
                  </div>
                ) : (
                  <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                    {filteredExperiences.map((m) => (
                      <div
                        key={m.memory_id}
                        style={{
                          padding: "13px 15px",
                          borderRadius: 11,
                          background: "var(--bg-elevated)",
                          border: "1px solid var(--border-hairline)",
                          display: "flex",
                          flexDirection: "column",
                          gap: 8,
                        }}
                      >
                        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                          <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 11.5, color: "var(--ink-muted)", flexWrap: "wrap" }}>
                            <span style={{ color: "var(--accent)", fontWeight: 600 }}>项目经验</span>
                            <span>·</span>
                            <span>{m.source_agent || "experience"}</span>
                            <span>·</span>
                            <span>{fmtTime(m.recorded_at)}</span>
                            <span>·</span>
                            <span>空间 {m.space_id}</span>
                          </div>
                          <button
                            className="btn btn-ghost"
                            style={{ height: 24, padding: "0 6px", color: "var(--ink-muted)" }}
                            title="移除该条经验"
                            onClick={() => void handleDeleteExperience(m.memory_id)}
                          >
                            <Trash2 size={13} />
                          </button>
                        </div>

                        <div style={{ fontSize: 13.5, lineHeight: 1.65, color: "var(--ink-primary)", whiteSpace: "pre-wrap" }}>
                          {m.verbatim_quote || m.summary}
                        </div>

                        {(m.keywords?.length > 0 || m.entities?.length > 0) && (
                          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                            {(m.keywords || []).map((kw) => (
                              <span
                                key={`k-${kw}`}
                                style={{
                                  fontSize: 11,
                                  padding: "1px 8px",
                                  borderRadius: 999,
                                  background: "rgba(56, 189, 248, 0.12)",
                                  color: "var(--accent)",
                                }}
                              >
                                #{kw}
                              </span>
                            ))}
                            {(m.entities || []).map((en) => (
                              <span
                                key={`e-${en}`}
                                style={{
                                  fontSize: 11,
                                  padding: "1px 8px",
                                  borderRadius: 999,
                                  background: "var(--bg-surface)",
                                  color: "var(--ink-secondary)",
                                  border: "1px solid var(--border-hairline)",
                                }}
                              >
                                {en}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )
              ) : runs.length === 0 ? (
                <div style={{ padding: "52px 16px", textAlign: "center", color: "var(--ink-muted)", fontSize: 13 }}>
                  暂无经验总结运行记录。
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  {runs.map((r) => {
                    const badge = STATUS_BADGE[r.status] || { label: r.status, color: "var(--ink-secondary)" };
                    return (
                      <div
                        key={r.run_id}
                        style={{
                          padding: "12px 14px",
                          borderRadius: 10,
                          background: "var(--bg-elevated)",
                          border: "1px solid var(--border-hairline)",
                          display: "flex",
                          flexDirection: "column",
                          gap: 6,
                        }}
                      >
                        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                          <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12 }}>
                            <span style={{ fontWeight: 600, color: badge.color }}>{badge.label}</span>
                            <span style={{ color: "var(--ink-muted)" }}>·</span>
                            <span style={{ color: "var(--ink-primary)" }}>
                              {r.trigger_type === "schedule" ? "定时触发" : "手动触发"}
                            </span>
                            <span style={{ color: "var(--ink-muted)" }}>·</span>
                            <span style={{ color: "var(--ink-secondary)" }}>
                              {r.agent_type}
                              {r.model_override ? ` (${r.model_override})` : ""}
                            </span>
                            <span style={{ color: "var(--ink-muted)" }}>·</span>
                            <span style={{ color: "var(--ink-muted)" }}>{fmtTime(r.created_at)}</span>
                          </div>
                          <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 11.5, color: "var(--ink-muted)" }}>
                            <span>扫描 {r.scanned_sessions} 来源 / {r.scanned_messages} 条消息</span>
                            {r.elapsed_ms > 0 && <span>{(r.elapsed_ms / 1000).toFixed(1)}s</span>}
                            <button
                              className="btn btn-ghost"
                              style={{ height: 22, padding: "0 5px" }}
                              title="删除该条记录"
                              onClick={async () => {
                                await edcaApi.experienceDeleteRun(r.run_id);
                                setRuns((prev) => prev.filter((x) => x.run_id !== r.run_id));
                              }}
                            >
                              <Trash2 size={12} />
                            </button>
                          </div>
                        </div>
                        {r.summary_note && (
                          <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", lineHeight: 1.55 }}>{r.summary_note}</div>
                        )}
                        {r.error_text && (
                          <div style={{ fontSize: 12.5, color: "var(--status-err, #f87171)", lineHeight: 1.5 }}>{r.error_text}</div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          </div>
        </div>
      </div>
    </div>
  );
};
