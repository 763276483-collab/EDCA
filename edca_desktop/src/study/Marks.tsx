import { useEffect, useLayoutEffect, useRef, useState, RefObject } from "react";
import { createPortal } from "react-dom";
import {
  ArrowUpRight,
  BookmarkPlus,
  Highlighter,
  MessageSquarePlus,
  PenLine,
  StickyNote,
  Trash2,
  X,
} from "lucide-react";
import { Book, Mark, uid, type MarkImageChange } from "./data";
import "./marks.css";
import { MarkImages } from "./MarkImages";
import { summaryPreview } from "./answerSummary";
import { useStudyVoice } from "./StudyVoice";

type Box = { left: number; top: number; width: number; height: number };
type Spot = { mark: Mark; boxes: Box[] };
type Popup = { kind: "list" } | { kind: "pick" | "edit"; mark: Mark; box: Box };
type Props = {
  book: Book;
  quote: (mark: Mark) => void;
  bookmark: (mark: Mark) => void;
  answers: { id: string; q: string; a: string; anchor?: Mark; summary?: string; summaryTurn?: string }[];
  onAnswer: (id: string, automatic: boolean) => void;
  reader: RefObject<HTMLDivElement>;
  persist: (marks: Mark[], images?: MarkImageChange) => Promise<void> | undefined;
  jump: (page: number) => void;
};
const colors = ["gold", "mint", "pink"] as const;
const names = ["黄色", "绿色", "粉色"];
const clamp = (x: number, a: number, b: number) => Math.max(a, Math.min(b, x));
const content = (el: HTMLElement) =>
  el.querySelector<HTMLElement>("article,.studyText");

