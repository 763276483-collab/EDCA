import {
  node,
  type Doc,
  type Node,
  type Edge,
  type Layout,
  type Port,
  type Point,
  type Kind,
} from "./workflowSpec";

export const IN = "$in",
  OUT = "$out";
export const terminal = (id: string) => id === IN || id === OUT;
export const size = (id: string) => (terminal(id) ? { w: 158, h: 44 } : { w: 226, h: 76 });
export const keyOf = (e: Edge) => [e.from, e.port || "", e.to].join(":");
export function wires(d: Doc): Edge[] {
  if (d.edges) return d.edges;
  const result: Edge[] = [{ from: IN, to: d.steps[0].id }];
  d.steps.forEach((s, i) => {
    const next = d.steps[i + 1]?.id || OUT;
    if (s.kind === "condition") {
      for (const port of ["yes", "no"] as const) {
        const dest = s[port] || "next";
        result.push({ from: s.id, port, to: dest === "end" ? OUT : dest === "next" ? next : dest });
      }
    } else result.push({ from: s.id, to: next });
  });
  return result;
}
export const outgoing = (n: Node, to: string): Edge[] =>
  n.kind === "condition"
    ? [
        { from: n.id, to, port: "yes" },
        { from: n.id, to: OUT, port: "no" },
      ]
    : [{ from: n.id, to }];

