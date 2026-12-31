import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Expand, Focus, Minus, Pause, Play, Plus, Shrink, Tags, Waypoints } from "lucide-react";
import { getKindLabel, kinds, Sky, Star, tau } from "./constellation";
import { drawOrbits, galaxyTexture } from "./galaxy";

type Props = {
  sky: Sky;
  visible: Set<string>;
  picked: Set<string>;
  selecting: boolean;
  selected: string | null;
  preview: string | null;
  immersive: boolean;
  onImmersive: () => void;
  onPick: (star: Star | null, shift: boolean) => void;
  recentFusedId: string | null;
  spaceNames: Map<string, string>;
  searching: boolean;
};

type Point = { x: number; y: number };
type Label = Point & { width: number; star: Star };
type ScreenStar = Point & { star: Star; r: number; color: string };
type PulseArc = { a: Point; b: Point; mid: Point; color: string; strong?: boolean };

const fresh = { x: 0, y: 0, zoom: 1 };
const clamp = (n: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, n));
const readTheme = (): "light" | "dark" => document.documentElement.dataset.theme === "light" ? "light" : "dark";

// Reuse the same screen-space buckets for label collision checks and pointer hits.
// One extra cell on each edge covers the 28px projection margin.
const bucketSize = 48;
class StarGrid {
  private buckets = new Map<number, ScreenStar[]>();
  private stride: number;

  constructor(width: number) {
    this.stride = Math.ceil(width / bucketSize) + 3;
  }

  add(p: ScreenStar) {
    const key = Math.floor(p.y / bucketSize) * this.stride + Math.floor(p.x / bucketSize);
    const entries = this.buckets.get(key);
    if (entries) entries.push(p);
    else this.buckets.set(key, [p]);
  }

  some(left: number, top: number, right: number, bottom: number, test: (p: ScreenStar) => boolean) {
    const minX = Math.floor(left / bucketSize), maxX = Math.floor(right / bucketSize);
    const minY = Math.floor(top / bucketSize), maxY = Math.floor(bottom / bucketSize);
    for (let y = minY; y <= maxY; y++) {
      for (let x = minX; x <= maxX; x++) {
        if (this.buckets.get(y * this.stride + x)?.some(test)) return true;
      }
    }
    return false;
  }

  nearest(x: number, y: number): Star | null {
    let closest: Star | null = null;
    let bestSq = 14 * 14;
    this.some(x - 14, y - 14, x + 14, y + 14, (p) => {
      const dx = p.x - x, dy = p.y - y;
      const dSq = dx * dx + dy * dy;
      if (dSq < bestSq || (dSq === bestSq && closest && p.star.rank > closest.rank)) {
        bestSq = dSq;
        closest = p.star;
      }
      return false;
    });
    return closest;
  }
}

// Module-level pre-rendered radial glow sprites (replaces thousands of createRadialGradient calls/sec).
const glowSpriteCache = new Map<string, HTMLCanvasElement>();
function getGlowSprite(color: string): HTMLCanvasElement {
  const existing = glowSpriteCache.get(color);
  if (existing) return existing;
  const size = 96;
  const half = size / 2;
  const off = document.createElement("canvas");
  off.width = size;
  off.height = size;
  const ctx = off.getContext("2d")!;
  const g = ctx.createRadialGradient(half, half, 0, half, half, half);
  g.addColorStop(0, color + "f2");
  g.addColorStop(0.18, color + "80");
  g.addColorStop(0.46, color + "24");
  g.addColorStop(0.75, color + "08");
  g.addColorStop(1, color + "00");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, size, size);
  glowSpriteCache.set(color, off);
  return off;
}

function drawGlow(c: CanvasRenderingContext2D, x: number, y: number, color: string, r: number) {
  if (r <= 0.5) return;
  const sprite = getGlowSprite(color);
  c.drawImage(sprite, x - r, y - r, r * 2, r * 2);
}

