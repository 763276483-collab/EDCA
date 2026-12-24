import React, { useEffect, useRef, useState } from "react";
import { ArrowRight, Check, ChevronRight, ClipboardCopy, FileText, LockKeyhole, MessagesSquare, Sparkles } from "lucide-react";
import { CuratorBatch, edcaApi, EdcaApiError, MemoryItem, Review, SessionCandidate } from "../api/edcaClient";
import "../styles/curator.css";

type Props = {
  spaces: { space_id: string; name: string; excluded?: number }[];
  activeSpace: string; paused: boolean; initialSession?: string;
  onSaved: (space: string) => void; onOpen: () => void;
};
type Session = {
  internal_session_id?: string;
  session_id: string;
  space_id?: string;
  connection_id?: string;
  title: string;
  agent_type: string;
  message_count?: number;
  updated_at: string;
  excluded: number;
};
const curatorSessionKey = (s: Session) => s.internal_session_id || s.session_id;
const toggle = (arr: string[], id: string) => arr.includes(id) ? arr.filter(x => x !== id) : [...arr, id];
const role = (key: string) => ({ user: "用户", assistant: "助手", tool: "工具" }[key] || "角色未知");
const explain = (err: unknown) => err instanceof Error ? err.message : "操作失败，请重试。";

export function CuratorPage({ spaces, activeSpace, initialSession, paused, onSaved, onOpen }: Props) {
  const [space, setSpace] = useState(activeSpace === "all" ? "personal" : activeSpace);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [selected, setSelected] = useState<string[]>(initialSession ? [initialSession] : []);
  const [manual, setManual] = useState(false);
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const [compare, setCompare] = useState(false);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [existing, setExisting] = useState<string[]>([]);
  const [batch, setBatch] = useState<CuratorBatch>();
  const [local, setLocal] = useState(false);
  const [port, setPort] = useState("11434");
  const [model, setModel] = useState("");
  const [models, setModels] = useState<string[]>([]);
  const [result, setResult] = useState("");
  const [prompt, setPrompt] = useState("");
  const [review, setReview] = useState<Review>();
  const [checked, setChecked] = useState<string[]>([]);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [candidates, setCandidates] = useState<SessionCandidate[]>([]);
  const [notice, setNotice] = useState("");
  const [done, setDone] = useState("");
  const [savedSpace, setSavedSpace] = useState("");
  const requestEpoch = useRef(0);
  useEffect(() => () => { requestEpoch.current += 1; }, []);
  const scroll = useRef<HTMLDivElement>(null);
  const sessionsSeqRef = useRef(0);
  const memoriesSeqRef = useRef(0);
  const stage = done ? 3 : review ? 2 : batch ? 1 : 0;
  const options = spaces.filter(s => !s.excluded);
  const spaceName = options.find(s => s.space_id === space)?.name;

  useEffect(() => {
    let alive = true;
    const seq = ++sessionsSeqRef.current;
    if (!paused && !manual) edcaApi.listSessions("", space).then(r => {
      if (alive && seq === sessionsSeqRef.current) setSessions(r.sessions.filter(s => !s.excluded && s.message_count));
    }).catch(err => alive && seq === sessionsSeqRef.current && setError(explain(err)));
    return () => { alive = false; };
  }, [space, manual, paused, done]);
  useEffect(() => {
    let alive = true;
    const seq = ++memoriesSeqRef.current;
    if (!paused && compare) edcaApi.listMemories({ space }).then(r => {
      if (alive && seq === memoriesSeqRef.current) setMemories(r.memories.filter(m => m.status === "active"));
    }).catch(err => alive && seq === memoriesSeqRef.current && setError(explain(err)));
    return () => { alive = false; };
  }, [space, compare, paused]);
  useEffect(() => {
    if (!batch) return;
    const timer = window.setTimeout(() => {
      reset(); setError("批次已过期，请重新选择。");
    }, batch.ttl_seconds * 1000);
    return () => {
      clearTimeout(timer);
      void edcaApi.discard(batch.handle).catch(() => {});
    };
  }, [batch]);
  useEffect(() => { if (paused) reset(); }, [paused]);
  useEffect(() => { scroll.current?.scrollTo(0, 0); }, [stage]);

  function reset() {
    requestEpoch.current += 1;
    setBusy("");
    setBatch(undefined); setReview(undefined); setResult(""); setChecked([]); setPrompt("");
    setError(""); setCandidates([]); setNotice(""); setDone(""); setSavedSpace(""); setSelected([]); setText(""); setExisting([]);
    setCompare(false); setQuery(""); setMemories([]);
  }
  async function act(label: string, action: () => Promise<void>) {
    const epoch = requestEpoch.current;
    setBusy(label); setError(""); setCandidates([]); setNotice("");
    try { await action(); } catch (err) {
      if (epoch !== requestEpoch.current) return;
      if (err instanceof EdcaApiError && err.status === 409 && err.candidates?.length) {
        setError("同名会话属于多个连接，请明确选择下列具体会话后重试。");
        setCandidates(err.candidates);
      } else {
        setError(explain(err));
      }
    } finally { if (epoch === requestEpoch.current) setBusy(""); }
  }
  const prepare = () => act("正在检查范围", async () => {
    const epoch = requestEpoch.current;
    const b = await edcaApi.prepare({ space_id: space, session_ids: manual ? [] : selected,
      text: manual ? text : "", existing_ids: compare ? existing : [] });
    if (epoch !== requestEpoch.current || b.space_id !== space) {
      if (b?.handle) void edcaApi.discard(b.handle).catch(() => {});
      if (epoch !== requestEpoch.current) return;
      throw new Error("预览空间不一致，请重新选择并检查前后端版本。");
    }
    setBatch(b);
  });
  const check = async (raw: string, epoch = requestEpoch.current) => {
    const next = await edcaApi.review(batch!.handle, raw);
    if (epoch !== requestEpoch.current) return;
    setReview(next); setChecked([]); setPrompt("");
  };
  const copy = () => act("正在生成任务", async () => {
    const epoch = requestEpoch.current;
    const data = await edcaApi.getPrompt(batch!.handle);
    if (epoch !== requestEpoch.current) return;
    try {
      await navigator.clipboard.writeText(data.prompt);
      if (epoch !== requestEpoch.current) return;
      setNotice("已复制整理要求和脱敏材料。请在你信任的 AI 中粘贴任务。");
    } catch {
      if (epoch !== requestEpoch.current) return;
      setPrompt(data.prompt);
      setNotice("浏览器未允许自动复制，请选中下面的任务并按 Ctrl+C。");
    }
  });
  const run = () => act("本机模型正在整理", async () => {
    const epoch = requestEpoch.current;
    const data = await edcaApi.runCurator(batch!.handle, Number(port), model.trim());
    if (epoch !== requestEpoch.current) return;
    setResult(data.result);
    await check(data.result, epoch);
  });
  const save = () => act("正在保存", async () => {
    const epoch = requestEpoch.current;
    if (!batch || batch.space_id !== space) throw new Error("目标已变更，请重新预览。");
    const r = await edcaApi.saveReview(batch.handle, review!.review_id, checked, batch.space_id);
    if (epoch !== requestEpoch.current) return;
    if (r.space_id !== batch.space_id || !r.space_name || !r.space_name.trim()) {
      reset();
      setError("保存回执与预览不一致，请先核对记忆列表，避免重复提交。");
      return;
    }
    reset();
    setSavedSpace(r.space_name);
    setDone(`已保存 ${r.memory_ids.length} 条记忆${r.skipped.length ? "，跳过 " + r.skipped.length + " 条重复记录" : ""}`);
    onSaved(r.space_id);
  });
  const visible = sessions.filter(s => (s.title + s.agent_type + (s.connection_id || "")).toLowerCase().includes(query.trim().toLowerCase()));
  const draft = review?.draft;
  const packet = batch?.packet;
  const disabled = !!busy || paused;
  const hasSource = manual ? !!text.trim() : !!selected.length;
  const steps = ["选择材料", "大模型整理", "核对与保存"];

  return <main className="edca-main curator">
    <header className="curator-head">
      <div className="cr-row"><Sparkles size={19} /><h1>大模型离线整理</h1></div>
      <div className="cr-steps">{steps.map((step, i) => <React.Fragment key={step}>
        {i > 0 && <ChevronRight size={14} />}
        <span aria-current={i === stage ? "step" : undefined} className={i <= stage ? "reached" : ""}>
          <b>{i < stage ? <Check size={13}/> : i + 1}</b>{step}
        </span>
      </React.Fragment>)}</div>
    </header>
    <div className="curator-scroll" ref={scroll}>
      <div className="cr-wrap">
        {paused ? <div className="cr-empty">记录已暂停。恢复记录后才能整理历史记忆。</div> :
        done ? <div className="cr-empty">
          <div className="cr-success"><Check size={26} /></div>
          <h2>{done}</h2><p>已写入「{savedSpace}」。可在记忆详情查看原话和出处。</p>
          <div className="cr-row"><button className="btn" onClick={reset}>再整理一批</button>
            <button className="btn btn-primary" onClick={onOpen}>查看记忆 <ArrowRight size={15}/></button></div>
        </div> : !packet ? <>
          <div className="cr-between">
            <div><h2>这次离线整理哪些对话？</h2><p>日常新对话会由当前 Agent 自动写入；这里用于补挖导入的旧会话、漏记长对话或外部粘贴文本（每次处理一个空间，未确认前绝不入库）。</p></div>
            <label className="cr-row">记忆空间
              <select aria-label="整理空间" value={space} onChange={e => { reset(); setSessions([]); setSpace(e.target.value); }}>
                {options.map(s => <option key={s.space_id} value={s.space_id}>{s.name}</option>)}
              </select>
            </label>
          </div>
          <section className="cr-card">
            <div className="cr-between">
              <div className="tab-group">
                <button className={`tab-btn ${!manual ? "active" : ""}`} disabled={disabled} onClick={() => { setManual(false); setError(""); }}><MessagesSquare size={15} />已归档会话</button>
                <button className={`tab-btn ${manual ? "active" : ""}`} disabled={disabled} onClick={() => { setManual(true); setError(""); }}><FileText size={15} />粘贴对话</button>
              </div>
              {!manual && <input className="cr-search" type="search" value={query} onChange={e => setQuery(e.target.value)} placeholder="筛选标题或来源" />}
            </div>
            {manual ? <>
              <textarea disabled={disabled} aria-label="粘贴对话" rows={10} value={text} onChange={e => setText(e.target.value)}
                placeholder={"用户：……\n助手：……\n\n请先移除私密信息，再粘贴允许整理的对话。"} />
              <p>识别“用户：”和“助手：”开头的消息。没有角色标记时，每个非空行算一条，角色和日期留空。</p>
            </> : <>
              <div className="cr-list">{visible.length ? visible.map(s => {
                const sKey = curatorSessionKey(s);
                return (
                <label key={sKey} className={selected.includes(sKey) ? "chosen" : ""}>
                  <input type="checkbox" disabled={disabled} checked={selected.includes(sKey)} onChange={() => { setCandidates([]); setSelected(toggle(selected, sKey)); }}/>
                  <span className="cr-grow">{s.title || "未命名会话"}<small>{s.agent_type}{s.connection_id ? " · " + s.connection_id : ""}{s.session_id && s.session_id !== s.title ? " · " + s.session_id : ""}　·　{s.updated_at.slice(0, 10)}</small></span>
                  <small>{s.message_count} 条消息</small>
                </label>);
              }) : <div className="cr-empty"><MessagesSquare size={28} />
                  {query ? "没有匹配的会话" : "此空间暂无可整理的会话"}<p>可以粘贴对话，或从「连接 → 读取以往记忆」只归档会话。</p></div>}
              </div>
              <div className="cr-between"><p>已选 {selected.length} 个会话 · 已排除的会话不会列出</p>
                {!!selected.length && <button className="cr-link" disabled={disabled} onClick={() => setSelected([])}>清空选择</button>}</div>
            </>}
          </section>
          <section className="cr-card">
            <label className="cr-row"><input type="checkbox" disabled={disabled} checked={compare} onChange={e => { setCompare(e.target.checked); setExisting([]); }}/>
              <strong>对照已有记忆</strong><span className="cr-note">可选</span></label>
            <p>仅提供你勾选的同空间记忆，让模型识别重复内容和更正。</p>
            {compare && <div className="cr-list compact">{memories.length ? memories.map(m =>
              <label key={m.memory_id}><input type="checkbox" disabled={disabled} checked={existing.includes(m.memory_id)} onChange={() => setExisting(toggle(existing, m.memory_id))}/>
                <span>{m.summary}<small>{m.curation?.topic || m.source_agent} · {m.recorded_at.slice(0, 10)}</small></span></label>) : <p>暂无可对照的有效记忆。</p>}</div>}
          </section>
        </> : !draft ? <>
          <div><h2>先检查要交给模型的内容</h2>
            <p>「{packet.space}」 · {packet.messages.length} 条消息 · {packet.existing_memories.length} 条已有记忆。请再次确认没有私密信息。离开本页或 30 分钟后，批次会失效。</p></div>
          <section className="cr-card cr-preview">
            {packet.messages.map(m => <div key={m.id}>
              <small>{m.conversation ? "会话 " + m.conversation + " · " : ""}{role(m.role)}　{m.recorded_at.slice(0, 16).replace("T", " ")}　{m.id}</small>
              <div className="cr-text">{m.text}</div></div>)}
            {packet.existing_memories.map(m => <div key={m.existing_id}><small>对照记忆 · {m.topic} {m.kind} · {m.status} · {m.effective_at || "日期未注明"} · {m.existing_id}</small>{m.memory}</div>)}
          </section>
          <section className="cr-card">
            <div className="tab-group">
              <button className={`tab-btn ${!local ? "active" : ""}`} disabled={disabled} onClick={() => setLocal(false)}>复制给 AI</button>
              <button className={`tab-btn ${local ? "active" : ""}`} disabled={disabled} onClick={() => setLocal(true)}>本机大模型</button>
            </div>
            {local ? <>
              <p>使用本机 127.0.0.1 的 Chat Completions 服务。请确认模型服务不会转发数据。</p>
              <div className="cr-row">
                <input aria-label="端口" type="number" value={port} min={1024} max={65535} onChange={e => { setPort(e.target.value); setModels([]); setModel(""); }}/>
                <input aria-label="模型名称" className="cr-grow" value={model} onChange={e => setModel(e.target.value)} list="local-models" placeholder="填写或选择模型名称"/>
                <datalist id="local-models">{models.map(m => <option key={m} value={m}/>)}</datalist>
                <button className="btn" disabled={disabled} onClick={() => act("正在读取模型", async () => {
                  const data = await edcaApi.localModels(Number(port)); setModels(data.models); setModel(data.models[0] || "");
                  setNotice(data.models.length ? "已读取 " + data.models.length + " 个模型，可在输入框中选择。" : "未发现模型，请先启动本地模型服务。");
                })}>读取模型</button>
                <button className="btn btn-primary" disabled={disabled || !model.trim()} onClick={run}><Sparkles size={14}/>开始整理</button>
              </div>
            </> : <>
              <p>复制任务到你信任的 AI，再把返回的完整 JSON 粘贴到下方。使用云端 AI 时，对方将收到上面列出的材料。</p>
              <button className="btn" disabled={disabled} onClick={copy}><ClipboardCopy size={15}/>复制提示词和脱敏材料</button>
              {prompt && <textarea className="mono" readOnly value={prompt} onFocus={e => e.target.select()} rows={5}/>}
            </>}
            {(!local || !!result) && <textarea className="mono" rows={5} aria-label="模型返回的 JSON" value={result} disabled={disabled}
              onChange={e => setResult(e.target.value)} placeholder="在此粘贴模型返回的 JSON，可修改后重新校验" />}
          </section>
        </> : <>
          <div className="cr-between"><div><h2>{draft.items.length ? "核对每条记忆的原话" : "本批没有需要保存的记忆"}</h2>
            <p>{draft.items.length} 条候选 · {Object.entries(draft.skipped_counts).map(([k, n]) => k + " " + n).join("　")}</p></div>
            <button className="btn" disabled={disabled} onClick={() => { setReview(undefined); setError(""); }}>修改 JSON</button></div>
          {draft.overviews.map((o, i) => <div key={i} className="cr-overview">
            <strong>{o.topic} · 概况</strong><p>{o.summary}</p><small>依据 {o.item_ids.join("、")} · 仅供核对，不单独入库</small></div>)}
          {draft.items.map(item => <article key={item.id} className={`cr-card ${checked.includes(item.id) ? "chosen" : ""}`}>
            <label className="cr-row"><input type="checkbox" disabled={disabled || !!item.question} checked={checked.includes(item.id)} onChange={() => setChecked(toggle(checked, item.id))} />
              <strong className="cr-grow">{item.memory}</strong><span className={`status-pill ${item.question ? "warn" : "ok"}`}>{item.action}</span></label>
            <div className="cr-row"><small>{item.id}　{item.topic} · {item.kind} · {item.status}{item.effective_at ? " · " + item.effective_at + " 生效" : ""}</small>
              {item.tags.map(t => <span className="cap-chip" key={t}>{t}</span>)}</div>
            <p>适用场景　{item.use_when}</p>
            {item.existing_id && <div className="cr-change">将生成新版本，保留旧版记录<br/>{packet.existing_memories.find(m => m.existing_id === item.existing_id)?.memory}</div>}
            {item.evidence.map((e, i) => {
              const m = packet.messages.find(m => m.id === e.message_id)!;
              return <details className="cr-evidence" key={i}><summary>{e.quote}
                <small>{role(m.role)}　{m.recorded_at.slice(0, 10)}　{m.id} · 查看上下文</small></summary>
                <div className="cr-text">{m.text}</div></details>;
            })}
            {item.question && <div className="cr-change">需先澄清　{item.question}<br/>请补充依据后重新整理，此项暂不能保存。</div>}
          </article>)}
        </>}
      </div>
    </div>
    {!paused && !done && <footer className="cr-footer">
      {error && <div role="alert">{error}</div>}
      {candidates.length > 0 && <div className="cr-row" style={{ flexWrap: "wrap", gap: 6 }}>
        {candidates.map(c => <button key={c.internal_session_id} className="btn" onClick={() => {
          setCandidates([]); setError("");
          setSelected(prev => prev.includes(c.internal_session_id) ? prev : [...prev.filter(x => !x.startsWith("isess_") ? false : true), c.internal_session_id]);
        }}>改选 {c.space_id} · {c.connection_id} · {c.internal_session_id}</button>)}
      </div>}
      {notice && <div role="status">{notice}</div>}
      <div className="cr-between">
        <div className="cr-row">{batch && <button className="btn" disabled={disabled} onClick={() => {
          setBatch(undefined); setReview(undefined); setResult(""); setPrompt(""); setNotice(""); setError(""); setChecked([]);
        }}>重选材料</button>}
          <small><LockKeyhole size={13} /> {busy ? busy + "…" : review ? "只写入勾选的候选" : "未确认前不会写入长期记忆"}</small></div>
        {!batch ? <button className="btn btn-primary" onClick={prepare} disabled={disabled || !hasSource || !spaceName}>预览脱敏材料 <ArrowRight size={15}/></button> :
          !review ? <button className="btn btn-primary" disabled={disabled || !result.trim()} onClick={() => act("正在核对", () => check(result))}>校验并查看候选 <ArrowRight size={15}/></button> :
          <button className="btn btn-primary" disabled={disabled || !checked.length || batch.space_id !== space} onClick={save}>确认保存 {checked.length} 条到「{batch.packet.space}」</button>}
      </div>
    </footer>}
  </main>;
}
