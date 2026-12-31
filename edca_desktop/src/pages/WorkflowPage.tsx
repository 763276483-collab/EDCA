import React, { useEffect, useRef, useState } from "react";
import {
  Bolt,
  Clock3,
  Copy,
  Download,
  History,
  Library,
  MessagesSquare,
  Play,
  Plus,
  RefreshCw,
  Save,
  Search,
  Sparkles,
  Trash2,
  Upload,
  Workflow,
  X,
} from "lucide-react";
import { edcaApi } from "../api/edcaClient";
import {
  agentPrompt,
  cloneDoc,
  dateLabel,
  errText,
  node,
  templates,
  uid,
  type Agent,
  type Doc,
  type Saved,
} from "./workflowSpec";
import { layout, wires } from "./workflowGraph";
import WorkflowEditor, { AgentPicker } from "./WorkflowEditor";
import WorkflowRuns, { type MemoryProps } from "./WorkflowRuns";
import "../styles/workflows.css";
import "../styles/workflowCanvas.css";

type Props = MemoryProps & { dirty: React.MutableRefObject<boolean>; disabled: boolean };
type Library = { flows: Saved[]; active: string[]; blocked?: string };
type Panel = "run" | "generate" | "versions" | "patterns" | "";
type Pattern = { agents: string[]; count: number };
const api = edcaApi.workflow;

function Modal({ title, close, children }: { title: string; close: () => void; children: React.ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog
      className="wf-modal"
      ref={ref}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
    >
      <div className="wf-row">
        <h3>{title}</h3>
        <button aria-label="关闭" onClick={close}>
          <X size={16} />
        </button>
      </div>
      {children}
    </dialog>
  );
}

