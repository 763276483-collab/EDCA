import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Expand, Focus, Minus, Pause, Play, Plus, Shrink, Tags, Waypoints } from "lucide-react";
import { getKindLabel, Sky, Star, tau } from "./constellation";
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
type ScreenStar = Point & { star: Star; r: number };
const fresh = { x: 0, y: 0, zoom: 1 };
const clamp = (n: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, n));
const glow = (c: CanvasRenderingContext2D, x: number, y: number, color: string, r: number) => {
  const g = c.createRadialGradient(x, y, 0, x, y, r);
  g.addColorStop(0, color + "ec");
  g.addColorStop(0.22, color + "66");
  g.addColorStop(0.52, color + "1b");
  g.addColorStop(1, color + "00");
  c.fillStyle = g;
  c.fillRect(x - r, y - r, r * 2, r * 2);
};
function dot(c: CanvasRenderingContext2D, x: number, y: number, r: number, color: string, ring = false) {
  c.beginPath();
  c.arc(x, y, r, 0, tau);
  if (ring) { c.strokeStyle = color; c.stroke(); }
  else { c.fillStyle = color; c.fill(); }
}

function labelNodes(c: CanvasRenderingContext2D, points: ScreenStar[], w: number, h: number, focus: string | null,
                    visible: Set<string>, picked: Set<string>, zoom: number) {
  const labels: Label[] = [];
  const used = new Set<string>();
  const marked: Point[] = [];
  const ordered = (focus || picked.size) ? [...points].sort((a, b) =>
    Number(b.star.id === focus) - Number(a.star.id === focus) ||
    Number(picked.has(b.star.id)) - Number(picked.has(a.star.id))) : points;
  const limit = clamp(Math.round(w * h / 82000 * Math.sqrt(zoom)), 3, 10);
  c.font = '500 12px "Inter Variable", "Microsoft YaHei UI", sans-serif';
  c.textBaseline = "middle";
  for (const p of ordered) {
    const { item, id, color } = p.star;
    if (id !== focus && !picked.has(id) && (!visible.has(id) || focus)) continue;
    if (!focus && !picked.has(id) && marked.some(q => Math.hypot(q.x - p.x, q.y - p.y) < Math.min(w, h) * 0.25)) continue;
    const raw = [item.fusion?.topic, ...(item.keywords || []), ...(item.entities || [])]
      .find(t => t && t.trim().length > 1 && t.length <= 24 && !used.has(t.trim()) && !/[\\/\r\n]/.test(t));
    if (!raw) continue;
    const text = raw.length > 12 ? raw.slice(0, 11) + "…" : raw.trim();
    if (used.has(text)) continue;
    const width = Math.ceil(c.measureText(text).width) + 20;
    const dx = p.x >= w / 2 ? 1 : -1, dy = p.y >= h / 2 ? 1 : -1;
    for (const [u, v] of [[dx, dy], [dx, -dy], [-dx, dy], [-dx, -dy]]) {
      const y = Math.round(p.y + v * 29 - 12);
      const x = Math.round(p.x + u * 23 - (u < 0 ? width : 0));
      if (x < 7 || x + width > w - 7 || y < 8 || y + 24 > h - 6) continue;
      if (labels.some(l => Math.abs(l.y - y) < 58 && l.x < x + width + 36 && x < l.x + l.width + 36)) continue;
      if (points.some(q => q !== p && (q.star.rank > 2 || q.star.id === focus) &&
        q.x > x - 8 && q.x < x + width + 8 && q.y > y - 8 && q.y < y + 32)) continue;
      c.lineWidth = 1;
      c.beginPath();
      c.moveTo(p.x, p.y);
      c.lineTo(p.x + 16 * u, y + 12);
      c.lineTo(u > 0 ? x : x + width, y + 12);
      c.strokeStyle = color + "af";
      c.stroke();
      dot(c, p.x, p.y, p.r + 3.5, color + "cb", true);
      c.beginPath();
      c.roundRect(x + 0.5, y + 0.5, width, 24, 6);
      c.fillStyle = "#071321ec";
      c.fill();
      c.strokeStyle = color + "66";
      c.stroke();
      c.fillStyle = "#e9f6ff";
      c.fillText(text, x + 10, y + 12.5);
      labels.push({ x, y, width, star: p.star });
      marked.push(p);
      used.add(text);
      break;
    }
    if (labels.length >= limit) break;
  }
  return labels;
}

