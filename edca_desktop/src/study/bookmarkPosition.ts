// Positions are local to one question and answer. A text offset survives
// reflow when the screen rotates or the reader pane changes width.
export type StudyBookmark = {
  id: string;
  turn: string;
  label: string;
  offset?: number;
  excerpt?: string;
};

function rangeAt(node: Text, start: number, length: number) {
  const r = document.createRange();
  r.setStart(node, start);
  r.setEnd(node, Math.min(node.length, start + length));
  return r;
}

function firstLine(body: HTMLElement, y: number) {
  const nodes = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  let offset = 0;
  for (let n = nodes.nextNode() as Text | null; n; n = nodes.nextNode() as Text | null) {
    const line = rangeAt(n, 0, n.length);
    if (n.data.trim() && line.getBoundingClientRect().bottom > y) {
      // A mobile answer may be a single text node spanning many screens.
      let lo = 0, hi = n.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >>> 1;
        if (rangeAt(n, 0, mid + 1).getBoundingClientRect().bottom > y) hi = mid;
        else lo = mid + 1;
      }
      return offset + lo;
    }
    offset += n.length;
  }
}

export function readingPosition(list: HTMLElement) {
  const bounds = list.getBoundingClientRect();
  const top = bounds.top + Math.min(16, bounds.height / 5);
  const selection = window.getSelection();
  const range = selection?.rangeCount && !selection.isCollapsed ? selection.getRangeAt(0) : null;
  const rows = Array.from(list.querySelectorAll<HTMLElement>("[data-study-turn]"));
  const selectedRow = range && range.getBoundingClientRect().bottom >= bounds.top &&
    range.getBoundingClientRect().top <= bounds.bottom &&
    rows.find(el => el.contains(range.startContainer));
  const row = selectedRow || rows.find(el => el.getBoundingClientRect().bottom > top);
  if (!row) return;
  const turn = row.dataset.studyTurn!;
  const answer = row.querySelector<HTMLElement>("[data-study-answer]");
  if (!answer) return { turn };
  let offset: number | undefined;
  if (selectedRow && range && answer.contains(range.startContainer)) {
    const before = document.createRange();
    before.selectNodeContents(answer);
    before.setEnd(range.startContainer, range.startOffset);
    offset = before.toString().length;
  } else if (answer.getBoundingClientRect().top < top) {
    offset = firstLine(answer, Math.min(top, answer.getBoundingClientRect().bottom - 2));
  }
  if (offset == null) return { turn };
  const text = answer.textContent || "";
  const excerpt = text.slice(offset, offset + 48);
  return excerpt.trim() ? { turn, offset, excerpt } : { turn };
}

function locateText(row: HTMLElement, mark: StudyBookmark) {
  if (mark.offset == null || !mark.excerpt) return;
  const body = row.querySelector<HTMLElement>("[data-study-answer]");
  if (!body) return;
  const text = body.textContent || "";
  let offset = text.startsWith(mark.excerpt, mark.offset) ? mark.offset : text.indexOf(mark.excerpt);
  if (offset < 0) return;
  const nodes = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  for (let n = nodes.nextNode() as Text | null; n; n = nodes.nextNode() as Text | null) {
    if (offset < n.length) return rangeAt(n, offset, mark.excerpt.length);
    offset -= n.length;
  }
}

export function jumpToBookmark(list: HTMLElement, mark: StudyBookmark) {
  const row = Array.from(list.querySelectorAll<HTMLElement>("[data-study-turn]"))
    .find(el => el.dataset.studyTurn === mark.turn);
  if (!row) return;
  const range = locateText(row, mark);
  const target = range?.getClientRects()[0] || row.getBoundingClientRect();
  // Scroll only the conversation, never the adjacent document or phone shell.
  list.scrollTop += target.top - list.getBoundingClientRect().top - (range ? 20 : 4);
  row.classList.add("bm-arrived");
  if (range && typeof Highlight !== "undefined" && CSS.highlights) {
    CSS.highlights.set("study-bookmark", new Highlight(range));
  }
  return () => {
    row.classList.remove("bm-arrived");
    CSS.highlights?.delete("study-bookmark");
  };
}