export default function WorkflowPage({ dirty, disabled, ...memory }: Props) {
  const [flows, setFlows] = useState<Saved[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agent, setAgent] = useState("");
  const [plannerModel, setPlannerModel] = useState("");
  const [doc, setDoc] = useState<Doc>(() => cloneDoc(templates[0]));
  const [modified, mark] = useState(false);
  const [active, setActive] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [blocked, setBlocked] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [panel, setPanel] = useState<Panel>("");
  const [history, setHistory] = useState(false);
  const [recent, setRecent] = useState("");
  const [versions, setVersions] = useState<Doc[]>([]);
  const [input, setInput] = useState("");
  const [prompt, setPrompt] = useState("");
  const [groups, setGroups] = useState<{ id: string; name: string }[]>([]);
  const [patterns, setPatterns] = useState<Pattern[]>();
  const [editor, bump] = useState(0);
  const file = useRef<HTMLInputElement>(null);
  const generating = useRef("");
  const base = doc.id ? "/" + doc.id : "";
  const remote = Array.from(
    new Set(
      doc.steps
        .filter((s) => s.kind === "ai")
        .map(
          (s) =>
            (agents.find((a) => a.agent_type === s.agent)?.display_name || s.agent) +
            (s.model ? " / " + s.model : ""),
        ),
    ),
  );
  const running = active.includes(doc.id || "");
  function edit(next: Doc) {
    setDoc(next);
    mark(true);
    dirty.current = true;
    setNotice("");
    setError("");
  }
  function discard() {
    return !dirty.current || confirm("切换后会丢失未保存的修改，确定继续？");
  }
  function open(next: Doc, draft = false, showRuns = false) {
    setDoc(next);
    mark(draft);
    dirty.current = draft;
    setPanel("");
    setNotice("");
    setError("");
    setHistory(showRuns);
    setRecent("");
    bump((x) => x + 1);
  }
  function stopGenerating() {
    const id = generating.current;
    generating.current = "";
    if (id) void edcaApi.studyTurn(id, "DELETE").catch(() => {});
  }
  function close() {
    if (busy && !generating.current) return;
    stopGenerating();
    setPanel("");
    setError("");
  }
  async function perform(fn: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await fn();
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }
  async function refresh(reset = false) {
    const result = await api<Library>("GET");
    setFlows(result.flows);
    setBlocked(result.blocked || "");
    setActive(result.active);
    if (reset) {
      const live = result.flows.find((d) => result.active.includes(d.id));
      open(live || result.flows[0] || cloneDoc(templates[0]), false, !!live);
    }
  }
  function refreshActive() {
    void api<{ active: string[]; blocked: string }>("GET", "/active")
      .then((r) => {
        setActive(r.active);
        if (r.blocked) stopGenerating();
        setBlocked(r.blocked);
      })
      .catch(() => {});
  }
  useEffect(() => {
    let alive = true;
    if (!disabled) {
      setLoading(true);
      void refresh(!modified)
        .catch((e) => {
          if (alive) setError(errText(e));
        })
        .finally(() => {
          if (alive) setLoading(false);
        });
      dirty.current = modified;
      void edcaApi
        .studyAgents()
        .then((r) => {
          if (alive) {
            setAgents(r.agents);
            setAgent(r.agents[0]?.agent_type || "");
          }
        })
        .catch(() => {});
    }
    const t = window.setInterval(() => {
      if (!disabled && !document.hidden) refreshActive();
    }, 5000);
    const before = (event: BeforeUnloadEvent) => {
      if (dirty.current) {
        event.preventDefault();
        event.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", before);
    return () => {
      alive = false;
      window.clearInterval(t);
      stopGenerating();
      window.removeEventListener("beforeunload", before);
      dirty.current = false;
    };
  }, [disabled]);
  useEffect(() => {
    if (!notice) return;
    const t = window.setTimeout(() => setNotice(""), 4500);
    return () => window.clearTimeout(t);
  }, [notice]);

  async function save(): Promise<Saved> {
    const { flow } = await api<{ flow: Saved }>(doc.id ? "PATCH" : "POST", base, doc);
    setFlows((items) => [flow, ...items.filter((d) => d.id !== flow.id)]);
    setDoc(flow);
    mark(false);
    dirty.current = false;
    if (doc.daily) bump((n) => n + 1);
    setNotice(doc.daily ? "已保存，原定时已暂停" : "已保存到本机 · v" + flow.version);
    return flow;
  }
  function run() {
    void perform(async () => {
      const flow = modified || !doc.id ? await save() : doc;
      const result = await api<{ id: string }>("POST", "/" + flow.id + "/runs", {
        version: flow.version,
        input,
        confirmed: true,
      });
      setActive((list) => Array.from(new Set([...list, flow.id!])));
      setPanel("");
      setRecent(result.id);
      setHistory(true);
    });
  }
  function schedule(daily: string) {
    const ai = remote.length ? "\n每次会将步骤内容提交给 " + remote.join("、") + "，可能消耗额度。" : "";
    if (daily && !confirm("每天 " + daily + " 在本机使用默认输入运行「" + doc.name + "」？" + ai)) return;
    void perform(async () => {
      const { flow } = await api<{ flow: Saved }>("POST", base + "/schedule", {
        daily,
        version: doc.version,
        confirmed: true,
      });
      setDoc((current) => ({ ...current, daily: flow.daily }));
      setFlows((list) => list.map((f) => (f.id === flow.id ? flow : f)));
      setNotice(daily ? "已开启每日运行" : "已停用定时");
    });
  }
  function exportFile() {
    const payload = { format: "edca.workflow.v2", ...cloneDoc(doc) };
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" }));
    a.download = (doc.name || "工作流").replace(/[^a-z0-9_\-\u4e00-\u9fff]/gi, "_") + ".json";
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(a.href), 15000);
  }
  function usePattern(p: Pattern) {
    const steps = p.agents.map((a, i) =>
      node("ai", {
        agent: a,
        title: i === 0 ? "起草方案" : i === p.agents.length - 1 ? "核对与定稿" : "复核与改进",
        text:
          i === 0
            ? "根据以下要求起草方案。\n{{prev}}"
            : "根据原始需求核对上一步的方案，修正问题，输出完整修订稿。\n需求：{{input}}\n方案：{{prev}}",
      }),
    );
    open(
      {
        name: "群聊协作流程",
        description: "沿用群聊中 AI 的回复顺序，使用可编辑的通用任务指令。",
        input: "",
        steps,
      },
      true,
    );
    setNotice("已复用 AI 顺序。请为每步调整任务指令。");
  }
  function importFile(f: File) {
    if (!discard()) return;
    void perform(async () => {
      if (f.size > 524288) throw Error("请选择 512 KB 以内的工作流文件。");
      let data;
      try {
        data = JSON.parse(await f.text());
      } catch {
        throw Error("无法读取 JSON 文件。");
      }
      if (!["edca.workflow.v1", "edca.workflow.v2"].includes(data?.format))
        throw Error("请使用 EDCA 导出的工作流文件。");
      const { flow } = await api<{ flow: Doc }>("POST", "/preview", data);
      open(flow, true);
      setNotice("已作为草稿导入。请检查步骤和默认输入。");
    });
  }
  function generate() {
    void perform(async () => {
      const key = uid();
      generating.current = key;
      try {
        const available = agents.map((a) => a.agent_type);
        let turn = await edcaApi.studyTurn(key, "POST", {
          purpose: "workflow",
          agent,
          model: plannerModel,
          prompt: agentPrompt(prompt, available),
        });
        while (turn.state === "running") {
          await new Promise((resolve) => setTimeout(resolve, 800));
          if (generating.current !== key) return;
          turn = await edcaApi.studyTurn(key, "GET");
        }
        if (generating.current !== key) return;
        if (turn.state !== "complete") throw Error(turn.error || "AI 未能生成草稿。");
        let data: Doc;
        try {
          data = JSON.parse(turn.text.slice(turn.text.indexOf("{"), turn.text.lastIndexOf("}") + 1));
          data.steps = data.steps.map((s) => {
            if (s.kind !== "ai") return s;
            const executor = s.agent && available.includes(s.agent) ? s.agent : agent;
            return { ...s, agent: executor, model: executor === agent ? plannerModel : "" };
          });
          delete data.positions;
          if (data.edges?.length) {
            const ids = data.steps.map((s) => s.id);
            if (!data.edges.some((e) => e.from === "$in")) {
              for (const id of ids)
                if (!data.edges.some((e) => e.to === id)) data.edges.push({ from: "$in", to: id });
            }
            for (const id of ids)
              if (!data.edges.some((e) => e.from === id)) data.edges.push({ from: id, to: "$out" });
          } else data.edges = wires({ ...data, edges: undefined });
          data.input = "";
        } catch {
          throw Error("AI 返回的步骤格式不完整，请调整描述重试。");
        }
        const { flow } = await api<{ flow: Doc }>("POST", "/preview", data);
        if (generating.current !== key) return;
        open({ ...flow, positions: layout(flow) }, true);
        setPrompt("");
        setNotice("初稿已放到画布，点击卡片即可微调。");
      } catch (e) {
        if (generating.current === key) throw e;
      } finally {
        if (generating.current === key) generating.current = "";
      }
    });
  }
  const filtered = flows.filter((d) =>
    (d.name + " " + d.description).toLowerCase().includes(filter.toLowerCase()),
  );
  if (disabled || blocked)
    return (
      <div className="wf wf-empty">
        <Workflow size={32} />
        <p>{blocked || "请退出私密或演示模式并恢复记录后使用工作流。"}</p>
      </div>
    );
  if (loading) return <div className="wf wf-empty">读取工作流…</div>;
  return (
    <div className="wf">
      <aside className="wf-library">
        <div className="wf-row">
          <h2>
            <Workflow size={21} />
            工作流
          </h2>
          <button
            title="刷新工作流"
            disabled={busy}
            onClick={() => {
              if (discard()) void perform(() => refresh(true));
            }}
          >
            <RefreshCw size={14} />
          </button>
        </div>
        <div className="wf-tools">
          <button
            className="wf-primary"
            disabled={busy}
            onClick={() => {
              if (discard())
                open({ name: "新工作流", description: "", input: "", steps: [node("text")] }, true);
            }}
          >
            <Plus size={15} />
            新建
          </button>
          <button
            className="wf-generate"
            disabled={busy}
            onClick={() => {
              if (discard()) {
                setError("");
                setPanel("generate");
              }
            }}
          >
            <Sparkles size={14} />
            AI 生成
          </button>
        </div>
        <div className="wf-search">
          <Search size={14} />
          <input
            aria-label="搜索工作流"
            placeholder="搜索我的工作流"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </div>
        <div className="wf-shelf">
          <h4>
            <Library size={14} />
            我的工作流 <span>{flows.length}</span>
          </h4>
          {!filtered.length && <p>{flows.length ? "没有匹配项" : "从下方模板开始，保存后会出现在这里。"}</p>}
          {filtered.map((f) => (
            <button
              className={f.id === doc.id ? "chosen" : ""}
              key={f.id}
              disabled={busy}
              onClick={() => {
                if (discard()) open(f, false, active.includes(f.id));
              }}
            >
              <span>{f.name}</span>
              {active.includes(f.id) ? (
                <i>运行中</i>
              ) : f.daily ? (
                <small>
                  <Clock3 size={11} />
                  {f.daily}
                </small>
              ) : (
                <small>v{f.version}</small>
              )}
            </button>
          ))}
          <h4>
            <Bolt size={14} />
            从模板开始
          </h4>
          {templates.map((t) => (
            <button
              key={t.name}
              className={!doc.id && !modified && doc.name === t.name ? "chosen" : ""}
              title={t.description}
              disabled={busy}
              onClick={() => {
                if (discard()) open(cloneDoc(t));
              }}
            >
              <span>{t.name}</span>
              <small>{t.steps.some((s) => s.kind === "ai") ? "AI" : "本地"}</small>
            </button>
          ))}
        </div>
        <input
          type="file"
          hidden
          accept=".json,application/json"
          ref={file}
          onChange={(e) => {
            const f = e.target.files?.[0];
            e.target.value = "";
            if (f) importFile(f);
          }}
        />
        <button
          disabled={busy}
          onClick={() => {
            if (discard())
              void perform(async () => {
                setPatterns(undefined);
                setGroups(
                  (await api<{ groups: { id: string; name: string }[] }>("POST", "/patterns", {})).groups,
                );
                setPanel("patterns");
              });
          }}
        >
          <MessagesSquare size={14} />
          复用群聊分工
        </button>
        <button disabled={busy} onClick={() => file.current?.click()}>
          <Upload size={14} />
          导入工作流
        </button>
      </aside>
      <main className="wf-main">
        <div className="wf-head">
          <div className="wf-row">
            <div className="wf-title">
              <h2>{doc.name || "未命名工作流"}</h2>
              <small>{modified ? "未保存" : doc.id ? "v" + doc.version : "模板预览"}</small>
            </div>
            <div className="wf-tools">
              <button
                disabled={busy || (!modified && !!doc.id) || running}
                onClick={() =>
                  perform(async () => {
                    await save();
                  })
                }
              >
                <Save size={15} />
                保存
              </button>
              <button
                className="wf-primary"
                disabled={busy}
                onClick={() => {
                  if (running) {
                    setRecent("");
                    setHistory(true);
                  } else {
                    setInput(doc.input);
                    setError("");
                    setPanel("run");
                  }
                }}
              >
                <Play size={14} />
                {running ? "查看进度" : "运行"}
              </button>
            </div>
          </div>
          <div className="wf-row">
            <div className="wf-tabs">
              <button className={!history ? "current" : ""} onClick={() => setHistory(false)}>
                <Workflow size={15} />
                编辑流程
              </button>
              <button
                disabled={!doc.id}
                className={history ? "current" : ""}
                onClick={() => {
                  setRecent("");
                  setHistory(true);
                }}
              >
                <History size={15} />
                运行记录{running ? " ●" : ""}
              </button>
            </div>
            <div className="wf-tools">
              <button
                title="创建副本"
                disabled={busy}
                onClick={() => {
                  if (discard()) open({ ...cloneDoc(doc), name: doc.name.slice(0, 55) + " · 副本" }, true);
                }}
              >
                <Copy size={14} />
              </button>
              <button title="导出 JSON（含默认输入，不含记录与定时）" disabled={busy} onClick={exportFile}>
                <Download size={15} />
              </button>
              {doc.id && (
                <button
                  title="删除工作流"
                  disabled={busy || running}
                  onClick={() => {
                    if (confirm("确定删除「" + doc.name + "」及其版本、定时和运行记录？"))
                      void perform(async () => {
                        await api("DELETE", base, { version: doc.version });
                        await refresh(true);
                      });
                  }}
                >
                  <Trash2 size={14} />
                </button>
              )}
            </div>
          </div>
        </div>
        {!panel && (error || notice) && (
          <div role={error ? "alert" : "status"} className={"wf-banner " + (error ? "wf-danger" : "")}>
            {error || notice}
            <button
              aria-label="关闭提示"
              onClick={() => {
                setError("");
                setNotice("");
              }}
            >
              <X size={14} />
            </button>
          </div>
        )}
        {history && doc.id ? (
          <WorkflowRuns
            key={doc.id + recent}
            flowId={doc.id}
            name={doc.name}
            recent={recent}
            {...memory}
            refresh={refreshActive}
          />
        ) : (
          <WorkflowEditor
            key={editor}
            doc={doc}
            agents={agents}
            edit={edit}
            modified={modified}
            busy={busy}
            schedule={schedule}
            versions={() =>
              perform(async () => {
                setVersions((await api<{ versions: Doc[] }>("GET", base + "/versions")).versions);
                setPanel("versions");
              })
            }
          />
        )}
      </main>
      {panel && (
        <Modal
          title={
            panel === "patterns"
              ? "复用群聊分工"
              : panel === "generate"
                ? "让 AI 设计工作流"
                : panel === "versions"
                  ? "版本历史"
                  : "运行「" + doc.name + "」"
          }
          close={close}
        >
          {error && (
            <p role="alert" className="wf-danger">
              {error}
            </p>
          )}
          {panel === "patterns" && (
            <div className="wf-stack">
              <p>
                选择群聊后，在本机统计最近 500 条 AI
                回复中的协作顺序。不读取消息正文，不继承群聊权限或会话。草稿中的任务指令可以自行修改。
              </p>
              <select
                aria-label="选择群聊"
                defaultValue=""
                disabled={!groups.length || busy}
                onChange={(e) => {
                  const group = e.target.value;
                  setPatterns(undefined);
                  if (group)
                    void perform(async () =>
                      setPatterns(
                        (await api<{ patterns: Pattern[] }>("POST", "/patterns", { group })).patterns,
                      ),
                    );
                }}
              >
                <option value="">{groups.length ? "选择群聊" : "没有可用的群聊"}</option>
                {groups.map((g) => (
                  <option key={g.id} value={g.id}>
                    {g.name}
                  </option>
                ))}
              </select>
              {patterns?.length === 0 && <small>未找到同一轮内连续 2 至 8 次的 AI 回复。</small>}
              {patterns?.map((p) => (
                <button className="wf-pattern" key={p.agents.join("-")} onClick={() => usePattern(p)}>
                  {p.agents.map((a) => agents.find((x) => x.agent_type === a)?.display_name || a).join(" → ")}{" "}
                  · {p.count} 次
                </button>
              ))}
            </div>
          )}
          {panel === "run" && (
            <div className="wf-stack">
              <label>
                本次输入
                <textarea
                  rows={7}
                  maxLength={12000}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder="仅用于本次运行，不修改默认输入"
                />
              </label>
              <small>
                {doc.steps.length} 个步骤 · 运行记录和各步输出保存在本机。
                {modified && doc.daily ? "保存后会暂停原定时。" : ""}
              </small>
              {remote.length > 0 && (
                <p className="wf-warn">
                  将通过 {remote.join("、")}{" "}
                  处理输入和步骤内容，可能消耗服务额度。请检查材料和提示词，避免提交隐私信息。
                </p>
              )}
              <button disabled={busy} className="wf-primary" onClick={run}>
                <Play size={15} />
                {modified || !doc.id ? "保存并运行" : "确认运行"}
              </button>
            </div>
          )}
          {panel === "versions" && (
            <div className="wf-stack">
              <small>保留最近 30 个版本。选择旧版会加载为草稿，保存后生成新版本。</small>
              {versions.map((v) => (
                <button
                  key={v.version}
                  disabled={doc.version === v.version}
                  onClick={() => {
                    if (discard())
                      open({ ...cloneDoc(v), id: doc.id, version: doc.version, daily: doc.daily }, true);
                  }}
                >
                  v{v.version} · {v.name} · {v.steps.length} 步 <small>{dateLabel(v.updated)}</small>
                </button>
              ))}
            </div>
          )}
          {panel === "generate" && (
            <div className="wf-stack">
              <fieldset className="wc-planner" disabled={busy}>
                <AgentPicker
                  planner
                  step={{ kind: "ai", id: "planner", agent, model: plannerModel, title: "规划" }}
                  agents={agents}
                  patch={(p) => {
                    if (p.agent !== undefined) setAgent(p.agent);
                    if (p.model !== undefined) setPlannerModel(p.model);
                  }}
                />
              </fieldset>
              <label>
                你想做什么？可以指定分支、汇总方式和执行者。
                <textarea
                  rows={5}
                  maxLength={3000}
                  disabled={busy}
                  placeholder="例如把需求分给产品、开发、测试三个方向分别分析，汇总成方案后交给我确认。"
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                />
              </label>
              <div className="wc-samples">
                {[
                  [
                    "一分三再汇总",
                    "读取一份产品需求，分成用户体验、技术可行性、测试风险三个独立的 AI 分支，再把结论汇总为可行方案，最后由我确认。",
                  ],
                  ["学习复盘", "把我的笔记去重，分别整理核心概念和自测题，两路合并成复习卡。"],
                  ["内容创作", "先为主题生成提纲，我确认后分两路写短文和标题，合成一篇草稿。"],
                ].map(([label, value]) => (
                  <button key={label} disabled={busy} onClick={() => setPrompt(value)}>
                    {label}
                  </button>
                ))}
              </div>
              <small>
                只发送上方需求和可用 AI 类型，可能消耗额度。初稿会自动排版，供你调节点和连线，不会自动运行。
              </small>
              {busy ? (
                <button onClick={close}>生成中，点击停止</button>
              ) : (
                <button className="wf-primary" disabled={!agent || !prompt.trim()} onClick={generate}>
                  <Sparkles size={15} />
                  生成草稿
                </button>
              )}
            </div>
          )}
        </Modal>
      )}
    </div>
  );
}
