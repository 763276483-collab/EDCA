import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  CheckCheck,
  Clock3,
  GripVertical,
  Maximize,
  Minus,
  MousePointerClick,
  Plus,
  Trash2,
  X,
  Unplug,
} from "lucide-react";
import {
  IN,
  OUT,
  terminal,
  size,
  bounds,
  positions,
  connect,
  endpoint,
  pathFor,
  keyOf,
  wires,
  reorder,
} from "./workflowGraph";
import { types, type Doc, type Edge, type Node, type Point, type Port, type Agent } from "./workflowSpec";

export type AddRequest = { at?: Point; source?: Pick<Edge, "from" | "port">; split?: Edge };
type View = Point & { scale: number };
type Action =
  | { mode: "move"; id: string; base: Point }
  | { mode: "pan"; base: Point }
  | { mode: "wire"; source: Pick<Edge, "from" | "port">; old?: Edge };
type Drag = Action & { origin: Point; pointer: number; moved: boolean };
type Props = {
  doc: Doc;
  edit: (doc: Doc) => void;
  agents: Agent[];
  focus: string;
  select: (id: string) => void;
  add: (request: AddRequest) => void;
  fitKey: number;
  onRemove: () => void;
  locator: React.MutableRefObject<(x: number, y: number) => AddRequest | undefined>;
};
const clamp = (n: number, low: number, high: number) => Math.max(low, Math.min(n, high));
const minor = (p: Point) => ({
  x: clamp(Math.round(p.x / 4) * 4, -50000, 50000),
  y: clamp(Math.round(p.y / 4) * 4, -50000, 50000),
});