// Store offsets in the rendered text, not pixel coordinates or the first matching phrase.
function selection(root: HTMLElement, el: HTMLElement, page: number) {
  const sel = window.getSelection();
  if (!sel?.rangeCount || sel.isCollapsed) return;
  const r = sel.getRangeAt(0);
  if (!root.contains(r.startContainer) || !root.contains(r.endContainer))
    return;
  const raw = r.toString();
  if (!raw.trim()) return;
  const prefix = document.createRange();
  prefix.selectNodeContents(root);
  prefix.setEnd(r.startContainer, r.startOffset);
  const start = prefix.toString().length + raw.length - raw.trimStart().length;
  const rects = Array.from(r.getClientRects()).filter(
    (x) => x.width && x.height,
  );
  const bounds = el.getBoundingClientRect();
  const anchor = rects
    .filter((x) => x.bottom > bounds.top && x.top < bounds.bottom)
    .pop();
  if (!anchor) return;
  const mark: Mark = {
    id: uid(),
    page,
    start,
    text: raw.trim(),
    body: "",
    color: "gold",
  };
  return { mark, box: relative(anchor, el), selected: sel.toString().trim() };
}
function relative(r: DOMRect, el: HTMLElement): Box {
  const base = el.getBoundingClientRect();
  return {
    left: r.left - base.left + el.scrollLeft,
    top: r.top - base.top + el.scrollTop,
    width: r.width,
    height: r.height,
  };
}
function locate(el: HTMLElement, root: HTMLElement, marks: Mark[]): Spot[] {
  if (!marks.length) return [];
  const nodes: { node: Text; start: number; end: number }[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let length = 0;
  while (walker.nextNode()) {
    const node = walker.currentNode as Text;
    nodes.push({ node, start: length, end: length + node.length });
    length += node.length;
  }
  const full = root.textContent || "";
  return marks.map((mark) => {
    const boxes: Box[] = [];
    if (!mark.text) return { mark, boxes };
    let start = mark.start;
    if (!full.startsWith(mark.text, start)) {
      // A rendering change may shift a unique passage. Never guess between duplicates.
      start = full.indexOf(mark.text);
      if (start < 0 || start !== full.lastIndexOf(mark.text))
        return { mark, boxes };
    }
    const end = start + mark.text.length;
    for (const n of nodes) {
      if (n.start >= end) break;
      if (n.end <= start || !n.node.length) continue;
      const r = document.createRange();
      r.setStart(n.node, Math.max(0, start - n.start));
      r.setEnd(n.node, Math.min(n.node.length, end - n.start));
      for (const rect of Array.from(r.getClientRects())) {
        if (rect.width > 0 && rect.height > 0) boxes.push(relative(rect, el));
      }
    }
    return { mark, boxes };
  });
}
export function Marks({ book, reader, persist, jump, quote, answers, bookmark, onAnswer }: Props) {
  const marks = [...(book.marks || [])];
  const same = (a: Mark, b: Mark) =>
    a.page === b.page && a.start === b.start && a.text === b.text;
  const replies = (m: Mark) =>
    answers.filter((n) => n.a && n.anchor && same(n.anchor, m)).reverse();
  for (const n of answers)
    if (n.a && n.anchor && !marks.some((m) => same(m, n.anchor!)))
      marks.push({ ...n.anchor, color: "mint", body: "", label: undefined, imageIds: undefined });
  const [filter, filterBy] = useState("");
  const [pageName, namePage] = useState("");
  const stored = book.marks || [];
  const pageMark = stored.find((m) => !m.text && m.page === book.page);
  function ask(m: Mark) {
    window.getSelection()?.removeAllRanges();
    show(null);
    quote({
      id: m.id,
      page: m.page,
      start: m.start,
      text: m.text,
      color: "mint",
      body: "",
    });
  }
  const [spots, setSpots] = useState<Spot[]>([]);
  const [popup, set] = useState<Popup | null>(null);
  const [target, go] = useState("");
  const [saving, status] = useState("");
  const [confirm, askDelete] = useState(false);
  const panel = useRef<HTMLDivElement>(null),
    trigger = useRef<HTMLButtonElement>(null);
  const revision = useRef(0);
  function show(next: Popup | null) {
    revision.current++;
    askDelete(false);
    status("");
    set(next);
  }
  const onPage = marks.filter((m) => m.page === book.page);
  const version = onPage.map((m) => m.id + m.color).join(",");
  useLayoutEffect(() => {
    const el = reader.current;
    if (!el) return;
    function measure() {
      if (!el) return;
      const root = content(el);
      setSpots(root ? locate(el, root, onPage) : []);
    }
    measure();
    const size = new ResizeObserver(measure);
    size.observe(el);
    const doc = el.querySelector<HTMLElement>("article,.studyPaper");
    if (doc) size.observe(doc);
    const observer = new MutationObserver(measure);
    if (doc)
      observer.observe(doc, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ["style"],
      });
    return () => {
      observer.disconnect();
      size.disconnect();
    };
  }, [book.id, book.page, version]);
  useLayoutEffect(() => {
    show(null);
  }, [book.id, book.page]);
  useLayoutEffect(() => {
    const hit = spots.find((x) => x.mark.id === target);
    const el = reader.current;
    if (!hit || !el) return;
    const box = hit.boxes[0];
    if (!hit.mark.text) {
      el.scrollTop = 0;
      el.scrollLeft = 0;
      go("");
      return;
    }
    if (!box && !content(el)?.textContent) return;
    if (box && el.scrollWidth > el.clientWidth)
      el.scrollLeft = Math.max(0, box.left - 32);
    go("");
    if (box) el.scrollTop = Math.max(0, box.top - el.clientHeight * 0.32);
    show({
      kind: "edit",
      mark: marks.find((m) => m.id === hit.mark.id) || hit.mark,
      box: box || { left: 0, top: el.scrollTop + 20, width: 0, height: 0 },
    });
  }, [target, spots]);
  useEffect(() => {
    const el = reader.current;
    if (!el) return;
    function at(e: MouseEvent) {
      const bounds = el!.getBoundingClientRect();
      const x = e.clientX - bounds.left + el!.scrollLeft,
        y = e.clientY - bounds.top + el!.scrollTop;
      for (const s of [...spots].reverse()) {
        const box = s.boxes.find(
          (r) =>
            x >= r.left &&
            x <= r.left + r.width &&
            y >= r.top &&
            y <= r.top + r.height,
        );
        if (box) return { box, mark: s.mark };
      }
    }
    function up(e: MouseEvent) {
      if (
        e.button !== 0 ||
        (e.target as HTMLElement).closest("button,a,input,textarea")
      )
        return;
      const root = content(el!);
      if (!root) return;
      const picked = selection(root, el!, book.page);
      if (picked) {
        show({ kind: "pick", mark: picked.mark, box: picked.box });
        return;
      }
      const match = at(e);
      if (match)
        show({
          kind: "edit",
          box: match.box,
          mark: marks.find((m) => m.id === match.mark.id) || match.mark,
        });
    }
    function move(e: MouseEvent) {
      el!.classList.toggle("overMark", !!at(e));
    }
    // Android selection handles update the range without firing mouseup.
    function changed() {
      const root = content(el!);
      if (!root) return;
      const picked = selection(root, el!, book.page);
      if (picked) show({ kind: "pick", mark: picked.mark, box: picked.box });
    }
    // Some WebViews don't create a native selection after a stationary long press.
    let hold: { x: number; y: number; time: number } | undefined;
    function start(e: TouchEvent) {
      const p = e.touches[0];
      hold =
        e.touches.length === 1
          ? { x: p.clientX, y: p.clientY, time: performance.now() }
          : undefined;
    }
    function cancel() {
      hold = undefined;
    }
    function drag(e: TouchEvent) {
      if (!hold) return;
      const p = e.touches[0];
      if (
        e.touches.length !== 1 ||
        Math.hypot(p.clientX - hold.x, p.clientY - hold.y) > 9
      )
        cancel();
    }
    function finish(e: TouchEvent) {
      const p = hold;
      cancel();
      if (!p || performance.now() - p.time < 420) return;
      const root = content(el!),
        sel = window.getSelection();
      if (!root || !sel || selection(root, el!, book.page)) return;
      const r = document.caretRangeFromPoint?.(p.x, p.y);
      if (
        !r ||
        r.startContainer.nodeType !== Node.TEXT_NODE ||
        !root.contains(r.startContainer)
      )
        return;
      const value = r.startContainer.textContent || "";
      const matches = Array.from(
        value.matchAll(/[a-z0-9]+(?:[-'’][a-z0-9]+)*|[^\s]/giu),
      );
      const word =
        matches.find(
          (x) =>
            x.index! <= r.startOffset && r.startOffset < x.index! + x[0].length,
        ) || matches.find((x) => x.index! + x[0].length === r.startOffset);
      if (!word) return;
      r.setStart(r.startContainer, word.index!);
      r.setEnd(r.startContainer, word.index! + word[0].length);
      if (
        !Array.from(r.getClientRects()).some(
          (b) =>
            p.x > b.left - 6 &&
            p.x < b.right + 6 &&
            p.y > b.top - 8 &&
            p.y < b.bottom + 8,
        )
      )
        return;
      if (e.cancelable) e.preventDefault();
      sel.removeAllRanges();
      sel.addRange(r);
      changed();
    }
    el.addEventListener("touchstart", start, { passive: true });
    el.addEventListener("touchmove", drag, { passive: true });
    el.addEventListener("touchcancel", cancel);
    el.addEventListener("touchend", finish, { passive: false });
    document.addEventListener("selectionchange", changed);
    el.addEventListener("mouseup", up);
    el.addEventListener("mousemove", move);
    return () => {
      el.removeEventListener("touchstart", start);
      el.removeEventListener("touchmove", drag);
      el.removeEventListener("touchcancel", cancel);
      el.removeEventListener("touchend", finish);
      document.removeEventListener("selectionchange", changed);
      el.removeEventListener("mouseup", up);
      el.removeEventListener("mousemove", move);
    };
  }, [spots, book.page, book.marks]);
  function save(m: Mark, remove = false, images?: MarkImageChange) {
    const list = remove
      ? stored.filter((v) => v.id !== m.id)
      : stored.some((v) => v.id === m.id)
        ? stored.map((v) => (v.id === m.id ? m : v))
        : [...stored, m];
    const seq = ++revision.current;
    status("保存中…");
    persist(list, remove && m.imageIds?.length ? { remove: m.imageIds } : images)
      ?.then(() => {
        if (seq === revision.current) status("已保存到本机");
      })
      .catch(() => {
        if (images) {
          const previous = stored.find(v => v.id === m.id)?.imageIds;
          set(current => current?.kind === "edit" && current.mark.id === m.id
            ? { ...current, mark: { ...current.mark, imageIds: previous } } : current);
        }
        if (seq === revision.current) status("保存失败");
      });
  }
  function edit(m: Mark, images?: MarkImageChange) {
    if (!popup || popup.kind === "list") return;
    set({ ...popup, kind: "edit", mark: m });
    save(m, false, images);
  }
  function markPicked(write: boolean) {
    if (popup?.kind !== "pick") return;
    const { mark, box } = popup;
    const same = marks.find(
      (x) =>
        x.start === mark.start && x.page === mark.page && x.text === mark.text,
    );
    window.getSelection()?.removeAllRanges();
    show(write ? { kind: "edit", mark: same || mark, box } : null);
    if (!same) save(mark);
  }
  useLayoutEffect(() => {
    const el = reader.current,
      card = panel.current;
    if (!popup || !el || !card) return;
    function place() {
      const base = el!.getBoundingClientRect();
      const w = card!.offsetWidth,
        h = card!.offsetHeight;
      const box =
        popup!.kind === "list"
          ? { left: el!.scrollLeft, top: el!.scrollTop, width: 0, height: 0 }
          : popup!.box;
      const left = base.left + box.left - el!.scrollLeft,
        top = base.top + box.top - el!.scrollTop;
      const right = left + box.width,
        below = top + box.height;
      const viewport = window.visualViewport;
      const offset = viewport?.offsetTop || 0;
      const bottom = offset + (viewport?.height || window.innerHeight);
      const edge = popup!.kind === "edit" && base.right >= w + 16
        ? Math.min(base.right, window.innerWidth) : window.innerWidth;
      let room = bottom - offset;
      let x = left,
        y = below + 9;
      if (popup!.kind === "list") {
        x = base.right - w - 12;
        y = base.bottom - h - 8;
      } else if (popup!.kind === "edit" && right + w + 20 <= edge) {
        x = right + 12;
        y = top - 16;
      } else if (popup!.kind === "edit" && left - w > 14) {
        x = left - w - 12;
        y = top - 16;
      } else if (popup!.kind === "edit") {
        // With a wide selection there may be no room beside the passage.
        // Fit above or below the line instead of covering it or the chat.
        const upper = top - offset - 18, lower = bottom - y - 9;
        const above = lower < card!.scrollHeight && upper > lower;
        room = Math.max(260, above ? upper : lower);
        if (above) y = top - Math.min(h, room) - 9;
      } else if (y + h > bottom - 10) y = top - h - 9;
      card!.style.setProperty("--mark-room", room + "px");
      card!.style.left = clamp(x, 8, edge - w - 8) + "px";
      card!.style.top =
        clamp(
          y,
          offset + 8,
          bottom - h - 8,
        ) + "px";
    }
    function dismiss(e: PointerEvent) {
      const node = e.target as Node;
      if (!card!.contains(node) && !trigger.current?.contains(node)) show(null);
    }
    function key(e: KeyboardEvent) {
      if (card!.querySelector("dialog[open]")) return;
      if (e.key === "Escape" && !e.isComposing) {
        window.getSelection()?.removeAllRanges();
        show(null);
      }
    }
    function scroll() {
      place();
    }
    place();
    const size = new ResizeObserver(place);
    size.observe(card);
    size.observe(el);
    document.addEventListener("pointerdown", dismiss, true);
    document.addEventListener("keydown", key);
    window.visualViewport?.addEventListener("resize", place);
    window.visualViewport?.addEventListener("scroll", place);
    window.addEventListener("resize", place);
    el.addEventListener("scroll", scroll);
    return () => {
      size.disconnect();
      document.removeEventListener("pointerdown", dismiss, true);
      document.removeEventListener("keydown", key);
      window.visualViewport?.removeEventListener("resize", place);
      window.visualViewport?.removeEventListener("scroll", place);
      window.removeEventListener("resize", place);
      el.removeEventListener("scroll", scroll);
    };
  }, [popup]);
  const el = reader.current;
  const active = popup?.kind === "edit" ? popup.mark : null;
  const noteInput = useRef<HTMLTextAreaElement>(null);
  const voice = useStudyVoice(noteInput, active?.body || "", body => {
    if (active) edit({ ...active, body });
  }, active?.id, !active);
  const linked = active ? replies(active) : [];
  // Reposition once when opening a passage. Typing and late summaries must not
  // take the reader away from an older reply they have selected.
  useEffect(() => {
    if (linked.length) onAnswer(linked[0].id, true);
  }, [active?.id]);
  return (
    <>
      <button
        ref={trigger}
        title="查看这份资料的所有标记"
        onClick={() => {
          filterBy("");
          namePage(pageMark?.label || "");
          show(popup?.kind === "list" ? null : { kind: "list" });
        }}
      >
        <StickyNote size={14} />
        标签与批注 {marks.length}
      </button>
      {el &&
        createPortal(
          <div className="markLayer" aria-hidden="true">
            {spots.map((s) =>
              s.boxes.map((box, i) => (
                <i
                  key={s.mark.id + i}
                  className={
                    "ink " +
                    s.mark.color +
                    (replies(s.mark).length ? " hasAnswer" : "") +
                    (marks.some((m) => m.id === s.mark.id && (m.body || m.imageIds?.length))
                      ? " written"
                      : "")
                  }
                  style={box}
                />
              )),
            )}
          </div>,
          el,
        )}
      {popup &&
        createPortal(
          <div
            ref={panel}
            role="dialog"
            aria-label={
              active
                ? "原文批注"
                : popup.kind === "pick"
                  ? "选文操作"
                  : "批注与高亮"
            }
            className={"studyMark " + popup.kind}
          >
            {popup.kind === "pick" && (
              <>
                <button onClick={() => markPicked(false)}>
                  <Highlighter size={15} />
                  标注
                </button>
                <button onClick={() => markPicked(true)}>
                  <PenLine size={15} />
                  写批注
                </button>
                <button onClick={() => {
                  show(null);
                  bookmark(popup.mark);
                }}>
                  <BookmarkPlus size={15} />书签
                </button>
                <button onClick={() => ask(popup.mark)}>
                  <MessageSquarePlus size={15} />问 AI
                </button>
              </>
            )}
            {active && (
              <>
                <div className="markHead">
                  <b>批注</b>
                  <span>第 {active.page} 页</span>
                  {colors.map((color, i) => (
                    <button
                      key={color}
                      aria-label={names[i]}
                      aria-pressed={active.color === color}
                      className={"swatch " + color}
                      onClick={() => edit({ ...active, color })}
                    />
                  ))}
                  <button aria-label="收起批注" onClick={() => show(null)}>
                    <X size={16} />
                  </button>
                </div>
                <blockquote className={active.color}>{active.text}</blockquote>
                {linked.length > 0 && (
                  <div className="markAnswers" key={active.id}>
                    {linked.map((n) => (
                      <section key={n.id}>
                        <b>{summaryPreview(n.q)}</b>
                        <p>{summaryPreview(n.a, n.summary)}</p>
                        <footer>
                          <span>{n.summaryTurn ? "正在精简…" : n.summary ? "AI 摘要" : "回答摘录"}</span>
                          <button onClick={() => { show(null); onAnswer(n.id, false); }}>
                            查看原回答 <ArrowUpRight size={14}/>
                          </button>
                        </footer>
                      </section>
                    ))}
                  </div>
                )}
                <input
                  className="tagField"
                  aria-label="段落标签"
                  placeholder="段落标签（可选）"
                  maxLength={60}
                  value={active.label || ""}
                  onChange={(e) => edit({ ...active, label: e.target.value })}
                />
                <textarea
                  ref={noteInput}
                  key={active.id}
                  autoFocus={!active.body && !active.imageIds?.length && !linked.length}
                  aria-label="批注内容"
                  placeholder="写下想法，或粘贴图片…"
                  value={voice.value}
                  readOnly={voice.active}
                  onChange={(e) => edit({ ...active, body: e.target.value })}
                />
                {voice.notice}
                <MarkImages book={book.id} key={"images-" + active.id} ids={active.imageIds || []}
                  change={images => {
                    const imageIds = [
                      ...(active.imageIds || []).filter(id => !images.remove?.includes(id)),
                      ...(images.add || []).map(row => row.id),
                    ];
                    edit({ ...active, imageIds }, images);
                  }}/>
                <div className="markHead">
                  {voice.active ? voice.controls : confirm ? (
                    <>
                      <button
                        className="remove"
                        onClick={() => {
                          save(active, true);
                          show(null);
                        }}
                      >
                        确认删除标记
                      </button>
                      <button onClick={() => askDelete(false)}>取消</button>
                    </>
                  ) : (
                    <>
                      {voice.noteButton}
                      <button onClick={() => ask(active)}>问 AI</button>
                      {stored.some((m) => m.id === active.id) && (
                        <button
                          aria-label="删除标记"
                          onClick={() => askDelete(true)}
                        >
                          <Trash2 size={15} />
                        </button>
                      )}
                      <span aria-live="polite">
                        {saving || "仅本机 · 自动保存"}
                      </span>
                      <button className="done" onClick={() => show(null)}>
                        完成
                      </button>
                    </>
                  )}
                </div>
              </>
            )}
            {popup.kind === "list" && (
              <>
                <div className="markHead">
                  <b>标签与批注</b>
                  <span>{marks.length} 处</span>
                  <button aria-label="关闭标记列表" onClick={() => show(null)}>
                    <X size={16} />
                  </button>
                </div>
                <form
                  className="tagForm"
                  onSubmit={(e) => {
                    e.preventDefault();
                    const label = pageName.trim() || "第 " + book.page + " 页";
                    save({
                      id: pageMark?.id || uid(),
                      page: book.page,
                      start: -1,
                      text: "",
                      body: "",
                      label,
                      color: "pink",
                    });
                    namePage(label);
                    filterBy("");
                  }}
                >
                  <input
                    className="tagField"
                    placeholder={"第 " + book.page + " 页标签"}
                    aria-label="页标签"
                    value={pageName}
                    maxLength={60}
                    onChange={(e) => namePage(e.target.value)}
                  />
                  <button>{pageMark ? "改名" : "收藏本页"}</button>
                  {pageMark && (
                    <button
                      type="button"
                      aria-label="删除页标签"
                      onClick={() => {
                        save(pageMark, true);
                        namePage("");
                      }}
                    >
                      <Trash2 size={14} />
                    </button>
                  )}
                </form>
                <small aria-live="polite">{saving}</small>
                <input
                  className="tagField"
                  type="search"
                  placeholder="搜索标签、批注和问答"
                  value={filter}
                  onChange={(e) => filterBy(e.target.value)}
                />
                {!marks.length && (
                  <p>选文后写批注可命名段落。问答会自动标到原句。</p>
                )}
                {marks
                  .filter((m) =>
                    [
                      m.label,
                      m.text,
                      m.body,
                      ...replies(m).flatMap((n) => [n.q, n.a]),
                    ]
                      .join(" ")
                      .toLowerCase()
                      .includes(filter.trim().toLowerCase()),
                  )
                  .sort((a, b) => a.page - b.page || a.start - b.start)
                  .map((m) => (
                    <button
                      key={m.id}
                      className={"markEntry " + m.color}
                      onClick={() => {
                        show(null);
                        go(m.id);
                        if (m.page !== book.page) jump(m.page);
                      }}
                    >
                      <small>
                        第 {m.page} 页 · {m.text.slice(0, 44)}
                      </small>
                      {m.label && <b>{m.label} · </b>}
                      {m.body.slice(0, 88) ||
                        (!m.text ? "整页" : replies(m).length || m.imageIds?.length ? "" : "仅标注")}
                      {!!m.imageIds?.length && <span> {m.imageIds.length} 张图片</span>}
                      {replies(m).length > 0 && (
                        <span>
                          {" "}
                          AI · {summaryPreview(replies(m)[0].q).slice(0, 55)} (
                          {replies(m).length})
                        </span>
                      )}
                    </button>
                  ))}
              </>
            )}
          </div>,
          document.body,
        )}
    </>
  );
}
