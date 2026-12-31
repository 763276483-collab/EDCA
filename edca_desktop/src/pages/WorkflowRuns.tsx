import React, { useEffect, useState } from "react";
import {
  Check,
  CheckCircle2,
  ChevronRight,
  CircleDashed,
  Copy,
  Database,
  Square,
  Trash2,
} from "lucide-react";
import { edcaApi } from "../api/edcaClient";
import { dateLabel, errText, types, type Kind } from "./workflowSpec";

const statusName = {
  running: "运行中",
  waiting: "等你确认",
  cancelled: "已停止",
  failed: "未完成",
  interrupted: "已中断",
  complete: "已完成",
};
type Status = keyof typeof statusName;
type Summary = {
  id: string;
  version: number;
  source: string;
  started: string;
  status: Status;
  error: string;
};
type Run = Summary & {
  trace: { title: string; kind: Kind; status: Status; output?: string; note?: string; step: number }[];
  result: string;
};
export type MemoryProps = {
  spaces: { space_id: string; name: string }[];
  localHost: boolean;
  onMemory: () => void;
};
type Props = MemoryProps & { flowId: string; name: string; recent: string; refresh: () => void };

export default function WorkflowRuns({ flowId, name, recent, spaces, localHost, onMemory, refresh }: Props) {
  const base = "/" + flowId + "/runs";
  const [list, setList] = useState<Summary[]>([]);
  const [selected, select] = useState(recent);
  const [run, setRun] = useState<Run>();
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [revision, update] = useState(0);
  const [pending, setPending] = useState("");
  const [memo, setMemo] = useState<string>();
  const [space, setSpace] = useState(spaces[0]?.space_id || "personal");
  const [loaded, setLoaded] = useState(false);
  const api = edcaApi.workflow;
  const live = run?.status === "waiting" || run?.status === "running";
  useEffect(() => {
    let done = false;
    let timer = 0;
    let last = "";
    async function load() {
      let delay = 6500;
      try {
        const { runs } = await api<{ runs: Summary[] }>("GET", base);
        if (done) return;
        setList(runs);
        const item = runs.find((r) => r.id === selected) || runs[0];
        if (item && (item.id + item.status !== last || item.status === "running")) {
          const next = (await api<{ run: Run }>("GET", base + "/" + item.id)).run;
          if (done) return;
          setRun(next);
          setList(runs.map((r) => (r.id === next.id ? { ...r, status: next.status, error: next.error } : r)));
          last = next.id + next.status;
          if (next.status !== "running") refresh();
        }
        if (!item) setRun(undefined);
        if (runs.some((r) => r.status === "running" || r.status === "waiting")) delay = 1100;
        setLoaded(true);
      } catch (e) {
        if (!done) setError(errText(e));
      }
      if (!done) timer = window.setTimeout(load, delay);
    }
    void load();
    return () => {
      done = true;
      window.clearTimeout(timer);
    };
  }, [base, selected, revision]);
  useEffect(() => {
    if (run?.status === "waiting") setPending(run.trace[run.trace.length - 1]?.output || "");
  }, [run?.id, run?.status, run?.trace.length]);
  useEffect(() => {
    setMemo(undefined);
    setMessage("");
  }, [run?.id]);

  async function action(fn: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await fn();
      update((r) => r + 1);
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }
  const path = base + "/" + run?.id;
  return (
    <div className="wf-history">
      <aside>
        <strong>运行记录</strong>
        <small>本机保留最近 50 次</small>
        {loaded && !list.length && <p>还没有运行记录。</p>}
        {list.map((r) => (
          <button
            key={r.id}
            className={r.id === run?.id ? "chosen" : ""}
            onClick={() => {
              select(r.id);
              setError("");
            }}
          >
            <div>
              <span className={"wf-state " + r.status}>{statusName[r.status]}</span>
              <small>v{r.version}</small>
            </div>
            <small>
              {dateLabel(r.started)} · {r.source === "daily" ? "每日定时" : "手动"}
            </small>
          </button>
        ))}
      </aside>
      <section className="wf-report">
        {error && (
          <p role="alert" className="wf-danger">
            {error}
          </p>
        )}
        {!run && (
          <div className="wf-empty">
            <CircleDashed size={30} />
            <p>{loaded ? "运行后可在这里核对每一步的输出。" : "读取记录中…"}</p>
          </div>
        )}
        {run && (
          <>
            <div className="wf-row">
              <h3>
                <span className={"wf-state " + run.status}>{statusName[run.status]}</span>　
                {dateLabel(run.started)} · v{run.version}
              </h3>
              {live ? (
                <button
                  disabled={busy}
                  className="wf-danger"
                  onClick={() =>
                    action(async () => {
                      await api("POST", path + "/stop", {});
                    })
                  }
                >
                  <Square size={14} />
                  停止
                </button>
              ) : (
                <button
                  title="删除这条运行记录"
                  disabled={busy}
                  onClick={() => {
                    if (confirm("确定删除本次运行的记录和输出？"))
                      void action(async () => {
                        await api("DELETE", path);
                        setRun(undefined);
                        select("");
                      });
                  }}
                >
                  <Trash2 size={15} />
                </button>
              )}
            </div>
            {run.error && <p className="wf-danger">{run.error}</p>}
            {run.status === "waiting" && (
              <div className="wf-callout">
                <h3>确认后继续</h3>
                <p>{run.trace[run.trace.length - 1]?.note}</p>
                <textarea
                  rows={6}
                  aria-label="确认内容"
                  value={pending}
                  maxLength={16000}
                  onChange={(e) => setPending(e.target.value)}
                />
                <button
                  disabled={busy}
                  className="wf-primary"
                  onClick={() =>
                    action(async () => {
                      await api("POST", path + "/approve", { index: run.trace.length, value: pending });
                    })
                  }
                >
                  <Check size={15} />
                  确认并继续
                </button>
              </div>
            )}
            {run.status === "complete" && (
              <div className="wf-callout">
                <div className="wf-row">
                  <h3>最终结果</h3>
                  <div className="wf-tools">
                    <button
                      disabled={busy || !run.result}
                      onClick={() =>
                        action(async () => {
                          await navigator.clipboard.writeText(run.result);
                          setMessage("已复制结果");
                        })
                      }
                    >
                      <Copy size={14} />
                      复制
                    </button>
                    {localHost && (
                      <button disabled={busy || !run.result} onClick={() => setMemo(run.result)}>
                        <Database size={14} />
                        存入记忆
                      </button>
                    )}
                  </div>
                </div>
                <pre>{run.result || "（空结果）"}</pre>
                {memo !== undefined && (
                  <div className="wf-stack">
                    <label>
                      核对后写入记忆
                      <select value={space} onChange={(e) => setSpace(e.target.value)}>
                        {spaces.map((s) => (
                          <option key={s.space_id} value={s.space_id}>
                            {s.name}
                          </option>
                        ))}
                      </select>
                    </label>
                    <textarea
                      rows={5}
                      aria-label="记忆正文"
                      value={memo}
                      onChange={(e) => setMemo(e.target.value)}
                    />
                    <div className="wf-tools">
                      <button onClick={() => setMemo(undefined)}>取消</button>
                      <button
                        className="wf-primary"
                        disabled={busy || !memo.trim() || !spaces.some((s) => s.space_id === space)}
                        onClick={() =>
                          action(async () => {
                            await edcaApi.addMemory(space, memo.trim(), "fact", ["工作流", name], {
                              category: "项目进展",
                            });
                            setMemo(undefined);
                            onMemory();
                            setMessage("已保存至记忆库");
                          })
                        }
                      >
                        确认写入
                      </button>
                    </div>
                  </div>
                )}
                {message && <p role="status">{message}</p>}
              </div>
            )}
            <h3>执行过程 · {run.trace.length} 步</h3>
            {run.trace.map((s, i) => (
              <details className="wf-trace" key={run.id + "-" + i}>
                <summary>
                  {s.status === "complete" ? <CheckCircle2 size={16} /> : <CircleDashed size={16} />}
                  {s.step}. {s.title}
                  <small>
                    {types[s.kind].label} · {statusName[s.status]}
                  </small>
                  <ChevronRight size={14} />
                </summary>
                {s.note && <p>{s.note}</p>}
                <pre>{s.output ?? "暂无输出"}</pre>
              </details>
            ))}
          </>
        )}
      </section>
    </div>
  );
}
