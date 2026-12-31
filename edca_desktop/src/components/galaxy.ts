import { disk, randomStream, tau } from "./constellation";

const galaxyTiles = new Map<boolean, HTMLCanvasElement>();

// Only the faint, non-interactive nebula & dust are procedural. Cached once per theme
// so switching spaces or tabs never regenerates 58,000+ dust points.
export function galaxyTexture(light = false): HTMLCanvasElement {
  const cached = galaxyTiles.get(light);
  if (cached) return cached;
  const tile = document.createElement("canvas");
  tile.width = 1800;
  tile.height = 1400;
  const c = tile.getContext("2d")!;
  c.translate(900, 700);
  c.scale(2, 2);
  // Layer transparent pigment over a pale sky. Additive light would wash it out.
  c.globalCompositeOperation = light ? "source-over" : "lighter";
  const rand = randomStream("edca-milky-way");
  const noise = () => rand() + rand() + rand() + rand() - 2;
  const plume = (x: number, y: number, r: number, color: string, alpha: number) => {
    const g = c.createRadialGradient(x, y, 0, x, y, r);
    g.addColorStop(0, color);
    g.addColorStop(0.42, color + "64");
    g.addColorStop(0.76, color + "1c");
    g.addColorStop(1, color + "00");
    c.globalAlpha = alpha;
    c.fillStyle = g;
    c.fillRect(x - r, y - r, r * 2, r * 2);
  };

  // A tilted atmospheric wash and a brighter center.
  c.save();
  c.rotate(-0.28);
  c.scale(1, 0.64);
  plume(0, 0, 445, light ? "#c2e2ff" : "#153b78", 0.44);
  plume(-122, 10, 278, light ? "#b6b5ff" : "#4c35a6", 0.25);
  plume(148, -12, 268, light ? "#73e1eb" : "#0f6e94", 0.31);
  plume(28, 72, 210, light ? "#fcfdff" : "#1d4e89", 0.16);
  c.restore();

  // Four logarithmic spiral nebula arms with layered starlight dust
  const armColors = light
    ? ["#27becd", "#5b92ee", "#9082e5", "#389bda"]
    : ["#58d4ff", "#6e8bff", "#9c7aff", "#3fa3ff"];
  for (let arm = 0; arm < 4; arm++) {
    const bright = arm % 2 === 0;
    const armColor = armColors[arm];
    const offset = (arm * tau) / 4 + 1.32;
    for (let j = 0; j < 205; j++) {
      const r = 0.08 + rand() * 1.02;
      const angle = offset - r * 5.12 + 0.13 * Math.sin(r * 16 + arm) + noise() * 0.16;
      const p = disk(r, angle);
      plume(
        p.x,
        p.y,
        9 + rand() * 48,
        armColor,
        (bright ? 0.115 : 0.056) * (1 - r * 0.7) * Math.min(1, r * 4.3)
      );
    }
    for (let j = 0; j < 14600; j++) {
      const r = 0.052 + rand() * 1.1;
      const angle = offset - r * 5.12 + 0.13 * Math.sin(r * 16 + arm) + noise() * (j % 4 ? 0.31 : 1.38);
      const p = disk(r, angle);
      const size = 0.32 + rand() ** 5 * 1.38;
      // Subtle cool-white & faint warm core dust accents
      c.fillStyle = light
        ? j % 4 ? "#ffffff" : "#5999cd"
        : r < 0.26 && j % 17 === 0 ? "#ffe7c2" : j % 3 ? armColor : "#e6f3ff";
      c.globalAlpha =
        (bright ? 0.65 : 0.4) * (1 - r * 0.67) * Math.min(1, r * 4.1) * (0.2 + rand() * 0.8);
      c.fillRect(p.x + noise() * 12, p.y + noise() * 12, size, size);
    }
  }

  // Luminous core bloom with crisp warm-white pinpoint nucleus
  c.rotate(-0.28);
  c.scale(1, 0.64);
  plume(0, 0, 142, light ? "#f3fbff" : "#5ec2ff", light ? 0.4 : 0.25);
  plume(0, 0, 66, light ? "#fffefa" : "#8de0ff", light ? 0.8 : 0.34);
  plume(0, 0, 26, light ? "#ffffff" : "#e8f6ff", 0.66);
  plume(0, 0, 10, "#fff8ec", 0.48);

  galaxyTiles.set(light, tile);
  return tile;
}

export function drawOrbits(c: CanvasRenderingContext2D, scale: number, light = false) {
  c.save();
  c.rotate(-0.28);

  // Subtle inner reference ellipse
  c.lineWidth = 0.75 / scale;
  c.strokeStyle = light ? "#3877a434" : "#7dd3fc16";
  c.setLineDash([1.5 / scale, 8 / scale]);
  c.beginPath();
  c.ellipse(0, 0, 224, 150, 0, 0, tau);
  c.stroke();

  // Primary dashed orbit
  c.lineWidth = 0.85 / scale;
  c.strokeStyle = light ? "#23779f66" : "#80d4ff36";
  c.setLineDash([2.2 / scale, 6 / scale]);
  c.beginPath();
  c.ellipse(0, 0, 365, 244, 0, 0, tau);
  c.stroke();

  // Outer calibrated astrolabe ring
  c.setLineDash([]);
  c.strokeStyle = light ? "#4280aa45" : "#7bcafa22";
  c.beginPath();
  c.ellipse(0, 0, 386, 259, 0, 0, tau);
  c.stroke();

  for (let i = 0; i < 180; i++) {
    const a = (tau * i) / 180;
    const major = i % 15 === 0;
    const l = major ? 8.5 : 3;
    c.strokeStyle = light
      ? major ? "#28729499" : "#4b85ad68"
      : major ? "#9fe3ff7a" : "#8ebff12a";
    c.lineWidth = (major ? 0.95 : 0.7) / scale;
    const ca = Math.cos(a);
    const sa = Math.sin(a);
    c.beginPath();
    c.moveTo(386 * ca, 259 * sa);
    c.lineTo((386 + l) * ca, (259 + l) * sa);
    c.stroke();
    if (i % 30 === 0) {
      const nx = 365 * ca;
      const ny = 244 * sa;
      c.fillStyle = light ? "#52bac438" : "#63e8da30";
      c.beginPath();
      c.arc(nx, ny, 4.2 / scale, 0, tau);
      c.fill();
      c.fillStyle = light ? "#2a80a2" : "#b8eeff";
      c.beginPath();
      c.arc(nx, ny, 1.55 / scale, 0, tau);
      c.fill();
    }
  }
  c.restore();
}
