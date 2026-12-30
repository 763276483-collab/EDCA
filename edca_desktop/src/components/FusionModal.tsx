import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  AlertCircle, CheckCircle2, GitMerge, Layers3, LoaderCircle, LockKeyhole,
  Pin, RotateCcw, TriangleAlert, X,
} from "lucide-react";
import {
  edcaApi, EdcaApiError, type FusionPreview, type FusionSubmission, type MemoryItem,
} from "../api/edcaClient";
import {
  assessmentLabel, formatCoverage, fusionSelection, fusionSpaces, sourceName, type FusionSpace,
} from "./fusion";
import "../styles/fusion-preview.css";

interface FusionModalProps {
  sourceMemories: MemoryItem[];
  spaces: FusionSpace[];
  // Older callers can supply suggestion text. Only the fresh preview may seed
  // the editor, since permissions and sources may have changed meanwhile.
  initialTopic?: string;
  initialSummary?: string;
  onClose: (refresh?: boolean) => void;
  onConfirm: (payload: FusionSubmission) => Promise<void>;
}

type Selection = { source_ids: string[]; space_id: string };
type PreviewState =
  | { kind: "loading" }
  | { kind: "ready"; preview: FusionPreview }
  | { kind: "blocked" | "retry" | "unknown"; reason: string };

function unavailable(error: unknown, writing = false): PreviewState {
  if (error instanceof EdcaApiError) {
    if (error.status === 403 || error.code === "already_fused") {
      return { kind: "blocked", reason: error.message };
    }
    if ([400, 409].includes(error.status)) return { kind: "retry", reason: error.message };
  }
  return writing
    ? { kind: "unknown", reason: "请先在「已融合」里查看结果，避免重复保存。" }
    : { kind: "retry", reason: "暂时无法读取预览，请检查本机服务后重试。" };
}

function checkPreview(p: FusionPreview, ids: string[]): PreviewState {
  const a = p?.assessment;
  if (a && (!a.allowed || a.state === "blocked")) {
    return { kind: "blocked", reason: a.reason || "请检查所选记忆的状态。" };
  }
  // Keep provenance, weights and the submit token together from one response.
  if (!a || a.allowed !== true || !["equivalent", "complementary", "review"].includes(a.state) ||
    typeof p.topic !== "string" || typeof a.reason !== "string" || typeof a.proposed_summary !== "string" ||
    !p.preview_token?.trim() || !Array.isArray(p.sources) || p.sources.length !== ids.length ||
    !p.sources.every((s, i) => s.memory_id === ids[i] && typeof s.summary === "string" &&
      typeof s.recorded_at === "string" && typeof s.source_agent === "string") ||
    a.source_count !== ids.length || !Array.isArray(a.labels) ||
    ![a.source_groups, a.source_claims, a.source_weights].every(
      values => Array.isArray(values) && values.length === ids.length &&
        values.every(value => Number.isFinite(value) && value >= 0)
    ) || !Number.isFinite(a.effective_support) ||
    (a.support_floor != null && (!Number.isFinite(a.support_floor) || a.support_floor < 0 || a.support_floor > a.effective_support))) {
    return { kind: "retry", reason: "预览与当前选择不一致，请重新核对来源。" };
  }
  return { kind: "ready", preview: p };
}

export function FusionModal({ sourceMemories, spaces, onClose, onConfirm }: FusionModalProps) {
  const ids = sourceMemories.map(m => m.memory_id);
  const space = sourceMemories[0]?.space_id;
  const name = fusionSpaces(spaces).get(space);
  const valid = !!name && !!fusionSelection(ids, new Map(sourceMemories.map(m => [m.memory_id, m]))).length;
  // A new order is a new request even when every ID is still present.
  return (
    <PreviewDialog key={JSON.stringify([space, ids, valid])} name={name}
      selection={valid ? { source_ids: ids, space_id: space } : null}
      onClose={onClose} onConfirm={onConfirm} />
  );
}

