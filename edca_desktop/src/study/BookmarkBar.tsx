import { forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import { Bookmark, BookmarkPlus, Check, List, PencilLine, Trash2, X } from "lucide-react";
import { uid } from "./data";
import { jumpToBookmark, readingPosition, type StudyBookmark } from "./bookmarkPosition";
import "./bookmarks.css";

export type BookmarkHandle = { mark: (turn: string) => void };
type Props = {
  history: RefObject<HTMLDivElement>;
  turns: { id: string; q: string }[];
  bookmarks?: StudyBookmark[];
  save: (marks: StudyBookmark[]) => Promise<void> | undefined;
};

export function TurnBookmark({ bar, id, saved }: {
  bar: RefObject<BookmarkHandle>; id: string; saved: boolean;
}) {
  const label = saved ? "编辑这条问答的书签" : "为这条问答添加书签";
  return <button type="button" className="bm-turn" title={label} aria-label={label}
    aria-pressed={saved} onClick={() => bar.current?.mark(id)}>
    <Bookmark size={17} fill={saved ? "currentColor" : "none"} />
  </button>;
}

export const BookmarkBar = forwardRef<BookmarkHandle, Props>(function BookmarkBar(
  { history, turns, bookmarks = [], save }, ref,
) {
  const [draft, edit] = useState<StudyBookmark>();
  const [confirm, setConfirm] = useState(false);
  const [active, setActive] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const strip = useRef<HTMLDivElement>(null);
  const pressed = useRef<ReturnType<typeof readingPosition>>();
  const cleanup = useRef<() => void>();
  const order = new Map(turns.map((n, i) => [n.id, i]));
  const marks = bookmarks.filter(m => order.has(m.turn)).sort((a, b) =>
    order.get(a.turn)! - order.get(b.turn)! || (a.offset ?? -1) - (b.offset ?? -1));
  const existing = draft && marks.some(m => m.id === draft.id);

  useEffect(() => () => cleanup.current?.(), []);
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
  }, [active, bookmarks]);

  function open(item?: StudyBookmark) {
    edit(item);
    setConfirm(false);
    fail("");
    if (!dialog.current?.open) dialog.current?.showModal();
  }
  function mark(turn?: string, captured?: ReturnType<typeof readingPosition>) {
    const pos = turn ? { turn, offset: undefined, excerpt: undefined }
      : captured || (history.current && readingPosition(history.current));
    if (!pos) return;
    const same = marks.find(m => m.turn === pos.turn && m.offset === pos.offset);
    const source = pos.excerpt || turns.find(t => t.id === pos.turn)?.q || "学习书签";
    const label = Array.from(source.trim().replace(/\s+/g, " ")).slice(0, 18).join("");
    open(same || { ...pos, id: uid(), label });
  }
  useImperativeHandle(ref, () => ({ mark }));

  function jump(m: StudyBookmark) {
    dialog.current?.close();
    if (!history.current) return;
    cleanup.current?.();
    const reset = jumpToBookmark(history.current, m);
    if (!reset) return;
    setActive(m.id);
    const timer = window.setTimeout(reset, 1800);
    cleanup.current = () => { window.clearTimeout(timer); reset(); };
  }
  async function commit(remove = false) {
    if (!draft || busy || (!remove && !draft.label.trim())) return;
    const next = bookmarks.filter(m => m.id !== draft.id);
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
  if (!turns.length) return null;
  return <div className="bm-bar" role="group" aria-label="本对话书签">
    {!!marks.length && <button type="button" className="bm-library" title="管理书签"
      aria-label={"管理书签，共 " + marks.length + " 个"} onClick={() => open()}>
      <List size={16} />{marks.length}
    </button>}
    <div className="bm-strip" ref={strip} onWheel={e => {
      if (e.deltaY && !e.deltaX && !e.ctrlKey) e.currentTarget.scrollLeft += e.deltaY;
    }}>
      {!marks.length && <span>标记问答或读到的位置</span>}
      {marks.map((m, i) => <button type="button" className="bm-chip" key={m.id}
        aria-current={active === m.id ? "location" : undefined} onClick={() => jump(m)}
        title={m.label} aria-label={"跳到书签 " + (i + 1) + " · " + m.label}>
        <Bookmark size={13} fill="currentColor" /><span>{m.label}</span>
      </button>)}
    </div>
    <button type="button" className="bm-add" aria-label="在当前位置添加书签"
      title="在当前位置添加书签，也可先选中回答文字"
      onPointerDown={() => {
        // Touch browsers can clear a text selection before dispatching click.
        pressed.current = history.current ? readingPosition(history.current) : undefined;
      }}
      onPointerCancel={() => { pressed.current = undefined; }}
      onMouseDown={e => e.preventDefault()}
      onClick={e => {
        mark(undefined, e.detail ? pressed.current : undefined);
        pressed.current = undefined;
      }}>
      <BookmarkPlus size={17} />{marks.length ? <span>标记</span> : "加书签"}
    </button>
    <dialog ref={dialog} className="bm-dialog" aria-label={draft ? "编辑学习书签" : "管理书签"}
      onCancel={e => { if (busy) e.preventDefault(); }}
      onClose={() => { edit(undefined); setConfirm(false); fail(""); }}>
      <div className="bm-head">
        <Bookmark size={18} /><strong>{draft ? existing ? "编辑书签" : "添加书签" : "本对话书签"}</strong>
        <button type="button" disabled={busy} onClick={() => dialog.current?.close()} aria-label="关闭书签窗口"><X size={18} /></button>
      </div>
      {draft ? <form onSubmit={e => { e.preventDefault(); void commit(); }}>
        <label>书签名称<input ref={input} aria-label="书签名称" value={draft.label} maxLength={48}
          onChange={e => { edit({ ...draft, label: e.target.value }); setConfirm(false); }} /></label>
        <p>{draft.excerpt || turns.find(n => n.id === draft.turn)?.q}</p>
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
        {marks.map((m, i) => <div key={m.id}>
          <button type="button" onClick={() => jump(m)}>
            <span>{i + 1}</span><span>{m.label}</span>
          </button>
          <button type="button" aria-label={"编辑书签 · " + m.label} onClick={() => open(m)}>
            <PencilLine size={16} />
          </button>
        </div>)}
      </div>}
    </dialog>
  </div>;
});
