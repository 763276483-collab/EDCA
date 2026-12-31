import { useEffect, useRef, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import { MessageSquarePlus, Quote, X } from "lucide-react";
import "./answerSelection.css";

export type AnswerExcerpt = { id: string; question: string; text: string };
type Pick = { id: string; text: string; x: number; y: number };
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
  const x = Math.max(box.left + 4, Math.min(last.left, box.right - 128));
  const y = last.bottom + 51 < bottom ? last.bottom + 7 : Math.max(top + 3, lines[0].top - 49);
  return { id:root.dataset.answerId!, text, x, y };
}

export function AnswerSelection({ history, onPick }: {
  history: RefObject<HTMLDivElement>;
  onPick: (id:string, text:string) => void;
}) {
  const [pick, set] = useState<Pick>();
  const trigger = useRef<HTMLButtonElement>(null);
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
  return createPortal(<button type="button" ref={trigger} className="answer-follow"
    style={{ left: pick.x, top: pick.y }} aria-label="追问这段"
    onPointerDown={e=>e.preventDefault()} onMouseDown={e=>e.preventDefault()}
    onClick={()=>{
      const text = pick.text.slice(0,limit).replace(/[\uD800-\uDBFF]$/, "");
      window.getSelection()?.removeAllRanges();
      set(undefined);
      onPick(pick.id, text);
    }}>
    <MessageSquarePlus size={16}/>
    {pick.text.length>limit ? "追问前 4000 字" : "追问这段"}
  </button>, document.body);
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