function PreviewDialog({ selection, name, onClose, onConfirm }: Pick<FusionModalProps, "onClose" | "onConfirm"> & {
  selection: Selection | null; name?: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const saving = useRef(false);
  const [busy, setBusy] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [request] = useState(selection);
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<PreviewState>(request
    ? { kind: "loading" }
    : { kind: "blocked", reason: "请在同一空间重新选择 2 至 32 条有效记忆。" });

  useLayoutEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);

  // A disabled or removed submit button otherwise leaves focus on the body.
  useLayoutEffect(() => {
    if (!dialog.current?.contains(document.activeElement)) title.current?.focus({ preventScroll: true });
  }, [busy, state.kind]);

  useEffect(() => {
    if (!request) return;
    const controller = new AbortController();
    const { signal } = controller;
    const timeout = window.setTimeout(() => {
      controller.abort();
      setState({ kind: "retry", reason: "读取预览超时，请重新预览。" });
    }, 15000);
    async function preview(payload: Selection) {
      try {
        const data = await edcaApi.previewFusion(payload, signal);
        if (!signal.aborted) setState(checkPreview(data, payload.source_ids));
      } catch (e) {
        if (signal.aborted) return;
        setState(unavailable(e));
      } finally {
        window.clearTimeout(timeout);
      }
    }
    queueMicrotask(() => { if (!signal.aborted) void preview(request); });
    return () => {
      controller.abort();
      window.clearTimeout(timeout);
    };
  }, [request, attempt]);

  const close = () => {
    if (!saving.current) onClose(attempt > 0 || (state.kind !== "ready" && state.kind !== "loading"));
  };
  const save = async (edits: Pick<FusionSubmission, "topic" | "summary" | "strategy" | "pinned">) => {
    if (saving.current || state.kind !== "ready" || !request) return;
    saving.current = true;
    setSaveError("");
    setBusy(true);
    try {
      await onConfirm({ ...request, ...edits, preview_token: state.preview.preview_token });
    } catch (e) {
      saving.current = false;
      setBusy(false);
      // Keep the draft only for explicit failures before a write. A stale
      // token must invalidate the source text and any prior opt-in to fold.
      if (e instanceof EdcaApiError && ["invalid_summary", "invalid_topic", "sensitive_input",
        "embedding_failed", "database_busy"].includes(e.code || "")) {
        setSaveError(e.message);
      } else {
        setState(unavailable(e, true));
      }
    }
  };

  return (
    <dialog ref={dialog} className="fus-dialog" aria-labelledby="fus-modal-title" aria-busy={busy}
      onCancel={e => { e.preventDefault(); close(); }}>
      <header className="fus-modal-head">
        <GitMerge size={20} aria-hidden />
        <h2 ref={title} tabIndex={-1} id="fus-modal-title">融合预览</h2>
        {name && <span><LockKeyhole size={13} aria-hidden />{name}</span>}
        <button type="button" className="modal-close-btn" aria-label="关闭预览"
          disabled={busy} onClick={close}><X size={18} /></button>
      </header>
      {state.kind === "ready" ? (
        <FusionEditor preview={state.preview} busy={busy} saveError={saveError} onSave={save} onClose={close} />
      ) : state.kind === "loading" ? (
        <div className="fus-message" role="status">
          <LoaderCircle className="fus-spin" size={26} aria-hidden />
          正在核对来源和内容…
        </div>
      ) : (
        <div className="fus-message">
          <AlertCircle size={26} aria-hidden />
          <h3>{state.kind === "unknown" ? "尚未确认保存结果" : state.kind === "blocked" ? "暂不可融合" : "需要重新预览"}</h3>
          <p role="alert">{state.reason}</p>
          <div>
            <button type="button" className="btn" onClick={close}>返回</button>
            {state.kind === "retry" && <button type="button" className="btn btn-primary"
              onClick={() => { setState({ kind: "loading" }); setAttempt(i => i + 1); }}>
              <RotateCcw size={14} />重新预览
            </button>}
          </div>
        </div>
      )}
    </dialog>
  );
}

