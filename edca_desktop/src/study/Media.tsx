import { memo, useEffect, useRef, useState } from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import katex from "katex";
import "katex/dist/katex.min.css";
import { binary } from "./data";
export async function engine() {
  const lib = await import("pdfjs-dist");
  lib.GlobalWorkerOptions.workerSrc = new URL(
    "pdfjs-dist/build/pdf.worker.min.mjs",
    import.meta.url,
  ).href;
  return lib;
}
export function Paper({
  id,
  page,
  ready,
}: {
  id: string;
  page: number;
  ready: (s: string) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const [error, set] = useState("");
  useEffect(() => {
    let dead = false,
      task: any;
    let resize: ResizeObserver | undefined;
    async function draw() {
      const lib = await engine(),
        data = await binary(id);
      if (dead) return;
      task = lib.getDocument({ data, isEvalSupported: false });
      const doc = await task.promise,
        p = await doc.getPage(page);
      if (dead) return;
      const el = root.current!,
        scale =
          Math.max(300, el.clientWidth) / p.getViewport({ scale: 1 }).width;
      const viewport = p.getViewport({ scale });
      const c = document.createElement("canvas"),
        layer = document.createElement("div");
      c.width = viewport.width * 2;
      c.height = viewport.height * 2;
      layer.className = "studyText";
      layer.style.setProperty("--scale-factor", String(scale));
      layer.style.width = viewport.width + "px";
      layer.style.height = viewport.height + "px";
      el.replaceChildren(c, layer);
      resize = new ResizeObserver(() => {
        layer.style.transform =
          "scale(" + el.clientWidth / viewport.width + ")";
      });
      resize.observe(el);
      const src = await p.getTextContent();
      await Promise.all([
        p.render({
          canvasContext: c.getContext("2d")!,
          viewport,
          transform: [2, 0, 0, 2, 0, 0],
        }).promise,
        new lib.TextLayer({
          container: layer,
          textContentSource: src,
          viewport,
        }).render(),
      ]);
      if (!dead)
        ready(src.items.map((i: any) => ("str" in i ? i.str : "")).join(" "));
    }
    draw().catch((e) => {
      if (!dead) set(String(e));
    });
    return () => {
      dead = true;
      resize?.disconnect();
      task?.destroy();
    };
  }, [id, page]);
  return (
    <>
      {error}
      <div className="studyPaper" ref={root} />
    </>
  );
}
export function Wave({ code }: { code: string }) {
  const [f, F] = useState(2),
    [a, A] = useState(1),
    [t, T] = useState(0),
    [play, P] = useState(false);
  useEffect(() => {
    if (play) {
      const h = setInterval(() => T((x) => x + 0.08), 40);
      return () => clearInterval(h);
    }
  }, [play]);
  useEffect(() => {
    try {
      const p = JSON.parse(code);
      F(Math.min(8, Math.max(0.5, +p.frequency || 2)));
      A(Math.min(2, Math.max(0.1, +p.amplitude || 1)));
    } catch {}
  }, [code]);
  return (
    <div className="wave">
      正弦波 · y = A sin(2πfx + φ)
      <svg viewBox="0 0 300 144">
        <path stroke="currentColor" opacity=".3" d="M0 72H300" />
        <polyline
          stroke="currentColor"
          fill="none"
          strokeWidth="2"
          points={Array.from(
            { length: 301 },
            (_, x) =>
              x +
              "," +
              (72 - 32 * a * Math.sin((2 * Math.PI * x * f) / 300 + t)),
          ).join(" ")}
        />
      </svg>
      <label>
        频率 {f}
        <input
          type="range"
          min=".5"
          max="8"
          step=".1"
          value={f}
          onChange={(e) => F(+e.target.value)}
        />
      </label>
      <label>
        振幅 {a}
        <input
          type="range"
          min=".1"
          max="2"
          step=".1"
          value={a}
          onChange={(e) => A(+e.target.value)}
        />
      </label>
      <button onClick={() => P(!play)}>{play ? "暂停" : "播放"}</button>
    </div>
  );
}
function Figure({ code }: { code: string }) {
  const dlg = useRef<HTMLDialogElement>(null);
  const clean = DOMPurify.sanitize(code, {
    USE_PROFILES: { svg: true },
    FORBID_TAGS: [
      "style",
      "foreignObject",
      "image",
      "use",
      "a",
      "animate",
      "set",
    ],
    FORBID_ATTR: ["style", "href", "xlink:href", "id", "class", "name"],
  });
  if (!clean.includes("<svg") || /url\s*\(\s*[^#]/i.test(clean))
    return <pre>{code}</pre>;
  const pic = (
    <div className="studyFig" dangerouslySetInnerHTML={{ __html: clean }} />
  );
  return (
    <>
      {pic}
      <button onClick={() => dlg.current?.showModal()}>放大图解</button>{" "}
      <a
        download="图解.svg"
        href={
          "data:image/svg+xml;charset=utf-8," +
          encodeURIComponent(
            clean.includes("xmlns=")
              ? clean
              : clean.replace(
                  "<svg",
                  '<svg xmlns="http://www.w3.org/2000/svg"',
                ),
          )
        }
      >
        保存 SVG
      </a>
      <dialog ref={dlg}>
        <button onClick={() => dlg.current?.close()}>关闭</button>
        {pic}
      </dialog>
    </>
  );
}
// Keep rendered text nodes (and their highlight ranges) stable while typing.
export const Answer = memo(function Answer({ text }: { text: string }) {
  return (
    <>
      {text.split(/(\x60{3}(?:svg|demo)\s*[\s\S]*?\x60{3})/gi).map((s, i) => {
        if (i % 2) {
          const code = s.replace(/^\x60{3}\w+\s*|\x60{3}$/g, "");
          return /^\x60{3}demo/i.test(s) ? (
            <Wave key={i} code={code} />
          ) : (
            <Figure key={i} code={code} />
          );
        }
        const formulas: string[] = [];
        const html = marked.parse(
          s.replace(
            /\$\$([\s\S]+?)\$\$|\$([^$\n]+?)\$/g,
            (_, big, small) =>
              "EDCAFORMULA" +
              (formulas.push(
                katex.renderToString(big || small, {
                  throwOnError: false,
                  displayMode: !!big,
                  maxSize: 10,
                }),
              ) -
                1) +
              "END",
          ),
          { async: false },
        );
        const safe = DOMPurify.sanitize(html, {
          ALLOWED_TAGS: [
            "p",
            "br",
            "pre",
            "code",
            "ol",
            "ul",
            "li",
            "strong",
            "em",
            "h1",
            "h2",
            "h3",
            "h4",
            "table",
            "tr",
            "th",
            "td",
            "tbody",
            "thead",
            "blockquote",
          ],
          ALLOWED_ATTR: [],
        });
        return (
          <div
            key={i}
            dangerouslySetInnerHTML={{
              __html: safe.replace(
                /EDCAFORMULA(\d+)END/g,
                (_, n) => formulas[n] || "",
              ),
            }}
          />
        );
      })}
    </>
  );
});
