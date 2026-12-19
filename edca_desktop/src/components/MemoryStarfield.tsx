import React, { useEffect, useMemo, useRef, useState } from "react";
import { GitMerge, Minus, PanelRightClose, PanelRightOpen, Pause, Play, Plus, RotateCcw, Sparkles } from "lucide-react";
import { FusionSuggestion, GraphEdge, MemoryItem } from "../api/edcaClient";

export type KindFilter = "all" | "fused" | "decision_fact" | "experience" | "preference" | "plan";

interface MemoryStarfieldProps {
  nodes: MemoryItem[];
  edges: GraphEdge[];
  suggestions: FusionSuggestion[];
  spaces: Array<{ space_id: string; name: string }>;
  selectedId: string | null;
  fusionDraftIds: string[];
  fusionPickMode: boolean;
  recentFusedId: string | null;
  searchQuery: string;
  inspectorOpen?: boolean;
  onToggleInspector?: () => void;
  onSelectNode: (node: MemoryItem) => void;
  onClearSelection?: () => void;
  onToggleFusionPick: (nodeId: string) => void;
  onSetFusionPickMode: (next: boolean) => void;
  onOpenFusionModal: (ids?: string[], preset?: { topic?: string; summary?: string }) => void;
  onClearFusionDraft: () => void;
}

interface LayoutNode {
  id: string;
  item: MemoryItem;
  x: number;
  y: number;
  baseX: number;
  baseY: number;
  radius: number;
  color: string;
  glow: string;
  clusterKey: Exclude<KindFilter, "all">;
  phase: number;
  satellites: Array<{
    dx: number;
    dy: number;
    r: number;
    alpha: number;
    label?: string;
    branchCtrlX: number;
    branchCtrlY: number;
  }>;
}

const KIND_META: Record<
  Exclude<KindFilter, "all">,
  { label: string; color: string; glow: string; anchorX: number; anchorY: number }
> = {
  fused: {
    label: "融合记忆",
    color: "#E0F7FA",
    glow: "rgba(94, 234, 212, 0.72)",
    anchorX: 0,
    anchorY: -18,
  },
  experience: {
    label: "经历片段",
    color: "#A78BFA",
    glow: "rgba(167, 139, 250, 0.62)",
    anchorX: -240,
    anchorY: -30,
  },
  decision_fact: {
    label: "事实决定",
    color: "#5EEAD4",
    glow: "rgba(94, 234, 212, 0.58)",
    anchorX: 235,
    anchorY: -12,
  },
  preference: {
    label: "偏好态度",
    color: "#F5B041",
    glow: "rgba(245, 176, 65, 0.62)",
    anchorX: -145,
    anchorY: 195,
  },
  plan: {
    label: "计划目标",
    color: "#F472B6",
    glow: "rgba(244, 114, 182, 0.58)",
    anchorX: 90,
    anchorY: -195,
  },
};

export function getClusterKey(item: MemoryItem): Exclude<KindFilter, "all"> {
  if (item.is_fused || item.kind === "fused" || (item.fusion && item.fusion.source_ids.length > 0)) return "fused";
  if (item.kind === "experience") return "experience";
  if (item.kind === "preference") return "preference";
  if (item.kind === "plan" || item.kind === "goal") return "plan";
  return "decision_fact";
}

export function getKindLabel(item: MemoryItem): string {
  if (item.is_fused || item.kind === "fused") return "融合记忆";
  if (item.category) return item.category;
  const map: Record<string, string> = {
    fused: "融合记忆",
    decision: "项目决策",
    fact: "事实知识",
    experience: "重要经历",
    preference: "长期偏好",
    plan: "项目约定",
    goal: "学习目标",
    hypothesis: "待验证",
  };
  return map[item.kind] || "其他事实";
}

