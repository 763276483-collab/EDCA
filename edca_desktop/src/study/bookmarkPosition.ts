// Answer offsets are local to one rendered turn and never refer to a document.
// Older bookmarks have no kind or color and are still plain AI bookmarks.
export type StudyBookmark = {
  id: string; turn: string; label: string; offset?: number; excerpt?: string;
  color?: "gold" | "mint" | "pink";
  body?: string;
  bookmarked?: boolean;
  quote?: string;
};

export type ReaderBookmark = {
  id: string;
  label: string;
  page: number;
  // Page-relative coordinates also work for scans without a text layer.
  y: number;
  x: number;
  offset?: number;
  excerpt?: string;
  inset?: number;
};

export type Passage = { page: number; start: number; text: string };

function textRange(node: Text, start: number, end: number) {
  const range = document.createRange();
  range.setStart(node, start);
  range.setEnd(node, Math.min(end, node.length));
  return range;
}

function selected(root: HTMLElement, box: DOMRect) {
  const selection = window.getSelection();
  if (!selection?.rangeCount || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  if (!root.contains(range.startContainer) || !root.contains(range.endContainer)) return;
  const bounds = range.getBoundingClientRect();
  if (bounds.bottom <= box.top || bounds.top >= box.bottom) return;
  const raw = range.toString();
  if (!raw.trim()) return;
  const prefix = document.createRange();
  prefix.selectNodeContents(root);
  prefix.setEnd(range.startContainer, range.startOffset);
  return { start: prefix.toString().length + raw.length - raw.trimStart().length, text: raw.trim() };
}

// Find the first readable line, even for a whole TXT file in one text node.
function visibleText(root: HTMLElement, box: DOMRect) {
  const nodes = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let offset = 0;
  const y = box.top + Math.min(14, box.height / 5);
  while (nodes.nextNode()) {
    const node = nodes.currentNode as Text;
    const base = offset;
    offset += node.length;
    if (!node.data.trim()) continue;
    const rect = textRange(node, 0, node.length).getBoundingClientRect();
    if (rect.bottom <= y || rect.top >= box.bottom || rect.right <= box.left || rect.left >= box.right) continue;
    let lo = 0, hi = node.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (textRange(node, 0, mid + 1).getBoundingClientRect().bottom > y) hi = mid;
      else lo = mid + 1;
    }
    const text = node.data.slice(lo).trimStart();
    if (!text) continue;
    const start = node.length - text.length;
    const line = textRange(node, start, start + 1).getBoundingClientRect();
    if (!line.height || line.top >= box.bottom) continue;
    return { start: base + start, inset: line.top - box.top };
  }
}

export function locate(root: HTMLElement, start: number, excerpt: string) {
  const raw = root.textContent || "";
  if (!raw.startsWith(excerpt, start)) {
    start = raw.indexOf(excerpt);
    if (start < 0 || start !== raw.lastIndexOf(excerpt)) return;
  }
  const nodes = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const end = start + excerpt.length;
  let base = 0, range: Range | undefined;
  while (nodes.nextNode()) {
    const node = nodes.currentNode as Text;
    if (!range && base + node.length > start) {
      range = document.createRange();
      range.setStart(node, start - base);
    }
    if (range && base + node.length >= end) {
      range.setEnd(node, end - base);
      return range;
    }
    base += node.length;
  }
}

export function readingPosition(el: HTMLElement, page: number, passage?: Passage) {
  const box = el.getBoundingClientRect();
  const root = el.querySelector<HTMLElement>("article,.studyText");
  const position: Omit<ReaderBookmark, "id" | "label"> = {
    page, y: el.scrollTop / Math.max(1, el.scrollHeight), x: el.scrollLeft / Math.max(1, el.scrollWidth),
  };
  if (!root) return position;
  const pick = passage || selected(root, box);
  const line = pick ? undefined : visibleText(root, box);
  const start = pick?.start ?? line?.start;
  if (start === undefined) return position;
  const excerpt = (pick?.text || (root.textContent || "").slice(start)).slice(0, 72).trimEnd();
  if (!excerpt) return position;
  const range = locate(root, start, excerpt);
  const rect = range?.getClientRects()[0];
  if (!rect) return position;
  if (pick) {
    position.y = (rect.top - box.top + el.scrollTop) / Math.max(1, el.scrollHeight);
    position.x = (rect.left - box.left + el.scrollLeft) / Math.max(1, el.scrollWidth);
  }
  return { ...position, offset: start, excerpt, inset: line?.inset };
}

export function jumpToBookmark(el: HTMLElement, mark: ReaderBookmark) {
  const root = el.querySelector<HTMLElement>("article,.studyText");
  const range = root && mark.offset != null && mark.excerpt ? locate(root, mark.offset, mark.excerpt) : undefined;
  const rect = range?.getClientRects()[0];
  const box = el.getBoundingClientRect();
  // Reflowable text follows its character offset. A zoomed PDF retains its exact viewport.
  if (rect && (mark.inset == null || root?.matches("article"))) {
    const inset = Math.min(mark.inset ?? 32, box.height / 3);
    el.scrollTop += rect.top - box.top - inset;
    if (el.scrollWidth > el.clientWidth) el.scrollLeft += rect.left - box.left - 18;
  } else {
    el.scrollTop = mark.y * el.scrollHeight;
    el.scrollLeft = mark.x * el.scrollWidth;
  }
  if (range && typeof Highlight !== "undefined" && CSS.highlights) {
    CSS.highlights.set("study-bookmark", new Highlight(range));
  }
  el.classList.add("bm-arrived");
  return () => {
    el.classList.remove("bm-arrived");
    CSS.highlights?.delete("study-bookmark");
  };
}
