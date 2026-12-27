import React, { useCallback, useEffect, useMemo, useState } from "react";
import "../styles/pages-experience.css";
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
    if (atype==="workbuddy") {
      setModels(["auto","glm-5v-turbo","glm-5.1","glm-5.0-turbo","glm-5.0","glm-4.7","kimi-k2.5","minimax-m2.7","deepseek-v3-2-volc"].map(id=>({id,label:id,source:"WorkBuddy CLI"})));
      return;
    }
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
          : "已启动内部复盘，完成后会自动刷新"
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
      <div className="xp-loading">
        <Loader2 size={18} className="spin" />
        <span>正在加载项目经验总结中心...</span>
      </div>
    );
  }

  const installedAgents = agents.filter((a) => a.installed);

  return (
    <div className="xp-root">
      <div
        className="xp-inner"
      >
        {/* Header Bar */}
        <div
          className="xp-head"
        >
          <div className="xp-title-col">
            <div className="xp-row wide wrap">
              <BookOpen size={20} color="var(--accent)" />
              <h2 className="xp-title">
                跨项目经验总结
              </h2>
              <span
                className={config.schedule_enabled ? "xp-chip ok" : "xp-chip"}
              >
                检索加权已开启
              </span>
              <span
                className={config.schedule_enabled ? "xp-chip ok" : "xp-chip"}
              >
                {config.schedule_enabled
                  ? config.schedule_type === "daily"
                    ? `定时开启 · 每日 ${config.daily_time}`
                    : `定时开启 · 每 ${config.interval_hours} 小时`
                  : "定时未开启"}
              </span>
            </div>
            <div className="xp-sub">
              所选引擎将处理勾选的历史会话与已有经验摘要，可能发送至对应服务并消耗额度。此处的设置独立于公开项目学习。
            </div>
          </div>

          <div className="xp-row wide">
            <button
              className="btn xp-head-btn"
              onClick={() => void loadOverview(false)}
              title="刷新数据"
            >
              <RefreshCw size={14} />
              刷新
            </button>
            {running ? (
              <button className="btn btn-danger xp-head-btn" onClick={handleCancelRun}>
                <Square size={13} />
                停止总结中...
              </button>
            ) : (
              <button className="btn btn-primary xp-head-btn" onClick={handleRunNow}>
                <Sparkles size={14} />
                {selectedSourceIds.length > 0 ? `总结已选会话（${selectedSourceIds.length}）` : "立即总结经验"}
              </button>
            )}
          </div>
        </div>

        {toast && (
          <div
            className={`xp-toast ${toast.kind === "ok" ? "ok" : "err"}`}
          >
            <span>{toast.text}</span>
            <button className="btn btn-ghost btn-xs" onClick={() => setToast(null)}>
              <X size={13} />
            </button>
          </div>
        )}

        {/* Main 2-Column Content */}
        <div
          className="xp-grid"
        >
          {/* LEFT: Agent + Schedule + Sources Configuration */}
          <div
            className="xp-col"
          >
            {/* Card 1: Agent & Model */}
            <section
              className="card xp-card"
            >
              <div className="xp-between">
                <strong className="xp-card-title">1. 执行 Agent 与目标空间</strong>
                <span className="xp-muted">只读安全模式</span>
              </div>

              <div className="xp-form-grid">
                <label className="xp-label">
                  <span>执行 Agent</span>
                  <select
                    className="space-select xp-input"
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
                    <option value="workbuddy">WorkBuddy（内置 CLI）</option>
                  </select>
                </label>

                <label className="xp-label">
                  <span>模型选择 {modelsLoading ? "（加载中...）" : ""}</span>
                  <select
                    className="space-select xp-input"
                    value={config.model_override}
                    onChange={(e) => setConfig({ ...config, model_override: e.target.value })}
                  >
                    <option value="">默认模型</option>
                    {config.model_override && !models.some(m=>m.id===config.model_override) && <option value={config.model_override}>{config.model_override}</option>}
                    {models.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <div className="xp-form-grid">
                <label className="xp-label">
                  <span>存入记忆空间</span>
                  <select
                    className="space-select xp-input"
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

                <label className="xp-label">
                  <span>单次最多提炼条数</span>
                  <select
                    className="space-select xp-input"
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

              <label className="xp-label">
                <span>可选关注重点（如：前端性能、跨端通信、踩坑排查）</span>
                <input
                  className="search-input xp-input"
                  placeholder="留空则按通用工程复盘标准提炼"
                  value={config.custom_focus}
                  onChange={(e) => setConfig({ ...config, custom_focus: e.target.value })}
                />
              </label>
            </section>

            {/* Card 2: Schedule & Save Mode */}
            <section
              className="card xp-card"
            >
              <div className="xp-between">
                <div className="xp-row">
                  <Clock size={15} color="var(--accent)" />
                  <strong className="xp-card-title">2. 定时总结与入库策略</strong>
                </div>
                <label className="xp-check">
                  <input
                    type="checkbox"
                    checked={config.schedule_enabled}
                    onChange={(e) => setConfig({ ...config, schedule_enabled: e.target.checked })}
                  />
                  <span>开启定时</span>
                </label>
              </div>

              <div className="xp-form-grid">
                <label className="xp-label">
                  <span>定时周期</span>
                  <select
                    className="space-select xp-input"
                    value={config.schedule_type}
                    onChange={(e) => setConfig({ ...config, schedule_type: e.target.value as any })}
                  >
                    <option value="daily">每天固定时间</option>
                    <option value="interval">每隔 N 小时</option>
                  </select>
                </label>

                {config.schedule_type === "daily" ? (
                  <label className="xp-label">
                    <span>每天几点执行</span>
                    <input
                      type="time"
                      className="search-input xp-input"
                      value={config.daily_time || "23:00"}
                      onChange={(e) => setConfig({ ...config, daily_time: e.target.value })}
                    />
                  </label>
                ) : (
                  <label className="xp-label">
                    <span>间隔小时数</span>
                    <select
                      className="space-select xp-input"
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

              <div className="xp-form-grid">
                <label className="xp-label">
                  <span>手动总结入库方式</span>
                  <select
                    className="space-select xp-input"
                    value={config.manual_save_mode}
                    onChange={(e) => setConfig({ ...config, manual_save_mode: e.target.value as any })}
                  >
                    <option value="preview">先预览草稿再入库</option>
                    <option value="auto_save">自动去重直接入库</option>
                  </select>
                </label>

                <label className="xp-label">
                  <span>定时总结入库方式</span>
                  <select
                    className="space-select xp-input"
                    value={config.schedule_save_mode}
                    onChange={(e) => setConfig({ ...config, schedule_save_mode: e.target.value as any })}
                  >
                    <option value="auto_save">自动去重入库并通知</option>
                    <option value="preview">生成草稿待我确认</option>
                  </select>
                </label>
              </div>

              <div className="xp-form-grid center">
                <label className="xp-label">
                  <span>回溯时间窗</span>
                  <select
                    className="space-select xp-input"
                    value={String(config.lookback_hours)}
                    onChange={(e) => setConfig({ ...config, lookback_hours: Number(e.target.value) })}
                  >
                    <option value="24">最近 24 小时</option>
                    <option value="72">最近 3 天</option>
                    <option value="168">最近 7 天</option>
                    <option value="720">最近 30 天</option>
                  </select>
                </label>

                <label className="xp-check top">
                  <input
                    type="checkbox"
                    checked={config.incremental_only}
                    onChange={(e) => setConfig({ ...config, incremental_only: e.target.checked })}
                  />
                  <span>仅增量扫描新会话（防重复耗额度）</span>
                </label>
              </div>

              <div
                className="xp-hint"
              >
                <div>下次定时执行：{config.schedule_enabled ? fmtTime(config.next_run_at) : "未开启"}</div>
                <div>上次增量水位：{fmtTime(config.last_watermark)}（累计运行 {config.run_count} 次）</div>
              </div>

              <button
                className="btn xp-btn-m"
                disabled={savingCfg}
                onClick={() => void handleSaveConfig()}
              >
                <Check size={14} />
                {savingCfg ? "保存中..." : "保存以上配置"}
              </button>
            </section>

            {/* Card 3: Sources & Optional Session Picker */}
            <section
              className="card xp-card"
            >
              <div className="xp-between">
                <strong className="xp-card-title">3. 数据来源范围</strong>
                <span className="xp-muted">已选 {config.sources.length} 项</span>
              </div>

              <div className="xp-chips">
                {catalog.map((src) => {
                  const active = config.sources.includes(src.id);
                  return (
                    <button
                      key={src.id}
                      type="button"
                      title={src.desc}
                      onClick={() => toggleSource(src.id)}
                      className={`xp-src ${active ? "active" : ""}`}
                    >
                      {active ? "✓ " : ""}
                      {src.label}
                    </button>
                  );
                })}
              </div>

              <div className="xp-divider">
                <button
                  className="btn xp-select-sm"
                  onClick={() => {
                    const next = !showSessionPicker;
                    setShowSessionPicker(next);
                    if (next) void loadRecentSources(config.lookback_hours, config.sources);
                  }}
                >
                  <span className="xp-row tight">
                    <FolderSearch size={14} />
                    定向勾选特定会话复盘（可选）
                  </span>
                  <span className="xp-muted-c">
                    {selectedSourceIds.length > 0 ? `已选 ${selectedSourceIds.length} 个` : showSessionPicker ? "收起" : "展开"}
                  </span>
                </button>

                {showSessionPicker && (
                  <div className="xp-stack mt">
                    <div className="xp-between muted">
                      <span>勾选后点顶部按钮将只复盘所选会话</span>
                      <div className="xp-actions">
                        {selectedSourceIds.length > 0 && (
                          <button
                            className="btn btn-ghost btn-xs"
                            onClick={() => setSelectedSourceIds([])}
                          >
                            清空选择
                          </button>
                        )}
                        <button
                          className="btn btn-ghost btn-xs"
                          onClick={() => void loadRecentSources(config.lookback_hours, config.sources)}
                        >
                          重新扫描
                        </button>
                      </div>
                    </div>

                    {sourcesLoading ? (
                      <div className="xp-note">正在扫描本机近期会话...</div>
                    ) : recentSources.length === 0 ? (
                      <div className="xp-note">当前时间窗内未发现匹配的本地会话。</div>
                    ) : (
                      <div className="xp-scan-list">
                        {recentSources.map((item) => {
                          const checked = selectedSourceIds.includes(item.item_id);
                          return (
                            <label
                              key={item.item_id}
                              className={`xp-scan-item ${checked ? "checked" : ""}`}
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
                              <div className="xp-grow">
                                <div className="xp-row tight wrap">
                                  <span className="xp-accent-sm">{item.source_label}</span>
                                  {item.is_new && (
                                    <span className="xp-chip ok xs">
                                      新
                                    </span>
                                  )}
                                  <span className="xp-muted sm">{fmtTime(item.updated_at)}</span>
                                </div>
                                <div className="xp-ellipsis">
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
          <div
            className="xp-main"
          >
            {/* Pending Review Drafts Banner */}
            {pendingRun && (
              <section
                className="card xp-card warn"
              >
                <div className="xp-between wrap">
                  <div className="xp-row">
                    <Sparkles size={16} color="var(--status-warn, #f59e0b)" />
                    <strong className="xp-card-title lg">
                      待确认入库的项目经验草稿（{pendingRun.draft_items.length} 条）
                    </strong>
                  </div>
                  <span className="xp-muted">
                    来自 {pendingRun.scanned_sessions} 个来源 · {fmtTime(pendingRun.created_at)}
                  </span>
                </div>

                <div className="xp-stack">
                  {pendingRun.draft_items.map((card) => {
                    const checked = draftChecked[card.card_id] !== false;
                    return (
                      <div
                        key={card.card_id}
                        className={`xp-cand ${checked ? "checked" : ""}`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(e) => setDraftChecked((prev) => ({ ...prev, [card.card_id]: e.target.checked }))}
                          className="xp-mt"
                        />
                        <div className="xp-grow col">
                          <div className="xp-between">
                            <strong className="xp-strong">{card.title}</strong>
                            {card.source_hint && (
                              <span className="xp-muted sm">{card.source_hint}</span>
                            )}
                          </div>
                          <div className="xp-text">{card.summary}</div>
                          {card.keywords?.length > 0 && (
                            <div className="xp-chips">
                              {card.keywords.map((kw) => (
                                <span
                                  key={kw}
                                  className="xp-chip sky xs"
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

                <div className="xp-actions end">
                  <button
                    className="btn xp-btn-m"
                    disabled={applyingRunId === pendingRun.run_id}
                    onClick={() => void handleDiscardDrafts(pendingRun.run_id)}
                  >
                    放弃草稿
                  </button>
                  <button
                    className="btn btn-primary xp-btn-m"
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
              className="card xp-card grow"
            >
              <div className="xp-between wrap">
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
                  <div className="xp-search">
                    <Search size={13} className="xp-search-icon" />
                    <input
                      className="search-input xp-search-input"
                      placeholder="搜索经验、标签、踩坑..."
                      value={expSearch}
                      onChange={(e) => setExpSearch(e.target.value)}
                    />
                  </div>
                )}
              </div>

              <div className="xp-list">
              {rightTab === "playbook" ? (
                filteredExperiences.length === 0 ? (
                  <div className="xp-empty">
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
                  <div className="xp-stack">
                    {filteredExperiences.map((m) => (
                      <div
                        key={m.memory_id}
                        className="xp-run"
                      >
                        <div className="xp-between">
                          <div className="xp-meta wrap">
                            <span className="xp-accent-strong">项目经验</span>
                            <span>·</span>
                            <span>{m.source_agent || "experience"}</span>
                            <span>·</span>
                            <span>{fmtTime(m.recorded_at)}</span>
                            <span>·</span>
                            <span>空间 {m.space_id}</span>
                          </div>
                          <button
                            className="btn btn-ghost btn-xs"
                            title="移除该条经验"
                            onClick={() => void handleDeleteExperience(m.memory_id)}
                          >
                            <Trash2 size={13} />
                          </button>
                        </div>

                        <div className="xp-body">
                          {m.verbatim_quote || m.summary}
                        </div>

                        {(m.keywords?.length > 0 || m.entities?.length > 0) && (
                          <div className="xp-chips">
                            {(m.keywords || []).map((kw) => (
                              <span
                                key={`k-${kw}`}
                                className="xp-chip sky xs"
                              >
                                #{kw}
                              </span>
                            ))}
                            {(m.entities || []).map((en) => (
                              <span
                                key={`e-${en}`}
                                className="xp-chip xs"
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
                <div className="xp-empty">
                  暂无经验总结运行记录。
                </div>
              ) : (
                <div className="xp-stack">
                  {runs.map((r) => {
                    const badge = STATUS_BADGE[r.status] || { label: r.status, color: "var(--ink-secondary)" };
                    return (
                      <div
                        key={r.run_id}
                        className="xp-run"
                      >
                        <div className="xp-between wrap">
                          <div className="xp-meta">
                            <span className="xp-badge" style={{ color: badge.color }}>{badge.label}</span>
                            <span className="xp-muted-c">·</span>
                            <span className="xp-ink">
                              {r.trigger_type === "schedule" ? "定时触发" : "手动触发"}
                            </span>
                            <span className="xp-muted-c">·</span>
                            <span className="xp-ink-2">
                              {r.agent_type}
                              {r.model_override ? ` (${r.model_override})` : ""}
                            </span>
                            <span className="xp-muted-c">·</span>
                            <span className="xp-muted-c">{fmtTime(r.created_at)}</span>
                          </div>
                          <div className="xp-meta">
                            <span>扫描 {r.scanned_sessions} 来源 / {r.scanned_messages} 条消息</span>
                            {r.elapsed_ms > 0 && <span>{(r.elapsed_ms / 1000).toFixed(1)}s</span>}
                            <button
                              className="btn btn-ghost btn-xs"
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
                          <div className="xp-text">{r.summary_note}</div>
                        )}
                        {r.error_text && (
                          <div className="xp-err">{r.error_text}</div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
              </div>
            </section>
          </div>
        </div>
      </div>
    </div>
  );
};
