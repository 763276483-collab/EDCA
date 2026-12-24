import React, { useCallback, useEffect, useState } from "react";
import "../styles/pages-recurate.css";
import {
  AlertTriangle,
  Check,
  ClipboardCopy,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import {
  CURATION_STATUS_LABELS,
  edcaApi,
  RECOMMENDED_CATEGORIES,
  RecurationBatchItem,
  RecurationJob,
  RecurationPreviewItem,
} from "../api/edcaClient";

interface Props {
  spaces: Array<{ space_id: string; name: string }>;
  activeSpace: string;
  paused: boolean;
  onApplied: () => void;
}

interface EditableProposal {
  memory_id: string;
  summary: string;
  keywordsText: string;
  entitiesText: string;
  category: string;
  importance: string;
  confidence: string;
  curation_status: string;
}

function splitCleanList(raw: string, maxItems: number): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(/[,，、;；\n]+/)) {
    const t = part.trim();
    if (!t || seen.has(t.toLowerCase())) continue;
    seen.add(t.toLowerCase());
    out.push(t);
    if (out.length >= maxItems) break;
  }
  return out;
}

const FILTER_OPTIONS = [
  ["pending_or_local", "待语义整理与本地自动提取"],
  ["low_quality", "疑似低质量/碎片标签"],
  ["all", "全部历史记忆"],
] as const;

const JOB_STATUS_LABELS: Record<string, string> = {
  running: "进行中",
  paused: "已暂停",
  completed: "已完成",
};

