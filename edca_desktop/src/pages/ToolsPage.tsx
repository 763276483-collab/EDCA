import { useColumns, Waiting } from "../study/Layout";
import type { Mark } from "../study/data";
import { useEffect, useLayoutEffect, useState, useRef } from "react";
import {
  ArrowLeft,
  ArrowUp,
  Bookmark,
  BookmarkPlus,
  BookOpen,
  Check,
  FilePlus2,
  MessageSquare,
  Mic,
  Paperclip,
  PencilLine,
  Plus,
  RefreshCw,
  Square,
  SquarePen,
  Star,
  Trash2,
  X,
} from "lucide-react";
import { edcaApi, GroupModelOption } from "../api/edcaClient";
import { Book, Note, Tool, uid, readReference } from "../study/data";
import { ReferenceShelf, ReferenceSources } from "../study/ReferenceShelf";
import { searchReferences, type ReferenceHit } from "../study/references";
import { Answer, engine, Paper, Wave } from "../study/Media";
import { excerpts } from "../study/excerpts";
import { Marks } from "../study/Marks";
import { revealAnswer } from "../study/summaryTurn";
import { useStudy } from "../study/useStudy";
import { useStudyVoice } from "../study/StudyVoice";
import { useAnswerMarks } from "../study/AnswerMarks";
import { BookmarkBar, type BookmarkHandle } from "../study/BookmarkBar";
import { AnswerSelection, AnswerQuote, type AnswerExcerpt } from "../study/AnswerSelection";
import "../study/style.css";
const actions: Tool[] = [
  { name: "解释", prompt: "用具体例子解释这段内容。" },
  { name: "翻译", prompt: "逐句翻译为中文，保留关键原词。" },
  { name: "画图", prompt: "用 SVG 图解并说明原理。" },
  { name: "演示", prompt: "制作交互演示，无法交互时给出分步图解。" },
];
const labels: Record<string, string> = {
  codex: "Codex",
  antigravity: "Antigravity",
  dsh: "DeepSeek Harness",
};
function clip(s: string, max: number) {
  return s.length <= max ? s : s.slice(0, max) + "…";
}
export default function ToolsPage({ onBack }: { onBack: () => void }) {
  const {
    ready,
    statuses,
    stop,
    error,
    fail,
    warn,
    thread: t,
    threads,
    books,
    create,
    select,
    drop,
    changeThread,
    changeReferences,
    updateBook,
    remember,
    attach,
    detach,
    ask,
  } = useStudy();
  const [tools, U] = useState<Tool[]>(() =>
    JSON.parse(localStorage.studyTools || "[]"),
  );
  const [sync, Y] = useState(localStorage.studySync === "yes");
  const [summaries, setSummaries] = useState(localStorage.studySummaries !== "off");
  const [query, L] = useState(""),
    [q, Q] = useState(""),
    [quote, S] = useState(""),
    [parent, P] = useState("");
  const [agents, A] = useState<{ agent_type: string; display_name: string }[]>(
      [],
    ),
    [models, M] = useState<GroupModelOption[]>([]);
  const [scanning, scan] = useState(false),
    [importing, setImport] = useState(false);
  const [lookup, setLookup] = useState(false),
    [searching, setSearching] = useState(false);
  const search = useRef<AbortController | null>(null);
  const hasReferences = t?.libraries?.some(l => l.enabled && l.files.length);
  const [naming, rename] = useState("");
  const [answerExcerpt, citeAnswer] = useState<AnswerExcerpt>();
  const paste = useRef<HTMLDialogElement>(null),
    studySettings = useRef<HTMLDialogElement>(null);
  const reader = useRef<HTMLDivElement>(null),
    chat = useRef<HTMLDivElement>(null),
    input = useRef<HTMLTextAreaElement>(null);
  const pageText = useRef(""),
    loaded = useRef(false),
    fileInput = useRef<HTMLInputElement>(null);
  const b = books.find((x) => x.id === t?.active);
  const bookmarkBar = useRef<BookmarkHandle>(null);
  const columns = useColumns(!!b);
  const voice = useStudyVoice(input, q, Q, t?.id, columns.cls.includes("hideRight"));
  const [answerTarget, jumpToAnswer] = useState<{ id: string }>();
  useLayoutEffect(() => {
    if (answerTarget) revealAnswer(chat.current, answerTarget.id);
  }, [answerTarget]);
  const anchor = useRef<Mark | undefined>(undefined);
  const prev = t?.notes.find((n) => n.id === parent);
  const agent =
    t?.agent ||
    agents.find((a) => a.agent_type === localStorage.studyAgent)?.agent_type ||
    agents[0]?.agent_type ||
    "";
  const model = t?.model || "";
  const canSend = agents.some((x) => x.agent_type === agent);
  const busy = t?.notes.find((n) => n.turn);
  const followLatest = useRef(true);
  const answerMarks = useAnswerMarks(chat, t,
    bookmarks => t && changeThread(t.id, { bookmarks }),
    () => { followLatest.current = false; columns.openChat(); }, fail);
  useLayoutEffect(() => {
    const list = chat.current;
    if (!busy?.turn || !list?.lastElementChild) return;
    const resize = new ResizeObserver(() => {
      if (followLatest.current) list.scrollTop = list.scrollHeight;
    });
    resize.observe(list.lastElementChild);
    return () => resize.disconnect();
  }, [busy?.turn]);
  function refresh() {
    scan(true);
    edcaApi
      .studyAgents()
      .then((r) => A(r.agents))
      .catch(() => fail("无法连接本机学习服务，请重新检测 Agent。"))
      .finally(() => scan(false));
  }
  useEffect(refresh, []);
  useEffect(() => {
    let active = true;
    M([]);
    if (agent)
      edcaApi
        .studyModels(agent)
        .then((r) => {
          if (active) M(r.models || []);
        })
        .catch(() => {});
    return () => {
      active = false;
    };
  }, [agent]);
  function clear() {
    citeAnswer(undefined);
    S("");
    P("");
    Q("");
    rename("");
  }
  useEffect(() => {
    clear();
    setLookup(false);
    input.current?.focus();
    return () => search.current?.abort();
  }, [t?.id]);
  useEffect(() => () => search.current?.abort(),
    [t?.id, t?.libraries, b?.id, b?.page, quote, answerExcerpt, agent, model]);
  useEffect(() => {
    followLatest.current = true;
    if (chat.current) chat.current.scrollTop = chat.current.scrollHeight;
  }, [t?.id, t?.notes.length]);
  function onReady(text: string) {
    pageText.current = text;
    if (reader.current && b) {
      reader.current.scrollTop = b.top;
      loaded.current = true;
      bookmarkBar.current?.ready();
    }
  }
  useEffect(() => {
    loaded.current = false;
    pageText.current = "";
    if (b?.text) onReady(b.text);
    S("");
  }, [b?.id, b?.page]);
  function open(x: Book, page = x.page, top = x.top) {
    if (!t) return;
    citeAnswer(undefined);
    if (x.id !== b?.id || page !== b.page) {
      loaded.current = false;
      pageText.current = "";
    } else if (reader.current) reader.current.scrollTop = top;
    S("");
    P("");
    void updateBook(x.id, { page, top });
    void changeThread(t.id, { active: x.id });
  }
  async function add(name: string, text: string, pdf?: ArrayBuffer, total = 1) {
    if (!t) return;
    if (!pdf && !text.trim()) throw Error("没有可读文字");
    const book: Book = {
      id: uid(),
      name,
      text,
      pdf,
      page: 1,
      top: 0,
      total,
      progress: 0,
      time: Date.now(),
    };
    await attach(t.id, book, sync);
  }
  async function importFile(f: File) {
    if (/\.pdf$/i.test(f.name)) {
      const data = await f.arrayBuffer(),
        lib = await engine(),
        task = lib.getDocument({ data: data.slice(0), isEvalSupported: false });
      try {
        const doc = await task.promise;
        await add(f.name, "", data, doc.numPages);
      } finally {
        await task.destroy();
      }
    } else if (/\.docx$/i.test(f.name)) {
      const lib = await import("mammoth");
      await add(
        f.name,
        (await lib.extractRawText({ arrayBuffer: await f.arrayBuffer() }))
          .value,
      );
    } else if (/\.json$/i.test(f.name)) {
      const item = JSON.parse(await f.text());
      if (
        typeof item.name !== "string" ||
        typeof item.prompt !== "string" ||
        !item.name.trim() ||
        !item.prompt.trim()
      )
        throw Error("工具需要 name 和 prompt");
      const list = [
        ...tools.filter((x) => x.name !== item.name),
        { name: item.name, prompt: item.prompt },
      ];
      localStorage.studyTools = JSON.stringify(list);
      U(list);
      studySettings.current?.showModal();
    } else if (/\.(txt|md)$/i.test(f.name)) await add(f.name, await f.text());
    else throw Error("支持 PDF、DOCX、TXT 和 Markdown");
  }
  async function importFiles(files: File[]) {
    setImport(true);
    try {
      for (const f of files) await importFile(f);
    } catch (e) {
      warn(e);
    } finally {
      setImport(false);
    }
  }
  async function send() {
    if (!t || !q.trim() || busy || !canSend || importing || searching || voice.active || q.length > 3200) return;
    if (b && !loaded.current && !quote && !prev) {
      fail("资料尚未加载完成");
      return;
    }
    const cited = prev && !quote && !answerExcerpt ? prev : undefined;
    const multi = cited ? !!cited.excerpts : !!b && lookup && !quote && !answerExcerpt;
    let excerpt = answerExcerpt ? "" : cited
      ? cited.quote
      : quote || pageText.current.slice(0, 4000);
    let references: ReferenceHit[] | undefined;
    if ((multi && !cited) || hasReferences) {
      const controller = new AbortController();
      search.current = controller;
      setSearching(true);
      try {
        if (multi && !cited) excerpt = await excerpts(docs, q, controller.signal);
        if (hasReferences && !controller.signal.aborted) {
          const current = answerExcerpt?.text || quote || pageText.current.slice(0, 4000);
          if (multi && current && !cited)
            excerpt = ("当前资料《" + b!.name.slice(0, 90) + "》\n" + current.slice(0, 1800) + "\n\n" + excerpt).slice(0, 4000);
          references = await searchReferences(t.libraries!, q, cited?.quote || current,
            id => readReference(t.id, id), controller.signal);
        }
        if (controller.signal.aborted) return;
      } catch (e) {
        if (!controller.signal.aborted) warn(e);
        return;
      } finally {
        setSearching(false);
        search.current = null;
      }
    }
    const n: Note = {
      id: uid(),
      references,
      answerExcerpt,
      source: multi || answerExcerpt ? undefined : cited ? cited.source : b?.id,
      excerpts: multi,
      title: answerExcerpt ? "回答选段" : multi ? "对话资料摘录" : cited ? cited.title : b?.name,
      page: cited?.page || b?.page || 1,
      top: cited?.top ?? reader.current?.scrollTop ?? 0,
      quote: excerpt,
      anchor: cited?.anchor || (quote ? anchor.current : undefined),
      q: q.trim(),
      a: "",
      parent,
      autoSave: sync,
    };
    void ask(t.id, agent, model, n).catch(warn);
    clear();
  }
  if (!ready || !t)
    return (
      <div className="study">
        <button onClick={onBack}>返回工具库</button>
        {error || "打开本机对话…"}
      </div>
    );
  const docs = t.books
    .map((id) => books.find((x) => x.id === id))
    .filter((x): x is Book => !!x);
  const empty = !t.notes.length && !b;
  const importBtn = (
    <button disabled={importing} onClick={() => fileInput.current?.click()}>
      <FilePlus2 size={16} />
      {importing ? "正在导入…" : "导入资料"}
    </button>
  );
  const pasteBtn = (
    <button disabled={importing} onClick={() => paste.current?.showModal()}>
      粘贴文本
    </button>
  );
  function nameEditor(key: string, title: string) {
    return (
      <form
        className="studyRename"
        key={key}
        onSubmit={(e) => {
          e.preventDefault();
          const field = e.currentTarget.elements.namedItem(
            "title",
          ) as HTMLInputElement;
          const name = field.value.trim();
          if (!name) {
            field.setCustomValidity("请输入对话名称");
            field.reportValidity();
            return;
          }
          void changeThread(key, { title: name });
          rename("");
        }}
      >
        <input
          autoFocus
          onFocus={(e) => e.currentTarget.select()}
          onInput={(e) => e.currentTarget.setCustomValidity("")}
          name="title"
          aria-label="对话名称"
          required
          maxLength={120}
          defaultValue={title}
          placeholder="对话名称"
          onKeyDown={(e) => {
            if (!e.nativeEvent.isComposing && e.key === "Escape") {
              e.preventDefault();
              rename("");
            }
          }}
        />
        <button type="submit" aria-label="保存名称" title="保存名称">
          <Check size={15} />
        </button>
        <button
          type="button"
          aria-label="取消改名"
          title="取消改名"
          onClick={() => rename("")}
        >
          <X size={15} />
        </button>
      </form>
    );
  }
  const bookmarkStrip = <BookmarkBar
    key={"bookmarks-" + (b?.id || t.id)} ref={bookmarkBar} reader={reader} page={b?.page || 0}
    marks={b?.readerBookmarks} answers={answerMarks}
    onPage={page => b && open(b, page, 0)}
    save={readerBookmarks => b && updateBook(b.id, { readerBookmarks })}
  />;
  const compose = (
    <div className="compose">
      <AnswerQuote item={answerExcerpt} onClear={() => {
        citeAnswer(undefined);
        P("");
        input.current?.focus({ preventScroll: true });
      }}/>
      {!answerExcerpt && (quote || prev) && (
        <button
          className="chosen citation"
          onClick={() => {
            P("");
            S("");
          }}
        >
          <X size={14} />
          {quote ? clip(quote, 100) : "追问 · " + clip(prev!.q, 70)}
        </button>
      )}
      <textarea
        ref={input}
        readOnly={searching || voice.active}
        maxLength={3200}
        value={voice.value}
        onChange={(e) => Q(e.target.value)}
        onKeyDown={(e) => {
          if (
            e.key === "Enter" &&
            !e.shiftKey &&
            !e.nativeEvent.isComposing &&
            e.keyCode !== 229
          ) {
            e.preventDefault();
            send();
          }
        }}
        placeholder={
          voice.active ? "请说出你的问题，完成后可以编辑…" :
          answerExcerpt ? "针对这段回答继续提问…" :
          b ? "询问当前资料，或选中一段原文…" : "输入学习问题，或添加资料…"
        }
        rows={3}
      />
      {voice.notice}
      {q.length > 3200 && <small role="alert">问题超过 3200 字，请删减后再发送。</small>}
      <div className="stRow">
        {voice.active ? voice.controls : <>
        <button
          aria-label="添加资料"
          title="添加资料"
          disabled={importing}
          onClick={() => fileInput.current?.click()}
        >
          <Paperclip size={16} />
        </button>
        <select
          aria-label="Agent"
          disabled={searching}
          value={agent}
          onChange={(e) => {
            localStorage.studyAgent = e.target.value;
            void changeThread(t.id, { agent: e.target.value, model: "" });
          }}
        >
          {!canSend && (
            <option value={agent}>
              {scanning ? "检测中…" : "未找到 Agent"}
            </option>
          )}
          {agents.map((a) => (
            <option value={a.agent_type} key={a.agent_type}>
              {a.display_name}
            </option>
          ))}
        </select>
        <select
          aria-label="模型"
          disabled={searching}
          value={model}
          onChange={(e) =>
            void changeThread(t.id, { model: e.target.value, agent })
          }
        >
          <option value="">默认模型</option>
          {model && !models.some((m) => m.id === model) && (
            <option value={model}>{model}</option>
          )}
          {models
            .filter((m) => m.id)
            .map((m) => (
              <option key={m.id} value={m.id}>
                {m.label || m.id}
              </option>
            ))}
        </select>
        <button type="button" className="stVoiceBtn" aria-label="语音输入"
          title="语音输入 · 本机识别，完成后可编辑" disabled={searching || importing}
          onMouseDown={e => e.preventDefault()} onClick={voice.start}><Mic size={17}/></button>
        </>}
        {searching ? (
          <button aria-label="取消检索" onClick={() => search.current?.abort()}>
            <Square size={15} />
          </button>
        ) : busy ? (
          <button
            aria-label="停止回答"
            onClick={() => stop(busy.turn!)}
          >
            <Square size={15} />
          </button>
        ) : !voice.active && (
          <button
            className="stSend"
            aria-label="发送"
            title="发送 · Enter"
            disabled={!q.trim() || !canSend || importing || q.length > 3200}
            onClick={send}
          >
            <ArrowUp size={19} />
          </button>
        )}
      </div>
    </div>
  );
  return (
    <div className="study">
      {answerMarks.editor}
      <header>
        <button onClick={onBack}>
          <ArrowLeft size={16} />
          返回工具库
        </button>
        <b>学习工作台</b>
        {columns.controls}
        <span style={{ flex: 1 }} />
        {error && (
          <button className="stErr" onClick={() => fail("")}>
            {error} ×
          </button>
        )}
        <button onClick={() => studySettings.current?.showModal()}>
          学习设置
        </button>
      </header>
      <input
        ref={fileInput}
        type="file"
        hidden
        multiple
        accept=".txt,.md,.pdf,.docx"
        onChange={(e) => {
          const files = Array.from(e.target.files || []);
          e.target.value = "";
          void importFiles(files);
        }}
      />
      <div
        ref={columns.grid}
        style={columns.style}
        className={"stGrid" + (b ? " reading" : " chatting") + columns.cls}
      >
        {columns.handles}
        <section className="threadNav">
          <button
            className="newThread"
            onClick={() => {
              L("");
              void create();
            }}
          >
            <SquarePen size={16} />
            新建对话
          </button>
          <input
            placeholder="搜索对话或资料"
            value={query}
            onChange={(e) => L(e.target.value)}
          />
          <small>最近对话</small>
          <div className="stList">
            {threads
              .filter((x) =>
                [
                  x.title || "新对话",
                  ...books
                    .filter((doc) => x.books.includes(doc.id))
                    .map((doc) => doc.name + " " + (doc.tags || "")),
                ]
                  .join(" ")
                  .toLowerCase()
                  .includes(query.trim().toLowerCase()),
              )
              .sort((x, y) => y.time - x.time)
              .map((x) => (
                <div
                  key={x.id}
                  className={"threadItem" + (x.id === t.id ? " current" : "")}
                >
                  {naming === x.id ? (
                    nameEditor(x.id, x.title)
                  ) : (
                    <>
                      <button
                        className="threadSelect"
                        onClick={() => select(x)}
                        title={x.title || "新对话"}
                      >
                        <span>
                          <MessageSquare size={14} /> {x.title || "新对话"}
                        </span>
                        <small>
                          {x.books.length} 份资料　{x.notes.length} 轮问答{" "}
                          {x.notes.some((n) => n.turn) ? " · 回答中" : ""}
                        </small>
                      </button>
                      <button
                        className="renameThread"
                        title="重命名对话"
                        aria-label={"重命名对话 · " + (x.title || "新对话")}
                        onClick={() => rename(x.id)}
                      >
                        <PencilLine size={14} />
                      </button>
                    </>
                  )}
                </div>
              ))}
          </div>
          <small>对话与资料保存在本机</small>
        </section>
        <div className="threadTitle stRow">
          {naming === "header" ? (
            nameEditor(t.id, t.title)
          ) : (
            <>
              <strong>{t.title || "新对话"}</strong>
              <button title="重命名对话" onClick={() => rename("header")}>
                <PencilLine size={14} />
              </button>
            </>
          )}
          <span style={{ flex: 1 }} />
          {!empty && (
            <>
              {importBtn}
              {pasteBtn}
            </>
          )}
          <button
            aria-label="删除对话"
            disabled={!!busy || importing || searching}
            onClick={() => {
              if (
                confirm(
                  "删除这条本机对话、其中的资料和问答？已写入的个人记忆会保留。",
                )
              )
                void drop(t);
            }}
          >
            <Trash2 size={15} />
          </button>
        </div>
        {b && (
          <section className="studyReader">
            <div className="stRow">
              <select
                aria-label="当前资料"
                value={b.id}
                onChange={(e) =>
                  open(docs.find((x) => x.id === e.target.value)!)
                }
              >
                {docs
                  .slice()
                  .sort((a, b) => Number(!!b.star) - Number(!!a.star))
                  .map((x) => (
                    <option key={x.id} value={x.id}>
                      {x.star ? "★ " : ""}
                      {x.name} · {x.progress}%
                    </option>
                  ))}
              </select>
              <small>{docs.length} 份</small>
              <button
                title="收藏"
                onClick={() => void updateBook(b.id, { star: !b.star })}
              >
                <Star size={14} fill={b.star ? "currentColor" : "none"} />
              </button>
              <button
                onClick={() => {
                  const tags = window.prompt("资料标签", b.tags);
                  if (tags !== null) void updateBook(b.id, { tags });
                }}
              >
                标签
              </button>
              <button disabled={!!b.sync} onClick={() => void remember(t, b)}>
                {b.sync || "记忆索引"}
              </button>
              <button
                title="移除这份资料"
                disabled={!!busy}
                onClick={() => {
                  if (confirm("移除本机资料？对话中的问答和引用摘录会保留。"))
                    void detach(t, b);
                }}
              >
                <X size={14} />
              </button>
            </div>
            {bookmarkStrip}
            <div
              className="stRead"
              ref={reader}
              key={b.id + ":" + b.page}
              onScroll={(e) => {
                if (!loaded.current) return;
                const r = e.currentTarget;
                const fraction =
                  r.scrollTop / Math.max(1, r.scrollHeight - r.clientHeight);
                void updateBook(b.id, {
                  top: r.scrollTop,
                  progress: Math.round(
                    (100 * (b.page - 1 + fraction)) / b.total,
                  ),
                });
              }}
            >
              {b.text ? (
                <article>
                  {b.name.endsWith(".md") ||
                  b.text.includes("\x60\x60\x60svg") ? (
                    <Answer text={b.text} />
                  ) : (
                    b.text
                  )}
                </article>
              ) : (
                <Paper id={b.id} page={b.page} ready={onReady} />
              )}
            </div>
            <div className="stRow">
              <button
                disabled={b.page <= 1}
                onClick={() => open(b, b.page - 1, 0)}
              >
                上一页
              </button>
              {b.page} / {b.total}
              <button
                disabled={b.page >= b.total}
                onClick={() => open(b, b.page + 1, 0)}
              >
                下一页
              </button>
              <Marks
                key={b.id}
                book={b}
                reader={reader}
                bookmark={(mark) => bookmarkBar.current?.markSelection(mark)}
                persist={(marks, images) => updateBook(b.id, { marks }, images)}
                jump={(page) => open(b, page, 0)}
                answers={t.notes.filter((n) => n.source === b.id)}
                onAnswer={(id) => {
                  columns.openChat();
                  jumpToAnswer({ id });
                }}
                quote={(mark) => {
                  columns.openChat();
                  citeAnswer(undefined);
                  anchor.current = mark;
                  S(mark.text.slice(0, 4000));
                  P("");
                  requestAnimationFrame(() => input.current?.focus());
                }}
              />
              <small>
                本页{" "}
                {
                  t.notes.filter((n) => n.source === b.id && n.page === b.page)
                    .length
                }{" "}
                条问答
              </small>
            </div>
          </section>
        )}
        <section className={"threadChat" + (empty ? " firstChat" : "")}>
          {!b && !empty && bookmarkStrip}
          {empty ? (
            <div className="welcome">
              <BookOpen size={32} />
              <h2>今天想学什么？</h2>
              <p>直接提问，或把相关资料放进这条对话。</p>
              <div className="stRow">
                {importBtn}
                {pasteBtn}
              </div>
              <small>PDF、DOCX、TXT、Markdown · 可一次导入多份</small>
            </div>
          ) : (
            <div className="stList" ref={chat} onScroll={({ currentTarget: list }) => {
              followLatest.current = list.scrollHeight - list.scrollTop - list.clientHeight <= 24;
            }}>
              {!t.notes.length && <p>选中原文提问，或直接询问当前页。</p>}
              {t.notes.map((n) => {
                const doc = docs.find((d) => d.id === n.source);
                const saved = answerMarks.marks.filter(m => m.turn === n.id);
                const pinned = saved.some(m => m.offset == null);
                return (
                  <div key={n.id} data-note-id={n.id} className="stNote">
                    {n.excerpts && (
                      <details>
                        <summary>本次使用的资料摘录</summary>
                        <pre style={{ whiteSpace: "pre-wrap" }}>{n.quote}</pre>
                      </details>
                    )}
                    {n.source && (
                      <button
                        className="citation"
                        title={n.quote}
                        disabled={!doc}
                        onClick={() => doc && open(doc, n.page, n.top)}
                      >
                        {clip(n.title || "资料", 28)} · 第 {n.page} 页{" "}
                        {clip(n.quote, 50)} ↗
                      </button>
                    )}
                    <AnswerQuote item={n.answerExcerpt}/>
                    {n.parent && !n.answerExcerpt && (
                      <small>
                        追问 ·{" "}
                        {clip(
                          t.notes.find((x) => x.id === n.parent)?.q || "",
                          42,
                        )}
                      </small>
                    )}
                    <h4>{n.q}</h4>
                    <small>
                      {labels[n.agent || ""] || "学习助手"} {n.model || ""}
                    </small>
                    {!!n.a && <div data-answer-id={n.id}><Answer text={n.a} /></div>}
                    {saved.filter(m => m.body).map(m =>
                      <button className="answer-note" key={m.id} onClick={() => answerMarks.edit(m)}
                        title="查看或编辑回答批注"><PencilLine size={14}/><span>{m.body}</span></button>)}
                    <ReferenceSources hits={n.references} load={id => readReference(t.id, id)} />
                    {n.turn && <Waiting started={n.started} turn={n.turn} statuses={statuses} />}
                    {n.error && (
                      <p className="stErr">
                        {n.error}{" "}
                        <button
                          disabled={voice.active}
                          onClick={() => {
                            Q(n.q);
                            if (doc) {
                              open(doc, n.page, n.top);
                            }
                            setLookup(!!n.excerpts);
                            S("");
                            citeAnswer(n.answerExcerpt);
                            P(n.answerExcerpt?.id || n.id);
                            input.current?.focus();
                          }}
                        >
                          编辑重试
                        </button>
                      </p>
                    )}
                    {n.a && (
                      <div className="stRow wrap">
                        <button onClick={() => answerMarks.whole(n.id, n.q)} title="给整条 AI 回答加书签"
                          className={pinned ? "chosen" : undefined}>
                          {pinned ? <Bookmark size={14} fill="currentColor"/> : <BookmarkPlus size={14}/>}
                          {pinned ? "编辑书签" : "加书签"}
                        </button>
                        <button
                          onClick={() =>
                            void add(n.q.slice(0, 48) + ".md", n.a).catch(warn)
                          }
                        >
                          作为资料阅读
                        </button>
                        <button
                          onClick={() => {
                            citeAnswer(undefined);
                            P(n.id);
                            S("");
                            input.current?.focus();
                          }}
                        >
                          追问
                        </button>
                        <button
                          disabled={!!n.sync}
                          onClick={() => remember(t, doc, n)}
                        >
                          {n.sync || "记入 EDCA"}
                        </button>
                        <button onClick={() => add(n.q, n.a).catch(warn)}>
                          另存资料
                        </button>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
          {!searching && <AnswerSelection key={t.id} history={chat} onMark={answerMarks.choose} onPick={(id, text) => {
            const note = t.notes.find(row => row.id === id);
            if (!note?.a) return;
            S("");
            P(id);
            citeAnswer({ id, text, question: note.q.slice(0, 200) });
            input.current?.focus({ preventScroll: true });
          }}/>}
          {b && (
            <div className="stRow wrap">
              {actions.concat(tools).map((a, i) => (
                <button
                  key={i}
                  disabled={voice.active}
                  onClick={() => {
                    Q(a.prompt);
                    input.current?.focus();
                  }}
                >
                  {a.name}
                </button>
              ))}
            </div>
          )}
          <div className="ref-controls">
          <ReferenceShelf key={t.id} libraries={t.libraries}
            save={refs => changeReferences(t.id, refs)}
            load={id => readReference(t.id, id)}
            disabled={!!busy || searching || importing} />
          {b && !quote && !prev && (
            <label className="studySearch">
              <input
                type="checkbox"
                checked={lookup}
                disabled={searching}
                onChange={(e) => setLookup(e.target.checked)}
              />{" "}
              检索本对话的阅读资料
            </label>
          )}
          </div>
          {compose}
          <small>
            {!canSend && !scanning ? (
              <button onClick={refresh}>
                <RefreshCw size={14} />
                重新检测 Agent
              </button>
            ) : (
              <>
                发送给所选 Agent ·{" "}
                {answerExcerpt ? "所选回答片段和来源问题" : prev
                  ? "引用原问答"
                  : b
                    ? quote
                      ? "所选文字（最多 4000 字）"
                      : searching
                        ? "正在本机查找…"
                        : lookup
                          ? "资料摘录（最多 4000 字）"
                          : "当前页前 4000 字"
                    : "当前问题"}
                {hasReferences ? "、勾选库的相关摘录" : ""}及最近三轮对话
                {summaries && (quote || (!answerExcerpt && prev?.anchor)) && " · 回答后再调用一次模型生成批注"}
              </>
            )}
          </small>
        </section>
      </div>
      <dialog ref={paste}>
        <form
          className="study-paste-form"
          onSubmit={(e) => {
            e.preventDefault();
            const f = e.currentTarget,
              d = new FormData(f);
            add(String(d.get("name")), String(d.get("body")))
              .then(() => {
                f.reset();
                paste.current?.close();
              })
              .catch(warn);
          }}
        >
          <h3>添加阅读资料</h3>
          <input required name="name" placeholder="标题" />
          <textarea required name="body" rows={12} placeholder="粘贴正文" />
          <div className="stRow">
            <button type="button" onClick={() => paste.current?.close()}>
              取消
            </button>
            <button className="stSend">保存并阅读</button>
          </div>
        </form>
      </dialog>
      <dialog ref={studySettings}>
        <h2>学习设置</h2>
        <p>
          <label>
            <input type="checkbox" checked={summaries} onChange={e => {
              setSummaries(e.target.checked);
              localStorage.studySummaries = e.target.checked ? "on" : "off";
            }} /> 选文提问后，用同一模型生成简短批注（额外调用一次）
          </label>
        </p>
        <label>
          <input
            type="checkbox"
            checked={sync}
            onChange={(e) => {
              Y(e.target.checked);
              localStorage.studySync = e.target.checked ? "yes" : "no";
            }}
          />{" "}
          新资料索引和问答摘要写入个人记忆
        </label>
        <p>
          <button onClick={refresh}>
            <RefreshCw size={14} />
            重新检测 Agent
          </button>
        </p>
        <details>
          <summary>试一试 · 正弦波交互演示</summary>
          <Wave code="{}" />
        </details>
        <h3>自制选文工具</h3>
        <p>导入 JSON 文件，添加到学习助手。示例</p>
        <pre>{'{"name":"出题","prompt":"根据选文出三道练习题"}'}</pre>
        {tools.map((a, i) => (
          <p key={i}>
            {a.name}{" "}
            <button
              onClick={() => {
                const list = tools.filter((v) => v !== a);
                U(list);
                localStorage.studyTools = JSON.stringify(list);
              }}
            >
              移除
            </button>
          </p>
        ))}
        <label className="stBtn">
          <Plus size={15} />
          导入工具
          <input
            hidden
            type="file"
            accept=".json"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void importFile(f).catch(warn);
              e.target.value = "";
            }}
          />
        </label>
        <button onClick={() => studySettings.current?.close()}>关闭</button>
      </dialog>
    </div>
  );
}
