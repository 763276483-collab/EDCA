import type { GraphEdge, MemoryItem } from "../api/edcaClient";

// DOM legends follow color-scheme. Canvas needs literal colors for its alpha stops.
function category(label: string, light: string, dark: string) {
  return { label, light, dark, color: `light-dark(${light}, ${dark})` };
}

export const kinds = {
  decision_fact: category("事实与决策", "#087694", "#55e2ee"),
  experience: category("经历与经验", "#7450bf", "#b397ff"),
  plan: category("计划与目标", "#ab5d11", "#ffbf69"),
  preference: category("长期偏好", "#be3970", "#ff8db8"),
  fused: category("融合记忆", "#08785d", "#66edb5"),
};
export type Kind = keyof typeof kinds;
export type KindFilter = Kind | "all";
export const keys = Object.keys(kinds) as Kind[];

export function getClusterKey(m: MemoryItem): Kind {
  if (m.is_fused || m.kind === "fused" || m.fusion?.source_ids?.length) return "fused";
  if (m.modality === "planned") return "plan";
  if (m.kind === "preference" || m.category === "长期偏好") return "preference";
  if (m.kind === "experience" || ["重要经历", "项目经验"].includes(m.category || "")) return "experience";
  if (m.kind === "plan" || m.kind === "goal" || m.category === "学习目标") return "plan";
  return "decision_fact";
}

export function getKindLabel(item: MemoryItem): string {
  if (getClusterKey(item) === "fused") return "融合记忆";
  if (item.has_unresolved_conflict) return "冲突待核对";
  if (item.status === "pending_confirm") return item.modality === "planned" ? "计划 · 待确认" : "待确认";
  if (item.modality === "planned") return "计划";
  if (item.modality === "speculated") return "推测";
  const map: Record<string, string> = {
    decision: "项目决策", fact: "事实知识", experience: "重要经历",
    preference: "长期偏好", plan: "项目约定", goal: "学习目标", hypothesis: "待验证",
  };
  return item.category || map[item.kind] || "其他事实";
}

export function randomStream(seed: string) {
  let h = 2166136261;
  for (const ch of seed) h = Math.imul(h ^ ch.charCodeAt(0), 16777619);
  return () => {
    h += 0x6d2b79f5;
    let t = Math.imul(h ^ (h >>> 15), 1 | h);
    t ^= t + Math.imul(t ^ (t >>> 7), 61 | t);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export const tau = Math.PI * 2;
export function disk(r: number, angle: number) {
  const x = r * Math.cos(angle), y = r * Math.sin(angle);
  return { x: 333 * x + 58 * y, y: 218 * y - 93 * x };
}

export type Star = {
  x: number; y: number; id: string; kind: Kind; item: MemoryItem;
  rank: number; phase: number; r: number;
};

export function makeSky(nodes: MemoryItem[], edges: GraphEdge[]) {
  const groups = new Map(keys.map(k => [k, [] as MemoryItem[]]));
  for (const m of nodes) groups.get(getClusterKey(m))!.push(m);
  const links = new Map<string, GraphEdge[]>();
  for (const e of edges) {
    for (const id of [e.source, e.target]) {
      const list = links.get(id) || [];
      list.push(e);
      links.set(id, list);
    }
  }
  const byId = new Map<string, Star>();
  const stars: Star[] = [];
  const overlap = new Map<number, Star[]>();
  const cell = Math.max(5, Math.min(34, 345 / Math.sqrt(nodes.length || 1)));
  const cellSq = cell * cell;
  const fused = groups.get("fused")!.length;
  const inner = fused ? Math.min(1, Math.sqrt(fused / nodes.length) + 0.128) : 0;
  let origin = -1.6;

  // A fixed number of local placement trials avoids an all-pairs force simulation.
  for (const key of keys) {
    const items = groups.get(key)!;
    const sweep = key === "fused" ? tau : tau * items.length / Math.max(1, nodes.length - fused);
    for (const m of items) {
      const id = m.memory_id, rand = randomStream(id);
      const neighbors = (links.get(id) || []).slice(0, 6)
        .map(e => byId.get(e.source === id ? e.target : e.source))
        .filter((n): n is Star => !!n);
      let best = -Infinity, pos = { x: 0, y: 0 };
      for (let i = 0; i < 10; i++) {
        const u = rand();
        const r = key === "fused" ? inner * Math.sqrt(0.15 + u * 0.85) :
          Math.sqrt(inner ** 2 + (1 - inner ** 2) * u) * (0.88 + rand() * 0.18);
        const p = disk(r, origin + rand() * sweep + (1 - r) * 2.6 + (rand() - 0.5) * 0.48);
        const cx = Math.floor(p.x / cell), cy = Math.floor(p.y / cell);
        let freeSq = cellSq;
        for (let a = cx - 1; a <= cx + 1; a++) {
          for (let b = cy - 1; b <= cy + 1; b++) {
            const near = overlap.get(a * 1024 + b);
            if (near) for (const n of near) {
              const dx = n.x - p.x, dy = n.y - p.y;
              freeSq = Math.min(freeSq, dx * dx + dy * dy);
            }
          }
        }
        let pull = 0;
        for (const n of neighbors) {
          const dx = n.x - p.x, dy = n.y - p.y;
          pull += Math.sqrt(dx * dx + dy * dy);
        }
        const clearance = freeSq === cellSq ? 1 : Math.sqrt(freeSq) / cell;
        const score = clearance - pull / (Math.max(1, neighbors.length) * 850);
        if (score > best) { best = score; pos = p; }
        if (score === 1) break;
      }
      const rank = (m.pinned ? 4 : 0) + (key === "fused" ? 2 : 0) +
        (m.importance ?? 0.5) + Math.min(0.6, (links.get(id)?.length || 0) * 0.16) + rand() * 0.6;
      const star: Star = { ...pos, kind: key, item: m, id, rank,
        phase: rand() * tau, r: rank > 2 ? 4.3 : 1.1 + rand() ** 2 * 1.95 };
      const hash = Math.floor(pos.x / cell) * 1024 + Math.floor(pos.y / cell);
      const bucket = overlap.get(hash) || [];
      bucket.push(star);
      overlap.set(hash, bucket);
      stars.push(star);
      byId.set(id, star);
    }
    origin += sweep;
  }
  stars.sort((a, b) => b.rank - a.rank);
  const priority = (e: GraphEdge) => e.weight + Number(e.kind === "fusion") * 2;
  const sorted = [...edges].sort((a, b) => priority(b) - priority(a));
  const degree = new Map<string, number>();
  const overview: GraphEdge[] = [];
  // Placement above uses source order. Reuse the one priority sort for every adjacency list.
  for (const list of links.values()) list.length = 0;
  for (const e of sorted) {
    links.get(e.source)!.push(e);
    links.get(e.target)!.push(e);
    if (overview.length >= 180) continue;
    const a = byId.get(e.source), b = byId.get(e.target);
    if (!a || !b || (degree.get(a.id) || 0) >= 3 || (degree.get(b.id) || 0) >= 3) continue;
    if (e.kind !== "fusion" && stars.length > 80 && Math.hypot(a.x - b.x, a.y - b.y) > 215) continue;
    overview.push(e);
    degree.set(a.id, (degree.get(a.id) || 0) + 1);
    degree.set(b.id, (degree.get(b.id) || 0) + 1);
  }
  return { stars, byId, overview, links };
}

export type Sky = ReturnType<typeof makeSky>;
