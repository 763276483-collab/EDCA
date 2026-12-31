import { forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import { Bookmark, BookmarkPlus, Check, Highlighter, List, PencilLine, StickyNote, Trash2, X } from "lucide-react";
import { uid } from "./data";
import { jumpToBookmark, readingPosition, type ReaderBookmark, type Passage, type StudyBookmark } from "./bookmarkPosition";
import "./bookmarks.css";

export type BookmarkHandle = { ready: () => void; markSelection: (passage: Passage) => void };
type Props = {
  reader: RefObject<HTMLDivElement>;
  page: number;
  marks?: ReaderBookmark[];
  onPage: (page: number) => void;
  onJump?: () => void;
  answers: {
    marks: StudyBookmark[];
    jump: (m: StudyBookmark) => void;
    edit: (m: StudyBookmark) => void;
  };
  save: (marks: ReaderBookmark[]) => Promise<void> | undefined;
};

export const BookmarkBar = forwardRef<BookmarkHandle, Props>(function BookmarkBar(
  { reader, page, marks: stored = [], onPage, onJump, save, answers }, ref,
) {
  const [draft, edit] = useState<ReaderBookmark>();
  const [confirm, setConfirm] = useState(false);
  const [active, setActive] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState("");
  const [query, search] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const strip = useRef<HTMLDivElement>(null);
  const pressed = useRef<ReturnType<typeof readingPosition>>();
  const cleanup = useRef<() => void>();
  const pending = useRef<ReaderBookmark>();
  const [readyPage, setReadyPage] = useState<number>();
  const marks = [...stored].sort((a, b) => a.page - b.page || a.y - b.y || (a.offset ?? 0) - (b.offset ?? 0));
  const existing = draft && marks.some(m => m.id === draft.id);
  const count = marks.length + answers.marks.length;
  const match = (m: ReaderBookmark | StudyBookmark) => [
    m.label, m.excerpt, "turn" in m ? m.body : "第 " + m.page + " 页",
  ].join(" ").toLowerCase().includes(query.trim().toLowerCase());
  const kind = (m: StudyBookmark) => m.bookmarked !== false ? "书签" : m.body ? "批注" : "重点";
  function jumpAnswer(m: StudyBookmark) {
    dialog.current?.close();
    pending.current = undefined;
    cleanup.current?.();
    setActive(m.id);
    answers.jump(m);
  }

  useLayoutEffect(() => {
    setReadyPage(undefined);
    if (pending.current?.page !== page) pending.current = undefined;
    return () => cleanup.current?.();
  }, [page]);
  useEffect(() => {
    if (active && !marks.some(m => m.id === active && m.page === page)
      && !answers.marks.some(m => m.id === active)) setActive("");
  }, [active, stored, page, answers.marks]);
  useLayoutEffect(() => {
    if (draft) input.current?.select();
  }, [draft?.id]);
  useLayoutEffect(() => {
    const box = strip.current;
    const chip = box?.querySelector<HTMLElement>("[aria-current]");
    if (!box || !chip) return;
    const viewport = box.getBoundingClientRect(), item = chip.getBoundingClientRect();
    if (item.right > viewport.right) box.scrollLeft += item.right - viewport.right;
    else if (item.left < viewport.left) box.scrollLeft -= viewport.left - item.left;
  }, [active, stored, answers.marks]);

  function open(item?: ReaderBookmark) {
    search("");
    edit(item);
    setConfirm(false);
    fail("");
    window.getSelection()?.removeAllRanges();
    if (!dialog.current?.open) dialog.current?.showModal();
  }
  function add(pos?: ReturnType<typeof readingPosition>) {
    if (!pos || pos.page !== page) return;
    const same = marks.find(m => m.page === page && (pos.offset == null
      ? m.offset == null && Math.abs(m.y - pos.y) < .001 && Math.abs(m.x - pos.x) < .001
      : m.offset === pos.offset && (m.inset == null || pos.inset == null || Math.abs(m.y - pos.y) < .001)));
    const label = Array.from(pos.excerpt?.trim().replace(/\s+/g, " ") || "第 " + page + " 页").slice(0, 18).join("");
    open(same || { ...pos, id: uid(), label });
  }
  function reveal(m: ReaderBookmark) {
    if (!reader.current) return;
    pending.current = undefined;
    cleanup.current?.();
    const reset = jumpToBookmark(reader.current, m);
    setActive(m.id);
    const timer = window.setTimeout(reset, 1800);
    cleanup.current = () => { window.clearTimeout(timer); reset(); };
  }
  function jump(m: ReaderBookmark) {
    dialog.current?.close();
    onJump?.();
    if (m.page === page && readyPage === page) reveal(m);
    else {
      // A PDF needs its canvas and text layer before we can restore a location.
      pending.current = m;
      if (m.page !== page) onPage(m.page);
    }
  }
  useImperativeHandle(ref, () => ({
    ready() {
      setReadyPage(page);
      if (pending.current?.page === page) reveal(pending.current);
    },
    markSelection(selection) {
      if (reader.current && selection.page === page) add(readingPosition(reader.current, page, selection));
    },
  }));
  async function commit(remove = false) {
    if (!draft || busy || (!remove && !draft.label.trim())) return;
    const next = stored.filter(m => m.id !== draft.id);
    if (!remove) next.push({ ...draft, label: draft.label.trim() });
    setBusy(true);
    fail("");
    try {
      await save(next);
      setActive(remove ? "" : draft.id);
      dialog.current?.close();
    } catch {
      fail("书签保存失败，请检查本机存储后重试。");
    } finally {
      setBusy(false);
    }
  }
  return <div className="bm-bar" role="group" aria-label="原文与 AI 回答书签">
    {!!count && <button type="button" className="bm-library" title="管理书签与标记"
      aria-label={"管理书签，共 " + count + " 个"} onClick={() => open()}>
      <List size={16} />{count}
    </button>}
    <div className="bm-strip" ref={strip} onWheel={e => {
      if (e.deltaY && !e.deltaX && !e.ctrlKey) e.currentTarget.scrollLeft += e.deltaY;
    }}>
      {!count && <span>{page ? "在原文中标记读到的位置" : "选中回答可标重点、写批注或加书签"}</span>}
      {marks.map((m, i) => <button type="button" className="bm-chip" key={m.id}
        aria-current={active === m.id ? "location" : undefined} onClick={() => jump(m)}
        title={"第 " + m.page + " 页 · " + m.label} aria-label={"跳到书签 " + (i + 1) + " · " + m.label}>
        <Bookmark size={13} fill="currentColor" /><span>{m.label}</span>
      </button>)}
      {answers.marks.map(m => {
        const Icon = m.bookmarked !== false ? Bookmark : m.body ? StickyNote : Highlighter;
        return <button type="button" className="bm-chip bm-ai" key={m.id}
          aria-current={active === m.id ? "location" : undefined}
          title={"AI " + kind(m) + " · " + m.label + (m.body ? "\n" + m.body : "")}
          aria-label={"跳到 AI " + kind(m) + " · " + m.label} onClick={() => jumpAnswer(m)}>
          <Icon size={13} data-ink={m.color}/><b>AI</b><span>{m.label}</span>
        </button>;
      })}
    </div>
    {!!page && <button type="button" className="bm-add" aria-label="在当前资料中添加书签"
      disabled={readyPage !== page} title="标记当前阅读位置，也可以先选中原文"
      onPointerDown={() => {
        // Touch browsers can clear the selection before dispatching click.
        pressed.current = reader.current ? readingPosition(reader.current, page) : undefined;
      }}
      onPointerCancel={() => { pressed.current = undefined; }}
      onMouseDown={e => e.preventDefault()}
      onClick={e => {
        if (reader.current) add((e.detail && pressed.current) || readingPosition(reader.current, page));
        pressed.current = undefined;
      }}>
      <BookmarkPlus size={16} />{count ? <span>加书签</span> : "加书签"}
    </button>}
    <dialog ref={dialog} className="bm-dialog" aria-label={draft ? "编辑学习书签" : "管理书签"}
      onCancel={e => { if (busy) e.preventDefault(); }}
      onClose={() => { edit(undefined); setConfirm(false); fail(""); }}>
      <div className="bm-head">
        <Bookmark size={18} /><strong>{draft ? existing ? "编辑书签" : "添加书签" : "书签与标记"}</strong>
        <button type="button" disabled={busy} onClick={() => dialog.current?.close()} aria-label="关闭书签窗口"><X size={18} /></button>
      </div>
      {draft ? <form onSubmit={e => { e.preventDefault(); void commit(); }}>
        <label>书签名称<input ref={input} aria-label="书签名称" value={draft.label} maxLength={48}
          onChange={e => { edit({ ...draft, label: e.target.value }); setConfirm(false); }} /></label>
        <p>{"第 " + draft.page + " 页" + (draft.excerpt ? " · " + draft.excerpt : " · 当前阅读位置")}</p>
        {error && <span role="alert">{error}</span>}
        <div className="bm-actions">
          {existing && <button type="button" className="bm-remove" disabled={busy}
            onClick={() => confirm ? void commit(true) : setConfirm(true)}>
            <Trash2 size={15} />{confirm ? "确认删除" : "删除书签"}
          </button>}
          <button type="submit" className="bm-save" disabled={busy || !draft.label.trim()}>
            <Check size={16} />保存书签
          </button>
        </div>
      </form> : <div className="bm-entries">
        <input type="search" value={query} onChange={e => search(e.target.value)}
          placeholder="搜索书签、摘录或批注" aria-label="搜索书签、摘录或批注"/>
        {!marks.some(match) && !answers.marks.some(match) && <p>没有匹配的书签或标记</p>}
        {marks.filter(match).map(m => <div key={m.id}>
          <button type="button" onClick={() => jump(m)}>
            <span>原文 · 第 {m.page} 页</span><span>{m.label}</span>
          </button>
          <button type="button" aria-label={"编辑书签 · " + m.label} onClick={() => open(m)}>
            <PencilLine size={16} />
          </button>
        </div>)}
        {answers.marks.filter(match).map(m => <div key={m.id}>
          <button type="button" onClick={() => jumpAnswer(m)}>
            <span>AI · {kind(m)}</span><span>{m.label}{m.body && <small>{m.body}</small>}</span>
          </button>
          <button type="button" aria-label={"编辑 AI 标记 · " + m.label}
            onClick={() => { dialog.current?.close(); answers.edit(m); }}>
            <PencilLine size={16}/>
          </button>
        </div>)}
      </div>}
    </dialog>
  </div>;
});
