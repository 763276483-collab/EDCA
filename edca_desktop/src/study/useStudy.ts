import { useEffect, useRef, useState } from "react";
import { edcaApi } from "../api/edcaClient";
import {
  Thread,
  Book,
  Note,
  Change,
  all,
  fresh,
  save,
  archive,
  prompt,
  uid,
} from "./data";

export function useStudy() {
  const store = useRef({
    threads: [] as Thread[],
    books: [] as Book[],
    current: "",
  });
  const live = useRef(true);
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
  function updateBook(id: string, delta: Partial<Book>) {
    const b = store.current.books.find((x) => x.id === id);
    if (b) return commit({ book: { ...b, ...delta } });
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
  async function watch(
    tid: string,
    n: Note,
    body?: { agent: string; model: string; prompt: string },
  ) {
    const key = n.turn!;
    try {
      let result = await edcaApi.studyTurn(key, body ? "POST" : "GET", body);
      while (result.state === "running") {
        await new Promise((r) => setTimeout(r, 1200));
        if (!live.current) return;
        try {
          result = await edcaApi.studyTurn(key, "GET");
        } catch {
          await new Promise((r) => setTimeout(r, 1500));
          result = await edcaApi.studyTurn(key, "GET");
        }
      }
      if (!live.current) return;
      const t = find(tid);
      if (!t?.notes.some((x) => x.turn === key)) return;
      const done = {
        ...n,
        turn: undefined,
        a: result.text,
        error: result.error || undefined,
      };
      await updateNote(tid, n.id, done);
      if (done.a && done.autoSave) await remember(t, undefined, done);
    } catch (e) {
      if (live.current && find(tid)?.notes.some((x) => x.turn === key))
        await updateNote(tid, n.id, { turn: undefined, error: String(e) });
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
          for (const n of t.notes) if (n.turn) void watch(t.id, n);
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
      active && !active.title && !active.books.length && !active.notes.length;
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
    const n = { ...question, started: Date.now(), turn: uid(), agent, model };
    const thread = {
      ...t,
      agent,
      model,
      title: t.title || n.q.slice(0, 40),
      time: Date.now(),
      notes: [...t.notes, n],
    };
    await commit({ thread });
    await watch(t.id, n, { agent, model, prompt: prompt(t, n) });
  }
  const s = visible;
  return {
    ready,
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
    updateBook,
    remember,
    attach,
    detach,
    ask,
  };
}