export function layout(d: Doc, edges = wires(d)): Layout {
  const ids = [IN, ...d.steps.map((s) => s.id), OUT];
  const levels = new Map<string, number>([[IN, 0]]);
  const pending = new Set(ids.slice(1, -1));
  while (pending.size) {
    let progressed = false;
    for (const id of pending) {
      const parents = edges.filter((e) => e.to === id).map((e) => e.from);
      if (parents.every((p) => levels.has(p))) {
        levels.set(id, 1 + Math.max(0, ...parents.map((p) => levels.get(p)!)));
        pending.delete(id);
        progressed = true;
      }
    }
    if (!progressed) {
      // A guarded return edge can point back to the first node of a loop.
      const entry =
        [...pending].find((id) => edges.some((e) => e.to === id && levels.has(e.from))) || [...pending][0];
      levels.set(entry, 1 + Math.max(...levels.values()));
      pending.delete(entry);
    }
  }
  levels.set(OUT, Math.max(...levels.values()) + 1);
  const rows: string[][] = [];
  ids.forEach((id) => (rows[levels.get(id)!] ??= []).push(id));
  return Object.fromEntries(
    rows.flatMap((row, i) =>
      row.map((id, j) => [
        id,
        { x: (j - (row.length - 1) / 2) * 264, y: i === 0 ? 0 : i * 130 - 14 - (id === OUT ? 14 : 0) },
      ]),
    ),
  );
}
export function positions(d: Doc): Layout {
  const auto = layout(d);
  return Object.fromEntries(
    Object.keys(auto).map((k) => [
      k,
      d.positions && Object.hasOwnProperty.call(d.positions, k) ? d.positions[k] : auto[k],
    ]),
  );
}
export function bounds(pos: Layout) {
  const xs = Object.keys(pos),
    left = Math.min(...xs.map((k) => pos[k].x - size(k).w / 2)),
    top = Math.min(...xs.map((k) => pos[k].y - size(k).h / 2));
  const right = Math.max(...xs.map((k) => pos[k].x + size(k).w / 2)),
    bottom = Math.max(...xs.map((k) => pos[k].y + size(k).h / 2));
  return { x: (left + right) / 2, y: (top + bottom) / 2, w: right - left, h: bottom - top };
}
export function connect(d: Doc, edge: Edge, old?: Edge): Doc {
  if (edge.from === edge.to || edge.to === IN || edge.from === OUT || (edge.from === IN && edge.to === OUT))
    return d;
  let edges = wires(d);
  if (edges.some((e) => keyOf(e) === keyOf(edge))) return d;
  if (old) edges = edges.filter((e) => keyOf(e) !== keyOf(old));
  // Replace the default terminal connection when extending an existing branch.
  if (edge.to !== OUT)
    edges = edges.filter((e) => !(e.from === edge.from && e.port === edge.port && e.to === OUT));
  return { ...d, positions: positions(d), edges: [...edges, edge] };
}
export function removeNode(d: Doc, id: string): Doc {
  if (terminal(id) || d.steps.length <= 1) return d;
  const before = wires(d),
    edges = before.filter((e) => e.to !== id && e.from !== id);
  const past = before.filter((e) => e.to === id);
  const future = before.filter((e) => e.from === id);
  if (future.length === 1 || (future.length === 2 && future[0].to === future[1].to)) {
    const to = future[0].to;
    for (const e of past) {
      const replacement = { ...e, to };
      if (
        e.from !== to &&
        !(e.from === IN && to === OUT) &&
        !edges.some((x) => keyOf(x) === keyOf(replacement))
      )
        edges.push(replacement);
    }
  }
  const pos = positions(d);
  delete pos[id];
  return { ...d, steps: d.steps.filter((s) => s.id !== id), positions: pos, edges };
}
export function place(d: Doc, n: Node, at?: Point, source?: Pick<Edge, "from" | "port">, split?: Edge): Doc {
  const steps = [...d.steps, n],
    prev = wires(d);
  let edges: Edge[];
  if (split) {
    edges = [
      ...prev.filter((e) => keyOf(e) !== keyOf(split)),
      { ...split, to: n.id },
      ...outgoing(n, split.to),
    ];
    const i = steps.findIndex((s) => s.id === split.to);
    if (i >= 0) {
      steps.pop();
      steps.splice(i, 0, n);
    }
  } else if (source) {
    edges = [
      ...prev.filter((e) => !(e.from === source.from && e.port === source.port && e.to === OUT)),
      { from: source.from, port: source.port, to: n.id },
      ...outgoing(n, OUT),
    ];
  } else if (at) {
    edges = [...prev, ...outgoing(n, OUT)];
  } else {
    edges = [...prev.map((e) => (e.to === OUT ? { ...e, to: n.id } : e)), ...outgoing(n, OUT)];
  }
  const next = { ...d, steps, edges };
  if (at && !split) return { ...next, positions: { ...positions(d), [n.id]: at } };
  return { ...next, positions: layout(next) };
}
export function reorder(d: Doc, from: number, to: number): Doc {
  if (from === to || Math.min(from, to) < 0 || Math.max(from, to) >= d.steps.length) return d;
  const steps = [...d.steps];
  steps.splice(to, 0, ...steps.splice(from, 1));
  if (!d.edges) {
    const next = { ...d, steps };
    return { ...next, positions: layout(next) };
  }
  // Move the step into the chosen slot. Preserve geometry and the wiring of each slot.
  const order = new Map(d.steps.map((s, i) => [s.id, steps[i].id]));
  const pos = positions(d);
  const mapped = (id: string) => order.get(id) || id;
  if (d.steps.some((s, i) => (s.kind === "condition") !== (steps[i].kind === "condition"))) {
    // Conditions have two named outputs. Keep them attached when reordering priorities.
    return { ...d, steps, positions: layout({ ...d, steps }) };
  }
  return {
    ...d,
    steps,
    positions: Object.fromEntries(Object.entries(pos).map(([k, p]) => [mapped(k), p])),
    edges: d.edges.map((e) => ({ ...e, from: mapped(e.from), to: mapped(e.to) })),
  };
}
export function endpoint(p: Layout, id: string, port?: Port, top = false) {
  return {
    x: p[id].x + (port === "yes" ? -53 : port === "no" ? 53 : 0),
    y: p[id].y + (size(id).h / 2) * (top ? -1 : 1),
  };
}
export function pathFor(a: Point, b: Point, layout?: Layout, e?: Edge) {
  const dy = b.y - a.y;
  const bend = Math.max(22, Math.min(105, dy * 0.53));
  const begin = `M${a.x} ${a.y}`;
  const cubic = `${begin} C${a.x} ${a.y + bend} ${b.x} ${b.y - bend} ${b.x} ${b.y}`;
  if (!layout || !e) return cubic;
  const obstacles = Object.entries(layout).filter(
    ([id, c]) =>
      id !== e.from &&
      id !== e.to &&
      c.y + size(id).h / 2 > Math.min(a.y, b.y) - 8 &&
      c.y - size(id).h / 2 < Math.max(a.y, b.y) + 8,
  );
  // Sample the actual Bezier. Its closest point to a card is rarely on the straight chord.
  const blocked =
    dy <= 18 ||
    obstacles.some(([id, c]) => {
      const box = size(id);
      for (let i = 1; i < 36; i++) {
        const t = i / 36,
          u = 1 - t;
        const x = a.x + (b.x - a.x) * t * t * (3 - 2 * t);
        const y = a.y + (b.y - a.y) * t * t * (3 - 2 * t) + 3 * bend * u * t * (u - t);
        if (Math.abs(c.x - x) < box.w / 2 + 9 && Math.abs(c.y - y) < box.h / 2 + 10) return true;
      }
      return false;
    });
  if (!blocked) return cubic;
  const backwards = dy <= 18;
  const avoid = backwards
    ? [...obstacles, [e.from, layout[e.from]] as const, [e.to, layout[e.to]] as const]
    : obstacles;
  const clear = (x: number) => avoid.every(([id, c]) => Math.abs(x - c.x) >= size(id).w / 2 + 12);
  const side = e.port === "yes" || (!e.port && a.x < b.x) ? -1 : 1;
  const candidates = [
    a.x,
    b.x,
    ...avoid.flatMap(([id, c]) => [c.x + side * (size(id).w / 2 + 26), c.x - side * (size(id).w / 2 + 26)]),
  ];
  const cost = (x: number) => Math.abs(x - a.x) + Math.abs(x - b.x) + (Math.sign(x - a.x) === side ? 0 : 6);
  const lane = candidates.filter(clear).sort((x, y) => cost(x) - cost(y))[0] ?? a.x + side * 160;
  const startY = a.y + 22,
    endY = b.y - 19;
  const sign = backwards ? -1 : 1;
  const r = backwards ? 11 : Math.max(0, Math.min(12, (endY - startY) / 2));
  const first =
    a.x === lane
      ? ` L${lane} ${startY}`
      : ` C${a.x} ${startY + 8} ${lane} ${a.y + 8} ${lane} ${startY + sign * r}`;
  const last = b.x === lane ? ` L${b.x} ${b.y}` : ` C${lane} ${b.y - 4} ${b.x} ${endY - 9} ${b.x} ${b.y}`;
  return begin + first + ` L${lane} ${endY - sign * r}` + last;
}