export const ReCuratePage: React.FC<Props> = ({ spaces, activeSpace, paused, onApplied }) => {
  const [spaceId, setSpaceId] = useState(activeSpace === "all" ? "all" : activeSpace);
  const [filterStatus, setFilterStatus] = useState<string>("pending_or_local");
  const [batchSize, setBatchSize] = useState<number>(10);
  const [authorizedExternal, setAuthorizedExternal] = useState<boolean>(false);

  const [jobs, setJobs] = useState<RecurationJob[]>([]);
  const [activeJob, setActiveJob] = useState<RecurationJob | null>(null);
  const [batchItems, setBatchItems] = useState<RecurationBatchItem[]>([]);
  const [batchIndex, setBatchIndex] = useState<number>(0);
  const [remaining, setRemaining] = useState<number>(0);
  const [exportPrompt, setExportPrompt] = useState<string | null>(null);
  const [llmJsonInput, setLlmJsonInput] = useState<string>("");

  const [proposals, setProposals] = useState<EditableProposal[]>([]);
  const [previews, setPreviews] = useState<RecurationPreviewItem[]>([]);

  const [busy, setBusy] = useState<string>("");
  const [error, setError] = useState<string>("");
  const [notice, setNotice] = useState<string>("");

  const loadJobs = useCallback(async () => {
    try {
      const res = await edcaApi.listRecurationJobs();
      setJobs(res.jobs || []);
      setActiveJob((prev) => {
        if (!prev) return res.jobs?.[0] || null;
        return res.jobs.find((j) => j.job_id === prev.job_id) || res.jobs?.[0] || null;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载历史重整任务失败");
    }
  }, []);

  useEffect(() => {
    void loadJobs();
  }, [loadJobs]);

  const buildPayloadProposals = () =>
    proposals.map((p) => {
      const imp = Number.parseFloat(p.importance);
      const conf = Number.parseFloat(p.confidence);
      return {
        memory_id: p.memory_id,
        summary: p.summary.trim(),
        keywords: splitCleanList(p.keywordsText, 8),
        entities: splitCleanList(p.entitiesText, 8),
        category: p.category || "其他事实",
        importance: Number.isFinite(imp) ? Math.max(0, Math.min(1, imp)) : 0.65,
        confidence: Number.isFinite(conf) ? Math.max(0, Math.min(1, conf)) : 0.85,
        curation_status: p.curation_status || "llm_curated",
      };
    });

  const handleCreateJob = async () => {
    setBusy("正在创建历史重整任务...");
    setError("");
    setNotice("");
    try {
      const res = await edcaApi.createRecurationJob({
        space_id: spaceId,
        filter_status: filterStatus,
        batch_size: batchSize,
        authorized_external: authorizedExternal,
      });
      setActiveJob(res.job);
      setBatchItems([]);
      setProposals([]);
      setPreviews([]);
      setExportPrompt(null);
      setLlmJsonInput("");
      await loadJobs();
      setNotice(`已创建任务 ${res.job.job_id}，匹配 ${res.job.total_candidates} 条候选历史记忆。`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建任务失败");
    } finally {
      setBusy("");
    }
  };

  const handleFetchNextBatch = async (authOverride?: boolean) => {
    if (!activeJob) return;
    setBusy("正在拉取下一批历史记忆...");
    setError("");
    setNotice("");
    try {
      const useAuth = authOverride !== undefined ? authOverride : authorizedExternal;
      const res = await edcaApi.nextRecurationBatch(activeJob.job_id, useAuth);
      setActiveJob(res.job);
      setBatchItems(res.items || []);
      setBatchIndex(res.batch_index || 0);
      setRemaining(res.remaining || 0);
      setExportPrompt(res.export_prompt || null);
      setPreviews([]);
      setLlmJsonInput("");
      setProposals(
        (res.items || []).map((item) => ({
          memory_id: item.memory_id,
          summary: item.local_suggestion?.summary || item.summary,
          keywordsText: (item.local_suggestion?.keywords || item.keywords || []).join(", "),
          entitiesText: (item.local_suggestion?.entities || item.entities || []).join(", "),
          category: item.local_suggestion?.category || item.category || "其他事实",
          importance: String(
            item.local_suggestion?.importance ?? item.importance ?? 0.65
          ),
          confidence: String(
            item.local_suggestion?.confidence ?? item.confidence ?? 0.85
          ),
          curation_status: useAuth ? "llm_curated" : "user_confirmed",
        }))
      );
      if (res.count === 0) {
        setNotice("当前任务已无更多待处理的历史记忆。");
      } else {
        setNotice(`已加载第 ${res.batch_index} 批（共 ${res.count} 条，剩余 ${res.remaining} 条）。`);
      }
      await loadJobs();
    } catch (err) {
      setError(err instanceof Error ? err.message : "拉取批次失败");
    } finally {
      setBusy("");
    }
  };

  const handlePauseOrResume = async () => {
    if (!activeJob) return;
    setBusy(activeJob.status === "paused" ? "正在恢复任务..." : "正在暂停任务...");
    setError("");
    try {
      const res =
        activeJob.status === "paused"
          ? await edcaApi.resumeRecurationJob(activeJob.job_id)
          : await edcaApi.pauseRecurationJob(activeJob.job_id);
      setActiveJob(res.job);
      await loadJobs();
      setNotice(res.job.status === "paused" ? "重整任务已暂停，当前断点已保留。" : "重整任务已恢复。");
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新任务状态失败");
    } finally {
      setBusy("");
    }
  };

  const handleCopyPrompt = async () => {
    if (!exportPrompt) return;
    try {
      await navigator.clipboard.writeText(exportPrompt);
      setNotice("已复制脱敏重整提示词，可粘贴到已连接的 Codex / Claude / Gemini / DeepSeek 对话中。");
    } catch {
      setNotice("自动复制受限，请手动选中下方提示词并复制。");
    }
  };

  const handleParseLlmJson = () => {
    setError("");
    const raw = llmJsonInput.trim();
    if (!raw) return;
    try {
      const stripped = raw.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/i, "").trim();
      const parsed = JSON.parse(stripped);
      const list: Array<Record<string, unknown>> = Array.isArray(parsed)
        ? parsed
        : Array.isArray(parsed?.items)
          ? parsed.items
          : [];
      if (!list.length) {
        throw new Error("未在 JSON 中找到有效的 items 数组。");
      }
      const byId = new Map<string, Record<string, unknown>>();
      for (const entry of list) {
        if (entry && typeof entry.memory_id === "string") {
          byId.set(entry.memory_id, entry);
        }
      }
      let matched = 0;
      setProposals((prev) =>
        prev.map((p) => {
          const hit = byId.get(p.memory_id);
          if (!hit) return p;
          matched += 1;
          const nextKeywords = Array.isArray(hit.keywords)
            ? hit.keywords.map(String).join(", ")
            : p.keywordsText;
          const nextEntities = Array.isArray(hit.entities)
            ? hit.entities.map(String).join(", ")
            : p.entitiesText;
          return {
            ...p,
            summary: typeof hit.summary === "string" && hit.summary.trim() ? hit.summary.trim() : p.summary,
            keywordsText: nextKeywords,
            entitiesText: nextEntities,
            category: typeof hit.category === "string" && hit.category.trim() ? hit.category.trim() : p.category,
            importance:
              typeof hit.importance === "number" && Number.isFinite(hit.importance)
                ? String(hit.importance)
                : p.importance,
            confidence:
              typeof hit.confidence === "number" && Number.isFinite(hit.confidence)
                ? String(hit.confidence)
                : p.confidence,
            curation_status: "llm_curated",
          };
        })
      );
      setPreviews([]);
      setNotice(`已解析并填充 ${matched} 条大模型重整建议，请点击「预览变更与冲突」确认。`);
    } catch (err) {
      setError(`JSON 解析失败：${err instanceof Error ? err.message : "格式无效"}`);
    }
  };

  const handlePreview = async () => {
    if (!activeJob || proposals.length === 0) return;
    setBusy("正在生成变更预览与冲突检测...");
    setError("");
    try {
      const res = await edcaApi.previewRecurationBatch(activeJob.job_id, buildPayloadProposals());
      setPreviews(res.previews || []);
      setNotice(`已生成 ${res.count} 条变更预览，请核对修改前/修改后标签、向量处理策略及冲突提示。`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "预览生成失败");
    } finally {
      setBusy("");
    }
  };

  const handleApply = async () => {
    if (!activeJob || proposals.length === 0) return;
    setBusy("正在应用本批语义重整并保存回滚快照...");
    setError("");
    try {
      const res = await edcaApi.applyRecurationBatch(activeJob.job_id, buildPayloadProposals(), true);
      setActiveJob(res.job);
      setBatchItems([]);
      setProposals([]);
      setPreviews([]);
      setExportPrompt(null);
      setLlmJsonInput("");
      await loadJobs();
      onApplied();
      setNotice(
        `第 ${res.batch_index} 批已应用（共 ${res.applied_count} 条）：保留原向量 ${res.vectors_preserved} 条，重算向量 ${res.vectors_recomputed} 条。随时可一键回滚。`
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "应用修改失败");
    } finally {
      setBusy("");
    }
  };

  const handleRollback = async (targetBatchIndex?: number) => {
    if (!activeJob) return;
    setBusy("正在回滚历史重整批次...");
    setError("");
    try {
      const res = await edcaApi.rollbackRecurationBatch(activeJob.job_id, targetBatchIndex);
      setActiveJob(res.job);
      await loadJobs();
      onApplied();
      setNotice(`已回滚第 ${res.batch_index} 批，完整恢复 ${res.restored_count} 条记忆的修改前状态。`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "回滚失败");
    } finally {
      setBusy("");
    }
  };

  const updateProposal = (memoryId: string, patch: Partial<EditableProposal>) => {
    setProposals((prev) => prev.map((p) => (p.memory_id === memoryId ? { ...p, ...patch } : p)));
    setPreviews([]);
  };

  const activeBatches = (activeJob?.batches || []).filter((b) => !b.rolled_back_at);

  return (
    <div className="rc-scroll">
      <div className="rc-page">
        {/* Header & Guardrail notice */}
        <div className="rc-head">
          <div>
            <div className="rc-title">
              <Sparkles size={17} color="var(--accent)" />
              <h2>历史记忆语义重整（可选 · 分批 · 可回滚）</h2>
            </div>
            <p className="rc-sub">
              仅清理历史 Bigram 碎片标签、补充分类与重要度。全程保留原 memory_id、来源记录、创建时间与版本链；摘要未变动时直接复用现有 BGE 向量。
            </p>
          </div>
          {paused && (
            <div className="rc-warn">
              <AlertTriangle size={14} />
              当前处于暂停或隐私模式，仅可查看与回滚
            </div>
          )}
        </div>

        {/* Step 1: Create Job Panel */}
        <section className="card rc-section">
          <div className="obs-section-title">
            <span>1. 选择待重整的历史记忆范围</span>
            <span className="mono">不强制全量重算 · 支持断点续跑</span>
          </div>
          <div className="rc-form-grid">
            <label className="rc-label">
              记忆空间
              <select className="space-select" value={spaceId} onChange={(e) => setSpaceId(e.target.value)}>
                <option value="all">全部空间</option>
                {spaces.map((s) => (
                  <option key={s.space_id} value={s.space_id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="rc-label">
              筛选条件
              <select className="space-select" value={filterStatus} onChange={(e) => setFilterStatus(e.target.value)}>
                {FILTER_OPTIONS.map(([val, lbl]) => (
                  <option key={val} value={val}>
                    {lbl}
                  </option>
                ))}
              </select>
            </label>
            <label className="rc-label">
              每批条数
              <select className="space-select" value={batchSize} onChange={(e) => setBatchSize(Number(e.target.value))}>
                <option value={10}>10 条 / 批</option>
                <option value={20}>20 条 / 批</option>
                <option value={50}>50 条 / 批</option>
              </select>
            </label>
            <button className="btn btn-primary" disabled={!!busy || paused} onClick={handleCreateJob}>
              <RefreshCw size={14} />
              创建重整任务
            </button>
          </div>

          <label className="rc-check">
            <input
              type="checkbox"
              checked={authorizedExternal}
              onChange={(e) => setAuthorizedExternal(e.target.checked)}
            />
            <ShieldCheck size={14} color={authorizedExternal ? "var(--accent)" : "var(--ink-muted)"} />
            <span>
              明确授权：允许生成脱敏后的大模型整理提示词，由我手动粘贴给已连接的大模型（不勾选时仅限本地修改，绝不生成外发内容）
            </span>
          </label>
        </section>

        {error && (
          <div className="quote-box rc-msg">
            {error}
          </div>
        )}
        {notice && (
          <div className="quote-box rc-msg ok">
            {notice}
          </div>
        )}

        {/* Step 2: Active Job & Batch Controls */}
        {jobs.length > 0 && (
          <section className="card rc-section">
            <div className="rc-toolbar">
              <div className="rc-toolbar-left">
                <span className="rc-toolbar-label">当前任务</span>
                <select
                  className="space-select rc-job-select"
                  value={activeJob?.job_id || ""}
                  onChange={(e) => {
                    const hit = jobs.find((j) => j.job_id === e.target.value) || null;
                    setActiveJob(hit);
                    setBatchItems([]);
                    setProposals([]);
                    setPreviews([]);
                    setExportPrompt(null);
                  }}
                >
                  {jobs.map((j) => (
                    <option key={j.job_id} value={j.job_id}>
                      {j.job_id} · {JOB_STATUS_LABELS[j.status] || j.status} ({j.processed_count}/{j.total_candidates})
                    </option>
                  ))}
                </select>
                {activeJob && (
                  <div className="meta-line">
                    <span>状态：{JOB_STATUS_LABELS[activeJob.status] || activeJob.status}</span>
                    <span className="meta-sep">·</span>
                    <span className="mono">
                      已处理 {activeJob.processed_count}/{activeJob.total_candidates}
                    </span>
                    <span className="meta-sep">·</span>
                    <span className="mono">已应用 {activeJob.applied_count} 条</span>
                  </div>
                )}
              </div>

              {activeJob && (
                <div className="rc-actions">
                  <button
                    className="btn btn-primary btn-sm"
                    disabled={!!busy || paused || activeJob.status !== "running"}
                    onClick={() => handleFetchNextBatch()}
                   
                  >
                    拉取下一批（{activeJob.batch_size} 条）
                  </button>
                  <button
                    className="btn btn-sm"
                    disabled={!!busy || activeJob.status === "completed"}
                    onClick={handlePauseOrResume}
                   
                  >
                    {activeJob.status === "paused" ? <Play size={13} /> : <Pause size={13} />}
                    {activeJob.status === "paused" ? "恢复任务" : "暂停任务"}
                  </button>
                  {activeBatches.length > 0 && (
                    <button
                      className="btn btn-danger btn-sm"
                      disabled={!!busy}
                      onClick={() => handleRollback()}
                     
                    >
                      <RotateCcw size={13} />
                      回滚最近批次
                    </button>
                  )}
                </div>
              )}
            </div>

            {activeJob && activeJob.batches.length > 0 && (
              <div className="rc-divider">
                <div className="obs-section-title">
                  <span>已提交批次快照（支持按批回滚）</span>
                </div>
                <div className="rc-actions">
                  {activeJob.batches.map((b) => (
                    <div
                      key={b.batch_index}
                      className={`rc-batch ${b.rolled_back_at ? "rolled" : ""}`}
                    >
                      <span className="mono">第 {b.batch_index} 批</span>
                      <span className="meta-sep">·</span>
                      <span>{b.count} 条</span>
                      {b.rolled_back_at ? (
                        <span className="rc-muted">已回滚</span>
                      ) : (
                        <button
                          className="btn btn-ghost btn-xs"
                          disabled={!!busy}
                          onClick={() => handleRollback(b.batch_index)}
                        >
                          回滚
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </section>
        )}

        {/* Step 3: Current Batch Workspace (Optional LLM Export + Inline Editor) */}
        {batchItems.length > 0 && (
          <section className="card rc-section">
            <div className="rc-toolbar">
              <div className="obs-section-title">
                <span>
                  2. 第 {batchIndex} 批整理工作区（共 {batchItems.length} 条 · 剩余 {remaining} 条）
                </span>
              </div>
              <div className="rc-actions">
                {!exportPrompt && (
                  <button
                    className="btn btn-sm"
                    disabled={!!busy || paused}
                    onClick={() => {
                      setAuthorizedExternal(true);
                      void handleFetchNextBatch(true);
                    }}
                  >
                    <ShieldCheck size={13} />
                    授权并生成大模型提示词
                  </button>
                )}
                <button
                  className="btn btn-primary btn-sm"
                  disabled={!!busy || proposals.length === 0}
                  onClick={handlePreview}
                >
                  预览变更与冲突
                </button>
              </div>
            </div>

            {/* Optional Authorized LLM Prompt Copy / Paste */}
            {exportPrompt && (
              <div
                className="rc-llm"
              >
                <div className="rc-stack">
                  <div className="rc-stack-head">
                    <span className="rc-stack-title">脱敏重整提示词（发送给已连接大模型）</span>
                    <button className="btn btn-sm" onClick={handleCopyPrompt}>
                      <ClipboardCopy size={13} />
                      复制提示词
                    </button>
                  </div>
                  <textarea
                    readOnly
                    rows={6}
                    value={exportPrompt}
                    className="rc-textarea mono"
                  />
                </div>
                <div className="rc-stack">
                  <div className="rc-stack-head">
                    <span className="rc-stack-title">粘贴大模型返回的 JSON</span>
                    <button
                      className="btn btn-primary btn-sm"
                      disabled={!llmJsonInput.trim()}
                      onClick={handleParseLlmJson}
                    >
                      解析并填充
                    </button>
                  </div>
                  <textarea
                    rows={6}
                    value={llmJsonInput}
                    onChange={(e) => setLlmJsonInput(e.target.value)}
                    placeholder='粘贴大模型返回的 {"items": [{"memory_id": "...", "summary": "...", "keywords": [...], "entities": [...], "category": "项目决策", "importance": 0.85, "confidence": 0.95}]}'
                    className="rc-textarea mono"
                  />
                </div>
              </div>
            )}

            {/* Per-item inline editing cards */}
            <div className="rc-stack">
              {batchItems.map((item) => {
                const prop = proposals.find((p) => p.memory_id === item.memory_id);
                if (!prop) return null;
                return (
                  <div key={item.memory_id} className="rc-item">
                    <div className="meta-line">
                      <span className="mono">{item.memory_id}</span>
                      <span className="meta-sep">·</span>
                      <span>{item.source_agent}</span>
                      <span className="meta-sep">·</span>
                      <span className="mono">{item.recorded_at.slice(0, 10)}</span>
                      <span className="meta-sep">·</span>
                      <span>当前状态：{CURATION_STATUS_LABELS[item.curation_status] || item.curation_status_label}</span>
                      <span className="meta-sep">·</span>
                      <span>旧标签：{item.keywords.length ? item.keywords.join(" / ") : "无"}</span>
                    </div>

                    <div className="rc-quote">原话：{item.verbatim_quote}</div>

                    <div className="rc-grid-2 wide">
                      <label className="rc-label sm">
                        语义摘要（保持不变则直接保留原 BGE 向量）
                        <input
                          className="search-input"
                         
                          value={prop.summary}
                          onChange={(e) => updateProposal(item.memory_id, { summary: e.target.value })}
                        />
                      </label>
                      <label className="rc-label sm">
                        语义标签（逗号分隔，3~8 个高质量概念）
                        <input
                          className="search-input"
                         
                          value={prop.keywordsText}
                          onChange={(e) => updateProposal(item.memory_id, { keywordsText: e.target.value })}
                        />
                      </label>
                    </div>

                    <div className="rc-grid-4">
                      <label className="rc-label sm">
                        实体（人物/项目/产品，逗号分隔）
                        <input
                          className="search-input"
                         
                          value={prop.entitiesText}
                          onChange={(e) => updateProposal(item.memory_id, { entitiesText: e.target.value })}
                        />
                      </label>
                      <label className="rc-label sm">
                        记忆分类
                        <select
                          className="space-select"
                         
                          value={prop.category}
                          onChange={(e) => updateProposal(item.memory_id, { category: e.target.value })}
                        >
                          {RECOMMENDED_CATEGORIES.map((cat) => (
                            <option key={cat} value={cat}>
                              {cat}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="rc-label sm">
                        重要度 (0~1)
                        <input
                          className="search-input mono"
                         
                          value={prop.importance}
                          onChange={(e) => updateProposal(item.memory_id, { importance: e.target.value })}
                        />
                      </label>
                      <label className="rc-label sm">
                        置信度 (0~1)
                        <input
                          className="search-input mono"
                         
                          value={prop.confidence}
                          onChange={(e) => updateProposal(item.memory_id, { confidence: e.target.value })}
                        />
                      </label>
                    </div>

                    {(item.duplicates.length > 0 || item.conflicts.length > 0) && (
                      <div style={{ fontSize: 12, color: "var(--status-warn)", display: "flex", alignItems: "center", gap: 6 }}>
                        <AlertTriangle size={13} />
                        {item.duplicates.length > 0 && <span>发现 {item.duplicates.length} 条高相似历史记忆</span>}
                        {item.conflicts.length > 0 && <span>发现 {item.conflicts.length} 条可能冲突的旧记录</span>}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </section>
        )}

        {/* Step 4: Preview Diff & Explicit Apply Confirmation */}
        {previews.length > 0 && (
          <section className="card card-accent rc-section">
            <div className="rc-toolbar">
              <div className="obs-section-title">
                <span>3. 变更前后对比预览（需明确确认后才写入本地库）</span>
              </div>
              <button
                className="btn btn-primary"
                disabled={!!busy || paused}
                onClick={handleApply}
              >
                <Check size={14} />
                确认应用本批修改（{previews.length} 条）
              </button>
            </div>

            <div className="rc-stack">
              {previews.map((pv) => (
                <div key={pv.memory_id} className="rc-item">
                  <div className="meta-line">
                    <span className="mono">{pv.memory_id}</span>
                    <span className="meta-sep">·</span>
                    <span className={pv.summary_changed ? "rc-warn-text" : "rc-accent-text"}>
                      {pv.vector_action === "preserve_existing" ? "摘要未变 · 保留原 BGE 向量" : "摘要已变 · 应用时增量重算向量"}
                    </span>
                    <span className="meta-sep">·</span>
                    <span>
                      分类：{pv.before.category || "未分类"} → <strong>{pv.after.category}</strong>
                    </span>
                  </div>
                  <div className="rc-grid-2">
                    <div>
                      <div className="rc-muted">修改前</div>
                      <div className="rc-text">{pv.before.summary}</div>
                      <div className="rc-muted mt">
                        标签：{pv.before.keywords.length ? pv.before.keywords.join(" · ") : "无"}
                      </div>
                    </div>
                    <div>
                      <div className="rc-muted accent">修改后</div>
                      <div className="rc-text after">{pv.after.summary}</div>
                      <div className="rc-text after mt">
                        标签：{pv.after.keywords.length ? pv.after.keywords.join(" · ") : "无"}
                      </div>
                    </div>
                  </div>
                  {(pv.duplicates.length > 0 || pv.conflicts.length > 0) && (
                    <div className="rc-warn-text">
                      {pv.duplicates.map((d) => (
                        <div key={d.memory_id}>
                          重复提示：与 {d.memory_id} 相似度 {Math.round(d.similarity * 100)}%（{d.summary}）
                        </div>
                      ))}
                      {pv.conflicts.map((c) => (
                        <div key={c.memory_id}>
                          冲突提示：与 {c.memory_id}（{c.summary}）— {c.reason}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </section>
        )}
      </div>
    </div>
  );
};