export default function WorkflowCanvas({
  doc,
  edit,
  agents,
  focus,
  select,
  add,
  fitKey,
  onRemove,
  locator,
}: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const op = useRef<Drag>();
  const replacing = useRef<Edge>();
  const [view, setView] = useState<View>({ scale: 1, x: 0, y: 0 });
  const [position, setPosition] = useState<{ id: string; point: Point }>();
  const [to, setTo] = useState("");
  const [link, setLink] = useState<Pick<Edge, "from" | "port">>();
  const [line, setLine] = useState<Point>();
  const [hover, setHover] = useState("");
  const [selected, setSelected] = useState("");
  const [moving, setMoving] = useState(false);
  const [tip, setTip] = useState("");
  const [anchor, setAnchor] = useState<Point>({ x: 0, y: 0 });
  const edges = wires(doc),
    saved = positions(doc);
  const pos = position ? { ...saved, [position.id]: position.point } : saved;
  const list = [IN, ...doc.steps.map((s) => s.id), OUT];
  const get = (id: string) => doc.steps.find((s) => s.id === id);
  const name = (id: string) => (id === IN ? "输入" : id === OUT ? "输出" : get(id)?.title || "未命名");
  const wire = edges.find((e) => keyOf(e) === selected);
  const loose = doc.steps.filter(
    (s) =>
      !edges.some((e) => e.to === s.id) ||
      !edges.some((e) => e.from === s.id) ||
      (s.kind === "condition" &&
        !(["yes", "no"] as const).every((port) => edges.some((e) => e.from === s.id && e.port === port))),
  );
  const fit = () => {
    const el = ref.current;
    if (!el) return;
    const b = bounds(saved);
    const scale = clamp(Math.min((el.clientWidth - 58) / b.w, (el.clientHeight - 100) / b.h), 0.16, 1.13);
    setView({ scale, x: el.clientWidth / 2 - scale * b.x, y: (el.clientHeight - 34) / 2 - scale * b.y });
  };
  const latest = useRef(fit);
  latest.current = fit;
  useLayoutEffect(() => {
    const ro = new ResizeObserver(() => latest.current());
    ro.observe(ref.current!);
    return () => ro.disconnect();
  }, []);
  useLayoutEffect(() => {
    fit();
    clear();
  }, [fitKey]);
  useEffect(() => {
    if (!tip) return;
    const t = setTimeout(() => setTip(""), 3300);
    return () => clearTimeout(t);
  }, [tip]);
  function zoom(factor: number, at?: Point) {
    const el = ref.current!;
    const origin = at || { x: el.clientWidth / 2, y: el.clientHeight / 2 };
    setView((v) => {
      const scale = clamp(v.scale * factor, 0.16, 2);
      return {
        scale,
        x: origin.x - ((origin.x - v.x) * scale) / v.scale,
        y: origin.y - ((origin.y - v.y) * scale) / v.scale,
      };
    });
  }
  useEffect(() => {
    const el = ref.current!;
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      if (!op.current)
        zoom(Math.exp(-clamp(e.deltaY, -160, 160) * 0.0019), { x: e.clientX - r.left, y: e.clientY - r.top });
    };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, []);
  const relative = (x: number, y: number) => {
    const rect = ref.current!.getBoundingClientRect();
    return { x: x - rect.left, y: y - rect.top };
  };
  const world = (p: Point) => ({ x: (p.x - view.x) / view.scale, y: (p.y - view.y) / view.scale });
  function hit(p: Point, skip?: string, margin = 0) {
    return list.find(
      (id) =>
        id !== skip &&
        Math.abs(p.x - saved[id].x) <= size(id).w / 2 + margin &&
        Math.abs(p.y - saved[id].y) <= size(id).h / 2 + margin,
    );
  }
  locator.current = (x, y) => {
    const p = relative(x, y),
      el = ref.current!;
    if (p.x < 0 || p.y < 0 || p.x > el.clientWidth || p.y > el.clientHeight) return;
    const location = world(p);
    const elAt = document.elementFromPoint(x, y);
    const edge = edges.find((e) => keyOf(e) === elAt?.getAttribute("data-edge"));
    if (edge) return { split: edge };
    const id = hit(location);
    if (id && id !== OUT && get(id)?.kind !== "condition") return { source: { from: id } };
    return { at: minor(location) };
  };
  function clear() {
    setPosition(undefined);
    setMoving(false);
    setLink(undefined);
    setLine(undefined);
    setSelected("");
    setHover("");
    setTo("");
    op.current = undefined;
    replacing.current = undefined;
  }
  function removeWire(e: Edge) {
    edit({ ...doc, edges: edges.filter((x) => keyOf(x) !== keyOf(e)), positions: saved });
    clear();
    setTip("已断开连线，可撤销");
  }
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (
        document.querySelector("dialog[open]") ||
        (e.target as HTMLElement)?.closest("input,textarea,select,[contenteditable]")
      )
        return;
      if (e.key === "Escape") {
        clear();
        setTip("");
        select("");
      }
      if (e.key === "Delete" || e.key === "Backspace") {
        if (wire) {
          e.preventDefault();
          removeWire(wire);
        } else if (get(focus)) {
          e.preventDefault();
          onRemove();
        }
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  });
  function start(e: React.PointerEvent, action: Action) {
    if (e.button !== 0 || op.current) return;
    e.preventDefault();
    e.stopPropagation();
    ref.current!.setPointerCapture(e.pointerId);
    op.current = { ...action, origin: relative(e.clientX, e.clientY), pointer: e.pointerId, moved: false };
    setSelected("");
    setTip("");
    if (action.mode === "wire") {
      replacing.current = action.old;
      setLink(action.source);
      setLine(endpoint(saved, action.source.from, action.source.port));
    }
  }
  function finish(source: Pick<Edge, "from" | "port">, id: string, old?: Edge) {
    const next = connect(doc, { ...source, to: id }, old || replacing.current);
    if (next !== doc) {
      edit(next);
      setTip("已连接 · 同一出口可继续拖出分支");
    } else setTip("请选择另一个有效目标，不能重复连线");
    clear();
  }
  function move(e: React.PointerEvent) {
    const drag = op.current,
      p = relative(e.clientX, e.clientY),
      w = world(p);
    if (!drag) {
      if (link) {
        setLine(w);
        setTo(hit(w, link.from, 12) || "");
      }
      return;
    }
    if (e.pointerId !== drag.pointer) return;
    const dx = p.x - drag.origin.x,
      dy = p.y - drag.origin.y;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    drag.moved = true;
    setMoving(true);
    if (drag.mode === "pan") setView({ ...view, x: drag.base.x + dx, y: drag.base.y + dy });
    if (drag.mode === "wire") {
      setLine(w);
      setTo(hit(w, drag.source.from, 12) || "");
    }
    if (drag.mode === "move") {
      const point = minor({ x: drag.base.x + dx / view.scale, y: drag.base.y + dy / view.scale });
      setPosition({ id: drag.id, point });
      const slot = hit(point, drag.id, -12);
      setTo(slot && !terminal(slot) && !terminal(drag.id) ? slot : "");
    }
  }
  function release(e: React.PointerEvent) {
    const drag = op.current;
    if (!drag || drag.pointer !== e.pointerId) return;
    op.current = undefined;
    setMoving(false);
    const p = relative(e.clientX, e.clientY),
      w = world(p);
    if (drag.mode === "move") {
      if (!drag.moved) {
        select(drag.id);
        return;
      }
      const point = minor({
        x: drag.base.x + (p.x - drag.origin.x) / view.scale,
        y: drag.base.y + (p.y - drag.origin.y) / view.scale,
      });
      const slot = hit(point, drag.id, -12);
      if (slot && !terminal(slot) && !terminal(drag.id)) {
        edit(reorder(doc, list.indexOf(drag.id) - 1, list.indexOf(slot) - 1));
        setTip("已调整步骤顺序");
      } else edit({ ...doc, positions: { ...saved, [drag.id]: point } });
      clear();
      return;
    }
    if (drag.mode === "wire") {
      if (!drag.moved) {
        setTip("点击目标节点，或按 Esc 取消");
        return;
      }
      const target = hit(w, drag.source.from, 12);
      if (target) {
        finish(drag.source, target, drag.old);
        return;
      }
      clear();
      if (hit(w) || drag.old) return;
      add({ source: drag.source, at: minor(w) });
      return;
    }
    if (!drag.moved) select("");
  }
  function describe(s: Node) {
    if (s.kind === "condition") return "包含「" + (s.text || "待设置") + "」？";
    if (s.kind === "ai")
      return (
        (agents.find((a) => a.agent_type === s.agent)?.display_name || s.agent) +
        " · " +
        (s.model || "默认模型")
      );
    return s.text || types[s.kind].label;
  }
  const wired = link && saved[link.from] ? link : undefined;
  const foot =
    tip ||
    (wired
      ? "拖至目标节点，拖到空白处新建"
      : to
        ? "松开以调整顺序"
        : loose.length
          ? "请接好「" + loose[0].title + "」的连线"
          : "拖动卡片移动，叠放排序 · 从下方圆点拖线");
  return (
    <div
      className={"wf-canvas" + (moving ? " moving" : "") + (wired ? " linking" : "")}
      ref={ref}
      style={{
        backgroundSize: 20 * view.scale + "px " + 20 * view.scale + "px",
        backgroundPosition: view.x + "px " + view.y + "px",
      }}
      onPointerDown={(e) => {
        if (wired) {
          clear();
          return;
        }
        start(e, { mode: "pan", base: view });
      }}
      onPointerMove={move}
      onPointerUp={release}
      onPointerCancel={clear}
      onDoubleClick={(e) => {
        if (e.target === ref.current) add({ at: minor(world(relative(e.clientX, e.clientY))) });
      }}
    >
      <div
        className="wc-space"
        style={{ transform: "translate(" + view.x + "px," + view.y + "px) scale(" + view.scale + ")" }}
      >
        <svg className="wc-links" width="1" height="1" overflow="visible">
          <defs>
            {["normal", "yes", "no", "active"].map((state) => (
              <marker
                key={state}
                id={"arrow-" + state}
                markerUnits="userSpaceOnUse"
                markerWidth={9}
                markerHeight={10}
                refX="8"
                refY="5"
                orient="auto"
              >
                <path d="M0,0 L9,5 L0,10 L2,5 Z" className={"wc-arrow " + state} />
              </marker>
            ))}
          </defs>
          {edges.map((e) => {
            const k = keyOf(e);
            const a = endpoint(pos, e.from, e.port),
              b = endpoint(pos, e.to, undefined, true);
            const path = pathFor(a, { ...b, y: b.y - 7 }, pos, e);
            const state = selected === k || hover === k ? "active" : e.port || "normal";
            return (
              <g key={k} className={"wc-connection " + state}>
                <path className="wc-curve" d={path} markerEnd={"url(#arrow-" + state + ")"} />
                <path
                  data-edge={k}
                  className="wc-hit"
                  d={path}
                  fill="none"
                  stroke="transparent"
                  strokeWidth="19"
                  onPointerEnter={() => setHover(k)}
                  onPointerLeave={() => setHover("")}
                  onPointerDown={(ev) => {
                    ev.stopPropagation();
                    ev.preventDefault();
                    if (wired) {
                      clear();
                      return;
                    }
                    setSelected(k);
                    setAnchor(relative(ev.clientX, ev.clientY));
                  }}
                  onDoubleClick={(ev) => {
                    ev.stopPropagation();
                    removeWire(e);
                  }}
                >
                  <title>{name(e.from) + " → " + name(e.to) + " · 单击编辑，双击断开"}</title>
                </path>
              </g>
            );
          })}
          {wired && line && (
            <path className="wc-ghost" d={pathFor(endpoint(pos, wired.from, wired.port), line)} />
          )}
        </svg>
        {list.map((id) => {
          const step = get(id),
            dim = size(id),
            p = pos[id];
          const Icon = step
            ? types[step.kind].icon
            : id === OUT
              ? CheckCheck
              : doc.daily
                ? Clock3
                : MousePointerClick;
          const outputs: (Port | undefined)[] =
            id === OUT ? [] : step?.kind === "condition" ? ["yes", "no"] : [undefined];
          const isLoose = loose.some((s) => s.id === id);
          return (
            <div
              key={id}
              data-node={id}
              className={[
                "wc-block",
                step?.kind || "terminal",
                id === focus ? "selected" : "",
                position?.id === id ? "lift" : "",
                to === id ? "target" : "",
                isLoose ? "loose" : "",
              ].join(" ")}
              style={{ left: p.x - dim.w / 2, top: p.y - dim.h / 2, width: dim.w, height: dim.h }}
            >
              <button
                className="wc-body"
                title={step ? step.title + " · " + describe(step) : name(id)}
                onPointerDown={(e) => {
                  e.stopPropagation();
                  if (wired) {
                    finish(wired, id);
                    return;
                  }
                  start(e, { mode: "move", id, base: p });
                }}
                onClick={(e) => {
                  if (!e.detail) select(id);
                }}
              >
                <span className="wf-icon">
                  <Icon size={step ? 18 : 16} />
                </span>
                {step ? (
                  <span className="wf-node-text">
                    <strong>{step.title || "未命名步骤"}</strong>
                    <small>{describe(step)}</small>
                  </span>
                ) : (
                  <strong>{id === OUT ? "输出结果" : doc.daily ? "每天 " + doc.daily : "手动输入"}</strong>
                )}
                {step && (
                  <span className="wc-sort">
                    {String(list.indexOf(id)).padStart(2, "0")}
                    <GripVertical size={13} />
                  </span>
                )}
              </button>
              {id !== IN && (
                <button
                  className="wc-port inlet"
                  aria-label={name(id) + " 输入口"}
                  title="输入口 · 可接收多个上游结果"
                  onPointerDown={(e) => {
                    e.stopPropagation();
                    if (wired) finish(wired, id);
                    else select(id);
                  }}
                />
              )}
              {outputs.map((port) => (
                <button
                  key={port || "out"}
                  data-port={port || "out"}
                  aria-label={name(id) + (port === "yes" ? " 是" : port === "no" ? " 否" : "") + " 输出口"}
                  className={
                    "wc-port outlet " +
                    (port || "") +
                    (wired?.from === id && wired.port === port ? " picked" : "")
                  }
                  title="拖到另一个节点，或拖到空白处创建分支"
                  onPointerDown={(e) => start(e, { mode: "wire", source: { from: id, port } })}
                >
                  {port && <span>{port === "yes" ? "是" : "否"}</span>}
                </button>
              ))}
            </div>
          );
        })}
      </div>
      {wire && (
        <div
          className="wc-edge-menu"
          style={{
            left: clamp(anchor.x - 92, 6, ref.current!.clientWidth - 210),
            top: clamp(anchor.y + 8, 4, ref.current!.clientHeight - 54),
          }}
          onPointerDown={(e) => e.stopPropagation()}
        >
          <button
            onClick={() => {
              add({ split: wire });
              clear();
            }}
          >
            <Plus size={14} />
            插入
          </button>
          <button
            title="拖到新目标"
            onPointerDown={(e) =>
              start(e, { mode: "wire", source: { from: wire.from, port: wire.port }, old: wire })
            }
          >
            <Unplug size={14} />
            改接
          </button>
          <button title="断开连线" onClick={() => removeWire(wire)}>
            <Trash2 size={15} />
          </button>
          <button title="关闭菜单" onClick={clear}>
            <X size={14} />
          </button>
        </div>
      )}
      <div className="wc-footer" onPointerDown={(e) => e.stopPropagation()}>
        <span className={"wc-hint" + (!tip && !wired && loose.length ? " warn" : "")} title={foot}>
          {foot}
        </span>
        <div className="wc-zoom">
          <button title="缩小" onClick={() => zoom(1 / 1.2)}>
            <Minus size={14} />
          </button>
          <button title="原始大小" onClick={() => zoom(1 / view.scale)}>
            {Math.round(view.scale * 100)}%
          </button>
          <button title="放大" onClick={() => zoom(1.2)}>
            <Plus size={14} />
          </button>
          <button title="适应画布" onClick={fit}>
            <Maximize size={14} />
          </button>
        </div>
      </div>
    </div>
  );
}
