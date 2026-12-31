import { summaryPreview, summaryPrompt } from "./answerSummary";

type Result = { state: string; text: string; error: string };
type Answer = { q: string; a: string };

// An independent turn keeps the main answer available even if the summary fails.
// A reopened window may retrieve an existing turn, never start a new one.
export async function fetchSummary(
  note: Answer,
  start: boolean,
  request: (prompt?: string) => Promise<Result>,
  active: () => boolean,
): Promise<string | undefined> {
  const deadline = Date.now() + 150_000;
  try {
    let result = await request(start ? summaryPrompt(note.q, note.a) : undefined);
    while (result.state === "running" && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 1300));
      if (!active()) return;
      result = await request();
    }
    if (result.state === "complete" && !result.error && result.text.trim())
      return summaryPreview(note.a, result.text);
  } catch {
    // The annotation can still show the local excerpt if the device is offline.
  }
}

// Scroll only the conversation. scrollIntoView can also move the reader or window.
export function revealAnswer(history: HTMLElement | null, id: string) {
  if (!history) return;
  const row = Array.from(history.querySelectorAll<HTMLElement>("[data-note-id]"))
    .find(el => el.dataset.noteId === id);
  if (!row) return;
  history.scrollTop += row.getBoundingClientRect().top - history.getBoundingClientRect().top - 12;
  row.animate?.(
    [{ backgroundColor: "rgba(22,184,166,.18)", boxShadow: "inset 3px 0 #0baf9b" },
     { backgroundColor: "transparent", boxShadow: "inset 3px 0 transparent" }],
    { duration: 2200, easing: "ease-in" },
  );
}