function FusionEditor({ preview, busy, saveError, onSave, onClose }: {
  preview: FusionPreview;
  busy: boolean;
  saveError: string;
  onSave: (edits: Pick<FusionSubmission, "topic" | "summary" | "strategy" | "pinned">) => void;
  onClose: () => void;
}) {
  const { assessment: a, sources } = preview;
  const review = a.state === "review" || a.reason_code === "replay";
  const [topic, setTopic] = useState(preview.topic || "");
  const [summary, setSummary] = useState(a.proposed_summary || "");
  const renamed = topic.trim() !== preview.topic.trim();
  const rewritten = summary.trim() !== a.proposed_summary.trim() || renamed;
  const unconfirmed = a.labels.includes("含未确认材料") || a.auto_eligible === false;
  const canFold = a.state === "equivalent" && !review && !rewritten && !unconfirmed && a.can_supersede === true;
  const [fold, setFold] = useState(false);
  const [pinned, setPinned] = useState(false);
  const [checked, setChecked] = useState(false);
  const topicLength = Array.from(topic).length;
  const summaryLength = Array.from(summary).length;
  const valid = topic.trim() && topicLength <= 64 && summary.trim() && summaryLength <= 1200 && (!review || checked);
  const labels = a.labels.filter(label => ["含未确认材料", "来源重叠", "重复不加权"].includes(label));
  return (
    <>
      <div className="fus-modal-body">
        <section className="fus-decision" data-review={review}>
          {review ? <TriangleAlert size={19} /> : <CheckCircle2 size={19} />}
          <div>
            <strong>{assessmentLabel(a)}</strong>
            {labels.map(label => <span key={label}>{label}</span>)}
            <p>{a.reason}</p>
          </div>
        </section>
        <div className="fus-columns">
          <section className="fus-evidence" aria-label="来源核对">
            <div className="fus-column-title"><Layers3 size={15} />来源核对 <span>{sources.length} 条记忆</span></div>
            <div className="fus-coverage">
              <span>出处分组 <b>{a.evidence_groups}</b></span>
              {!review && <span>内容分组 <b>{a.claim_count}</b></span>}
              <span>{a.support_floor != null && a.support_floor < a.effective_support ? "保守覆盖量" : "有效覆盖量"} <b>{formatCoverage(a.support_floor ?? a.effective_support)}</b></span>
            </div>
            <p className="fus-fineprint">
              {a.support_floor != null && a.support_floor < a.effective_support
                ? `有些记录出处不明。上方按可能来自不同出处给出下界，下方权重按同一出处估算，合计约 ${formatCoverage(a.effective_support)}。`
                : "同一出处或重复内容会分摊权重，出处不明的记录按一组估算。"}
              覆盖量不能用来判断真伪。
            </p>
            <ol className="fus-evidence-list" tabIndex={0} aria-label="来源摘要">
              {sources.map((source, i) => (
                <li key={source.memory_id}>
                  <div><b>{sourceName(source.source_agent)}</b>
                    <time dateTime={source.recorded_at}>{source.recorded_at.slice(0, 16).replace("T", " ")}</time>
                  </div>
                  <p>{source.summary || "此记录没有摘要"}</p>
                  <small>出处组 {a.source_groups[i]}{!review && " · 内容组 " + a.source_claims[i]} · 权重 {formatCoverage(a.source_weights[i])}</small>
                </li>
              ))}
            </ol>
          </section>
          <section className="fus-editor" aria-label="编辑摘要">
            <label htmlFor="fus-topic" className="fus-column-title">主题
              <span className={topicLength > 64 ? "fus-over" : ""}>{topicLength} / 64</span>
            </label>
            <input id="fus-topic" className="input" disabled={busy} value={topic}
              aria-invalid={topicLength > 64} onChange={e => {
                setTopic(e.target.value);
                if (e.target.value.trim() !== preview.topic.trim()) setFold(false);
              }} placeholder="为这组记忆命名" />
            <div className="fus-column-title">
              <label htmlFor="fus-summary">融合摘要</label>
              {(renamed || (a.proposed_summary && summary !== a.proposed_summary)) &&
                <button type="button" title="恢复建议的主题和摘要" disabled={busy} onClick={() => {
                  setTopic(preview.topic);
                  if (a.proposed_summary) setSummary(a.proposed_summary);
                }}>
                  <RotateCcw size={12} />恢复建议
                </button>}
              <span className={summaryLength > 1200 ? "fus-over" : ""}>{summaryLength} / 1200</span>
            </div>
            <textarea id="fus-summary" rows={4} className="textarea" disabled={busy} value={summary}
              aria-invalid={summaryLength > 1200} onChange={e => {
                setSummary(e.target.value);
                if (e.target.value.trim() !== a.proposed_summary.trim()) setFold(false);
              }}
              placeholder={review ? "请分项写明对象、时间和条件，保留原有差异。" : "写下希望日后检索到的摘要"} />
            <fieldset disabled={busy} className="fus-strategy">
              <legend>来源处理</legend>
              {canFold ? <>
                <label><input type="radio" name="fusion-strategy" checked={!fold} onChange={() => setFold(false)} />保留来源</label>
                <label><input type="radio" name="fusion-strategy" checked={fold} onChange={() => setFold(true)} />收起重复来源</label>
              </> : <span><LockKeyhole size={13} />保留来源</span>}
              <p className="fus-fineprint">{fold
                ? "收起后原记录的状态不变。删除摘要即可恢复显示。"
                : "原记录仍可单独检索，摘要会保留来源关联。"}</p>
              {(review || rewritten || unconfirmed) && <p className="fus-manual-only" role="status">
                {review ? "这组来源需逐条核对。" : renamed ? "主题已修改。" : rewritten ? "已改写摘要。" : "来源的确认状态或置信度尚不满足自动引用条件。"}
                你仍可主动查询，摘要不会自动加入对话。
              </p>}
            </fieldset>
            {review && <label className="fus-confirm">
              <input type="checkbox" disabled={busy} checked={checked} onChange={e => setChecked(e.target.checked)} />
              我已逐条核对，可以保留来源并汇总
            </label>}
            <label className="fus-pin">
              <input type="checkbox" disabled={busy} checked={pinned} onChange={e => setPinned(e.target.checked)} />
              <Pin size={13} aria-hidden />置顶摘要
            </label>
          </section>
        </div>
      </div>
      <footer className="fus-modal-foot">
        {saveError ? <p role="alert">{saveError}</p> : <p>任一来源被更改或撤销，摘要将失效。</p>}
        <div>
          <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
          <button type="button" className="btn btn-primary" disabled={busy || !valid} onClick={() => {
            if (!busy && valid) onSave({
              topic: topic.trim(), summary: summary.trim(), pinned,
              strategy: canFold && fold ? "supersede_sources" : "merge_keep_sources",
            });
          }}>
            {busy ? "正在保存…" : fold ? "保存并收起" : "保存摘要"}
          </button>
        </div>
      </footer>
    </>
  );
}
