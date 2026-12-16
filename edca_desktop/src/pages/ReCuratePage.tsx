import React, { useCallback, useEffect, useState } from "react";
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
    <div style={{ flex: 1, overflowY: "auto", padding: "22px 28px 40px", background: "var(--bg-app)" }}>
      <div style={{ maxWidth: 1120, margin: "0 auto", display: "flex", flexDirection: "column", gap: 18 }}>
        {/* Header & Guardrail notice */}
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "flex-start",
            gap: 16,
            flexWrap: "wrap",
          }}
        >
          <div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <Sparkles size={17} color="var(--accent)" />
              <h2 style={{ margin: 0, fontSize: 18, fontWeight: 600 }}>历史记忆语义重整（可选 · 分批 · 可回滚）</h2>
            </div>
            <p style={{ margin: "6px 0 0", fontSize: 13, color: "var(--ink-secondary)", lineHeight: 1.6 }}>
              仅清理历史 Bigram 碎片标签、补充分类与重要度。全程保留原 memory_id、来源记录、创建时间与版本链；摘要未变动时直接复用现有 BGE 向量。
            </p>
          </div>
          {paused && (
            <div style={{ fontSize: 12.5, color: "var(--status-warn)", display: "flex", alignItems: "center", gap: 6 }}>
              <AlertTriangle size={14} />
              当前处于暂停或隐私模式，仅可查看与回滚
            </div>
          )}
        </div>

        {/* Step 1: Create Job Panel */}
        <section
          style={{
            background: "var(--bg-panel)",
            border: "1px solid var(--border-hairline)",
            borderRadius: 10,
            padding: 16,
            display: "flex",
            flexDirection: "column",
            gap: 12,
          }}
        >
          <div className="obs-section-title">
            <span>1. 选择待重整的历史记忆范围</span>
            <span className="mono">不强制全量重算 · 支持断点续跑</span>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1.4fr 140px auto", gap: 10, alignItems: "end" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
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
            <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
              筛选条件
              <select className="space-select" value={filterStatus} onChange={(e) => setFilterStatus(e.target.value)}>
                {FILTER_OPTIONS.map(([val, lbl]) => (
                  <option key={val} value={val}>
                    {lbl}
                  </option>
                ))}
              </select>
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12, color: "var(--ink-secondary)" }}>
              每批条数
              <select className="space-select" value={batchSize} onChange={(e) => setBatchSize(Number(e.target.value))}>
                <option value={10}>10 条 / 批</option>
                <option value={20}>20 条 / 批</option>
                <option value={50}>50 条 / 批</option>
              </select>
            </label>
            <button className="btn btn-primary" disabled={!!busy || paused} onClick={handleCreateJob} style={{ height: 36 }}>
              <RefreshCw size={14} />
              创建重整任务
            </button>
          </div>

          <label
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              fontSize: 12.5,
              color: "var(--ink-secondary)",
              cursor: "pointer",
            }}
          >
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
          <div className="quote-box" style={{ borderColor: "var(--status-err)", color: "var(--status-err)", fontSize: 13 }}>
            {error}
          </div>
        )}
        {notice && (
          <div className="quote-box" style={{ borderColor: "var(--accent)", color: "var(--ink-primary)", fontSize: 13 }}>
            {notice}
          </div>
        )}

        {/* Step 2: Active Job & Batch Controls */}
        {jobs.length > 0 && (
          <section
            style={{
              background: "var(--bg-panel)",
              border: "1px solid var(--border-hairline)",
              borderRadius: 10,
              padding: 16,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
              <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                <span style={{ fontSize: 12.5, color: "var(--ink-secondary)" }}>当前任务</span>
                <select
                  className="space-select"
                  style={{ minWidth: 220, height: 32 }}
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
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  <button
                    className="btn btn-primary"
                    disabled={!!busy || paused || activeJob.status !== "running"}
                    onClick={() => handleFetchNextBatch()}
                    style={{ height: 32, fontSize: 12.5 }}
                  >
                    拉取下一批（{activeJob.batch_size} 条）
                  </button>
                  <button
                    className="btn"
                    disabled={!!busy || activeJob.status === "completed"}
                    onClick={handlePauseOrResume}
                    style={{ height: 32, fontSize: 12.5 }}
                  >
                    {activeJob.status === "paused" ? <Play size={13} /> : <Pause size={13} />}
                    {activeJob.status === "paused" ? "恢复任务" : "暂停任务"}
                  </button>
                  {activeBatches.length > 0 && (
                    <button
                      className="btn btn-danger"
                      disabled={!!busy}
                      onClick={() => handleRollback()}
                      style={{ height: 32, fontSize: 12.5 }}
                    >
                      <RotateCcw size={13} />
                      回滚最近批次
                    </button>
                  )}
                </div>
              )}
            </div>

            {activeJob && activeJob.batches.length > 0 && (
              <div style={{ display: "flex", flexDirection: "column", gap: 6, paddingTop: 6, borderTop: "1px solid var(--border-hairline)" }}>
                <div className="obs-section-title">
                  <span>已提交批次快照（支持按批回滚）</span>
                </div>
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  {activeJob.batches.map((b) => (
                    <div
                      key={b.batch_index}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 8,
                        padding: "5px 10px",
                        borderRadius: 6,
                        border: "1px solid var(--border-hairline)",
                        background: "var(--bg-app)",
                        fontSize: 12,
                        opacity: b.rolled_back_at ? 0.55 : 1,
                      }}
                    >
                      <span className="mono">第 {b.batch_index} 批</span>
                      <span className="meta-sep">·</span>
                      <span>{b.count} 条</span>
                      {b.rolled_back_at ? (
                        <span style={{ color: "var(--ink-muted)" }}>已回滚</span>
                      ) : (
                        <button
                          className="btn btn-ghost"
                          style={{ height: 22, padding: "0 6px", fontSize: 11.5 }}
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
          <section
            style={{
              background: "var(--bg-panel)",
              border: "1px solid var(--border-hairline)",
              borderRadius: 10,
              padding: 16,
              display: "flex",
              flexDirection: "column",
              gap: 14,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 10 }}>
              <div className="obs-section-title" style={{ margin: 0 }}>
                <span>
                  2. 第 {batchIndex} 批整理工作区（共 {batchItems.length} 条 · 剩余 {remaining} 条）
                </span>
              </div>
              <div style={{ display: "flex", gap: 8 }}>
                {!exportPrompt && (
                  <button
                    className="btn"
                    style={{ height: 30, fontSize: 12 }}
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
                  className="btn btn-primary"
                  style={{ height: 30, fontSize: 12 }}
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
                style={{
                  display: "grid",
                  gridTemplateColumns: "1fr 1fr",
                  gap: 12,
                  padding: 12,
                  borderRadius: 8,
                  border: "1px solid var(--border-hairline)",
                  background: "var(--bg-app)",
                }}
              >
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                    <span style={{ fontSize: 12.5, fontWeight: 600 }}>脱敏重整提示词（发送给已连接大模型）</span>
                    <button className="btn" style={{ height: 28, fontSize: 12 }} onClick={handleCopyPrompt}>
                      <ClipboardCopy size={13} />
                      复制提示词
                    </button>
                  </div>
                  <textarea
                    readOnly
                    rows={6}
                    value={exportPrompt}
                    style={{
                      width: "100%",
                      padding: 8,
                      borderRadius: 6,
                      border: "1px solid var(--border-hairline)",
                      background: "var(--bg-panel)",
                      color: "var(--ink-secondary)",
                      fontSize: 12,
                      fontFamily: "var(--font-mono)",
                    }}
                  />
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                    <span style={{ fontSize: 12.5, fontWeight: 600 }}>粘贴大模型返回的 JSON</span>
                    <button
                      className="btn btn-primary"
                      style={{ height: 28, fontSize: 12 }}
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
                    style={{
                      width: "100%",
                      padding: 8,
                      borderRadius: 6,
                      border: "1px solid var(--border-hairline)",
                      background: "var(--bg-panel)",
                      color: "var(--ink-primary)",
                      fontSize: 12,
                      fontFamily: "var(--font-mono)",
                    }}
                  />
                </div>
              </div>
            )}

            {/* Per-item inline editing cards */}
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {batchItems.map((item) => {
                const prop = proposals.find((p) => p.memory_id === item.memory_id);
                if (!prop) return null;
                return (
                  <div
                    key={item.memory_id}
                    style={{
                      padding: 12,
                      borderRadius: 8,
                      border: "1px solid var(--border-hairline)",
                      background: "var(--bg-app)",
                      display: "flex",
                      flexDirection: "column",
                      gap: 8,
                    }}
                  >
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

                    <div style={{ fontSize: 12, color: "var(--ink-secondary)" }}>原话：{item.verbatim_quote}</div>

                    <div style={{ display: "grid", gridTemplateColumns: "1.4fr 1fr", gap: 8 }}>
                      <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                        语义摘要（保持不变则直接保留原 BGE 向量）
                        <input
                          className="search-input"
                          style={{ height: 32, fontSize: 12.5 }}
                          value={prop.summary}
                          onChange={(e) => updateProposal(item.memory_id, { summary: e.target.value })}
                        />
                      </label>
                      <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                        语义标签（逗号分隔，3~8 个高质量概念）
                        <input
                          className="search-input"
                          style={{ height: 32, fontSize: 12.5 }}
                          value={prop.keywordsText}
                          onChange={(e) => updateProposal(item.memory_id, { keywordsText: e.target.value })}
                        />
                      </label>
                    </div>

                    <div style={{ display: "grid", gridTemplateColumns: "1fr 160px 100px 100px", gap: 8 }}>
                      <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                        实体（人物/项目/产品，逗号分隔）
                        <input
                          className="search-input"
                          style={{ height: 32, fontSize: 12.5 }}
                          value={prop.entitiesText}
                          onChange={(e) => updateProposal(item.memory_id, { entitiesText: e.target.value })}
                        />
                      </label>
                      <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                        记忆分类
                        <select
                          className="space-select"
                          style={{ height: 32, fontSize: 12.5 }}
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
                      <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                        重要度 (0~1)
                        <input
                          className="search-input mono"
                          style={{ height: 32, fontSize: 12.5 }}
                          value={prop.importance}
                          onChange={(e) => updateProposal(item.memory_id, { importance: e.target.value })}
                        />
                      </label>
                      <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                        置信度 (0~1)
                        <input
                          className="search-input mono"
                          style={{ height: 32, fontSize: 12.5 }}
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
          <section
            style={{
              background: "var(--bg-panel)",
              border: "1px solid var(--accent)",
              borderRadius: 10,
              padding: 16,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 10 }}>
              <div className="obs-section-title" style={{ margin: 0 }}>
                <span>3. 变更前后对比预览（需明确确认后才写入本地库）</span>
              </div>
              <button
                className="btn btn-primary"
                disabled={!!busy || paused}
                onClick={handleApply}
                style={{ height: 34, fontSize: 13 }}
              >
                <Check size={14} />
                确认应用本批修改（{previews.length} 条）
              </button>
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {previews.map((pv) => (
                <div
                  key={pv.memory_id}
                  style={{
                    padding: 12,
                    borderRadius: 8,
                    border: "1px solid var(--border-hairline)",
                    background: "var(--bg-app)",
                    display: "flex",
                    flexDirection: "column",
                    gap: 6,
                  }}
                >
                  <div className="meta-line">
                    <span className="mono">{pv.memory_id}</span>
                    <span className="meta-sep">·</span>
                    <span style={{ color: pv.summary_changed ? "var(--status-warn)" : "var(--accent)" }}>
                      {pv.vector_action === "preserve_existing" ? "摘要未变 · 保留原 BGE 向量" : "摘要已变 · 应用时增量重算向量"}
                    </span>
                    <span className="meta-sep">·</span>
                    <span>
                      分类：{pv.before.category || "未分类"} → <strong>{pv.after.category}</strong>
                    </span>
                  </div>
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, fontSize: 12.5 }}>
                    <div>
                      <div style={{ color: "var(--ink-muted)", marginBottom: 3 }}>修改前</div>
                      <div style={{ color: "var(--ink-secondary)" }}>{pv.before.summary}</div>
                      <div style={{ color: "var(--ink-muted)", marginTop: 3 }}>
                        标签：{pv.before.keywords.length ? pv.before.keywords.join(" · ") : "无"}
                      </div>
                    </div>
                    <div>
                      <div style={{ color: "var(--accent)", marginBottom: 3 }}>修改后</div>
                      <div style={{ color: "var(--ink-primary)", fontWeight: 500 }}>{pv.after.summary}</div>
                      <div style={{ color: "var(--ink-primary)", marginTop: 3 }}>
                        标签：{pv.after.keywords.length ? pv.after.keywords.join(" · ") : "无"}
                      </div>
                    </div>
                  </div>
                  {(pv.duplicates.length > 0 || pv.conflicts.length > 0) && (
                    <div style={{ fontSize: 12, color: "var(--status-warn)" }}>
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
