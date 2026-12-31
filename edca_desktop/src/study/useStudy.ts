import { useEffect, useRef, useState } from "react";
import { edcaApi, EdcaApiError, type StudyTurn } from "../api/edcaClient";
import { fetchSummary } from "./summaryTurn";
import {
  Thread,
  Book,
  Note,
  Change,
  all,
  fresh,
  save,
  archive,
  studyRequest,
  uid,
} from "./data";

// Kept outside Note so drafts never enter local storage, summaries or memory.
export type StudyStatus = { progress?: StudyTurn["progress"]; disconnected?: boolean; stopping?: boolean };

// A pending stop survives leaving and reopening the study view. The first
// DELETE starts immediately. After that, the regular poller owns all retries.
const pendingStops = new Map<string, Promise<StudyTurn | undefined> | null>();

export function useStudy() {
  const store = useRef({
    threads: [] as Thread[],
    books: [] as Book[],
    current: "",
  });
  const live = useRef(true);
  const statuses = useRef(new Map<string, StudyStatus>()).current;
  const imageWrites = useRef(new Map<string, Promise<void>>());
  const [visible, show] = useState(store.current),
    [error, fail] = useState(""),
    [ready, setReady] = useState(false);
  function warn(e: unknown) {
    fail(String(e));
  }
  function commit(change: Change, current?: string) {
    const before = store.current;
    const s = { ...before };
    const { thread, book, remove = [], drop } = change;
    if (thread)
      s.threads = [thread, ...s.threads.filter((t) => t.id !== thread.id)];
    if (drop) s.threads = s.threads.filter((t) => t.id !== drop);
    if (remove.length) s.books = s.books.filter((b) => !remove.includes(b.id));
    if (book) {
      const { pdf, ...meta } = book;
      s.books = [meta, ...s.books.filter((b) => b.id !== book.id)];
    }
    if (current !== undefined) {
      s.current = current;
      localStorage.studyThread = current;
    }
    store.current = s;
    // Switching already saved documents is immediate. New documents become
    // readable only once both the document and its thread have been committed.
    const inserting = book && !before.books.some((x) => x.id === book.id);
    if (!inserting) show(s);
    return save(change)
      .then(() => {
        if (inserting) show({ ...store.current });
      })
      .catch((e) => {
        if (store.current === s) {
          store.current = before;
          show(before);
        } else if (book && change.images) {
          // A concurrent answer may already have replaced the outer state.
          // Roll back only this book, leaving that answer and selection intact.
          const old = before.books.find((b) => b.id === book.id);
          if (old) {
            store.current = {
              ...store.current,
              books: store.current.books.map((b) =>
                b.id === book.id && b.marks === book.marks ? old : b),
            };
            show(store.current);
          }
        }
        fail("本机保存失败，请勿关闭窗口。" + String(e));
        throw e;
      });
  }
  function find(id: string) {
    return store.current.threads.find((t) => t.id === id);
  }
  function changeThread(id: string, delta: Partial<Thread>) {
    const t = find(id);
    if (t) return commit({ thread: { ...t, ...delta } });
  }
  function updateBook(
    id: string,
    delta: Partial<Book>,
    images?: Change["images"],
  ): Promise<void> | undefined {
    // Do not let a concurrent scroll persist an image ID before the Blob commits.
    const writing = imageWrites.current.get(id);
    if (writing) {
      const resume = () => updateBook(id, delta, images);
      return writing.then(resume, delta.marks ? undefined : resume);
    }
    const b = store.current.books.find((x) => x.id === id);
    if (!b) return;
    const request = commit({ book: { ...b, ...delta }, images });
    if (images) {
      imageWrites.current.set(id, request);
      const done = () => imageWrites.current.delete(id);
      request.then(done, done);
    }
    return request;
  }
  function changeReferences(id: string, refs: NonNullable<Change["refs"]>) {
    const t = find(id);
    if (!t) throw Error("当前对话已删除");
    return commit({ thread: { ...t, libraries: refs.libraries }, refs });
  }
  function updateNote(id: string, key: string, delta: Partial<Note>) {
    const t = find(id);
    if (t)
      return changeThread(id, {
        notes: t.notes.map((n) => (n.id === key ? { ...n, ...delta } : n)),
      });
  }
  async function remember(t: Thread, b?: Book, n?: Note) {
    try {
      await archive(t, b, n);
      if (n) await updateNote(t.id, n.id, { sync: "已记忆" });
      else if (b) await updateBook(b.id, { sync: "已记忆" });
    } catch (e) {
      fail("写入个人记忆失败：" + e);
    }
  }
  async function summarize(tid: string, n: Note, start: boolean) {
    const key = n.summaryTurn;
    if (!key || !n.agent) return;
    const agent = n.agent, model = n.model || "";
    const active = () => live.current && !!find(tid)?.notes.some(
      row => row.id === n.id && row.summaryTurn === key);
    if (!active()) return;
    const summary = await fetchSummary(n, start, prompt =>
      edcaApi.studyTurn(key, prompt ? "POST" : "GET",
        prompt ? { agent, model, prompt, purpose: "summary" } : undefined), active);
    if (active()) await updateNote(tid, n.id, { summary, summaryTurn: undefined });
  }
  function stop(key: string) {
    if (pendingStops.has(key)) return;
    statuses.set(key, { ...statuses.get(key), stopping: true });
    pendingStops.set(key, edcaApi.studyTurn(key, "DELETE", undefined, AbortSignal.timeout?.(15_000))
      .catch(() => {
        if (pendingStops.has(key))
          statuses.set(key, { ...statuses.get(key), stopping: true, disconnected: true });
        return undefined;
      }));
  }
  async function watch(
    tid: string,
    n: Note,
    body?: { agent: string; model: string; prompt: string },
  ) {
    const key = n.turn!;
    try {
      let result: StudyTurn, failures = 0;
      for (;;) {
        // A lost POST response can still mean the task started. Only reconnect
        // by ID, never resubmit the prompt. The per-fetch timeout is for HTTP.
        const send = body;
        body = undefined;
        const stopping = pendingStops.has(key);
        // The user can click Stop while the new note is being saved, before POST.
        if (stopping && send) {
          result = { state: "cancelled", text: "", error: "已停止回答" };
          break;
        }
        const firstStop = pendingStops.get(key);
        if (stopping) pendingStops.set(key, null);
        try {
          const confirmed = firstStop && await firstStop;
          result = confirmed ?? await edcaApi.studyTurn(key, stopping ? "DELETE" : send ? "POST" : "GET",
            send && { ...send, purpose: "study" }, AbortSignal.timeout?.(15_000));
          if (result.state !== "running") break;
          if (!stopping && pendingStops.has(key)) continue;
          statuses.set(key, { progress: result.progress, stopping });
          failures = 0;
        } catch (e) {
          if (e instanceof EdcaApiError && e.status < 500 && e.status !== 408
              && (send || e.status !== 429)) throw e;
          if (!stopping && pendingStops.has(key)) continue;
          statuses.set(key, { ...statuses.get(key), disconnected: true, stopping });
          failures++;
        }
        await new Promise((r) => setTimeout(r, failures ? Math.min(6000, failures * 1500) : 1200));
        if (!live.current || !find(tid)?.notes.some((x) => x.turn === key)) return;
      }
      if (!live.current) return;
      const t = find(tid);
      if (!t?.notes.some((x) => x.turn === key)) return;
      const done = {
        ...n,
        turn: undefined,
        a: result.text,
        error: result.error || undefined,
        summaryTurn: !pendingStops.has(key) && n.anchor?.text && result.state === "complete" && result.text?.trim()
          && !result.error && localStorage.studySummaries !== "off" ? uid() : undefined,
      };
      await updateNote(tid, n.id, done);
      if (done.summaryTurn) void summarize(tid, done, true).catch(warn);
      if (done.a && done.autoSave) await remember(t, undefined, done);
    } catch (e) {
      if (live.current && find(tid)?.notes.some((x) => x.turn === key))
        await updateNote(tid, n.id, { turn: undefined, error: String(e) });
    } finally {
      if (live.current) pendingStops.delete(key);
      statuses.delete(key);
    }
  }
  useEffect(() => {
    live.current = true;
    let cancelled = false;
    all()
      .then(([threads, books]) => {
        if (cancelled) return;
        threads.sort((a, b) => b.time - a.time);
        if (!threads.length) threads.push(fresh());
        const last = localStorage.studyThread || localStorage.studyLast;
        const current = threads.find((t) => t.id === last)?.id || threads[0].id;
        store.current = { threads, books, current };
        show({ ...store.current });
        setReady(true);
        for (const t of threads)
          for (const n of t.notes) {
            if (n.turn) void watch(t.id, n);
            else if (n.summaryTurn) void summarize(t.id, n, false).catch(warn);
          }
      })
      .catch(warn);
    return () => {
      live.current = false;
      cancelled = true;
    };
  }, []);
  function create() {
    const t = fresh();
    const active = find(store.current.current);
    const empty =
      active && !active.title && !active.books.length && !active.notes.length && !active.libraries?.length;
    return commit({ thread: t, drop: empty ? active.id : undefined }, t.id);
  }
  function select(t: Thread) {
    localStorage.studyThread = t.id;
    store.current.current = t.id;
    show((x) => ({ ...x, current: t.id }));
  }
  function drop(t: Thread) {
    const other = store.current.threads.find((x) => x.id !== t.id) || fresh();
    return commit({ remove: t.books, drop: t.id, thread: other }, other.id);
  }
  async function attach(tid: string, book: Book, autoSave: boolean) {
    const t = find(tid);
    if (!t) throw Error("对话已删除");
    const thread = {
      ...t,
      books: [...t.books, book.id],
      active: book.id,
      time: Date.now(),
      title: t.title || book.name,
    };
    await commit({ book, thread });
    if (autoSave) void remember(thread, book);
  }
  function detach(t: Thread, b: Book) {
    const books = t.books.filter((id) => id !== b.id);
    return commit({
      remove: [b.id],
      thread: { ...t, books, active: books[0] || "" },
    });
  }
  async function ask(
    tid: string,
    agent: string,
    model: string,
    question: Note,
  ) {
    const t = find(tid);
    if (!t || t.notes.some((n) => n.turn)) return;
    const { prompt, contextFiles } = studyRequest(t, question);
    const n = { ...question, contextFiles, started: Date.now(), turn: uid(), agent, model };
    const thread = {
      ...t,
      agent,
      model,
      title: t.title || n.q.slice(0, 40),
      time: Date.now(),
      notes: [...t.notes, n],
    };
    await commit({ thread });
    await watch(t.id, n, { agent, model, prompt });
  }
  const s = visible;
  return {
    ready,
    statuses,
    stop,
    error,
    fail,
    warn,
    threads: s.threads,
    books: s.books,
    thread: s.threads.find((x) => x.id === s.current),
    create,
    select,
    drop,
    changeThread,
    changeReferences,
    updateBook,
    remember,
    attach,
    detach,
    ask,
  };
}
