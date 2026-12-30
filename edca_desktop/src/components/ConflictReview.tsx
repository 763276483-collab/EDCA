import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Check, CheckCheck, ChevronLeft, ChevronRight, GitCompareArrows, Link2Off, RotateCcw, X } from "lucide-react";
import { edcaApi, type ComparisonMember, type ConflictPage } from "../api/edcaClient";
import "../styles/conflict-review.css";

type Props = { space: string; memory: string; close: () => void; refresh: () => void };
type Choice = "both" | 0 | 1;
type Revert = { token: string; end: number };

// A bounded longest common subsequence is a reading aid only. It never
// classifies a conflict, invents a match or decides which source to keep.
function highlight(left: string, right: string): React.ReactNode[] {
  if (left.length > 1300 || right.length > 1300) return [left, right];
  // Keep values such as 18.5 or PDF intact when one character changes.
  const tokens = (s: string) => s.match(/[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*|[\s\S]/gu) || [];
  const a = tokens(left), b = tokens(right);
  if (left === right || !a.length || !b.length || a.length > 420 || b.length > 420) return [left,right];
  const stride = b.length + 1, lengths = new Uint16Array((a.length + 1) * stride);
  for (let i = a.length - 1; i >= 0; --i) {
    for (let j = b.length - 1; j >= 0; --j) {
      const w = i * stride + j;
      lengths[w] = a[i] === b[j] ? 1 + lengths[w + stride + 1]
        : Math.max(lengths[w+stride], lengths[w+1]);
    }
  }
  if (lengths[0] < 4 || 4 * lengths[0] < a.length + b.length) return [left,right];
  let i = 0, j = 0;
  const equalA = new Set<number>(), equalB = new Set<number>();
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { equalA.add(i++); equalB.add(j++); }
    else if (lengths[(i+1) * stride + j] >= lengths[i * stride + j + 1]) i++;
    else j++;
  }
  function parts(chars: string[], same: Set<number>) {
    const spans: React.ReactNode[] = [];
    for (let start = 0; start < chars.length;) {
      let end = start + 1;
      while (end < chars.length && same.has(start) === same.has(end)) end++;
      const value = chars.slice(start,end).join("");
      spans.push(same.has(start) ? value : <mark key={start}>{value}</mark>);
      start = end;
    }
    return spans;
  }
  return [parts(a,equalA), parts(b,equalB)];
}

function when(value?: string | null) {
  if (!value) return "未注明";
  const time = Date.parse(value);
  return Number.isFinite(time)
    ? new Date(time+8*3600000).toISOString().slice(0,16).replace("T"," ")
    : value.slice(0,25);
}

function Member({ item, index, children, choice, enabled, choose }: {
  item: ComparisonMember; index: 0 | 1; children: React.ReactNode; choice: Choice | null;
  enabled: boolean; choose: (i: Choice) => void;
}) {
  const name = index === 0 ? "甲" : "乙";
  const speaker = item.speaker === "user" ? "用户" : item.speaker === "assistant" ? "助手"
    : item.speaker === "tool" ? "工具" : "来源未知";
  const mode = item.kind === "plan" || item.modality === "planned" ? "计划"
    : item.modality === "speculated" ? "推测" : item.category || "记忆";
  const labels = Array.from(new Set([...(item.entities || []), ...item.keywords]));
  return <article className="cp-member" data-side={index} data-selected={index === choice}>
    <header><b>{name}</b><span>{speaker} · {mode}</span>{!!item.pinned && <small>已置顶</small>}</header>
    <div className="cp-text">{children || "没有简介"}</div>
    <div className="cp-tags">{labels.slice(0,6).map(s => <span key={s} title={s}>{s}</span>)}</div>
    <dl>
      <dt>记录于</dt><dd>{when(item.recorded_at)}</dd>
      {item.effective_at && item.effective_at !== item.recorded_at && <><dt>生效于</dt><dd>{when(item.effective_at)}</dd></>}
      {item.valid_to && <><dt>有效至</dt><dd>{when(item.valid_to)}</dd></>}
      <dt>来源</dt><dd>{item.source_agent === "manual" ? "手动记录" : item.source_agent || "未注明"}</dd>
    </dl>
    {item.verbatim_quote && item.verbatim_quote !== item.summary
      ? <details><summary>查看原文 · {item.verbatim_quote.length.toLocaleString()} 字符</summary>
          <div className="cp-quote" tabIndex={0}>{item.verbatim_quote}</div></details>
      : <p className="cp-same">{item.verbatim_quote ? "原文与简介一致" : "没有可核对的原文"}</p>}
    {enabled && <button className="cp-select" type="button" disabled={choice !== null} onClick={() => choose(index)}>
      <Check />以{name}为准
    </button>}
  </article>;
}

