import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { Check, Mic, X } from "lucide-react";
import { Dictation } from "./dictation";

type Phase = "opening" | "listening" | "finishing";

function Listening({ session }: { session: Dictation }) {
  const [sec, seconds] = useState(0);
  const meter = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    const start = performance.now();
    const timer = window.setInterval(() => {
      seconds(Math.floor((performance.now() - start) / 1000));
      meter.current?.style.setProperty("--level", String(session.level));
    }, 90);
    return () => clearInterval(timer);
  }, [session]);
  return <span className="stListening">
    <Mic size={15} />正在听
    <time>{Math.floor(sec / 60)}:{String(sec % 60).padStart(2, "0")}</time>
    <span className="stMicLevel" ref={meter} aria-hidden="true"/>
  </span>;
}

export function useStudyVoice(input: RefObject<HTMLTextAreaElement>, draft: string,
  change: (text: string) => void, threadId: string | undefined, hidden: boolean) {
  const session = useRef<Dictation>();
  const [phase, setPhase] = useState<Phase>();
  const [preview, setPreview] = useState("");
  const [error, fail] = useState("");
  const position = useRef(0);
  const caret = useRef<number>();
  const commit = useRef(change);
  useLayoutEffect(() => { commit.current = change; });
  const insert = (words: string) => draft.slice(0, position.current) + words + draft.slice(position.current);

  function cancel() {
    session.current?.cancel();
    session.current = undefined;
    setPhase(undefined);
    setPreview("");
  }
  useLayoutEffect(() => {
    cancel();
    fail("");
    return () => {
      session.current?.cancel();
      session.current = undefined;
      caret.current = undefined;
    };
  }, [threadId, hidden]);
  useLayoutEffect(() => {
    const el = input.current;
    if (!el) return;
    if (!phase && caret.current !== undefined) {
      el.focus({ preventScroll: true });
      el.setSelectionRange(caret.current, caret.current);
      caret.current = undefined;
    } else if (phase && preview) {
      const end = position.current + preview.length;
      el.setSelectionRange(end, end);
      if (position.current === draft.length) el.scrollTop = el.scrollHeight;
    }
  }, [draft, phase, preview]);
  useEffect(() => {
    if (!phase) return;
    function key(e: KeyboardEvent) {
      if (e.key === "Escape" && !e.isComposing) {
        e.preventDefault();
        e.stopPropagation();
        cancel();
      }
    }
    function hide() {
      if (document.hidden) session.current?.finish();
    }
    document.addEventListener("keydown", key, true);
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("pagehide", cancel);
    return () => {
      document.removeEventListener("keydown", key, true);
      document.removeEventListener("visibilitychange", hide);
      window.removeEventListener("pagehide", cancel);
    };
  }, [phase]);

  function start() {
    if (session.current || !input.current || document.hidden) return;
    position.current = input.current.selectionEnd;
    fail("");
    setPhase("opening");
    const current = new Dictation({
      ready: () => setPhase("listening"),
      preview: setPreview,
      finishing: () => setPhase("finishing"),
      done: (words, err) => {
        if (session.current !== current) return;
        session.current = undefined;
        setPhase(undefined);
        setPreview("");
        fail(err);
        if (words) {
          caret.current = position.current + words.length;
          commit.current(insert(words));
        }
      },
    });
    session.current = current;
    void current.start();
  }

  return {
    active: !!phase,
    value: phase && preview ? insert(preview) : draft,
    notice: error && <small className="stVoiceError" role="alert">{error}
      <button onClick={() => fail("")} aria-label="关闭语音提示"><X size={13}/></button></small>,
    start,
    noteButton: <button type="button" className="stNoteMic" aria-label="语音输入批注"
      title="语音输入批注" onMouseDown={e => e.preventDefault()} onClick={start}><Mic size={15}/></button>,
    controls: phase && <div className="stVoiceLive">
      {phase === "listening" && session.current ? <Listening session={session.current}/> :
        <span role="status">{phase === "opening" ? "正在打开麦克风…" : "正在转文字…"}</span>}
      <button type="button" aria-label="取消语音输入" title="取消语音输入 (Esc)" onClick={cancel}>
        <X size={16}/></button>
      {phase === "listening" && <button type="button" className="stVoiceDone"
        aria-label="完成语音输入" title="完成并填入提问框" onClick={() => session.current?.finish()}>
        <Check size={16}/>完成</button>}
    </div>,
  };
}