// Pre-rendered soft 4-point optical diffraction flare sprite for high-rank / pinned / fused stars.
const flareSpriteCache = new Map<string, HTMLCanvasElement>();
function getFlareSprite(color: string): HTMLCanvasElement {
  const existing = flareSpriteCache.get(color);
  if (existing) return existing;
  const size = 96;
  const half = size / 2;
  const off = document.createElement("canvas");
  off.width = size;
  off.height = size;
  const ctx = off.getContext("2d")!;

  const hGrad = ctx.createLinearGradient(0, half, size, half);
  hGrad.addColorStop(0, color + "00");
  hGrad.addColorStop(0.32, color + "48");
  hGrad.addColorStop(0.5, "#ffffffe8");
  hGrad.addColorStop(0.68, color + "48");
  hGrad.addColorStop(1, color + "00");
  ctx.fillStyle = hGrad;
  ctx.fillRect(0, half - 0.9, size, 1.8);

  const vGrad = ctx.createLinearGradient(half, 6, half, size - 6);
  vGrad.addColorStop(0, color + "00");
  vGrad.addColorStop(0.32, color + "40");
  vGrad.addColorStop(0.5, "#ffffffdc");
  vGrad.addColorStop(0.68, color + "40");
  vGrad.addColorStop(1, color + "00");
  ctx.fillStyle = vGrad;
  ctx.fillRect(half - 0.85, 6, 1.7, size - 12);

  flareSpriteCache.set(color, off);
  return off;
}

function drawFlare(c: CanvasRenderingContext2D, x: number, y: number, color: string, span: number) {
  const sprite = getFlareSprite(color);
  c.drawImage(sprite, x - span, y - span, span * 2, span * 2);
}

function dot(c: CanvasRenderingContext2D, x: number, y: number, r: number, color: string, ring = false) {
  c.beginPath();
  c.arc(x, y, r, 0, tau);
  if (ring) {
    c.strokeStyle = color;
    c.stroke();
  } else {
    c.fillStyle = color;
    c.fill();
  }
}

function labelNodes(
  c: CanvasRenderingContext2D,
  points: ScreenStar[],
  grid: StarGrid,
  w: number,
  h: number,
  focus: string | null,
  picked: Set<string>,
  zoom: number,
  light: boolean
) {
  const labels: Label[] = [];
  const used = new Set<string>();
  const marked: Point[] = [];
  const limit = clamp(Math.round(((w * h) / 82000) * Math.sqrt(zoom)), 3, 10);
  const minDist = Math.min(w, h) * 0.25;
  const minDistSq = minDist * minDist;
  c.font = '500 12px "Inter Variable", "Microsoft YaHei UI", sans-serif';
  c.textBaseline = "middle";
  for (const p of points) {
    const { item, id } = p.star;
    const { color } = p;
    if (
      !focus &&
      !picked.has(id) &&
      marked.some((q) => {
        const dx = q.x - p.x;
        const dy = q.y - p.y;
        return dx * dx + dy * dy < minDistSq;
      })
    ) {
      continue;
    }
    const raw = [item.fusion?.topic, ...(item.keywords || []), ...(item.entities || [])].find(
      (t) => t && t.trim().length > 1 && t.length <= 24 && !used.has(t.trim()) && !/[\\/\r\n]/.test(t)
    );
    if (!raw) continue;
    const text = raw.length > 12 ? raw.slice(0, 11) + "…" : raw.trim();
    if (used.has(text)) continue;
    const width = Math.ceil(c.measureText(text).width) + 27;
    const dx = p.x >= w / 2 ? 1 : -1;
    const dy = p.y >= h / 2 ? 1 : -1;
    for (const [u, v] of [
      [dx, dy],
      [dx, -dy],
      [-dx, dy],
      [-dx, -dy],
    ]) {
      const y = Math.round(p.y + v * 29 - 12);
      const x = Math.round(p.x + u * 23 - (u < 0 ? width : 0));
      if (x < 7 || x + width > w - 7 || y < 8 || y + 24 > h - 6) continue;
      if (labels.some((l) => Math.abs(l.y - y) < 58 && l.x < x + width + 36 && x < l.x + l.width + 36)) continue;
      if (
        grid.some(x - 8, y - 8, x + width + 8, y + 32,
          (q) =>
            q !== p &&
            (q.star.rank > 2 || q.star.id === focus) &&
            q.x > x - 8 &&
            q.x < x + width + 8 &&
            q.y > y - 8 &&
            q.y < y + 32
        )
      ) {
        continue;
      }
      // Crisp leader line with anchor node
      c.lineWidth = 1;
      c.beginPath();
      c.moveTo(p.x, p.y);
      c.lineTo(p.x + 15 * u, y + 12);
      c.lineTo(u > 0 ? x : x + width, y + 12);
      c.strokeStyle = color + "9e";
      c.stroke();
      dot(c, p.x, p.y, p.r + 3.5, color + "bd", true);

      // Frosted label with a category dot
      c.beginPath();
      c.roundRect(x + 0.5, y + 0.5, width, 24, 7);
      c.fillStyle = light ? "#ffffffef" : "rgba(8, 17, 32, 0.88)";
      c.fill();
      c.strokeStyle = color + "58";
      c.stroke();

      c.beginPath();
      c.moveTo(x + 6, y + 1.5);
      c.lineTo(x + width - 6, y + 1.5);
      c.strokeStyle = "rgba(235, 248, 255, 0.16)";
      c.stroke();

      dot(c, x + 10.5, y + 12.5, 2.5, color);
      c.fillStyle = light ? "#203950" : "#edf6ff";
      c.fillText(text, x + 18, y + 12.5);
      labels.push({ x, y, width, star: p.star });
      marked.push(p);
      used.add(text);
      break;
    }
    if (labels.length >= limit) break;
  }
  return labels;
}