function seededRand(seedStr: string): () => number {
  let h = 2166136261 >>> 0;
  for (let i = 0; i < seedStr.length; i++) {
    h ^= seedStr.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return () => {
    h += 0x6d2b79f5;
    let t = Math.imul(h ^ (h >>> 15), 1 | h);
    t ^= t + Math.imul(t ^ (t >>> 7), 61 | t);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export const MemoryStarfield: React.FC<MemoryStarfieldProps> = ({
  nodes,
  edges,
  suggestions,
  spaces,
  selectedId,
  fusionDraftIds,
  fusionPickMode,
  recentFusedId,
  searchQuery,
  inspectorOpen = false,
  onToggleInspector,
  onSelectNode,
  onClearSelection,
  onToggleFusionPick,
  onSetFusionPickMode,
  onOpenFusionModal,
  onClearFusionDraft,
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);

  const [viewMode, setViewMode] = useState<"network" | "fusion">("network");
  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [pausedAnim, setPausedAnim] = useState(false);
  const [hovered, setHovered] = useState<{ item: MemoryItem; screenX: number; screenY: number } | null>(null);

  const camRef = useRef({ x: 0, y: 8, scale: 1 });
  const dragRef = useRef<{ active: boolean; moved: boolean; startX: number; startY: number; origX: number; origY: number }>({
    active: false,
    moved: false,
    startX: 0,
    startY: 0,
    origX: 0,
    origY: 0,
  });
  const hoverIdRef = useRef<string | null>(null);
  const birthTimeRef = useRef<number>(0);

  useEffect(() => {
    if (recentFusedId) {
      birthTimeRef.current = performance.now();
    }
  }, [recentFusedId]);

  const spaceNameMap = useMemo(() => new Map(spaces.map((s) => [s.space_id, s.name])), [spaces]);

  // Deterministic neural constellation layout with semantic pull & fusion centering
  const layoutNodes = useMemo<LayoutNode[]>(() => {
    const byCluster = new Map<Exclude<KindFilter, "all">, MemoryItem[]>();
    for (const item of nodes) {
      const ck = getClusterKey(item);
      if (!byCluster.has(ck)) byCluster.set(ck, []);
      byCluster.get(ck)!.push(item);
    }

    const posMap = new Map<string, { x: number; y: number }>();

    // First pass: place non-fused nodes organically around their semantic cluster anchor
    for (const [ck, items] of byCluster.entries()) {
      if (ck === "fused") continue;
      const meta = KIND_META[ck];
      items.forEach((item, idx) => {
        const rand = seededRand(item.memory_id);
        const angle = (idx / Math.max(1, items.length)) * Math.PI * 2 + rand() * 0.55;
        const ring = 48 + Math.sqrt(idx + 1) * 44 + rand() * 32;
        const x = meta.anchorX + Math.cos(angle) * ring * 1.18;
        const y = meta.anchorY + Math.sin(angle) * ring * 0.92;
        posMap.set(item.memory_id, { x, y });
      });
    }

    // Second pass: place fused nodes at the centroid of their source memories (shifted slightly toward center)
    const fusedItems = byCluster.get("fused") || [];
    fusedItems.forEach((item, idx) => {
      const rand = seededRand(item.memory_id);
      const srcs = (item.fusion?.source_ids || [])
        .map((id) => posMap.get(id))
        .filter((p): p is { x: number; y: number } => Boolean(p));

      if (srcs.length > 0) {
        const cx = srcs.reduce((acc, p) => acc + p.x, 0) / srcs.length;
        const cy = srcs.reduce((acc, p) => acc + p.y, 0) / srcs.length;
        posMap.set(item.memory_id, {
          x: cx * 0.62 + (rand() - 0.5) * 34,
          y: cy * 0.62 + (rand() - 0.5) * 34,
        });
      } else {
        const angle = (idx / Math.max(1, fusedItems.length)) * Math.PI * 2;
        posMap.set(item.memory_id, {
          x: Math.cos(angle) * 75,
          y: Math.sin(angle) * 58,
        });
      }
    });

    // Gentle iterative relaxation to avoid overlaps while preserving organic clustering
    const ids = nodes.map((n) => n.memory_id);
    for (let iter = 0; iter < 26; iter++) {
      for (let i = 0; i < ids.length; i++) {
        const pA = posMap.get(ids[i])!;
        for (let j = i + 1; j < ids.length; j++) {
          const pB = posMap.get(ids[j])!;
          const dx = pB.x - pA.x;
          const dy = pB.y - pA.y;
          const dist = Math.hypot(dx, dy) || 0.001;
          const minDist = 66;
          if (dist < minDist) {
            const push = (minDist - dist) * 0.28;
            const ux = dx / dist;
            const uy = dy / dist;
            pA.x -= ux * push;
            pA.y -= uy * push;
            pB.x += ux * push;
            pB.y += uy * push;
          }
        }
      }
    }

    // Build layout nodes with organic dendritic micro-satellites derived from real keywords
    return nodes.map((item) => {
      const ck = getClusterKey(item);
      const meta = KIND_META[ck];
      const p = posMap.get(item.memory_id) || { x: 0, y: 0 };
      const rand = seededRand(`${item.memory_id}_sat`);
      const isFused = ck === "fused";
      const degreeBoost = Math.min(4.5, (item.fusion?.source_ids.length || 0) * 1.1 + (item.deliveries?.length || 0) * 0.8);
      const radius = (isFused ? 7.6 : item.pinned ? 5.6 : 4.2) + degreeBoost * 0.45;

      // Real nodes only — no fake decorative satellite nodes or phantom branches
      const satellites: LayoutNode["satellites"] = [];

      return {
        id: item.memory_id,
        item,
        x: p.x,
        y: p.y,
        baseX: p.x,
        baseY: p.y,
        radius,
        color: meta.color,
        glow: meta.glow,
        clusterKey: ck,
        phase: rand() * Math.PI * 2,
        satellites,
      };
    });
  }, [nodes]);

  const layoutMap = useMemo(() => new Map(layoutNodes.map((n) => [n.id, n])), [layoutNodes]);

  // Ambient deep starfield dust (static deterministic coordinates)
  const ambientDust = useMemo(() => {
    const rand = seededRand("edca_cosmic_nebula_v1");
    return Array.from({ length: 190 }, () => ({
      x: (rand() - 0.5) * 1240,
      y: (rand() - 0.5) * 780,
      r: 0.55 + rand() * 1.15,
      color: rand() > 0.52 ? "#5EEAD4" : rand() > 0.24 ? "#A78BFA" : "#F5B041",
      alpha: 0.08 + rand() * 0.2,
      phase: rand() * Math.PI * 2,
    }));
  }, []);

  // Precompute neighbor map for instant hover ego-network illumination
  const adjacency = useMemo(() => {
    const map = new Map<string, Set<string>>();
    for (const e of edges) {
      if (!map.has(e.source)) map.set(e.source, new Set());
      if (!map.has(e.target)) map.set(e.target, new Set());
      map.get(e.source)!.add(e.target);
      map.get(e.target)!.add(e.source);
    }
    return map;
  }, [edges]);

  const worldToScreen = (wx: number, wy: number, w: number, h: number) => {
    const c = camRef.current;
    return {
      x: w / 2 + (wx + c.x) * c.scale,
      y: h / 2 + (wy + c.y) * c.scale,
    };
  };

  const screenToWorld = (sx: number, sy: number, w: number, h: number) => {
    const c = camRef.current;
    return {
      x: (sx - w / 2) / c.scale - c.x,
      y: (sy - h / 2) / c.scale - c.y,
    };
  };

  // Main 60fps Canvas Render Loop
  useEffect(() => {
    const canvas = canvasRef.current;
    const stage = stageRef.current;
    if (!canvas || !stage) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let rafId = 0;
    let timeSec = 0;
    let lastTs = performance.now();

    const resize = () => {
      const rect = stage.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.max(1, Math.floor(rect.width * dpr));
      canvas.height = Math.max(1, Math.floor(rect.height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    resize();
    const ro = new ResizeObserver(resize);
    ro.observe(stage);

    const fusionDraftSet = new Set(fusionDraftIds);
    const hasSearch = searchQuery.trim().length > 0;

    const render = (now: number) => {
      const dt = Math.min(0.05, (now - lastTs) / 1000);
      lastTs = now;
      if (!pausedAnim) {
        timeSec += dt;
      }

      const rect = stage.getBoundingClientRect();
      const w = rect.width;
      const h = rect.height;
      const cam = camRef.current;

      ctx.clearRect(0, 0, w, h);

      // Subtle atmospheric nebula clouds behind the primary clusters
      const drawNebula = (wx: number, wy: number, r: number, color: string) => {
        const s = worldToScreen(wx, wy, w, h);
        const sr = r * cam.scale;
        const grad = ctx.createRadialGradient(s.x, s.y, 0, s.x, s.y, sr);
        grad.addColorStop(0, color);
        grad.addColorStop(1, "rgba(7, 10, 17, 0)");
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(s.x, s.y, sr, 0, Math.PI * 2);
        ctx.fill();
      };

      drawNebula(-240, -25, 290, "rgba(139, 92, 246, 0.085)");
      drawNebula(235, -10, 310, "rgba(45, 212, 191, 0.075)");
      drawNebula(0, -10, 210, "rgba(56, 189, 248, 0.055)");
      drawNebula(-145, 195, 190, "rgba(245, 158, 11, 0.055)");

      // Ambient distant micro-stars
      for (const d of ambientDust) {
        const s = worldToScreen(d.x, d.y, w, h);
        if (s.x < -10 || s.x > w + 10 || s.y < -10 || s.y > h + 10) continue;
        const twinkle = 0.7 + 0.3 * Math.sin(timeSec * 0.9 + d.phase);
        ctx.globalAlpha = d.alpha * twinkle;
        ctx.fillStyle = d.color;
        ctx.beginPath();
        ctx.arc(s.x, s.y, d.r * Math.min(1.4, Math.max(0.7, cam.scale)), 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;

      // Subtle cluster watermark labels (crisp, readable semantic regions like reference image)
      // Automatically fade/hide labels entering the top-left title or top-right toolbar safe zones.
      ctx.save();
      ctx.font = `500 ${Math.max(10, Math.min(12.5, 11.5 * cam.scale))}px "Plus Jakarta Sans", "Noto Sans SC", sans-serif`;
      ctx.textAlign = "center";
      (Object.keys(KIND_META) as Array<Exclude<KindFilter, "all">>).forEach((ck) => {
        const meta = KIND_META[ck];
        const s = worldToScreen(meta.anchorX, meta.anchorY - 128, w, h);
        const inTitleSafeZone = s.x < 460 && s.y < 190;
        const inModeBarSafeZone = s.x > w - 340 && s.y < 90;
        const inLegendSafeZone = s.x < 540 && s.y > h - 76;
        if (inTitleSafeZone || inModeBarSafeZone || inLegendSafeZone) return;
        const dim = kindFilter !== "all" && kindFilter !== ck;
        ctx.fillStyle = dim ? "rgba(148, 163, 184, 0.14)" : meta.color;
        ctx.globalAlpha = dim ? 0.2 : 0.42;
        ctx.fillText(meta.label, s.x, s.y);
      });
      ctx.restore();

      const focusId = hoverIdRef.current || selectedId;
      const focusNeighbors = focusId ? adjacency.get(focusId) || new Set<string>() : null;

      // Gentle breathing float for each layout node
      for (const n of layoutNodes) {
        n.x = n.baseX + Math.sin(timeSec * 0.55 + n.phase) * 2.2;
        n.y = n.baseY + Math.cos(timeSec * 0.48 + n.phase * 1.3) * 2.2;
      }

      const isNodeEmphasized = (n: LayoutNode): boolean => {
        if (kindFilter !== "all" && n.clusterKey !== kindFilter) return false;
        if (hasSearch) return (n.item.match_score || 0) > 0;
        if (viewMode === "fusion") {
          if (n.clusterKey === "fused" || fusionDraftSet.has(n.id)) return true;
          const connectedToFusion = edges.some(
            (e) => e.kind === "fusion" && (e.source === n.id || e.target === n.id)
          );
          if (connectedToFusion) return true;
          return suggestions.some((s) => s.memory_ids.includes(n.id));
        }
        return true;
      };

      // Draw pending auto-fusion suggestion halos in Fusion mode
      if (viewMode === "fusion" && suggestions.length > 0) {
        ctx.save();
        for (const sug of suggestions) {
          const pts = sug.memory_ids
            .map((id) => layoutMap.get(id))
            .filter((n): n is LayoutNode => Boolean(n));
          if (pts.length < 2) continue;
          const cx = pts.reduce((a, p) => a + p.x, 0) / pts.length;
          const cy = pts.reduce((a, p) => a + p.y, 0) / pts.length;
          const maxR = Math.max(...pts.map((p) => Math.hypot(p.x - cx, p.y - cy))) + 38;
          const sc = worldToScreen(cx, cy, w, h);
          ctx.setLineDash([4, 6]);
          ctx.strokeStyle = "rgba(251, 191, 36, 0.34)";
          ctx.lineWidth = 1.1;
          ctx.beginPath();
          ctx.arc(sc.x, sc.y, maxR * cam.scale, 0, Math.PI * 2);
          ctx.stroke();

          ctx.setLineDash([]);
          ctx.fillStyle = "rgba(251, 191, 36, 0.72)";
          ctx.font = `500 11px "Noto Sans SC", sans-serif`;
          ctx.textAlign = "center";
          ctx.fillText(`可融合候选 · ${sug.topic}`, sc.x, sc.y - maxR * cam.scale - 7);
        }
        ctx.restore();
      }

      // 1. Draw Real Synaptic Edges (calm when idle; dynamic flowing glow when focused/selected)
      for (const edge of edges) {
        const a = layoutMap.get(edge.source);
        const b = layoutMap.get(edge.target);
        if (!a || !b) continue;

        const sa = worldToScreen(a.x, a.y, w, h);
        const sb = worldToScreen(b.x, b.y, w, h);
        const mx = (sa.x + sb.x) / 2;
        const my = (sa.y + sb.y) / 2;
        const dx = sb.x - sa.x;
        const dy = sb.y - sa.y;
        const curveSign = edge.source < edge.target ? 1 : -1;
        const ctrlX = mx - dy * 0.14 * curveSign;
        const ctrlY = my + dx * 0.14 * curveSign;

        const isFusion = edge.kind === "fusion";
        const isCross = edge.kind === "cross_agent";
        const touchesFocus = Boolean(focusId && (edge.source === focusId || edge.target === focusId));
        const bothVisible = isNodeEmphasized(a) && isNodeEmphasized(b);

        // Quiet normal lines when nothing is selected; rich dynamic glow only on focused edges
        let alpha = isFusion ? 0.46 : isCross ? 0.22 : 0.16;
        if (viewMode === "fusion" && !isFusion) alpha *= 0.28;
        if (!bothVisible) alpha *= 0.16;
        if (focusId) {
          alpha = touchesFocus ? (isFusion ? 0.94 : 0.78) : alpha * 0.2;
        }

        ctx.save();
        if (touchesFocus) {
          // Soft outer luminous glow halo on the connected edge
          const glowGrad = ctx.createLinearGradient(sa.x, sa.y, sb.x, sb.y);
          glowGrad.addColorStop(0, a.color);
          glowGrad.addColorStop(0.5, isFusion ? "#5EEAD4" : isCross ? "#C4B5FD" : "#7DD3FC");
          glowGrad.addColorStop(1, b.color);

          ctx.beginPath();
          ctx.moveTo(sa.x, sa.y);
          ctx.quadraticCurveTo(ctrlX, ctrlY, sb.x, sb.y);
          ctx.strokeStyle = glowGrad;
          ctx.lineWidth = isFusion ? 5.2 : 3.8;
          ctx.globalAlpha = 0.22;
          ctx.stroke();

          // Crisp main gradient line
          ctx.beginPath();
          ctx.moveTo(sa.x, sa.y);
          ctx.quadraticCurveTo(ctrlX, ctrlY, sb.x, sb.y);
          ctx.strokeStyle = glowGrad;
          ctx.lineWidth = isFusion ? 2.1 : 1.55;
          ctx.globalAlpha = alpha;
          ctx.stroke();

          // Animated shimmering energy stream flowing outward from the selected/hovered node
          const fromFocused = edge.source === focusId;
          const p0 = fromFocused ? sa : sb;
          const p2 = fromFocused ? sb : sa;
          ctx.beginPath();
          ctx.moveTo(p0.x, p0.y);
          ctx.quadraticCurveTo(ctrlX, ctrlY, p2.x, p2.y);
          ctx.strokeStyle = "#FFFFFF";
          ctx.lineWidth = isFusion ? 1.8 : 1.35;
          ctx.globalAlpha = 0.55;
          ctx.setLineDash([12, 34]);
          ctx.lineDashOffset = -(timeSec * 52 + (a.phase + b.phase) * 8);
          ctx.stroke();
          ctx.setLineDash([]);

          // Traveling glowing comet pulse with soft trailing tail
          const baseT = (timeSec * 0.52 + (fromFocused ? a.phase : b.phase) * 0.17) % 1;
          for (let step = 0; step < 5; step++) {
            const tt = baseT - step * 0.022;
            if (tt < 0 || tt > 1) continue;
            const inv = 1 - tt;
            const px = inv * inv * p0.x + 2 * inv * tt * ctrlX + tt * tt * p2.x;
            const py = inv * inv * p0.y + 2 * inv * tt * ctrlY + tt * tt * p2.y;
            const rad = step === 0 ? 5.6 : 4.2 - step * 0.55;
            const pg = ctx.createRadialGradient(px, py, 0, px, py, rad);
            if (step === 0) {
              pg.addColorStop(0, "rgba(255, 255, 255, 0.98)");
              pg.addColorStop(0.45, isCross ? "rgba(196, 181, 253, 0.85)" : "rgba(94, 234, 212, 0.88)");
              pg.addColorStop(1, "rgba(94, 234, 212, 0)");
            } else {
              pg.addColorStop(0, isCross ? "rgba(167, 139, 250, 0.55)" : "rgba(94, 234, 212, 0.55)");
              pg.addColorStop(1, "rgba(94, 234, 212, 0)");
            }
            ctx.globalAlpha = step === 0 ? 0.95 : (0.52 * (1 - step / 5));
            ctx.fillStyle = pg;
            ctx.beginPath();
            ctx.arc(px, py, rad, 0, Math.PI * 2);
            ctx.fill();
          }
        } else {
          // Calm, clean normal line when idle or non-focused
          ctx.beginPath();
          ctx.moveTo(sa.x, sa.y);
          ctx.quadraticCurveTo(ctrlX, ctrlY, sb.x, sb.y);
          if (isFusion) {
            const grad = ctx.createLinearGradient(sa.x, sa.y, sb.x, sb.y);
            grad.addColorStop(0, a.color);
            grad.addColorStop(1, "#5EEAD4");
            ctx.strokeStyle = grad;
            ctx.lineWidth = 1.35;
          } else {
            ctx.strokeStyle = isCross ? "#A78BFA" : "#64748B";
            ctx.lineWidth = isCross ? 0.95 : 0.8;
          }
          ctx.globalAlpha = alpha;
          ctx.stroke();
        }
        ctx.restore();
      }

      // 2. Draw Live Preview Fusion Beams between manually selected draft stars
      if (fusionDraftIds.length >= 2) {
        const draftNodes = fusionDraftIds
          .map((id) => layoutMap.get(id))
          .filter((n): n is LayoutNode => Boolean(n));
        if (draftNodes.length >= 2) {
          const cx = draftNodes.reduce((s, n) => s + n.x, 0) / draftNodes.length;
          const cy = draftNodes.reduce((s, n) => s + n.y, 0) / draftNodes.length;
          const sc = worldToScreen(cx, cy, w, h);

          ctx.save();
          for (const dn of draftNodes) {
            const sn = worldToScreen(dn.x, dn.y, w, h);
            ctx.setLineDash([5, 5]);
            ctx.strokeStyle = "#5EEAD4";
            ctx.lineWidth = 1.6;
            ctx.globalAlpha = 0.85;
            ctx.beginPath();
            ctx.moveTo(sn.x, sn.y);
            ctx.lineTo(sc.x, sc.y);
            ctx.stroke();
          }
          ctx.setLineDash([]);
          const pulseR = 11 + Math.sin(timeSec * 4) * 3;
          const cg = ctx.createRadialGradient(sc.x, sc.y, 1, sc.x, sc.y, pulseR * 2.2);
          cg.addColorStop(0, "#FFFFFF");
          cg.addColorStop(0.4, "rgba(94, 234, 212, 0.7)");
          cg.addColorStop(1, "rgba(94, 234, 212, 0)");
          ctx.fillStyle = cg;
          ctx.beginPath();
          ctx.arc(sc.x, sc.y, pulseR * 2.2, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
        }
      }

      // 3. Draw Dendritic Micro-Satellites + Primary Memory Stars
      const birthElapsed = (now - birthTimeRef.current) / 1000;

      for (const n of layoutNodes) {
        const s = worldToScreen(n.x, n.y, w, h);
        if (s.x < -90 || s.x > w + 90 || s.y < -90 || s.y > h + 90) continue;

        const emphasized = isNodeEmphasized(n);
        const isSelected = n.id === selectedId;
        const isHovered = n.id === hoverIdRef.current;
        const isDraftPicked = fusionDraftSet.has(n.id);
        const isFocusNeighbor = focusNeighbors?.has(n.id);

        let nodeAlpha = emphasized ? 1 : 0.16;
        if (focusId && !isSelected && !isHovered && !isFocusNeighbor && !isDraftPicked) {
          nodeAlpha *= 0.34;
        }

        const scaleR = n.radius * Math.max(0.75, Math.min(1.5, cam.scale));

        // Outer bioluminescent aura (fake decorative satellites removed — every dot is a real memory)
        ctx.save();
        const haloMult = n.clusterKey === "fused" ? 4.8 : isHovered || isSelected ? 4.4 : 3.2;
        const haloR = scaleR * haloMult;
        const aura = ctx.createRadialGradient(s.x, s.y, scaleR * 0.2, s.x, s.y, haloR);
        aura.addColorStop(0, n.glow);
        aura.addColorStop(0.45, n.clusterKey === "fused" ? "rgba(167, 139, 250, 0.2)" : "rgba(15, 23, 42, 0)");
        aura.addColorStop(1, "rgba(7, 10, 17, 0)");
        ctx.globalAlpha = nodeAlpha;
        ctx.fillStyle = aura;
        ctx.beginPath();
        ctx.arc(s.x, s.y, haloR, 0, Math.PI * 2);
        ctx.fill();

        // Fused memory concentric orbital ring
        if (n.clusterKey === "fused") {
          ctx.strokeStyle = "rgba(94, 234, 212, 0.55)";
          ctx.lineWidth = 1.15;
          ctx.beginPath();
          ctx.arc(s.x, s.y, scaleR + 4.5, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Birth ripple wave when newly fused
        if (recentFusedId === n.id && birthElapsed >= 0 && birthElapsed < 2.2) {
          const prog = birthElapsed / 2.2;
          ctx.strokeStyle = "#5EEAD4";
          ctx.globalAlpha = (1 - prog) * 0.9;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(s.x, s.y, scaleR + prog * 68, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Draft selection ring (for memory fusion picking)
        if (isDraftPicked) {
          ctx.strokeStyle = "#5EEAD4";
          ctx.lineWidth = 2;
          ctx.globalAlpha = 0.95;
          ctx.beginPath();
          ctx.arc(s.x, s.y, scaleR + 7, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Selected or hovered crisp reticle ring
        if (isSelected || isHovered) {
          ctx.strokeStyle = "#FFFFFF";
          ctx.lineWidth = 1.5;
          ctx.globalAlpha = 0.9;
          ctx.beginPath();
          ctx.arc(s.x, s.y, scaleR + 4, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Bright star core
        ctx.globalAlpha = nodeAlpha;
        ctx.fillStyle = n.color;
        ctx.beginPath();
        ctx.arc(s.x, s.y, scaleR, 0, Math.PI * 2);
        ctx.fill();

        ctx.fillStyle = "#FFFFFF";
        ctx.globalAlpha = nodeAlpha * (n.clusterKey === "fused" ? 0.95 : 0.72);
        ctx.beginPath();
        ctx.arc(s.x, s.y, scaleR * 0.44, 0, Math.PI * 2);
        ctx.fill();

        // Crisp label on fused hubs, pinned stars, search hits, or hovered/selected nodes
        const showLabel =
          n.clusterKey === "fused" ||
          isSelected ||
          isHovered ||
          isDraftPicked ||
          (hasSearch && (n.item.match_score || 0) > 0) ||
          (cam.scale > 1.22 && n.item.pinned);

        if (showLabel && nodeAlpha > 0.3) {
          const shortLabel =
            n.item.fusion?.topic ||
            (n.item.entities && n.item.entities[0]) ||
            n.item.keywords[0] ||
            n.item.summary.replace(/^【融合】/, "").slice(0, 12);
          ctx.font = `${n.clusterKey === "fused" || isSelected ? 600 : 500} 11.5px "Plus Jakarta Sans", "Noto Sans SC", sans-serif`;
          ctx.textAlign = "center";
          ctx.fillStyle = n.clusterKey === "fused" ? "#E0F7FA" : "#CBD5E1";
          ctx.globalAlpha = isSelected || isHovered ? 0.98 : 0.78 * nodeAlpha;
          ctx.fillText(shortLabel, s.x, s.y + scaleR + 16);
        }

        ctx.restore();
      }

      rafId = requestAnimationFrame(render);
    };

    rafId = requestAnimationFrame(render);
    return () => {
      cancelAnimationFrame(rafId);
      ro.disconnect();
    };
  }, [layoutNodes, layoutMap, edges, suggestions, adjacency, ambientDust, selectedId, fusionDraftIds, viewMode, kindFilter, pausedAnim, searchQuery, recentFusedId]);

  // Pointer hit-testing & pan/zoom
  const findHitNode = (clientX: number, clientY: number): LayoutNode | null => {
    const stage = stageRef.current;
    if (!stage) return null;
    const rect = stage.getBoundingClientRect();
    const sx = clientX - rect.left;
    const sy = clientY - rect.top;
    let best: LayoutNode | null = null;
    let bestDist = Infinity;

    for (const n of layoutNodes) {
      const p = worldToScreen(n.x, n.y, rect.width, rect.height);
      const d = Math.hypot(p.x - sx, p.y - sy);
      const hitRadius = Math.max(14, n.radius * camRef.current.scale + 9);
      if (d <= hitRadius && d < bestDist) {
        best = n;
        bestDist = d;
      }
    }
    return best;
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = {
      active: true,
      moved: false,
      startX: e.clientX,
      startY: e.clientY,
      origX: camRef.current.x,
      origY: camRef.current.y,
    };
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const stage = stageRef.current;
    if (!stage) return;
    const rect = stage.getBoundingClientRect();

    if (dragRef.current.active) {
      const dx = e.clientX - dragRef.current.startX;
      const dy = e.clientY - dragRef.current.startY;
      if (Math.hypot(dx, dy) > 4) dragRef.current.moved = true;
      camRef.current.x = dragRef.current.origX + dx / camRef.current.scale;
      camRef.current.y = dragRef.current.origY + dy / camRef.current.scale;
      setHovered(null);
      return;
    }

    const hit = findHitNode(e.clientX, e.clientY);
    hoverIdRef.current = hit ? hit.id : null;
    if (hit) {
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      setHovered({ item: hit.item, screenX: sx, screenY: sy });
    } else {
      setHovered(null);
    }
  };

  const handlePointerUp = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const wasMoved = dragRef.current.moved;
    dragRef.current.active = false;
    if (!wasMoved) {
      const hit = findHitNode(e.clientX, e.clientY);
      if (hit) {
        if (fusionPickMode || e.shiftKey) {
          onToggleFusionPick(hit.id);
        } else {
          onSelectNode(hit.item);
        }
      } else if (!fusionPickMode) {
        onClearSelection?.();
      }
    }
  };

  const handleWheel = (e: React.WheelEvent<HTMLCanvasElement>) => {
    e.preventDefault();
    const stage = stageRef.current;
    if (!stage) return;
    const rect = stage.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const before = screenToWorld(sx, sy, rect.width, rect.height);
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    const nextScale = Math.max(0.45, Math.min(2.6, camRef.current.scale * factor));
    camRef.current.scale = nextScale;
    const after = screenToWorld(sx, sy, rect.width, rect.height);
    camRef.current.x += after.x - before.x;
    camRef.current.y += after.y - before.y;
  };

  const zoomBy = (factor: number) => {
    camRef.current.scale = Math.max(0.45, Math.min(2.6, camRef.current.scale * factor));
  };

  const resetCamera = () => {
    camRef.current = { x: 0, y: 8, scale: 1 };
  };

  const fusedCount = useMemo(() => nodes.filter((n) => getClusterKey(n) === "fused").length, [nodes]);
  const fusionEdgeCount = useMemo(() => edges.filter((e) => e.kind === "fusion").length, [edges]);

  // Compute safe tooltip placement inside stage bounds
  const tooltipStyle = useMemo<React.CSSProperties>(() => {
    if (!hovered || !stageRef.current) return { display: "none" };
    const rect = stageRef.current.getBoundingClientRect();
    const tipW = 320;
    const tipH = 148;
    const left = Math.min(Math.max(16, hovered.screenX + 18), Math.max(16, rect.width - tipW - 16));
    const top = Math.min(Math.max(16, hovered.screenY + 14), Math.max(16, rect.height - tipH - 76));
    return { left, top };
  }, [hovered]);

  return (
    <section className="starfield-stage" ref={stageRef} aria-label="记忆星海神经网络可视化">
      <canvas
        ref={canvasRef}
        className="starfield-canvas"
        style={{ cursor: hovered ? "pointer" : fusionPickMode ? "crosshair" : "grab" }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerLeave={() => {
          dragRef.current.active = false;
          hoverIdRef.current = null;
          setHovered(null);
        }}
        onWheel={handleWheel}
      />

      {/* Top-Left Editorial Title Overlay */}
      <div className="starfield-header-overlay">
        <div className="starfield-kicker">THE ARCHITECTURE OF MEMORY</div>
        <h1 className="starfield-title">
          记忆的星海<span className="starfield-title-dot">.</span>
        </h1>
        <p className="starfield-sub">从一点线索，重返一段经历；将跨端碎片融合为可溯源的长期脉络。</p>
        <div className="starfield-metrics">
          <span>
            <strong>{nodes.length}</strong> 个记忆节点
          </span>
          <span className="meta-sep">·</span>
          <span>
            <strong>{edges.length}</strong> 条语义关联
          </span>
          <span className="meta-sep">·</span>
          <span>
            <strong>{fusedCount}</strong> 条融合记忆（{fusionEdgeCount} 条谱系连线）
          </span>
        </div>
      </div>

      {/* Top-Right Mode Switch + Multi-Pick Fusion Trigger */}
      <div className="starfield-mode-bar">
        <div className="starfield-seg" role="tablist" aria-label="图谱观察模式">
          <button
            role="tab"
            aria-selected={viewMode === "network"}
            className={`starfield-seg-btn ${viewMode === "network" ? "active" : ""}`}
            onClick={() => setViewMode("network")}
          >
            神经网络
          </button>
          <button
            role="tab"
            aria-selected={viewMode === "fusion"}
            className={`starfield-seg-btn ${viewMode === "fusion" ? "active" : ""}`}
            onClick={() => setViewMode("fusion")}
          >
            融合脉络
          </button>
        </div>
        <button
          className={`btn ${fusionPickMode ? "btn-primary" : ""}`}
          style={{ height: 34, fontSize: 12.5 }}
          onClick={() => onSetFusionPickMode(!fusionPickMode)}
          title="开启后直接点击星海中的多颗记忆星辰进行融合，也可按住 Shift 点击"
        >
          <GitMerge size={14} />
          {fusionPickMode ? `正在圈选融合 (${fusionDraftIds.length})` : "圈选融合"}
        </button>
        {onToggleInspector && (
          <button
            className={`btn ${inspectorOpen ? "btn-primary" : ""}`}
            style={{ height: 34, fontSize: 12.5 }}
            onClick={onToggleInspector}
            title={inspectorOpen ? "收起右侧面板，进入全屏星空" : "展开记忆列表与详情面板"}
            aria-expanded={inspectorOpen}
          >
            {inspectorOpen ? <PanelRightClose size={14} /> : <PanelRightOpen size={14} />}
            {inspectorOpen ? "收起面板" : `记忆列表 (${nodes.length})`}
          </button>
        )}
      </div>

      {/* Hover Tooltip (Matching reference image glass quote card) */}
      {hovered && (
        <div className="starfield-tooltip" style={tooltipStyle}>
          <div className="starfield-tooltip-meta">
            <span className="mono">{hovered.item.recorded_at.slice(0, 10)}</span>
            <span>·</span>
            <span>{getKindLabel(hovered.item)}</span>
            <span>·</span>
            <span>{spaceNameMap.get(hovered.item.space_id) || hovered.item.space_id}</span>
            {hovered.item.curation_status_label && (
              <>
                <span>·</span>
                <span style={{ color: hovered.item.curation_status === "pending_semantic" ? "#F5B041" : "#9BA8BF" }}>
                  {hovered.item.curation_status_label}
                </span>
              </>
            )}
          </div>
          <div className="starfield-tooltip-body">{hovered.item.summary || hovered.item.verbatim_quote}</div>
          {hovered.item.keywords.length > 0 && (
            <div className="starfield-tooltip-meta" style={{ marginTop: 8, marginBottom: 0 }}>
              <span>{hovered.item.keywords.slice(0, 4).join(" · ")}</span>
              {hovered.item.importance !== undefined && hovered.item.importance !== null && (
                <>
                  <span>·</span>
                  <span className="mono">重要度 {Math.round(hovered.item.importance * 100)}%</span>
                </>
              )}
            </div>
          )}
          {hovered.item.fusion && hovered.item.fusion.sources.length > 0 && (
            <div className="starfield-tooltip-meta" style={{ marginTop: 6, marginBottom: 0, color: "#5EEAD4" }}>
              <GitMerge size={12} />
              <span>融合自 {hovered.item.fusion.sources.length} 条原话记忆 · 点击查看完整谱系</span>
            </div>
          )}
        </div>
      )}

      {/* Active Multi-Select Fusion Dock */}
      {(fusionPickMode || fusionDraftIds.length > 0) && (
        <div className="fusion-dock">
          <Sparkles size={15} color="#5EEAD4" />
          <span style={{ fontSize: 13 }}>
            {fusionDraftIds.length === 0
              ? "点击星海中的 2 条及以上记忆节点，预览并融合为一条长期脉络"
              : `已选 ${fusionDraftIds.length} 条记忆准备融合`}
          </span>
          <button
            className="btn btn-primary"
            style={{ height: 30, fontSize: 12.5, padding: "0 12px" }}
            disabled={fusionDraftIds.length < 2}
            onClick={() => onOpenFusionModal(fusionDraftIds)}
          >
            执行融合
          </button>
          <button
            className="btn btn-ghost"
            style={{ height: 30, fontSize: 12, padding: "0 8px", color: "#9BA8BF" }}
            onClick={() => {
              onClearFusionDraft();
              onSetFusionPickMode(false);
            }}
          >
            取消
          </button>
        </div>
      )}

      {/* Bottom-Left Interactive Cluster Filter Legend */}
      <div className="starfield-legend-bar" aria-label="记忆类型筛选">
        <button
          className={`cluster-filter-btn ${kindFilter === "all" ? "active" : ""}`}
          onClick={() => setKindFilter("all")}
        >
          全部星群
        </button>
        {(Object.keys(KIND_META) as Array<Exclude<KindFilter, "all">>).map((ck) => (
          <button
            key={ck}
            className={`cluster-filter-btn ${kindFilter === ck ? "active" : ""}`}
            onClick={() => setKindFilter(kindFilter === ck ? "all" : ck)}
          >
            <span className="cluster-swatch" style={{ background: KIND_META[ck].color }} />
            <span>{KIND_META[ck].label}</span>
          </button>
        ))}
      </div>

      {/* Bottom-Right Canvas Controls */}
      <div className="starfield-controls" aria-label="画布视角控制">
        <button className="starfield-ctrl-btn" title="放大" aria-label="放大" onClick={() => zoomBy(1.18)}>
          <Plus size={15} />
        </button>
        <button className="starfield-ctrl-btn" title="缩小" aria-label="缩小" onClick={() => zoomBy(0.84)}>
          <Minus size={15} />
        </button>
        <button className="starfield-ctrl-btn" title="重置视角" aria-label="重置视角" onClick={resetCamera}>
          <RotateCcw size={14} />
        </button>
        <button
          className="starfield-ctrl-btn"
          title={pausedAnim ? "继续呼吸动效" : "暂停呼吸动效"}
          aria-label={pausedAnim ? "继续动效" : "暂停动效"}
          onClick={() => setPausedAnim((p) => !p)}
        >
          {pausedAnim ? <Play size={14} /> : <Pause size={14} />}
        </button>
      </div>
    </section>
  );
};
