import { useEffect, useRef, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import { BookmarkPlus, Highlighter, MessageSquarePlus, PenLine, Quote, X } from "lucide-react";
import "./answerSelection.css";

export type AnswerExcerpt = { id: string; question: string; text: string };
export type AnswerPassage = { id: string; text: string; offset: number; excerpt: string };
export type MarkAction = "highlight" | "note" | "bookmark";
type Pick = AnswerPassage & { x: number; y: number };
const limit = 4000;

function currentPick(history: HTMLElement): Pick | undefined {
  const selection = window.getSelection();
  if (!selection?.rangeCount || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  const node = range.startContainer;
  const root = (node instanceof Element ? node : node.parentElement)
    ?.closest<HTMLElement>("[data-answer-id]");
  // A selection spanning two turns or reaching the adjacent paper has no single author.
  if (!root || !history.contains(root) || !root.contains(range.endContainer)) return;
  const text = selection.toString().trim();
  if (!text) return;
  const box = history.getBoundingClientRect();
  const viewport = window.visualViewport;
  const top = Math.max(box.top, viewport?.offsetTop || 0);
  const bottom = Math.min(box.bottom, (viewport?.offsetTop || 0) + (viewport?.height || innerHeight));
  const lines = Array.from(range.getClientRects()).filter(r => r.width && r.height &&
    r.bottom > top && r.top < bottom && r.right > box.left && r.left < box.right);
  const last = lines[lines.length - 1];
  if (!last) return;
  const raw = range.toString();
  if (!raw.trim()) return;
  const prefix = document.createRange();
  prefix.selectNodeContents(root);
  prefix.setEnd(range.startContainer, range.startOffset);
  const offset = prefix.toString().length + raw.length - raw.trimStart().length;
  const x = Math.max(6, Math.min(last.left, box.right - 344, innerWidth - 350));
  const y = last.bottom + 51 < bottom ? last.bottom + 7 : Math.max(top + 3, lines[0].top - 49);
  return { id:root.dataset.answerId!, text, offset, excerpt: raw.trim(), x, y };
}

export function AnswerSelection({ history, onPick, onMark }: {
  history: RefObject<HTMLDivElement>;
  onPick: (id:string, text:string) => void;
  onMark: (pick: AnswerPassage, action: MarkAction) => void;
}) {
  const [pick, set] = useState<Pick>();
  const trigger = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let frame = 0;
    let dragging = false;
    function update() {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (!dragging) set(history.current ? currentPick(history.current) : undefined);
      });
    }
    function down(e: PointerEvent) {
      if (trigger.current?.contains(e.target as Node)) return;
      dragging = e.pointerType === "mouse" && e.button === 0;
      set(undefined);
    }
    function up() { dragging = false; update(); }
    function key(e: KeyboardEvent) {
      if (e.key === "Escape" && !e.isComposing && history.current?.contains(window.getSelection()?.anchorNode || null)) {
        window.getSelection()?.removeAllRanges();
        set(undefined);
      }
    }
    document.addEventListener("selectionchange", update);
    document.addEventListener("pointerdown", down, true);
    document.addEventListener("pointerup", up, true);
    document.addEventListener("pointercancel", up, true);
    document.addEventListener("keydown", key);
    document.addEventListener("scroll", update, true);
    window.addEventListener("resize", update);
    window.visualViewport?.addEventListener("resize", update);
    return () => {
      cancelAnimationFrame(frame);
      document.removeEventListener("selectionchange", update);
      document.removeEventListener("pointerdown", down, true);
      document.removeEventListener("pointerup", up, true);
      document.removeEventListener("pointercancel", up, true);
      document.removeEventListener("keydown", key);
      document.removeEventListener("scroll", update, true);
      window.removeEventListener("resize", update);
      window.visualViewport?.removeEventListener("resize", update);
    };
  }, [history]);
  if (!pick) return null;
  const choose = (action?: MarkAction) => {
    window.getSelection()?.removeAllRanges();
    set(undefined);
    if (action) onMark(pick, action);
    else onPick(pick.id, pick.text.slice(0,limit).replace(/[\uD800-\uDBFF]$/, ""));
  };
  return createPortal(<div ref={trigger} className="answer-tools" role="group" aria-label="回答选段操作"
    style={{ left: pick.x, top: pick.y }}
    onPointerDown={e=>e.preventDefault()} onMouseDown={e=>e.preventDefault()}>
    <button type="button" onClick={()=>choose("highlight")}><Highlighter size={15}/>标重点</button>
    <button type="button" onClick={()=>choose("note")}><PenLine size={15}/>写批注</button>
    <button type="button" onClick={()=>choose("bookmark")}><BookmarkPlus size={15}/>加书签</button>
    <button type="button" aria-label="追问这段" className="answer-follow" onClick={()=>choose()}>
      <MessageSquarePlus size={15}/>{pick.text.length>limit ? "追问前 4000 字" : "追问这段"}
    </button>
  </div>, document.body);
}

export function AnswerQuote({ item, onClear }: { item?: AnswerExcerpt; onClear?: () => void }) {
  if (!item) return null;
  return <div className="answer-quote">
    <details key={item.id + item.text.slice(0, 20)}>
      <summary title="展开查看引用的回答"><Quote size={13}/>
        <b>追问</b><span>{item.text}</span>
      </summary>
      <div><small>{item.question}</small>{item.text}</div>
    </details>
    {onClear && <button type="button" onClick={onClear} aria-label="取消引用回答" title="取消引用回答">
      <X size={15}/>
    </button>}
  </div>;
}