export function StarMap({
  sky,
  visible,
  picked,
  selected,
  preview,
  selecting,
  onPick,
  immersive,
  onImmersive,
  recentFusedId,
  spaceNames,
  searching,
}: Props) {
  const box = useRef<HTMLDivElement>(null);
  const base = useRef<HTMLCanvasElement>(null);
  const fx = useRef<HTMLCanvasElement>(null);
  const hits = useRef<{ grid: StarGrid; labels: Label[] } | null>(null);
  const fxState = useRef<{
    sparks: ScreenStar[];
    pulses: PulseArc[];
    pointById: Map<string, ScreenStar>;
    ox: number;
    oy: number;
    s: number;
  }>({ sparks: [], pulses: [], pointById: new Map(), ox: 0, oy: 0, s: 1 });
  const drag = useRef<{ start: Point; origin: Point; moved: boolean; id: number; pending?: Point } | null>(null);
  const panRaf = useRef<number>(0);

  const [bounds, setBounds] = useState({ w: 0, h: 0, dpr: 1 });
  const [cam, setCam] = useState(fresh);
  const [hover, setHover] = useState<(Point & { id: string }) | null>(null);
  const [labels, setLabels] = useState(true);
  const [links, setLinks] = useState(true);
  const [paused, setPaused] = useState(() => window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const [inView, setInView] = useState(!document.hidden);
  const [theme, setTheme] = useState(readTheme);
  const light = theme === "light";
  const texture = useMemo(() => galaxyTexture(light), [light]);
  const { w, h, dpr } = bounds;
  const hovered = hover ? sky.byId.get(hover.id) || null : null;
  const hoverColor = hovered ? kinds[hovered.kind][theme] : "";
  useEffect(() => setHover(null), [sky, visible]);

  // Base canvas only depends on stableFocus (preview/selected); hover renders on lightweight fx layer!
  const stableFocus = preview || selected;
  const fit = Math.max(0.1, Math.min(w / 810, h / 585));
  const s = fit * cam.zoom;
  const birth = useRef(0);
  useLayoutEffect(() => {
    if (recentFusedId) birth.current = performance.now();
  }, [recentFusedId]);

  useLayoutEffect(() => {
    const el = box.current!;
    const ro = new ResizeObserver(() =>
      setBounds({
        w: el.clientWidth,
        h: el.clientHeight,
        dpr: Math.min(2, window.devicePixelRatio || 1),
      })
    );
    ro.observe(el);
    let intersects = true;
    const visibility = () => setInView(intersects && !document.hidden);
    const observer = new IntersectionObserver(([entry]) => {
      intersects = entry.isIntersecting;
      visibility();
    });
    observer.observe(el);
    const themeObserver = new MutationObserver(() => setTheme(readTheme()));
    themeObserver.observe(document.documentElement, { attributeFilter: ["data-theme"] });
    setTheme(readTheme());
    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const syncMotion = () => setPaused(motion.matches);
    motion.addEventListener("change", syncMotion);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      ro.disconnect();
      observer.disconnect();
      themeObserver.disconnect();
      motion.removeEventListener("change", syncMotion);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, []);

  useEffect(() => {
    return () => {
      if (panRaf.current) cancelAnimationFrame(panRaf.current);
    };
  }, []);

  function zoomBy(factor: number, x = 0, y = 0) {
    setHover(null);
    setCam((prev) => {
      const zoom = clamp(prev.zoom * factor, 0.5, 5);
      const ratio = zoom / prev.zoom;
      return { zoom, x: x + (prev.x - x) * ratio, y: y + (prev.y - y) * ratio };
    });
  }

  useEffect(() => {
    const el = base.current!;
    function wheel(e: WheelEvent) {
      e.preventDefault();
      const rect = el.getBoundingClientRect();
      zoomBy(
        e.deltaY < 0 ? 1.12 : 1 / 1.12,
        e.clientX - rect.left - rect.width / 2,
        e.clientY - rect.top - rect.height / 2
      );
    }
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, []);

  useEffect(() => {
    const star = selected && sky.byId.get(selected);
    if (!star) return;
    setCam((prev) => {
      const x = star.x * s + prev.x;
      const y = star.y * s + prev.y;
      if (Math.abs(x) < w / 2 - 18 && Math.abs(y) < h / 2 - 18) return prev;
      return { ...prev, x: -star.x * s, y: -star.y * s };
    });
  }, [selected, sky, w, h]); // Keep manual pan/zoom free after the initial selection.

  // Layer 1: Static base canvas (galaxy, orbits, overview links, stars, labels). Never redraws on hover!
  useLayoutEffect(() => {
    if (!w || !h || !inView) return;
    const c = base.current!.getContext("2d")!;
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, w, h);

    const ox = w / 2 + cam.x;
    const oy = h / 2 + cam.y;
    c.save();
    c.translate(ox, oy);
    c.scale(s, s);
    c.globalAlpha = stableFocus || searching ? 0.56 : 0.92;
    c.drawImage(texture, -450, -350, 900, 700);
    if (sky.stars.length) drawOrbits(c, s, light);
    c.restore();

    const family = stableFocus ? (sky.links.get(stableFocus) || []).slice(0, 18) : [];
    const familySet = new Set(family);
    const near = new Set(family.flatMap((e) => [e.source, e.target]));
    const pulses: PulseArc[] = [];
    const project = (star: Star) => ({ x: ox + star.x * s, y: oy + star.y * s });

    if (links) {
      for (const e of new Set([...sky.overview, ...family])) {
        const from = sky.byId.get(e.source);
        const to = sky.byId.get(e.target);
        if (!from || !to) continue;
        const strong = familySet.has(e);
        const a = project(from);
        const b = project(to);
        if (
          Math.max(a.x, b.x) < -30 ||
          Math.min(a.x, b.x) > w + 30 ||
          Math.max(a.y, b.y) < -30 ||
          Math.min(a.y, b.y) > h + 30
        ) {
          continue;
        }
        const mid = {
          x: (a.x + b.x) / 2 - (b.y - a.y) * 0.09,
          y: (a.y + b.y) / 2 + (b.x - a.x) * 0.09,
        };
        const bothVisible = visible.has(from.id) && visible.has(to.id);
        const color = kinds[from.kind][theme];
        const ink = e.kind === "fusion" ? "#0c897d" : e.kind === "semantic" ? "#327ab1" : "#317fa1";
        c.globalAlpha = strong
          ? 0.92
          : !bothVisible || stableFocus
          ? 0.048
          : e.kind === "fusion"
          ? (light ? 0.37 : 0.64)
          : (light ? 0.22 : 0.16) + e.weight * 0.12;
        c.lineWidth = strong ? 1.55 : 0.85;
        c.strokeStyle = light ? (strong ? "#126e9a" : ink) : (strong ? "#aef8ff" : color);
        c.beginPath();
        c.moveTo(a.x, a.y);
        c.quadraticCurveTo(mid.x, mid.y, b.x, b.y);
        c.stroke();
        if (strong || (!stableFocus && bothVisible && pulses.length < 12)) {
          pulses.push({ a, b, mid, color: light ? ink : color, strong });
        }
      }
    }

    const grid = new StarGrid(w);
    const priority: ScreenStar[] = [];
    const points: ScreenStar[] = [];
    const pointById = new Map<string, ScreenStar>();
    const density = Math.min(1, Math.sqrt(540 / Math.max(1, sky.stars.length)));
    const radiusScale = clamp(Math.sqrt(s), 0.78, 1.65);
    const sparks: ScreenStar[] = [];

    for (const star of sky.stars) {
      const { id } = star;
      const { x, y } = project(star);
      if (x < -28 || y < -28 || x > w + 28 || y > h + 28) continue;
      const color = kinds[star.kind][theme];
      const active = stableFocus === id || selected === id || picked.has(id);
      const hit = visible.has(id);
      const bright = active || near.has(id) || (hit && searching);
      const opacity = bright ? 1 : !hit ? 0.11 : stableFocus ? 0.34 : 0.95;
      c.globalAlpha = opacity;
      const r = Math.max(
        0.98,
        (star.r + (light ? 0.45 : 0) + (active ? 2.3 : bright ? 1 : 0)) * radiusScale * (active ? 1 : density)
      );
      const ss: ScreenStar = { x, y, star, r, color };
      pointById.set(id, ss);

      if (hit || active || near.has(id)) {
        grid.add(ss);
        // Incoming stars are already ranked. Partition while projecting instead of sorting again.
        if (labels) {
          if (id === stableFocus) priority.unshift(ss);
          else if (picked.has(id)) priority.push(ss);
          else if (!stableFocus && hit) points.push(ss);
        }
        if (sparks.length < 42 && (bright || !stableFocus)) sparks.push(ss);
        if (r > 1.2) {
          if (light) c.globalAlpha = opacity * (bright ? 0.58 : 0.32);
          drawGlow(c, x, y, color, r * (bright ? 6.4 : 4.6));
          if (light) c.globalAlpha = opacity;
        }
        if (r > 3.5) {
          drawFlare(c, x, y, color, r * 3.4);
        }
      }
      if (light && r > 1.4) dot(c, x, y, r + 0.9, "#ffffffec");
      dot(c, x, y, r, color);
      if (!light || r > 2.8) dot(c, x, y, r * (light ? 0.36 : 0.56), "#f7ffff");
      if (active || near.has(id) || (star.item.pinned && hit)) {
        c.lineWidth = picked.has(id) ? 2 : 1;
        dot(c, x, y, r + 4.2, picked.has(id) ? (light ? "#b85800" : "#ffcb78") : color + "d8", true);
        if (active) {
          c.lineWidth = 1;
          dot(c, x, y, r + 8.5, color + "64", true);
        }
      }
    }

    c.globalAlpha = 1;
    const ordered = priority.length ? priority.concat(points) : points;
    const rendered = labels ? labelNodes(c, ordered, grid, w, h, stableFocus, picked, cam.zoom, light) : [];
    hits.current = { grid, labels: rendered };
    fxState.current = { sparks, pulses, pointById, ox, oy, s };
  }, [w, h, dpr, cam, theme, light, texture, s, sky, visible, picked, stableFocus, selected, labels, links, searching, inView]);

  // Layer 2: Lightweight FX & Hover Constellation overlay canvas.
  useLayoutEffect(() => {
    if (!w || !h || !inView) return;
    const motion = fx.current!.getContext("2d")!;
    motion.setTransform(dpr, 0, 0, dpr, 0, 0);

    const { sparks, pulses, pointById, ox, oy, s: curScale } = fxState.current;
    const hoverStar = hovered;
    const hoverFamily = hoverStar && links ? (sky.links.get(hoverStar.id) || []).slice(0, 18) : [];
    const hoverPulses: PulseArc[] = [];
    const hoverNeighbors: ScreenStar[] = [];

    if (hoverStar) {
      const seenNear = new Set<string>([hoverStar.id]);
      for (const e of hoverFamily) {
        const from = sky.byId.get(e.source);
        const to = sky.byId.get(e.target);
        if (!from || !to) continue;
        const a = { x: ox + from.x * curScale, y: oy + from.y * curScale };
        const b = { x: ox + to.x * curScale, y: oy + to.y * curScale };
        const mid = {
          x: (a.x + b.x) / 2 - (b.y - a.y) * 0.09,
          y: (a.y + b.y) / 2 + (b.x - a.x) * 0.09,
        };
        hoverPulses.push({ a, b, mid, color: hoverColor, strong: true });
        const peerId = e.source === hoverStar.id ? e.target : e.source;
        if (!seenNear.has(peerId)) {
          seenNear.add(peerId);
          const peerScreen = pointById.get(peerId);
          if (peerScreen) hoverNeighbors.push(peerScreen);
        }
      }
    }

    const drawFrame = (t: number, animated: boolean) => {
      motion.clearRect(0, 0, w, h);

      // 1. Ambient starlight breathing & flow pulses
      if (animated) {
        for (const p of sparks) {
          motion.globalAlpha = (light ? 0.48 : 1) * (0.28 + 0.24 * Math.sin(t / 840 + p.star.phase));
          drawGlow(motion, p.x, p.y, p.color, 5.8 * p.r);
        }
        const activePulses = hoverPulses.length ? hoverPulses : pulses;
        for (let i = 0; i < activePulses.length; i++) {
          const { a, b, mid, color, strong } = activePulses[i];
          const f = (t / (strong ? 2300 : 3300) + i * 0.37) % 1;
          const g = 1 - f;
          const px = a.x * g * g + mid.x * 2 * g * f + b.x * f * f;
          const py = a.y * g * g + mid.y * 2 * g * f + b.y * f * f;
          motion.globalAlpha = Math.sin(f * Math.PI) * (strong || stableFocus ? 0.96 : 0.68);
          drawGlow(motion, px, py, color, strong ? 7.5 : 5.5);
          dot(motion, px, py, strong ? 1.55 : 1.25, light ? color : "#ffffff");
        }
      }

      // 2. Zero-lag Hover Constellation & Orbital Telemetry Reticle (drawn even when paused!)
      if (hoverStar) {
        const hs = pointById.get(hoverStar.id) || {
          x: ox + hoverStar.x * curScale,
          y: oy + hoverStar.y * curScale,
          star: hoverStar,
          r: 4.5,
        };
        if (hoverPulses.length) {
          motion.lineWidth = 1.65;
          motion.strokeStyle = light ? "#0d759a" : "#b4faff";
          motion.globalAlpha = 0.88;
          for (const arc of hoverPulses) {
            motion.beginPath();
            motion.moveTo(arc.a.x, arc.a.y);
            motion.quadraticCurveTo(arc.mid.x, arc.mid.y, arc.b.x, arc.b.y);
            motion.stroke();
          }
        }
        for (const nb of hoverNeighbors) {
          motion.globalAlpha = light ? 0.36 : 0.86;
          drawGlow(motion, nb.x, nb.y, nb.color, nb.r * 5.2);
          motion.globalAlpha = 0.86;
          motion.lineWidth = 1.1;
          dot(motion, nb.x, nb.y, nb.r + 4.2, nb.color + "cc", true);
        }

        // Hovered star luminous halo + diffraction flare + segmented orbital reticle
        motion.globalAlpha = light ? 0.52 : 1;
        drawGlow(motion, hs.x, hs.y, hoverColor, Math.max(18, hs.r * 7.2));
        motion.globalAlpha = 1;
        drawFlare(motion, hs.x, hs.y, hoverColor, Math.max(16, hs.r * 4.2));
        if (light) dot(motion, hs.x, hs.y, hs.r + 2.5, "#ffffff");
        dot(motion, hs.x, hs.y, hs.r + 1.4, hoverColor);
        dot(motion, hs.x, hs.y, (hs.r + 1.4) * 0.56, "#ffffff");

        const rot = animated ? t / 2400 : 0.4;
        const ringR = hs.r + 9.5;
        motion.save();
        motion.translate(hs.x, hs.y);
        motion.rotate(rot);
        motion.lineWidth = 1.25;
        motion.strokeStyle = hoverColor + "d8";
        motion.setLineDash([5, 5]);
        motion.beginPath();
        motion.arc(0, 0, ringR, 0, tau);
        motion.stroke();
        motion.setLineDash([]);
        motion.strokeStyle = light ? "#237394a0" : "#e0fbff88";
        motion.lineWidth = 1;
        motion.beginPath();
        motion.arc(0, 0, ringR + 4.5, 0, Math.PI * 0.36);
        motion.stroke();
        motion.beginPath();
        motion.arc(0, 0, ringR + 4.5, Math.PI, Math.PI * 1.36);
        motion.stroke();
        motion.restore();
      }

      // 3. Recent fused memory birth ripple
      if (animated && recentFusedId) {
        const age = (t - birth.current) / 1800;
        const added = age > 0 && age < 1 ? sky.byId.get(recentFusedId) : null;
        if (added) {
          const px = ox + added.x * curScale;
          const py = oy + added.y * curScale;
          motion.globalAlpha = 1 - age;
          motion.lineWidth = 1.6;
          dot(motion, px, py, 8 + 62 * age, kinds[added.kind][theme], true);
          motion.globalAlpha = (1 - age) * 0.55;
          dot(motion, px, py, 4 + 34 * age, light ? "#227f9a" : "#e6ffff", true);
        }
      }
      motion.globalAlpha = 1;
    };

    if (paused) {
      drawFrame(performance.now(), false);
      return;
    }

    // Sleep between frames instead of checking every display refresh (up to 240 Hz).
    // Preserve the faster cadence while inspecting connections or playing a fusion ripple.
    const rippleEnd = recentFusedId && sky.byId.has(recentFusedId) ? birth.current + 1800 : 0;
    let timer = 0;
    let request = 0;
    function animate(t: number) {
      drawFrame(t, true);
      const ripple = t < rippleEnd;
      if (!sparks.length && !pulses.length && !hoverStar && !ripple) return;
      const fps = hoverStar || ripple || stableFocus ? 30 : 15;
      timer = window.setTimeout(() => {
        request = requestAnimationFrame(animate);
      }, 1000 / fps - 6);
    }
    animate(performance.now());
    return () => {
      window.clearTimeout(timer);
      cancelAnimationFrame(request);
    };
  }, [w, h, dpr, cam, sky, visible, picked, stableFocus, selected, searching, paused, inView, links, hovered, hoverColor, theme, light, recentFusedId]);

  const hitAt = ({ x, y }: Point) => {
    const label = hits.current?.labels.find(
      (l) => x >= l.x && x <= l.x + l.width && y >= l.y && y <= l.y + 24
    );
    return label?.star ?? hits.current?.grid.nearest(x, y) ?? null;
  };

  const pointer = (e: React.PointerEvent) => {
    const rect = e.currentTarget.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  };

  const size = { width: Math.round(w * dpr), height: Math.round(h * dpr) };
  const control = (title: string, action: () => void, icon: React.ReactNode, pressed?: boolean) => (
    <button type="button" aria-label={title} title={title} aria-pressed={pressed} onClick={action}>
      {icon}
    </button>
  );

  return (
    <>
      <div className="sky-map" ref={box}>
        <canvas
          ref={base}
          {...size}
          aria-label="记忆星图，可拖动和缩放，也可通过右侧记忆列表选择节点"
          style={{ cursor: hovered ? "pointer" : selecting ? "crosshair" : "grab" }}
          onPointerDown={(e) => {
            if (e.button !== 0 || !e.isPrimary) return;
            e.currentTarget.setPointerCapture(e.pointerId);
            drag.current = { start: pointer(e), origin: cam, moved: false, id: e.pointerId };
          }}
          onPointerMove={(e) => {
            const p = pointer(e);
            const d = drag.current;
            if (d) {
              if (d.id !== e.pointerId) return;
              const dx = p.x - d.start.x;
              const dy = p.y - d.start.y;
              if (dx * dx + dy * dy > 16) d.moved = true;
              if (d.moved) {
                setHover(null);
                d.pending = { x: d.origin.x + dx, y: d.origin.y + dy };
                if (!panRaf.current) {
                  panRaf.current = requestAnimationFrame(() => {
                    panRaf.current = 0;
                    const pending = drag.current?.pending;
                    if (pending) {
                      setCam((prev) => ({ ...prev, x: pending.x, y: pending.y }));
                    }
                  });
                }
              }
            } else {
              const hit = hitAt(p);
              if (hover?.id !== hit?.id) {
                setHover(hit ? { ...p, id: hit.id } : null);
              }
            }
          }}
          onPointerLeave={() => setHover(null)}
          onLostPointerCapture={() => {
            drag.current = null;
          }}
          onPointerUp={(e) => {
            if (drag.current?.id !== e.pointerId) return;
            if (!drag.current.moved) onPick(hitAt(pointer(e)), e.shiftKey);
            setHover(null);
            drag.current = null;
          }}
        />
        <canvas ref={fx} {...size} aria-hidden="true" />
        {hover && hovered && (
          <div
            className="sky-tooltip"
            style={
              {
                left: clamp(hover.x + 18, 8, Math.max(8, w - 298)),
                top: clamp(hover.y + 18, 8, Math.max(8, h - 172)),
                "--tip-tint": hoverColor,
              } as React.CSSProperties
            }
          >
            <div className="sky-tooltip-head" style={{ color: hoverColor }}>
              <i style={{ background: hoverColor }} />
              <span>
                {getKindLabel(hovered.item)} · {spaceNames.get(hovered.item.space_id) || hovered.item.space_id} ·{" "}
                {hovered.item.recorded_at.slice(0, 10)}
              </span>
            </div>
            <p>{hovered.item.summary || hovered.item.verbatim_quote}</p>
            <small>
              {hovered.item.curation_status_label || hovered.item.keywords.slice(0, 2).join(" · ")}
              {hovered.item.importance != null && " · 重要度 " + Math.round(hovered.item.importance * 100) + "%"}
              {hovered.item.fusion && " · " + hovered.item.fusion.source_ids.length + " 条来源"}
            </small>
          </div>
        )}
      </div>
      <div className="sky-controls" role="group" aria-label="星图控制">
        {control("缩小", () => zoomBy(1 / 1.2), <Minus />)}
        <button className="sky-percent" title="重置视角" onClick={() => setCam(fresh)}>
          {Math.round(cam.zoom * 100)}%
        </button>
        {control("放大", () => zoomBy(1.2), <Plus />)}
        {control("重置视角", () => setCam(fresh), <Focus />)}
        <i />
        {control("显示标签", () => setLabels(!labels), <Tags />, labels)}
        {control("显示关联", () => setLinks(!links), <Waypoints />, links)}
        {control(paused ? "继续动效" : "暂停动效", () => setPaused(!paused), paused ? <Play /> : <Pause />)}
        <i />
        {control(immersive ? "退出全屏星图" : "全屏星图", onImmersive, immersive ? <Shrink /> : <Expand />)}
      </div>
    </>
  );
}
