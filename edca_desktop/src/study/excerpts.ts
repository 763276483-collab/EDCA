import { binary, Book } from "./data";
import { engine } from "./Media";

async function* pages(book: Book, signal: AbortSignal) {
  if (book.text) {
    yield { page: 1, text: book.text };
    return;
  }
  const lib = await engine();
  const task = lib.getDocument({
    data: await binary(book.id),
    isEvalSupported: false,
  });
  try {
    const pdf = await task.promise;
    for (let page = 1; page <= pdf.numPages; page++) {
      if (signal.aborted) return;
      const p = await pdf.getPage(page);
      const content = await p.getTextContent();
      yield {
        page,
        text: content.items.map((i) => ("str" in i ? i.str : "")).join(" "),
      };
      p.cleanup();
    }
  } finally {
    await task.destroy();
  }
}

// Opt-in local lookup. Only a bounded set of attributed passages leaves the reader.
export async function excerpts(
  docs: Book[],
  question: string,
  signal: AbortSignal,
) {
  const words =
    question.toLowerCase().match(/[a-z0-9]{2,}|[\u3400-\u9fff]+/g) || [];
  const terms = [
    ...new Set(
      words.flatMap((w) =>
        w.length > 2 && /[\u3400-\u9fff]/.test(w)
          ? Array.from({ length: w.length - 1 }, (_, i) => w.slice(i, i + 2))
          : [w],
      ),
    ),
  ].slice(0, 60);
  const picks: string[][] = [];
  for (const doc of docs) {
    const best: { score: number; value: string }[] = [];
    for await (const { page, text } of pages(doc, signal)) {
      if (signal.aborted) return "";
      for (let i = 0; i < text.length; i += 540) {
        const passage = text.slice(i, i + 600).trim();
        if (!passage) continue;
        const lower = passage.toLowerCase();
        const score =
          terms.filter((w) => lower.includes(w)).length +
          (i === 0 && page === 1 ? 0.2 : 0);
        best.push({
          score,
          value:
            "《" + doc.name.slice(0, 80) + "》第" + page + "页\n" + passage,
        });
        best.sort((a, b) => b.score - a.score);
        if (best.length > 8) best.pop();
        if (i + 600 >= text.length) break;
      }
    }
    if (signal.aborted) return "";
    if (best.length) picks.push(best.map((x) => x.value));
  }
  let result = "";
  for (let i = 0; i < 8 && result.length < 4000; i++) {
    for (const list of picks) if (list[i]) result += list[i] + "\n\n";
  }
  if (!result.trim())
    throw Error("没有找到可提取的文字，请检查资料是否为扫描件。");
  return result.slice(0, 4000);
}