export function ConflictReview({ space, memory, close, refresh }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const [request, setRequest] = useState({ index: 0, focus: memory });
  const [page, setPage] = useState<ConflictPage | null>(null);
  const [choice, setChoice] = useState<Choice | null>(null);
  const [undo, setUndo] = useState<Revert | null>(null);
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const [seconds, setSeconds] = useState(0);
  const pair = page?.pair;
  const texts = useMemo(() => pair ? highlight(pair.members[0].summary, pair.members[1].summary) : [], [pair]);
  const move = (index: number, focus = request.focus) => {
    setProblem(""); setChoice(null); setPage(null); setRequest({ index, focus });
  };
  useLayoutEffect(() => {
    const el = dialog.current!;
    el.showModal(); 
    return () => el.close();
  }, []);
  useLayoutEffect(() => { if (choice !== null) cancel.current?.focus(); }, [choice]);
  useEffect(() => {
    const ctrl = new AbortController();
    edcaApi.compareConflict(space,request.focus,request.index,ctrl.signal).then(p => {
      if (ctrl.signal.aborted) return;
      if (p.pair && ((space !== "all" && p.pair.space_id !== space)
          || (request.focus && !p.pair.members.some(m => m.memory_id === request.focus)))) {
        throw new Error("核对范围已变化，请刷新。");
      }
      setPage(p);
    }).catch(err => { if (!ctrl.signal.aborted) setProblem(err.message || "核对记录加载失败。"); });
    return () => ctrl.abort();
  }, [request,space]);
  useEffect(() => {
    if (!undo) return;
    const tick = () => {
      const left = Math.ceil((undo.end-Date.now())/1000);
      setSeconds(Math.max(left,0));
      if (left <= 0) setUndo(null);
    };
    tick();
    const timer = window.setInterval(tick,1000);
    return () => clearInterval(timer);
  }, [undo]);

  const commit = async (revert: boolean) => {
    if (submitting.current || (revert ? !undo : !pair || choice === null)) return;
    submitting.current = true;
    setBusy(true);
    setProblem("");
    try {
      if (revert && undo) {
        await edcaApi.undoConflict(undo.token);
        setNote("已撤回上次处理，两条记录恢复为核对前的状态。");
        setUndo(null);
      } else if (pair && choice !== null) {
        const winner = choice === "both" ? undefined : pair.members[choice].memory_id;
        const result = await edcaApi.decideConflict(pair,winner);
        const message = choice === "both" ? "已解除这两条之间的冲突标记。" : "已确认当前版本，另一条保留在历史中。";
        setNote(message);
        setSeconds(result.seconds);
        setUndo(result.undo ? {token: result.undo,end:Date.now()+1000*result.seconds} : null);
      }
      move(revert ? 0 : page?.index || 0);
      refresh();
    } catch (err: any) {
      setPage(null); setUndo(null); setChoice(null); setNote("");
      setProblem(err?.status ? err.message : "未收到保存结果。请刷新核实最新状态。");
      refresh();
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  };
  const dismiss = () => {
    if (busy) return;
    if (choice !== null) setChoice(null);
    else close();
  };
  const which = choice === 0 ? "甲" : "乙";
  return <dialog ref={dialog} className="cp-dialog" aria-labelledby="cp-title"
    onCancel={e => { e.preventDefault(); dismiss(); }}>
    <div className="cp-frame">
      <header className="cp-head"><div className="cp-badge"><GitCompareArrows /></div>
        <div><h2 id="cp-title">核对冲突</h2>
          <p>{pair?.space_name || "主电脑本机"} · {request.focus ? "仅此条关联" : space === "all" ? "全部空间" : "当前空间"} · 东八区时间</p>
        </div>
        <button type="button" className="cp-icon" aria-label="关闭核对" disabled={busy} onClick={dismiss}><X /></button>
      </header>
      {note && <div role="status" className="cp-saved"><span><CheckCheck />{note}</span>
        {undo && <button type="button" disabled={busy || choice !== null}
          title="只可撤回最近一次操作，记忆库变化后失效" onClick={() => void commit(true)}>
          <RotateCcw />撤回 · {seconds} 秒</button>}</div>}
      <div key={pair?.preview_token || "empty"} className="cp-scroll">
        {problem ? <div className="cp-empty" role="alert"><p>{problem}</p>
          <button type="button" onClick={() => move(request.index)}>重新核对</button></div>
          : !page ? <p className="cp-empty" role="status">正在核对两条记录…</p>
          : !pair ? <div className="cp-empty"><CheckCheck />
              <h3>{request.focus ? "这条记忆没有其他待核对项" : "当前范围没有待核对的冲突"}</h3>
              <p>已处理的原文仍保存在记忆库中。</p>
              <button type="button" onClick={close}>返回记忆星空</button>
            </div> : <>
            <section className="cp-reason">
              <h3>{pair.reason}</h3>
              <p>对照两条记录的主体、时间和适用条件。核对前，两条记录都不会自动提供给助手。</p>
            </section>
            <div className="cp-members">{([0,1] as const).map(i =>
              <Member key={pair.members[i].memory_id} item={pair.members[i]} index={i} choice={choice}
                enabled={pair.can_select && !busy} choose={setChoice}>{texts[i]}</Member>)}</div>
            {!pair.can_unlink ? <p className="cp-hint">原文过长或记录已不在当前有效期内，仅供核对。</p>
              : pair.related ? <p className="cp-hint">还有其他关联冲突。可单独解除这一对的标记，其他关联仍会保留。</p>
              : !pair.can_select && <p className="cp-hint">此处仅能核对两条是否独立。计划、其他来源和已置顶等记录保留原有状态。</p>}
          </>}
      </div>
      {choice !== null && pair ?
        <div className="cp-confirm">
          <div><strong>{choice === "both" ? "确认两条互不冲突？" : `确认以${which}为准？`}</strong>
            <p>{choice === "both" ? "两条原文都保留。没有其他限制的记录会恢复自动检索。"
              : `另一条转为历史版本，记录${which}标为用户已确认。原文不会删除。`}</p>
          </div>
          <div><button type="button" ref={cancel} disabled={busy} onClick={() => setChoice(null)}>取消</button>
            <button className="cp-submit" type="button" disabled={busy} onClick={() => void commit(false)}>
              {busy ? "正在保存…" : "确认处理"}</button></div>
        </div>
        : <footer className="cp-foot">
          <div className="cp-pager">
            <button className="cp-icon" type="button" aria-label="上一对" disabled={!page || busy || !page.index}
              onClick={() => page && move(page.index-1)}><ChevronLeft /></button>
            <span>{page && page.total ? page.index+1 : 0} / {page?.total || 0} 对</span>
            <button className="cp-icon" type="button" aria-label="下一对" disabled={!page || busy || page.index+1>=page.total}
              onClick={() => page && move(page.index+1)}><ChevronRight /></button>
          </div>
          {request.focus && <button type="button" disabled={busy} onClick={() => move(0,"")}>看全部</button>}
          {pair?.can_unlink && <button className="cp-unlink" type="button" disabled={busy} onClick={() => setChoice("both")}>
            <Link2Off />两条互不冲突</button>}
        </footer>}
    </div>
  </dialog>;
}
