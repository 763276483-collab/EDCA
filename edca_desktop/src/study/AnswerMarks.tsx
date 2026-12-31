import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { Bookmark, Check, PencilLine, Trash2, X } from "lucide-react";
import { uid, type Thread } from "./data";
import { locate, type StudyBookmark } from "./bookmarkPosition";
import { useStudyVoice } from "./StudyVoice";
import type { AnswerPassage, MarkAction } from "./AnswerSelection";
import "./answerMarks.css";

const colors = { gold: "黄色", mint: "绿色", pink: "粉色" };
const empty: StudyBookmark[] = [];
type Edit = { mark: StudyBookmark; focus: "label" | "body" };
type Save = (marks: StudyBookmark[]) => Promise<void> | undefined;
type Item = { mark: StudyBookmark; range: Range };

function short(text: string) {
  return Array.from(text.trim().replace(/\s+/g, " ")).slice(0, 18).join("");
}

function answerRoot(list: HTMLElement, turn: string) {
  return Array.from(list.querySelectorAll<HTMLElement>("[data-answer-id]"))
    .find(el => el.dataset.answerId === turn);
}

// Do not wrap the Markdown, math or code in extra HTML. The native highlight
// ranges follow line wrapping and leave copied text and follow-ups unchanged.
function useInk(history: RefObject<HTMLDivElement>, marks: StudyBookmark[],
  notes: Thread["notes"] | undefined, edit: (mark: StudyBookmark) => void) {
  useLayoutEffect(() => {
    const list = history.current;
    if (!list || !marks.length) return;
    const roots = new Map(Array.from(list.querySelectorAll<HTMLElement>("[data-answer-id]"))
      .map(el => [el.dataset.answerId, el]));
    const groups = new Map<string, Range[]>();
    const items: Item[] = [];
    function paint(name: string, range: Range) {
      if (!groups.has(name)) groups.set(name, []);
      groups.get(name)!.push(range);
    }
    for (const mark of marks) {
      const root = roots.get(mark.turn);
      if (!root || mark.offset == null || !mark.excerpt) continue;
      const range = locate(root, mark.offset, mark.excerpt);
      if (!range) continue;
      if (mark.color) paint("answer-" + mark.color, range);
      if (mark.body || !mark.color) paint("answer-underline", range);
      items.push({ mark, range });
    }
    if (typeof Highlight !== "undefined" && CSS.highlights)
      for (const [name, ranges] of groups) CSS.highlights.set(name, new Highlight(...ranges));
    function click(e: MouseEvent) {
      if (e.button || !window.getSelection()?.isCollapsed || !(e.target instanceof Element)
          || e.target.closest("button,a,input,dialog") || !e.target.closest("[data-answer-id]")) return;
      for (const item of items) {
        if (!e.target.closest("[data-answer-id]")?.contains(item.range.startContainer)) continue;
        if (Array.from(item.range.getClientRects()).some(r =>
            r.left <= e.clientX && r.right >= e.clientX && r.top <= e.clientY && r.bottom >= e.clientY)) {
          edit(item.mark);
          break;
        }
      }
    }
    list.addEventListener("click", click);
    return () => {
      list.removeEventListener("click", click);
      for (const name of groups.keys()) CSS.highlights?.delete(name);
    };
  }, [marks, notes, history]);
}

export function useAnswerMarks(history: RefObject<HTMLDivElement>, thread: Thread | undefined,
  save: Save, openChat: () => void, warn: (message: string) => void) {
  const marks = thread?.bookmarks ?? empty;
  const [draft, setDraft] = useState<Edit>();
  const [target, setTarget] = useState<StudyBookmark>();
  const edit = (mark: StudyBookmark) => setDraft({ mark, focus: mark.body ? "body" : "label" });
  useInk(history, marks, thread?.notes, edit);
  useLayoutEffect(() => { setDraft(undefined); setTarget(undefined); }, [thread?.id]);
  useLayoutEffect(() => {
    const list = history.current;
    if (!target || !list || !marks.some(m => m.id === target.id)) return;
    const root = answerRoot(list, target.turn);
    const row = root?.closest<HTMLElement>("[data-note-id]");
    if (!row || !root) return;
    const range = target.offset != null && target.excerpt ? locate(root, target.offset, target.excerpt) : undefined;
    const rect = range && Array.from(range.getClientRects()).find(r => r.width && r.height);
    const box = list.getBoundingClientRect();
    list.scrollTop += (rect || row.getBoundingClientRect()).top - box.top - (rect ? Math.min(52, box.height / 4) : 6);
    if (range && typeof Highlight !== "undefined" && CSS.highlights)
      CSS.highlights.set("answer-arrived", new Highlight(range));
    row.classList.add("answer-arrived");
    const timer = window.setTimeout(() => setTarget(undefined), 1800);
    return () => {
      clearTimeout(timer);
      row.classList.remove("answer-arrived");
      CSS.highlights?.delete("answer-arrived");
    };
  }, [target, history, marks]);

  function choose(pick: AnswerPassage, action: MarkAction) {
    const same = marks.find(m => m.turn === pick.id && m.offset === pick.offset && m.excerpt === pick.excerpt);
    const mark: StudyBookmark = same || {
      id: uid(), turn: pick.id, offset: pick.offset, excerpt: pick.excerpt, quote: pick.text,
      label: short(pick.text), bookmarked: false,
    };
    if (action === "highlight" && !mark.color) {
      void save([{ ...mark, color: "gold" }, ...marks.filter(m => m.id !== mark.id)])
        ?.catch(() => warn("重点保存失败，请重试。"));
    } else if (action === "bookmark") {
      setDraft({ mark: { ...mark, bookmarked: true }, focus: "label" });
    } else {
      setDraft({ mark: { ...mark, color: mark.color || "gold" }, focus: "body" });
    }
  }
  function whole(turn: string, question: string) {
    const found = marks.find(m => m.turn === turn && m.offset == null);
    edit(found || { id: uid(), turn, label: short(question) || "整条回答", quote: question, bookmarked: true });
  }
  return {
    marks, edit, choose, whole,
    jump: (mark: StudyBookmark) => {
      openChat();
      setTarget({ ...mark });
    },
    editor: draft && <AnswerEditor key={draft.mark.id} draft={draft}
      exists={marks.some(m => m.id === draft.mark.id)}
      close={() => setDraft(undefined)}
      save={async next => {
        const rest = marks.filter(m => m.id !== draft.mark.id);
        await save(next ? [next, ...rest] : rest);
      }}/>,
  };
}

