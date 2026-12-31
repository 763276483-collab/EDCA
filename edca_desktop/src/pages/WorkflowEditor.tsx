import React, { useEffect, useState, useRef } from "react";
import {
  ArrowDown,
  ArrowUp,
  Undo2,
  Redo2,
  ListOrdered,
  LayoutGrid,
  X,
  Copy,
  Cable,
  Clock3,
  GripVertical,
  History,
  Plus,
  Settings2,
  Trash2,
} from "lucide-react";
import { edcaApi, type GroupModelOption } from "../api/edcaClient";
import { IN, OUT, wires, positions, layout, reorder, place, removeNode, keyOf } from "./workflowGraph";
import WorkflowCanvas, { type AddRequest } from "./WorkflowCanvas";
import { node, types, type Agent, type Kind, type Doc, type Node } from "./workflowSpec";

export function AgentPicker({
  step,
  agents,
  patch,
  planner = false,
}: {
  step: Node;
  planner?: boolean;
  agents: Agent[];
  patch: (data: Partial<Node>) => void;
}) {
  const [models, setModels] = useState<GroupModelOption[]>([]);
  useEffect(() => {
    let active = true;
    setModels([]);
    if (step.agent)
      void edcaApi
        .studyModels(step.agent)
        .then((res) => {
          if (active) setModels(res.models || []);
        })
        .catch(() => {});
    return () => {
      active = false;
    };
  }, [step.agent]);
  return (
    <>
      <label>
        {planner ? "选择设计流程的 AI" : "执行 AI"}
        <select value={step.agent} onChange={(e) => patch({ agent: e.target.value, model: "" })}>
          {!agents.some((a) => a.agent_type === step.agent) && (
            <option value={step.agent}>{step.agent}（未检测到）</option>
          )}
          {agents.map((a) => (
            <option key={a.agent_type} value={a.agent_type}>
              {a.display_name}
            </option>
          ))}
        </select>
      </label>
      <label>
        {planner ? "生成模型" : "模型"}
        <input
          list={planner ? "wf-planner-models" : "wf-models"}
          autoComplete="off"
          value={step.model || ""}
          placeholder="跟随默认模型"
          maxLength={160}
          onChange={(e) => patch({ model: e.target.value })}
        />
        <datalist id={planner ? "wf-planner-models" : "wf-models"}>
          {models.map((m) => (
            <option key={m.id} value={m.id}>
              {m.label}
            </option>
          ))}
        </datalist>
      </label>
    </>
  );
}