export function StarMap({ sky, visible, picked, selected, preview, selecting, onPick, immersive, onImmersive,
                          recentFusedId, spaceNames, searching }: Props) {
  const box = useRef<HTMLDivElement>(null);
  const base = useRef<HTMLCanvasElement>(null);
  const fx = useRef<HTMLCanvasElement>(null);
  const hits = useRef<{ points: ScreenStar[]; labels: Label[] }>({ points: [], labels: [] });
  const drag = useRef<{ start: Point; origin: Point; moved: boolean; id: number } | null>(null);
  const [bounds, setBounds] = useState({ w: 0, h: 0, dpr: 1 });
  const [cam, setCam] = useState(fresh);
  const [hover, setHover] = useState<(Point & { id: string }) | null>(null);
  const [labels, setLabels] = useState(true);
  const [links, setLinks] = useState(true);
  const [paused, setPaused] = useState(() => window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const [inView, setInView] = useState(!document.hidden);
  const texture = useMemo(galaxyTexture, []);
  const { w, h, dpr } = bounds;
  const hovered = hover && sky.byId.get(hover.id);
  useEffect(() => setHover(null), [sky, visible]);
  const focus = hovered?.id || preview || selected;
  const fit = Math.max(0.1, Math.min(w / 810, h / 585));
  const s = fit * cam.zoom;
  const birth = useRef(0);
  useEffect(() => { if (recentFusedId) birth.current = performance.now(); }, [recentFusedId]);

  useLayoutEffect(() => {
    const el = box.current!;
    const ro = new ResizeObserver(() => setBounds({
      w: el.clientWidth, h: el.clientHeight, dpr: Math.min(2, window.devicePixelRatio || 1),
    }));
    ro.observe(el);
    const visibility = () => setInView(!document.hidden);
    document.addEventListener("visibilitychange", visibility);
    return () => { ro.disconnect(); document.removeEventListener("visibilitychange", visibility); };
  }, []);

  function zoomBy(factor: number, x = 0, y = 0) {
    setHover(null);
    setCam(prev => {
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
      zoomBy(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX - rect.left - rect.width / 2, e.clientY - rect.top - rect.height / 2);
    }
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, []);

  useEffect(() => {
    const star = selected && sky.byId.get(selected);
    if (!star) return;
    setCam(prev => {
      const x = star.x * s + prev.x, y = star.y * s + prev.y;
      if (Math.abs(x) < w / 2 - 18 && Math.abs(y) < h / 2 - 18) return prev;
      return { ...prev, x: -star.x * s, y: -star.y * s };
    });
  }, [selected, sky, w, h]); // Keep manual pan/zoom free after the initial selection.

  useLayoutEffect(() => {
    if (!w || !h) return;
    const c = base.current!.getContext("2d")!;
    const motion = fx.current!.getContext("2d")!;
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    motion.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, w, h);
    motion.clearRect(0, 0, w, h);
    const ox = w / 2 + cam.x, oy = h / 2 + cam.y;
    c.save();
    c.translate(ox, oy);
    c.scale(s, s);
    c.globalAlpha = focus || searching ? 0.57 : 0.91;
    c.drawImage(texture, -450, -350, 900, 700);
    if (sky.stars.length) drawOrbits(c, s);
    c.restore();

    const family = focus ? (sky.links.get(focus) || []).slice(0, 18) : [];
    const near = new Set(family.flatMap(e => [e.source, e.target]));
    const pulses: Array<{ a: Point; b: Point; mid: Point; color: string }> = [];
    const project = (star: Star) => ({ x: ox + star.x * s, y: oy + star.y * s });
    if (links) for (const e of new Set([...sky.overview, ...family])) {
      const from = sky.byId.get(e.source), to = sky.byId.get(e.target);
      if (!from || !to) continue;
      const strong = family.includes(e);
      const a = project(from), b = project(to);
      if (Math.max(a.x, b.x) < -30 || Math.min(a.x, b.x) > w + 30 ||
          Math.max(a.y, b.y) < -30 || Math.min(a.y, b.y) > h + 30) continue;
      const mid = { x: (a.x + b.x) / 2 - (b.y - a.y) * 0.09, y: (a.y + b.y) / 2 + (b.x - a.x) * 0.09 };
      const light = visible.has(from.id) && visible.has(to.id);
      c.globalAlpha = strong ? 0.94 : !light || focus ? 0.048 : e.kind === "fusion" ? 0.62 : 0.15 + e.weight * 0.12;
      c.lineWidth = strong ? 1.6 : 0.85;
      c.strokeStyle = strong ? "#b4faff" : from.color;
      c.beginPath();
      c.moveTo(a.x, a.y);
      c.quadraticCurveTo(mid.x, mid.y, b.x, b.y);
      c.stroke();
      if (strong || (!focus && light && pulses.length < 12)) pulses.push({ a, b, mid, color: from.color });
    }
    const points: ScreenStar[] = [];
    const density = Math.min(1, Math.sqrt(540 / Math.max(1, sky.stars.length)));
    const sparks: ScreenStar[] = [];
    for (const star of sky.stars) {
      const { id, color } = star;
      const { x, y } = project(star);
      if (x < -28 || y < -28 || x > w + 28 || y > h + 28) continue;
      const active = focus === id || selected === id || picked.has(id);
      const hit = visible.has(id);
      const bright = active || near.has(id) || (hit && searching);
      c.globalAlpha = bright ? 1 : !hit ? 0.11 : focus ? 0.35 : 0.94;
      const r = Math.max(0.96, (star.r + (active ? 2.3 : bright ? 1 : 0)) *
        clamp(Math.sqrt(s), 0.78, 1.65) * (active ? 1 : density));
      if (hit || active || near.has(id)) {
        points.push({ x, y, star, r });
        if (sparks.length < 42 && (bright || !focus)) sparks.push({ x, y, star, r });
        if (r > 1.25) glow(c, x, y, color, r * (bright ? 6 : 4.4));
        if (r > 3.6) {
          c.fillStyle = color + "7f";
          c.fillRect(x - r * 3, y - 0.45, r * 6, 0.9);
          c.fillRect(x - 0.45, y - r * 2.3, 0.9, r * 4.6);
        }
      }
      dot(c, x, y, r, color);
      dot(c, x, y, r * 0.57, "#f8ffff");
      if (active || near.has(id) || (star.item.pinned && hit)) {
        c.lineWidth = picked.has(id) ? 2 : 1;
        dot(c, x, y, r + 4, picked.has(id) ? "#ffcb78" : color, true);
        if (active) dot(c, x, y, r + 8, color + "71", true);
      }
    }
    c.globalAlpha = 1;
    // Hover should never move a label out from under the pointer.
    const rendered = labels ? labelNodes(c, points, w, h, selected || preview, visible, picked, cam.zoom) : [];
    hits.current = { points, labels: rendered };

    // The full graph stays cached while only a small set of light pulses moves.
    if (paused || !inView || !points.length) return;
    let request = 0, last = -100;
    function animate(t: number) {
      request = requestAnimationFrame(animate);
      if (t - last < 1000 / 30 - 1) return;
      last = t;
      motion.clearRect(0, 0, w, h);
      for (const p of sparks) {
        motion.globalAlpha = 0.34 + 0.26 * Math.sin(t / 810 + p.star.phase);
        glow(motion, p.x, p.y, p.star.color, 6 * p.r);
      }
      pulses.forEach(({ a, b, mid, color }, i) => {
        const f = (t / 3300 + i * 0.38) % 1, g = 1 - f;
        const x = a.x * g * g + mid.x * 2 * g * f + b.x * f * f;
        const y = a.y * g * g + mid.y * 2 * g * f + b.y * f * f;
        motion.globalAlpha = Math.sin(f * Math.PI) * (focus ? 1 : 0.7);
        glow(motion, x, y, color, 6);
        dot(motion, x, y, 1.35, "#ffffff");
      });
      const age = (t - birth.current) / 1800;
      const added = recentFusedId && age < 1 && sky.byId.get(recentFusedId);
      if (added && age > 0) {
        motion.globalAlpha = 1 - age;
        const p = project(added);
        dot(motion, p.x, p.y, 8 + 58 * age, added.color, true);
      }
    }
    request = requestAnimationFrame(animate);
    return () => cancelAnimationFrame(request);
  }, [w, h, dpr, cam, texture, s, sky, visible, picked, focus, preview, selected, paused, inView, labels, links, recentFusedId, searching]);

  const hitAt = ({ x, y }: Point) => {
    const label = hits.current.labels.find(l => x >= l.x && x <= l.x + l.width && y >= l.y && y <= l.y + 24);
    if (label) return label.star;
    let closest: Star | null = null, dist = 13;
    for (const p of hits.current.points) {
      const d = Math.hypot(p.x - x, p.y - y);
      if (d < dist) { dist = d; closest = p.star; }
    }
    return closest;
  };
  const pointer = (e: React.PointerEvent) => {
    const rect = e.currentTarget.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  };
  const size = { width: Math.round(w * dpr), height: Math.round(h * dpr) };
  const control = (title: string, action: () => void, icon: React.ReactNode, pressed?: boolean) =>
    <button type="button" aria-label={title} title={title} aria-pressed={pressed} onClick={action}>{icon}</button>;
  return <>
    <div className="sky-map" ref={box}>
      <canvas ref={base} {...size} aria-label="记忆星图，可拖动和缩放，也可通过右侧记忆列表选择节点"
        style={{ cursor: hovered ? "pointer" : selecting ? "crosshair" : "grab" }}
        onPointerDown={e => {
          if (e.button !== 0 || !e.isPrimary) return;
          e.currentTarget.setPointerCapture(e.pointerId);
          drag.current = { start: pointer(e), origin: cam, moved: false, id: e.pointerId };
        }}
        onPointerMove={e => {
          const p = pointer(e), d = drag.current;
          if (d) {
            if (d.id !== e.pointerId) return;
            const x = p.x - d.start.x, y = p.y - d.start.y;
            if (Math.hypot(x, y) > 4) d.moved = true;
            if (d.moved) { setHover(null); setCam({ ...cam, x: d.origin.x + x, y: d.origin.y + y }); }
          } else {
            const hit = hitAt(p);
            if (hover?.id !== hit?.id) setHover(hit ? { ...p, id: hit.id } : null);
          }
        }}
        onPointerLeave={() => setHover(null)}
        onLostPointerCapture={() => { drag.current = null; }}
        onPointerUp={e => {
          if (drag.current?.id !== e.pointerId) return;
          if (!drag.current.moved) onPick(hitAt(pointer(e)), e.shiftKey);
          setHover(null);
          drag.current = null;
        }} />
      <canvas ref={fx} {...size} aria-hidden="true" />
      {hover && hovered && <div className="sky-tooltip" style={{
        left: clamp(hover.x + 17, 6, w - 290), top: clamp(hover.y + 17, 6, h - 164),
      }}>
        <div style={{ color: hovered.color }}>{getKindLabel(hovered.item)} · {spaceNames.get(hovered.item.space_id) || hovered.item.space_id} · {hovered.item.recorded_at.slice(0, 10)}</div>
        <p>{hovered.item.summary || hovered.item.verbatim_quote}</p>
        <small>{hovered.item.curation_status_label || hovered.item.keywords.slice(0,2).join(" · ")} {hovered.item.importance != null && " · 重要度 " + Math.round(hovered.item.importance * 100) + "%"}{hovered.item.fusion && " · " + hovered.item.fusion.source_ids.length + " 条来源"}</small>
      </div>}
    </div>
    <div className="sky-controls" role="group" aria-label="星图控制">
      {control("缩小", () => zoomBy(1 / 1.2), <Minus />)}
      <button className="sky-percent" title="重置视角" onClick={() => setCam(fresh)}>{Math.round(cam.zoom * 100)}%</button>
      {control("放大", () => zoomBy(1.2), <Plus />)}
      {control("重置视角", () => setCam(fresh), <Focus />)}
      <i />
      {control("显示标签", () => setLabels(!labels), <Tags />, labels)}
      {control("显示关联", () => setLinks(!links), <Waypoints />, links)}
      {control(paused ? "继续动效" : "暂停动效", () => setPaused(!paused), paused ? <Play /> : <Pause />)}
      <i />
      {control(immersive ? "退出全屏星图" : "全屏星图", onImmersive, immersive ? <Shrink /> : <Expand />)}
    </div>
  </>;
}
