import { forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import { Bookmark, BookmarkPlus, Check, List, PencilLine, Trash2, X } from "lucide-react";
import { uid } from "./data";
import { jumpToBookmark, readingPosition, type ReaderBookmark, type Passage } from "./bookmarkPosition";
import "./bookmarks.css";

export type BookmarkHandle = { ready: () => void; markSelection: (passage: Passage) => void };
type Props = {
  reader: RefObject<HTMLDivElement>;
  page: number;
  marks?: ReaderBookmark[];
  onPage: (page: number) => void;
  onJump?: () => void;
  save: (marks: ReaderBookmark[]) => Promise<void> | undefined;
};

export const BookmarkBar = forwardRef<BookmarkHandle, Props>(function BookmarkBar(
  { reader, page, marks: stored = [], onPage, onJump, save }, ref,
) {
  const [draft, edit] = useState<ReaderBookmark>();
  const [confirm, setConfirm] = useState(false);
  const [active, setActive] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const strip = useRef<HTMLDivElement>(null);
  const pressed = useRef<ReturnType<typeof readingPosition>>();
  const cleanup = useRef<() => void>();
  const pending = useRef<ReaderBookmark>();
  const [readyPage, setReadyPage] = useState<number>();
  const marks = [...stored].sort((a, b) => a.page - b.page || a.y - b.y || (a.offset ?? 0) - (b.offset ?? 0));
  const existing = draft && marks.some(m => m.id === draft.id);

  useLayoutEffect(() => {
    setReadyPage(undefined);
    if (pending.current?.page !== page) pending.current = undefined;
    return () => cleanup.current?.();
  }, [page]);
  useEffect(() => {
    if (active && !marks.some(m => m.id === active && m.page === page)) setActive("");
  }, [active, stored, page]);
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
  }, [active, stored]);

  function open(item?: ReaderBookmark) {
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
  return <div className="bm-bar" role="group" aria-label="当前资料书签">
    {!!marks.length && <button type="button" className="bm-library" title="管理书签"
      aria-label={"管理书签，共 " + marks.length + " 个"} onClick={() => open()}>
      <List size={16} />{marks.length}
    </button>}
    <div className="bm-strip" ref={strip} onWheel={e => {
      if (e.deltaY && !e.deltaX && !e.ctrlKey) e.currentTarget.scrollLeft += e.deltaY;
    }}>
      {!marks.length && <span>在原文中标记读到的位置</span>}
      {marks.map((m, i) => <button type="button" className="bm-chip" key={m.id}
        aria-current={active === m.id ? "location" : undefined} onClick={() => jump(m)}
        title={"第 " + m.page + " 页 · " + m.label} aria-label={"跳到书签 " + (i + 1) + " · " + m.label}>
        <Bookmark size={13} fill="currentColor" /><span>{m.label}</span>
      </button>)}
    </div>
    <button type="button" className="bm-add" aria-label="在当前资料中添加书签"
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
      <BookmarkPlus size={16} />{marks.length ? <span>加书签</span> : "加书签"}
    </button>
    <dialog ref={dialog} className="bm-dialog" aria-label={draft ? "编辑学习书签" : "管理书签"}
      onCancel={e => { if (busy) e.preventDefault(); }}
      onClose={() => { edit(undefined); setConfirm(false); fail(""); }}>
      <div className="bm-head">
        <Bookmark size={18} /><strong>{draft ? existing ? "编辑书签" : "添加书签" : "本资料书签"}</strong>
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
        {marks.map(m => <div key={m.id}>
          <button type="button" onClick={() => jump(m)}>
            <span>第 {m.page} 页</span><span>{m.label}</span>
          </button>
          <button type="button" aria-label={"编辑书签 · " + m.label} onClick={() => open(m)}>
            <PencilLine size={16} />
          </button>
        </div>)}
      </div>}
    </dialog>
  </div>;
});