type Props = {
  doc: Doc;
  edit: (doc: Doc) => void;
  agents: Agent[];
  modified: boolean;
  versions: () => void;
  schedule: (daily: string) => void;
  busy: boolean;
};
export default function WorkflowEditor({
  doc,
  edit: commit,
  agents,
  modified,
  versions,
  schedule,
  busy,
}: Props) {
  const [focus, setFocus] = useState("");
  const [panel, setPanel] = useState<"add" | "sort" | "inspect" | "">("");
  const [request, remember] = useState<AddRequest>({});
  const [daily, setDaily] = useState(doc.daily || "09:00");
  const [fitKey, fit] = useState(0);
  const [past, setPast] = useState<Doc[]>([]);
  const [future, setFuture] = useState<Doc[]>([]);
  const [floating, setFloating] = useState<{ x: number; y: number; title: string }>();
  const [hoverSort, setHoverSort] = useState("");
  const locator = useRef<(x: number, y: number) => AddRequest | undefined>(() => undefined);
  const steps = doc.steps,
    edges = wires(doc);
  const index = steps.findIndex((s) => s.id === focus),
    step = steps[index];
  function select(id: string) {
    setFocus(id);
    setPanel(id ? "inspect" : "");
  }
  function edit(next: Doc) {
    if (busy || next === doc) return;
    setPast((prev) => [...prev.slice(-49), doc]);
    setFuture([]);
    commit(next);
  }
  function undo(redo = false) {
    const list = redo ? future : past;
    if (!list.length || busy) return;
    const next = list[list.length - 1];
    if (redo) {
      setFuture(list.slice(0, -1));
      setPast([...past, doc]);
    } else {
      setPast(list.slice(0, -1));
      setFuture([...future, doc]);
    }
    commit({ ...next, id: doc.id, version: doc.version, daily: doc.daily, updated: doc.updated });
    if (focus && !next.steps.some((s) => s.id === focus)) select("");
    fit((n) => n + 1);
  }
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (
        document.querySelector("dialog[open]") ||
        (e.target as HTMLElement)?.closest("input,textarea,select")
      )
        return;
      if ((e.ctrlKey || e.metaKey) && ["z", "y"].includes(e.key.toLowerCase())) {
        e.preventDefault();
        undo(e.shiftKey || e.key.toLowerCase() === "y");
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  });
  function patch(data: Partial<Node>) {
    edit({ ...doc, steps: steps.map((s) => (s === step ? { ...s, ...data } : s)) });
  }
  function move(from: number, to: number) {
    const next = reorder(doc, from, to);
    if (next === doc) return;
    edit(next);
    setFocus(steps[from].id);
  }
  function remove() {
    if (!step || steps.length <= 1) return;
    edit(removeNode(doc, step.id));
    select("");
  }
  function beginAdd(req: AddRequest) {
    remember(req);
    setPanel("add");
  }
  function insert(kind: Kind, req: AddRequest, copy?: Node) {
    if (steps.length >= 24) return;
    const s = node(kind, kind === "ai" ? { agent: agents[0]?.agent_type || "codex" } : {});
    if (copy) Object.assign(s, copy, { id: s.id, title: copy.title.slice(0, 54) + " 副本" });
    const next = place(doc, s, req.at, req.source, req.split);
    edit(next);
    select(s.id);
    fit((n) => n + 1);
  }
  function dragItem(ev: React.PointerEvent, title: string, kind?: Kind, from?: number) {
    if (ev.button !== 0) return;
    const origin = { x: ev.clientX, y: ev.clientY };
    ev.preventDefault();
    let moved = false;
    const rowAt = (e: PointerEvent) =>
      document.elementFromPoint(e.clientX, e.clientY)?.closest<HTMLElement>("[data-order]")?.dataset.order;
    function track(e: PointerEvent) {
      if (!moved && Math.hypot(e.clientX - origin.x, e.clientY - origin.y) < 5) return;
      moved = true;
      setFloating({ x: e.clientX + 12, y: e.clientY + 10, title });
      if (from !== undefined) setHoverSort(rowAt(e) || "");
    }
    function end() {
      setFloating(undefined);
      setHoverSort("");
      window.removeEventListener("pointermove", track);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", end);
    }
    function up(e: PointerEvent) {
      end();
      if (kind) {
        const target = moved ? locator.current(e.clientX, e.clientY) : request;
        if (target) insert(kind, target);
      } else if (from !== undefined && moved && rowAt(e)) move(from, Number(rowAt(e)));
    }
    window.addEventListener("pointermove", track);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", end);
  }
  return (
    <div className="wf-editor">
      <section className="wf-paper">
        <div className="wc-bar">
          <button
            className={panel === "add" ? "chosen" : ""}
            disabled={steps.length >= 24}
            onClick={() => (panel === "add" ? select("") : beginAdd({}))}
          >
            <Plus size={15} />
            添加步骤
          </button>
          <button
            title="拖动排序"
            onClick={() => {
              setFocus("");
              setPanel(panel === "sort" ? "" : "sort");
            }}
          >
            <ListOrdered size={15} />
            <span>排序</span>
          </button>
          <button
            title="按连线自动排列"
            onClick={() => {
              edit({ ...doc, positions: layout(doc) });
              fit((n) => n + 1);
            }}
          >
            <LayoutGrid size={15} />
            <span>自动排列</span>
          </button>
          <div className="wc-spacer" />
          <button title="撤销 Ctrl+Z" disabled={!past.length} onClick={() => undo()}>
            <Undo2 size={15} />
          </button>
          <button title="重做 Ctrl+Y" disabled={!future.length} onClick={() => undo(true)}>
            <Redo2 size={15} />
          </button>
          <button title="流程设置" onClick={() => select(panel === "inspect" && !step ? "" : IN)}>
            <Settings2 size={15} />
            <span>流程设置</span>
          </button>
        </div>
        <WorkflowCanvas
          doc={doc}
          agents={agents}
          edit={edit}
          focus={focus}
          select={select}
          add={beginAdd}
          fitKey={fitKey}
          onRemove={remove}
          locator={locator}
        />
      </section>
      {floating && (
        <div className="wc-floating" style={{ left: floating.x, top: floating.y }}>
          {floating.title}
        </div>
      )}
      {panel && (
        <aside className="wf-inspect wf-stack" key={panel + focus}>
          <button className="wc-close" title="收起侧栏" onClick={() => select("")}>
            <X size={14} />
          </button>
          {panel === "sort" ? (
            <>
              <h3>拖动排序</h3>
              <p>拖动行可调整步骤位置和汇总顺序。连线决定依赖关系，条件出口保持原有指向。</p>
              {steps.map((s, i) => (
                <button
                  key={s.id}
                  data-order={i}
                  className={"wc-order " + (hoverSort === String(i) ? "chosen" : "")}
                  onPointerDown={(e) => dragItem(e, s.title, undefined, i)}
                >
                  <GripVertical size={14} />
                  {i + 1} · {s.title}
                </button>
              ))}
            </>
          ) : panel === "add" ? (
            <>
              <h3>{request.split ? "插入步骤" : request.source ? "添加分支" : "添加步骤"}</h3>
              <p>
                点击可{request.split ? "插入选中的连线" : request.source ? "接到选定出口" : "追加到输出前"}
                。也可以拖到画布、节点或连线上。
              </p>
              {(Object.keys(types) as Kind[]).map((kind) => {
                const { label, icon: Icon, help } = types[kind];
                return (
                  <button
                    key={kind}
                    className={"wf-option " + kind}
                    onPointerDown={(e) => dragItem(e, label, kind)}
                    onClick={(e) => {
                      if (e.detail === 0) insert(kind, request);
                    }}
                  >
                    <Icon size={17} />
                    <span>
                      {label}
                      <small>{help}</small>
                    </span>
                  </button>
                );
              })}
            </>
          ) : !step ? (
            <>
              <div className="wf-row">
                <h3>流程设置</h3>
                {doc.id && (
                  <button onClick={versions}>
                    <History size={14} />
                    版本
                  </button>
                )}
              </div>
              <label>
                工作流名称
                <input
                  value={doc.name}
                  maxLength={60}
                  onChange={(e) => edit({ ...doc, name: e.target.value })}
                />
              </label>
              <label>
                用途
                <textarea
                  rows={2}
                  maxLength={300}
                  value={doc.description}
                  placeholder="这个流程解决什么问题？"
                  onChange={(e) => edit({ ...doc, description: e.target.value })}
                />
              </label>
              <label>
                默认输入
                <textarea
                  rows={5}
                  maxLength={12000}
                  value={doc.input}
                  placeholder="也可以在运行时填写"
                  onChange={(e) => edit({ ...doc, input: e.target.value })}
                />
              </label>
              <div className="wf-divider" />
              <h3>
                <Clock3 size={15} />
                每日定时
              </h3>
              <div className="wf-tools">
                <input
                  type="time"
                  aria-label="每天运行时间"
                  value={daily}
                  onChange={(e) => setDaily(e.target.value)}
                />
                <button
                  disabled={!doc.id || modified || !daily || busy || daily === doc.daily}
                  onClick={() => schedule(daily)}
                >
                  {doc.daily ? "更新" : "开启"}
                </button>
                {doc.daily && (
                  <button disabled={busy} onClick={() => schedule("")}>
                    停用
                  </button>
                )}
              </div>
              <small>
                {!doc.id || modified
                  ? "先保存再开启。修改并保存会暂停旧定时。"
                  : "按本机时间使用默认输入，EDCA 后台需保持运行。关机错过不补跑。"}
              </small>
              <small>各步输出保存在本机。含 AI 的步骤会将材料交给对应服务处理。</small>
            </>
          ) : (
            <>
              <div className="wf-row">
                <h3>
                  第 {index + 1} 步 · {types[step.kind].label}
                </h3>
                <div className="wf-tools">
                  <button title="上移" disabled={index === 0} onClick={() => move(index, index - 1)}>
                    <ArrowUp size={14} />
                  </button>
                  <button
                    title="下移"
                    disabled={index === steps.length - 1}
                    onClick={() => move(index, index + 1)}
                  >
                    <ArrowDown size={14} />
                  </button>
                  <button title="移除步骤" disabled={steps.length === 1} onClick={remove}>
                    <Trash2 size={14} />
                  </button>
                </div>
              </div>
              <p>{types[step.kind].help}</p>
              <label>
                步骤名称
                <input value={step.title} maxLength={60} onChange={(e) => patch({ title: e.target.value })} />
              </label>
              {step.kind === "ai" && <AgentPicker step={step} agents={agents} patch={patch} />}
              {step.kind === "condition" || step.kind === "filter" ? (
                <label>
                  包含文字
                  <input
                    value={step.text || ""}
                    maxLength={500}
                    onChange={(e) => patch({ text: e.target.value })}
                  />
                </label>
              ) : (
                step.text !== undefined && (
                  <label>
                    {step.kind === "ai" ? "处理要求" : step.kind === "review" ? "确认提示" : "模板内容"}
                    <textarea
                      rows={7}
                      value={step.text}
                      maxLength={4000}
                      onChange={(e) => patch({ text: e.target.value })}
                    />
                  </label>
                )
              )}
              {step.kind === "condition" && (
                <>
                  <p>「是」和「否」两个出口都可以连接多个步骤。把线从出口拖向目标卡片即可。</p>

                  <label>
                    最多回跳
                    <select value={step.limit} onChange={(e) => patch({ limit: Number(e.target.value) })}>
                      {[1, 2, 3, 4, 5].map((n) => (
                        <option key={n} value={n}>
                          {n} 次
                        </option>
                      ))}
                    </select>
                  </label>
                  <small>达到上限后将停止并保留记录。</small>
                </>
              )}
              {(step.kind === "text" || step.kind === "ai") && (
                <>
                  <div className="wf-tools">
                    {[
                      ["prev", "上一步"],
                      ["input", "初始输入"],
                      ["date", "日期"],
                    ].map(([token, name]) => (
                      <button
                        key={token}
                        onClick={() => patch({ text: (step.text || "") + "{{" + token + "}}" })}
                      >
                        + {name}
                      </button>
                    ))}
                  </div>
                  <small>
                    {step.kind === "ai"
                      ? "未写 {{prev}} 时会自动附上上一步结果。"
                      : "点击变量可将它追加到模板末尾。"}
                  </small>
                </>
              )}
              <button
                onClick={() => beginAdd(step.kind === "condition" ? {} : { source: { from: step.id } })}
              >
                <Plus size={15} />
                {step.kind === "condition" ? "追加步骤" : "从此步添加分支"}
              </button>
              <button onClick={() => insert(step.kind, {}, step)} disabled={steps.length >= 24}>
                <Copy size={14} />
                复制步骤到末尾
              </button>
              <div className="wf-divider" />
              <h3>
                <Cable size={15} />
                下游连线
              </h3>
              {edges
                .filter((e) => e.from === focus)
                .map((e) => (
                  <div className="wc-out-row" key={keyOf(e)}>
                    <span>
                      {e.port ? (e.port === "yes" ? "是 → " : "否 → ") : "→ "}
                      {e.to === OUT ? "输出结果" : steps.find((s) => s.id === e.to)?.title}
                    </span>
                    <button
                      title="断开此线"
                      onClick={() =>
                        edit({
                          ...doc,
                          positions: positions(doc),
                          edges: edges.filter((v) => keyOf(v) !== keyOf(e)),
                        })
                      }
                    >
                      <X size={13} />
                    </button>
                  </div>
                ))}
              <small>多条线接到同一步时，按步骤编号合并上游的标题和结果。</small>
            </>
          )}
        </aside>
      )}
    </div>
  );
}