function AnswerEditor({ draft, exists, close, save }: {
  draft: Edit; exists: boolean; close: () => void;
  save: (next?: StudyBookmark) => Promise<void>;
}) {
  const [mark, set] = useState(draft.mark);
  const [confirm, remove] = useState(false);
  const [busy, wait] = useState(false);
  const [error, fail] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const label = useRef<HTMLInputElement>(null);
  const note = useRef<HTMLTextAreaElement>(null);
  const voice = useStudyVoice(note, mark.body || "", body => update({ body }), mark.id, false);
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    if (draft.focus === "label") label.current?.select();
    else note.current?.focus();
    return () => el.close();
  }, []);
  const whole = mark.offset == null;
  function update(patch: Partial<StudyBookmark>) { set({ ...mark, ...patch }); remove(false); }
  const canSave = !voice.active && !!mark.label.trim() && (mark.bookmarked !== false || !!mark.color || !!mark.body?.trim());
  async function commit(deleting = false) {
    if (busy || (!deleting && !canSave)) return;
    wait(true);
    try {
      await save(deleting ? undefined : { ...mark, label: mark.label.trim(), body: mark.body?.trim() });
      close();
    } catch {
      fail("未能保存到本机，请检查存储空间后重试。");
      wait(false);
    }
  }
  return <dialog ref={dialog} className="answer-editor" aria-label="AI 回答标记"
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <form onSubmit={e => { e.preventDefault(); void commit(); }}>
      <div className="stRow">
        {mark.bookmarked !== false ? <Bookmark size={18}/> : <PencilLine size={18}/>}
        <strong>{whole ? "整条回答书签" : mark.bookmarked !== false ? "回答书签" : "回答批注与重点"}</strong>
        <button type="button" aria-label="关闭回答标记" onClick={close} disabled={busy}><X size={17}/></button>
      </div>
      <blockquote>{mark.quote || mark.excerpt || mark.label}</blockquote>
      <label>{mark.bookmarked !== false ? "书签名称" : "标签名称"}
        <input ref={label} maxLength={48} value={mark.label} onChange={e => update({label: e.target.value})}/>
      </label>
      <div>
        <div className="stRow"><label htmlFor="answer-note-text">批注</label>
          {!voice.active && voice.noteButton}</div>
        <textarea ref={note} id="answer-note-text" value={voice.value} readOnly={voice.active} rows={3}
          placeholder="写下你的理解或疑问…" onChange={e => update({body: e.target.value})}/>
        {voice.notice}{voice.controls}
      </div>
      {!whole && <div className="stRow wrap">
        <span>重点</span>
        {(Object.keys(colors) as (keyof typeof colors)[]).map(color =>
          <button type="button" key={color} className={"ink-choice " + color}
            title={colors[color]} aria-label={colors[color]} aria-pressed={mark.color === color}
            onClick={() => update({color: mark.color === color ? undefined : color})}>
            {mark.color === color && <Check size={14}/>}
          </button>)}
        <label className="answer-pin">
          <input type="checkbox" checked={mark.bookmarked !== false}
            onChange={e => update({bookmarked: e.target.checked})}/>加入书签
        </label>
      </div>}
      {error && <small role="alert">{error}</small>}
      <div className="stRow">
        {exists && <button type="button" className="remove" disabled={busy || voice.active}
          onClick={() => confirm ? void commit(true) : remove(true)}>
          <Trash2 size={15}/>{confirm ? "确认删除" : "删除标记"}</button>}
        <button type="submit" disabled={busy || !canSave}><Check size={15}/>
          {mark.bookmarked !== false ? "保存书签" : "保存标记"}</button>
      </div>
    </form>
  </dialog>;
}
