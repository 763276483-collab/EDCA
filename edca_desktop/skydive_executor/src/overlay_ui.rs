//! Unified single-process topmost layered overlay (Direct2D + DirectWrite) — Skydive visual style:
//! - Top floating luminous orb + frosted glass pill with live streaming typewriter text & Stop button
//! - Letter-by-letter on-screen typing (`draw_writing_text`) with soft trailing fade & sliding glowing dot
//! - Progressive stroke-by-stroke violet arrows, highlight frames, comet pointer trail & numbered badges
//! - Nearby frosted glass reply card (pinnable, copyable, closable, never steals keyboard focus)
//! - Excluded from screen captures via WDA_EXCLUDEFROMCAPTURE; supports negative multi-monitor coords.
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).
use crate::displays::{display_for_point, list as list_displays, Display, RectPx};
use crate::input_hook::{BallMotion, HitAction, HitZones};
use crate::protocol::{AnnotationSpec, HostEvent, OverlayPosition};
use anyhow::Result;
use std::mem::size_of;
use std::sync::mpsc::{channel, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use windows::core::{w, HSTRING};
use windows::Win32::Foundation::*;
use windows::Win32::Graphics::Direct2D::Common::*;
use windows::Win32::Graphics::Direct2D::*;
use windows::Win32::Graphics::DirectWrite::*;
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM;
use windows::Win32::Graphics::Gdi::*;
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows_numerics::{Matrix3x2, Vector2};

const CF_UNICODETEXT: u32 = 13;
const TYPE_CHARS_PER_SEC: f32 = 34.0;
const TYPE_SOFT_CHARS: f32 = 3.2;
const STROKE_ANIM_SEC: f32 = 0.34;
const INK_ANIM_SEC: f32 = 0.20;
// The stroke, waver and contrasting rims extend at most 14 logical px past the text.
const INK_PAD: f32 = 14.0;

#[derive(Clone, Debug, Default)]
pub struct BallState {
    pub visible: bool,
    pub state: String,
    pub transcript: String,
    pub action_label: String,
    pub show_stop: bool,
    pub continuous_mic: bool,
    pub display_index: usize,
    pub position: Option<OverlayPosition>,
    pub compact_idle: bool,
    pub action_btn_id: Option<String>,
    pub action_btn_label: Option<String>,
}

#[derive(Clone, Debug)]
pub struct ReplyCardState {
    pub card_id: String,
    pub anchor_rect: RectPx,
    pub position: Option<OverlayPosition>,
    pub title: String,
    pub body: String,
    pub pinned: bool,
    pub copyable: bool,
    pub diff_before: Option<String>,
    pub diff_after: Option<String>,
    pub confirm_action_id: Option<String>,
    pub streaming: bool,
    pub expanded: bool,
    pub status_badge: Option<String>,
    pub action_btn_id: Option<String>,
    pub action_btn_label: Option<String>,
}

#[derive(Clone, Debug, Default)]
pub struct OverlayModel {
    pub ball: BallState,
    pub annotations: Vec<AnnotationSpec>,
    pub reply_card: Option<ReplyCardState>,
}

/// Animation clocks kept on the render thread for smooth 60 FPS Skydive typing & stroke reveals.
struct AnimState {
    started: Instant,
    card_id: String,
    card_body: String,
    card_body_at: Instant,
    card_body_base: f32,
    annotations: Vec<AnnotationSpec>,
    ann_at: Instant,
}

impl Default for AnimState {
    fn default() -> Self {
        let now = Instant::now();
        Self {
            started: now,
            card_id: String::new(),
            card_body: String::new(),
            card_body_at: now,
            card_body_base: 0.0,
            annotations: Vec::new(),
            ann_at: now,
        }
    }
}

/// Pure helper: computes `(shown_chars, dot_alpha)` for Skydive letter-by-letter typing.
pub fn typewriter_progress(total_chars: usize, base_chars: f32, elapsed_sec: f32) -> (f32, f32) {
    if total_chars == 0 {
        return (0.0, 0.0);
    }
    let total = total_chars as f32;
    let raw_shown = base_chars + elapsed_sec.max(0.0) * TYPE_CHARS_PER_SEC;
    let shown = raw_shown.min(total + TYPE_SOFT_CHARS);
    let done_sec = ((raw_shown - total) / TYPE_CHARS_PER_SEC).max(0.0);
    let dot_alpha = if raw_shown < total {
        1.0
    } else {
        (1.0 - done_sec / 0.38).clamp(0.0, 1.0)
    };
    (shown, dot_alpha)
}

/// Pure helper: smooth ease-out cubic for stroke-by-stroke arrow/box reveals.
pub fn stroke_progress(elapsed_sec: f32) -> f32 {
    let t = (elapsed_sec / STROKE_ANIM_SEC).clamp(0.0, 1.0);
    1.0 - (1.0 - t).powi(3)
}

/// Three breathing progress dots (cosine wave from SayHand).
fn thinking_dots(elapsed_sec: f32) -> [f32; 3] {
    let phase = (elapsed_sec % 1.2) / 1.2;
    [0.0, 0.18, 0.36].map(|lag| {
        0.28 + 0.72 * (std::f32::consts::TAU * (phase - lag)).cos().max(0.0)
    })
}

impl AnimState {
    fn sync_from_model(&mut self, model: &OverlayModel, now: Instant) {
        if let Some(card) = &model.reply_card {
            if card.card_id != self.card_id || card.body != self.card_body {
                let common = if card.card_id == self.card_id {
                    common_prefix_chars(&self.card_body, &card.body) as f32
                } else {
                    0.0
                };
                self.card_id = card.card_id.clone();
                self.card_body = card.body.clone();
                self.card_body_base = common;
                self.card_body_at = now;
            }
        } else {
            self.card_id.clear();
            self.card_body.clear();
        }
        // A new target can have exactly the same serialized length. Pointer motion
        // and unrelated updates, however, must not restart a partially drawn ring.
        let strokes = |a: &&AnnotationSpec| !matches!(a, AnnotationSpec::VirtualCursor { .. });
        if self.annotations.iter().filter(strokes).ne(model.annotations.iter().filter(strokes)) {
            self.annotations.clone_from(&model.annotations);
            self.ann_at = now;
        }
    }

    fn needs_fast_tick(&self, model: &OverlayModel, now: Instant) -> bool {
        if !model.ball.visible && model.annotations.is_empty() && model.reply_card.is_none() {
            return false;
        }
        let card_typing = model.reply_card.is_some()
            && typewriter_progress(
                self.card_body.chars().count(),
                self.card_body_base,
                now.saturating_duration_since(self.card_body_at).as_secs_f32(),
            )
            .1 > 0.01;
        let ann_anim = !model.annotations.is_empty()
            && now.saturating_duration_since(self.ann_at).as_secs_f32() < STROKE_ANIM_SEC + 0.08;
        let active_orb = matches!(
            model.ball.state.as_str(),
            "listening" | "processing" | "executing"
        );
        card_typing || ann_anim || active_orb
    }
}

fn common_prefix_chars(a: &str, b: &str) -> usize {
    a.chars().zip(b.chars()).take_while(|(x, y)| x == y).count()
}

#[derive(Clone, Debug)]
pub struct ComputedLayout {
    pub bounds: RectPx,
    annotation_scales: Vec<f32>,
    pub ball_scale: f32,
    pub ball_compact: bool,
    pub ball_rect: Option<RectPx>,
    pub orb_rect: Option<RectPx>,
    pub stop_rect: Option<RectPx>,
    pub continuous_off_rect: Option<RectPx>,
    pub quick_fix_rect: Option<RectPx>,
    pub card_scale: f32,
    pub card_rect: Option<RectPx>,
    pub card_pin_rect: Option<RectPx>,
    pub card_copy_rect: Option<RectPx>,
    pub card_close_rect: Option<RectPx>,
    pub card_confirm_rect: Option<RectPx>,
    pub card_reject_rect: Option<RectPx>,
    pub hit_zones: Vec<(HitAction, RectPx)>,
}

pub fn clamp_rect_to_work(x: i32, y: i32, w: i32, h: i32, work: RectPx, margin: i32) -> RectPx {
    let cw = w.min((work.width() - margin * 2).max(180));
    let ch = h.min((work.height() - margin * 2).max(80));
    let cx = x.clamp(work.left + margin, (work.right - cw - margin).max(work.left + margin));
    let cy = y.clamp(work.top + margin, (work.bottom - ch - margin).max(work.top + margin));
    RectPx {
        left: cx,
        top: cy,
        right: cx + cw,
        bottom: cy + ch,
    }
}

fn ball_display_text(ball: &BallState) -> String {
    let status = ball.action_label.trim();
    let text = if ball.state == "followup" { "" } else { ball.transcript.trim() };
    let caption = match (status.is_empty(), text.is_empty()) {
        (false, false) => format!("{status} · {text}"),
        (false, true) => status.to_owned(),
        (true, false) => text.to_owned(),
        (true, true) if ball.state == "followup" => "可接着说".into(),
        (true, true) => "Skydive".into(),
    };
    caption.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn single_line(text: &str, width: i32, size: f32) -> String {
    let capacity = width as f32 / (size + 0.5);
    let mut used = 0.0;
    let mut end = 0;
    for (i, c) in text.char_indices() {
        if used + 1.0 <= capacity {
            end = i;
        }
        used += if c == ' ' { 0.35 } else if c.is_ascii_digit() { 0.65 } else { 1.0 };
        if used > capacity {
            return if capacity < 1.0 { String::new() } else { format!("{}…", &text[..end]) };
        }
    }
    text.to_owned()
}

fn ink_color(color: &str) -> D2D1_COLOR_F {
    let value = color.trim();
    let hex = value.strip_prefix('#').unwrap_or(value);
    let rgb = if hex.len() == 6 && hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        u32::from_str_radix(hex, 16).ok()
    } else {
        None
    }.unwrap_or_else(|| match value {
        "cyan" => 0x22d3ee,
        "violet" => 0x9461ff,
        "amber" => 0xffb020,
        _ => 0xff493f,
    });
    rgba((rgb >> 16) as u8, (rgb >> 8) as u8, rgb as u8, 1.0)
}

/// Oval around the *outside* of a line of text. An inscribed ellipse would
/// cross the first and last glyphs. Soften each axis independently, ensuring
/// clearance at the 45° points, even on very wide lines and tiny selections.
fn ink_path(rect: RectPx, k: f32, elapsed: f32) -> Vec<Vector2> {
    const N: usize = 192;
    let axis = |lo: i32, hi: i32| {
        let half = (hi - lo) as f32 * 0.5;
        let radius = half + (half * 0.25).clamp(7.0 * k, 10.0 * k);
        let blend = ((radius / (half + 4.5 * k)).powi(2) - 1.0).clamp(0.0001, 1.0);
        (lo as f32 + half, radius, blend)
    };
    let (cx, rx, bx) = axis(rect.left, rect.right);
    let (cy, ry, by) = axis(rect.top, rect.bottom);
    let mut points = Vec::with_capacity(N + 1);
    for i in 0..=N {
        let theta = std::f32::consts::TAU * (i as f32 / N as f32 - 0.3125);
        let (s, c) = theta.sin_cos();
        // A small stable pen wobble, with a slightly raised finish at the join.
        let lift = ((i as f32 / N as f32 - 0.94) / 0.06).max(0.0);
        let x = cx + rx * c / (c * c + bx * s * s).sqrt();
        let y = cy + ry * s / (s * s + by * c * c).sqrt();
        points.push(Vector2 {
            X: x + k * 0.45 * (3.0 * theta + 0.6).sin(),
            Y: y + k * (0.55 * (4.0 * theta).cos() - lift * 0.8),
        });
    }
    // Reveal by arc length. Equal angular steps would pause at the ends of long lines.
    if elapsed < INK_ANIM_SEC {
        let dist = |a: Vector2, b: Vector2| (a.X - b.X).hypot(a.Y - b.Y);
        let length: f32 = points.windows(2).map(|p| dist(p[0], p[1])).sum();
        let mut remaining = length * (1.0 - 0.96 * (1.0 - elapsed.max(0.0) / INK_ANIM_SEC).powi(2));
        for i in 1..points.len() {
            let (a, b) = (points[i - 1], points[i]);
            let d = dist(a, b);
            if remaining <= d {
                let t = remaining / d.max(f32::EPSILON);
                points[i] = Vector2 { X: a.X + (b.X - a.X) * t, Y: a.Y + (b.Y - a.Y) * t };
                points.truncate(i + 1);
                break;
            }
            remaining -= d;
        }
    }
    points
}

/// Pure layout calculator (tested without any Win32 windows).
pub fn compute_layout(model: &OverlayModel, displays: &[Display]) -> Option<ComputedLayout> {
    // A removed monitor or an obsolete position falls back to the normal top row.
    let placed = model.ball.position.and_then(|p| {
        displays.iter().find(|d| d.bounds().contains(p.x, p.y)).map(|d| (p, d))
    });
    let disp = placed.map(|(_, d)| d).or_else(|| displays.get(model.ball.display_index))
        .or_else(|| displays.first())?;
    let mut hit_zones: Vec<(HitAction, RectPx)> = Vec::new();
    let mut union: Option<RectPx> = None;

    let mut include = |r: RectPx| {
        union = Some(match union {
            None => r,
            Some(u) => RectPx {
                left: u.left.min(r.left),
                top: u.top.min(r.top),
                right: u.right.max(r.right),
                bottom: u.bottom.max(r.bottom),
            },
        });
    };

    let k = disp.scale_factor();
    let edge = (4.0 * k).round() as i32;
    let reversed = placed.is_some_and(|(p, _)| p.x > disp.work.center().0);
    // A header or a first line can sit underneath the normal top-center orb.
    // Move only our own pill and its hit zones; document coordinates stay fixed.
    let ball_origin = |w: i32, h: i32| {
        if let Some((p, _)) = placed {
            let orb_x = if reversed { w - h + h / 2 } else { h / 2 };
            let min_x = disp.work.left + edge;
            let min_y = disp.work.top + edge;
            return (
                (p.x - orb_x).clamp(min_x, (disp.work.right - edge - w).max(min_x)),
                (p.y - h / 2).clamp(min_y, (disp.work.bottom - edge - h).max(min_y)),
            );
        }
        let x = disp.work.left + (disp.work.width() - w) / 2;
        let y = disp.work.top + (12.0 * k).round() as i32;
        let gap = (18.0 * k).ceil() as i32;
        let free = |left: i32, top: i32| model.annotations.iter().all(|ann| match ann {
            AnnotationSpec::Ellipse { rect, .. } => left + w + gap <= rect.left
                || left - gap >= rect.right || top + h + gap <= rect.top || top - gap >= rect.bottom,
            _ => true,
        });
        for p in [(x, y), (disp.work.right - w - 4, y), (disp.work.left + 4, y)] {
            if free(p.0, p.1) {
                return p;
            }
        }
        let bottom = disp.work.bottom - h - gap;
        for ann in &model.annotations {
            if let AnnotationSpec::Ellipse { rect, .. } = ann {
                let below = rect.bottom.saturating_add(gap);
                if below >= y && below <= bottom && free(x, below) {
                    return (x, below);
                }
            }
        }
        (x, y)
    };
    let mut ball_rect = None;
    let mut orb_rect = None;
    let mut stop_rect = None;
    let mut continuous_off_rect = None;
    let mut quick_fix_rect = None;
    let is_compact_idle = model.ball.compact_idle
        && !model.ball.continuous_mic
        && model.ball.state == "idle"
        && model.ball.transcript.is_empty()
        && model.ball.action_btn_id.is_none();

    if model.ball.visible {
        if is_compact_idle {
            // Idle collapses cleanly into a compact top-center floating orb (left-click opens input bar!)
            let orb_d = (44.0 * k).round() as i32;
            let (x, y) = ball_origin(orb_d, orb_d);
            let br = RectPx {
                left: x,
                top: y,
                right: x + orb_d,
                bottom: y + orb_d,
            };
            ball_rect = Some(br);
            orb_rect = Some(br);
            hit_zones.push((HitAction::OpenInputBar, br));
            let halo = (14.0 * k).round() as i32;
            include(RectPx {
                left: br.left - halo,
                top: (br.top - halo).max(disp.y),
                right: br.right + halo,
                bottom: br.bottom + halo,
            });
        } else {
            let label = ball_display_text(&model.ball);
            let text_len = label.chars().count();
            let qf_extra = model
                .ball
                .action_btn_label
                .as_ref()
                .map(|l| (l.chars().count() as f32 * 13.0 + 28.0).clamp(92.0, 180.0))
                .unwrap_or(0.0);
            let mic_extra = if model.ball.continuous_mic { 84.0 } else { 0.0 };
            let pill_w = ((174.0 + (text_len.min(42) as f32) * 14.5 + qf_extra + mic_extra) * k).round() as i32;
            let narrow = (disp.work.width() as f32) < 480.0 * k;
            let margin = if narrow { 8.0 } else { 40.0 };
            let pill_h = (48.0 * k).round() as i32;
            let max_pill_w = (disp.work.width() - (margin * k).round() as i32).max(1);
            let mut pill_w = pill_w.max((240.0 * k) as i32).min((780.0 * k) as i32).min(max_pill_w);
            if let Some((p, _)) = placed {
                // Keep the orb stable when the transcript grows. On the right half
                // of a display the strip expands left, away from the outer edge.
                let room = if reversed { p.x - disp.work.left } else { disp.work.right - p.x };
                let minimum = ((236.0 + mic_extra + qf_extra) * k).round() as i32;
                pill_w = pill_w.min((room + pill_h / 2 - edge).max(minimum));
            }
            let (x, y) = ball_origin(pill_w, pill_h);
            let br = RectPx {
                left: x,
                top: y,
                right: x + pill_w,
                bottom: y + pill_h,
            };
            ball_rect = Some(br);
            let halo = (14.0 * k).round() as i32;
            include(RectPx {
                left: br.left - halo,
                top: (br.top - halo).max(disp.y),
                right: br.right + halo,
                bottom: br.bottom + halo,
            });

            let orb_left = if reversed { br.right - pill_h } else { br.left };
            let mr = RectPx { left: orb_left, right: orb_left + pill_h, ..br };
            orb_rect = Some(mr);
            let orb_action = match model.ball.state.as_str() {
                "listening" | "processing" | "executing" => HitAction::Inactive,
                _ => HitAction::OpenInputBar,
            };
            hit_zones.push((orb_action, mr));

            let text_start = if reversed { br.left + (14.0 * k) as i32 } else { mr.right };
            let mut right_edge = if reversed { mr.left } else { br.right - (7.0 * k) as i32 };
            if model.ball.show_stop {
                let sw = (if narrow { 56.0 * k } else { 72.0 * k }).round() as i32;
                let sr = RectPx {
                    left: right_edge - sw,
                    top: br.top + (7.0 * k) as i32,
                    right: right_edge,
                    bottom: br.bottom - (7.0 * k) as i32,
                };
                stop_rect = Some(sr);
                hit_zones.push((HitAction::Stop, sr));
                right_edge = sr.left - (6.0 * k) as i32;
            }
            if model.ball.continuous_mic {
                let off = RectPx {
                    left: right_edge - (if narrow { 64.0 * k } else { 78.0 * k }).round() as i32,
                    top: br.top + (9.0 * k) as i32,
                    right: right_edge,
                    bottom: br.bottom - (9.0 * k) as i32,
                };
                continuous_off_rect = Some(off);
                hit_zones.push((HitAction::ContinuousOff, off));
                right_edge = off.left - (6.0 * k) as i32;
            }
            if let (Some(qid), Some(qlbl)) = (&model.ball.action_btn_id, &model.ball.action_btn_label) {
                let qw = ((qlbl.chars().count() as f32 * 12.5 + 22.0).clamp(84.0, 168.0) * k).round() as i32;
                let qr = RectPx {
                    left: right_edge - qw,
                    top: br.top + (8.0 * k) as i32,
                    right: right_edge,
                    bottom: br.bottom - (8.0 * k) as i32,
                };
                if qr.left >= text_start + (66.0 * k) as i32 {
                    quick_fix_rect = Some(qr);
                    hit_zones.push((HitAction::QuickFix(qid.clone()), qr));
                }
            }
            // Last in hit-test order: never steal the stop, mic or quick-action button.
            hit_zones.push((HitAction::BallGrip, br));
        }
    }

    let mut annotation_scales = Vec::with_capacity(model.annotations.len());
    for ann in &model.annotations {
        let k = match ann {
            AnnotationSpec::Ellipse { rect, .. } => {
                let (x, y) = rect.center();
                displays[display_for_point(displays, x, y)].scale_factor()
            }
            AnnotationSpec::VirtualCursor { x, y, .. } =>
                displays[display_for_point(displays, *x, *y)].scale_factor(),
            _ => k,
        };
        annotation_scales.push(k);
        match ann {
            AnnotationSpec::Ellipse { rect, .. } => {
                let pad = (INK_PAD * k).ceil() as i32;
                for d in displays {
                    let screen = d.bounds();
                    let ink = RectPx {
                        left: rect.left.saturating_sub(pad).max(screen.left),
                        top: rect.top.saturating_sub(pad).max(screen.top),
                        right: rect.right.saturating_add(pad).min(screen.right),
                        bottom: rect.bottom.saturating_add(pad).min(screen.bottom),
                    };
                    if ink.left < ink.right && ink.top < ink.bottom {
                        include(ink);
                    }
                }
            }
            AnnotationSpec::Box { rect, .. } | AnnotationSpec::NumberBadge { rect, .. } => {
                include(RectPx {
                    left: rect.left - (32.0 * k) as i32,
                    top: rect.top - (40.0 * k) as i32,
                    right: rect.right + (32.0 * k) as i32,
                    bottom: rect.bottom + (32.0 * k) as i32,
                });
            }
            AnnotationSpec::Arrow { from, to, .. } => {
                include(RectPx {
                    left: from.0.min(to.0) - (36.0 * k) as i32,
                    top: from.1.min(to.1) - (36.0 * k) as i32,
                    right: from.0.max(to.0) + (200.0 * k) as i32,
                    bottom: from.1.max(to.1) + (36.0 * k) as i32,
                });
            }
            AnnotationSpec::Trail { points, .. } => {
                for &(px, py) in points {
                    include(RectPx {
                        left: px - (24.0 * k) as i32,
                        top: py - (24.0 * k) as i32,
                        right: px + (24.0 * k) as i32,
                        bottom: py + (24.0 * k) as i32,
                    });
                }
            }
            AnnotationSpec::VirtualCursor { x, y, .. } => {
                include(RectPx {
                    left: x - (40.0 * k) as i32,
                    top: y - (40.0 * k) as i32,
                    right: x + (220.0 * k) as i32,
                    bottom: y + (64.0 * k) as i32,
                });
            }
        }
    }

    let mut card_scale = k;
    let mut card_rect = None;
    let mut card_pin_rect = None;
    let mut card_copy_rect = None;
    let mut card_close_rect = None;
    let mut card_confirm_rect = None;
    let mut card_reject_rect = None;

    if let Some(card) = &model.reply_card {
        let (ax, ay) = card.anchor_rect.center();
        let card_disp = &displays[display_for_point(displays, ax, ay)];
        let ck = card_disp.scale_factor();
        card_scale = ck;
        let dock_spec = crate::floating_dock::DockCardSpec {
            card_id: card.card_id.clone(),
            anchor_rect: card.anchor_rect,
            position: card.position,
            title: card.title.clone(),
            body: card.body.clone(),
            pinned: card.pinned,
            copyable: card.copyable,
            diff_before: card.diff_before.clone(),
            diff_after: card.diff_after.clone(),
            confirm_action_id: card.confirm_action_id.clone(),
            streaming: card.streaming,
            expanded: card.expanded,
            status_badge: card.status_badge.clone(),
            action_btn_id: card.action_btn_id.clone(),
            action_btn_label: card.action_btn_label.clone(),
        };
        let (cr, _) = crate::floating_dock::compute_reply_card_rect(&dock_spec, displays, None);
        let has_confirm = card.confirm_action_id.is_some();
        card_rect = Some(cr);
        let pad = (12.0 * ck).round() as i32;
        include(RectPx {
            left: cr.left - pad,
            top: cr.top - pad,
            right: cr.right + pad,
            bottom: cr.bottom + pad,
        });

        let btn_h = (26.0 * ck).round() as i32;
        let btn_w = (50.0 * ck).round() as i32;
        let gap = (6.0 * ck).round() as i32;
        let top_y = cr.top + (10.0 * ck).round() as i32;

        let close_r = RectPx {
            left: cr.right - btn_w - (10.0 * ck) as i32,
            top: top_y,
            right: cr.right - (10.0 * ck) as i32,
            bottom: top_y + btn_h,
        };
        let copy_r = RectPx {
            left: close_r.left - btn_w - gap,
            top: top_y,
            right: close_r.left - gap,
            bottom: top_y + btn_h,
        };
        let pin_r = RectPx {
            left: copy_r.left - btn_w - gap,
            top: top_y,
            right: copy_r.left - gap,
            bottom: top_y + btn_h,
        };
        card_pin_rect = Some(pin_r);
        card_copy_rect = Some(copy_r);
        card_close_rect = Some(close_r);
        hit_zones.push((HitAction::CardClose(card.card_id.clone()), close_r));
        if card.copyable {
            hit_zones.push((HitAction::CardCopy(card.card_id.clone()), copy_r));
        }
        hit_zones.push((HitAction::CardPin(card.card_id.clone()), pin_r));

        if has_confirm {
            let cy = cr.bottom - (38.0 * ck).round() as i32;
            let confirm_r = RectPx {
                left: cr.left + (14.0 * ck) as i32,
                top: cy,
                right: cr.left + (120.0 * ck) as i32,
                bottom: cy + (28.0 * ck) as i32,
            };
            let reject_r = RectPx {
                left: confirm_r.right + (10.0 * ck) as i32,
                top: cy,
                right: confirm_r.right + (88.0 * ck) as i32,
                bottom: cy + (28.0 * ck) as i32,
            };
            card_confirm_rect = Some(confirm_r);
            card_reject_rect = Some(reject_r);
            hit_zones.push((HitAction::CardConfirm(card.card_id.clone()), confirm_r));
            hit_zones.push((HitAction::CardReject(card.card_id.clone()), reject_r));
        }
    }

    let bounds = union?;
    Some(ComputedLayout {
        bounds,
        annotation_scales,
        ball_scale: k,
        ball_compact: is_compact_idle,
        ball_rect,
        orb_rect,
        stop_rect,
        continuous_off_rect,
        quick_fix_rect,
        card_scale,
        card_rect,
        card_pin_rect,
        card_copy_rect,
        card_close_rect,
        card_confirm_rect,
        card_reject_rect,
        hit_zones,
    })
}

/// Copies UTF-16 text to Windows clipboard WITHOUT stealing keyboard focus.
pub fn copy_to_clipboard(text: &str) -> bool {
    let wide: Vec<u16> = text.encode_utf16().chain(Some(0)).collect();
    let bytes = wide.len() * size_of::<u16>();
    unsafe {
        if OpenClipboard(None).is_err() {
            return false;
        }
        let ok = (|| -> bool {
            let _ = EmptyClipboard();
            let Ok(hmem) = GlobalAlloc(GMEM_MOVEABLE, bytes) else {
                return false;
            };
            let ptr = GlobalLock(hmem);
            if ptr.is_null() {
                return false;
            }
            std::ptr::copy_nonoverlapping(wide.as_ptr(), ptr as *mut u16, wide.len());
            let _ = GlobalUnlock(hmem);
            SetClipboardData(CF_UNICODETEXT, Some(HANDLE(hmem.0))).is_ok()
        })();
        let _ = CloseClipboard();
        ok
    }
}

fn rgba(r: u8, g: u8, b: u8, a: f32) -> D2D1_COLOR_F {
    D2D1_COLOR_F {
        r: r as f32 / 255.0,
        g: g as f32 / 255.0,
        b: b as f32 / 255.0,
        a,
    }
}

struct Dib {
    dc: HDC,
    bitmap: HBITMAP,
    w: i32,
    h: i32,
}

impl Dib {
    fn new(w: i32, h: i32) -> Result<Self> {
        let head = BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w,
            biHeight: -h,
            biPlanes: 1,
            biBitCount: 32,
            ..Default::default()
        };
        unsafe {
            let dc = CreateCompatibleDC(None);
            let mut bits = std::ptr::null_mut();
            let bitmap = CreateDIBSection(
                Some(dc),
                &BITMAPINFO {
                    bmiHeader: head,
                    ..Default::default()
                },
                DIB_RGB_COLORS,
                &mut bits,
                None,
                0,
            )?;
            SelectObject(dc, bitmap.into());
            Ok(Self { dc, bitmap, w, h })
        }
    }
}

impl Drop for Dib {
    fn drop(&mut self) {
        unsafe {
            let _ = DeleteDC(self.dc);
            let _ = DeleteObject(self.bitmap.into());
        }
    }
}

extern "system" fn wnd_proc(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    unsafe { DefWindowProcW(h, m, w, l) }
}

struct RealOverlayWindow {
    hwnd: HWND,
    shown: bool,
    factory: ID2D1Factory,
    dw: IDWriteFactory,
    target: ID2D1DCRenderTarget,
    stroke: ID2D1StrokeStyle,
    dib: Option<Dib>,
}

impl RealOverlayWindow {
    fn new() -> Result<Self> {
        unsafe {
            let module = GetModuleHandleW(None)?;
            let class = w!("edca_skydive_overlay");
            RegisterClassW(&WNDCLASSW {
                lpfnWndProc: Some(wnd_proc),
                hInstance: module.into(),
                lpszClassName: class,
                ..Default::default()
            });
            let ex = WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_NOACTIVATE
                | WS_EX_TOOLWINDOW;
            let hwnd = CreateWindowExW(
                ex,
                class,
                w!("EDCA Skydive"),
                WS_POPUP,
                0,
                0,
                0,
                0,
                None,
                None,
                Some(module.into()),
                None,
            )?;
            if crate::floating_dock::capture_exclusion_enabled() {
                let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
            }

            let factory: ID2D1Factory = D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, None)?;
            let dw: IDWriteFactory = DWriteCreateFactory(DWRITE_FACTORY_TYPE_SHARED)?;
            let props = D2D1_RENDER_TARGET_PROPERTIES {
                r#type: D2D1_RENDER_TARGET_TYPE_DEFAULT,
                pixelFormat: D2D1_PIXEL_FORMAT {
                    format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    alphaMode: D2D1_ALPHA_MODE_PREMULTIPLIED,
                },
                dpiX: 96.0,
                dpiY: 96.0,
                usage: D2D1_RENDER_TARGET_USAGE_NONE,
                minLevel: D2D1_FEATURE_LEVEL_DEFAULT,
            };
            let target = factory.CreateDCRenderTarget(&props)?;
            let round = D2D1_STROKE_STYLE_PROPERTIES {
                startCap: D2D1_CAP_STYLE_ROUND,
                endCap: D2D1_CAP_STYLE_ROUND,
                dashCap: D2D1_CAP_STYLE_ROUND,
                lineJoin: D2D1_LINE_JOIN_ROUND,
                miterLimit: 10.0,
                dashStyle: D2D1_DASH_STYLE_SOLID,
                dashOffset: 0.0,
            };
            let stroke = factory.CreateStrokeStyle(&round, None)?;
            Ok(Self {
                hwnd,
                shown: false,
                factory,
                dw,
                target,
                stroke,
                dib: None,
            })
        }
    }

    fn hide(&mut self) {
        if self.shown {
            let _ = unsafe { ShowWindow(self.hwnd, SW_HIDE) };
            self.shown = false;
        }
    }

    fn draw_text(
        &self,
        text: &str,
        rect: RectPx,
        size: f32,
        color: D2D1_COLOR_F,
        bold: bool,
        center: bool,
    ) {
        if text.is_empty() {
            return;
        }
        unsafe {
            let weight = if bold {
                DWRITE_FONT_WEIGHT_SEMI_BOLD
            } else {
                DWRITE_FONT_WEIGHT_NORMAL
            };
            let Ok(fmt) = self.dw.CreateTextFormat(
                &HSTRING::from("Microsoft YaHei UI"),
                None,
                weight,
                DWRITE_FONT_STYLE_NORMAL,
                DWRITE_FONT_STRETCH_NORMAL,
                size,
                w!("zh-cn"),
            ) else {
                return;
            };
            if center {
                let _ = fmt.SetTextAlignment(DWRITE_TEXT_ALIGNMENT_CENTER);
                let _ = fmt.SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
            }
            let Ok(brush) = self.target.CreateSolidColorBrush(&color, None) else {
                return;
            };
            let wide: Vec<u16> = text.encode_utf16().collect();
            let r = D2D_RECT_F {
                left: rect.left as f32,
                top: rect.top as f32,
                right: rect.right as f32,
                bottom: rect.bottom as f32,
            };
            self.target.DrawText(
                &wide,
                &fmt,
                &r,
                &brush,
                D2D1_DRAW_TEXT_OPTIONS_CLIP,
                DWRITE_MEASURING_MODE_NATURAL,
            );
        }
    }

    /// Skydive signature on-screen typing effect: reveals characters smoothly with a trailing
    /// soft opacity gradient and a luminous glowing dot sliding alongside the active character.
    fn draw_writing_text(
        &self,
        text: &str,
        rect: RectPx,
        size: f32,
        color: D2D1_COLOR_F,
        dot_color: D2D1_COLOR_F,
        shown: f32,
        dot_alpha: f32,
        vert_center: bool,
    ) {
        if text.is_empty() {
            return;
        }
        unsafe {
            let Ok(fmt) = self.dw.CreateTextFormat(
                &HSTRING::from("Microsoft YaHei UI"),
                None,
                DWRITE_FONT_WEIGHT_MEDIUM,
                DWRITE_FONT_STYLE_NORMAL,
                DWRITE_FONT_STRETCH_NORMAL,
                size,
                w!("zh-cn"),
            ) else {
                return;
            };
            if vert_center {
                let _ = fmt.SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
            }
            let wide: Vec<u16> = text.encode_utf16().collect();
            let max_w = (rect.width() as f32).max(16.0);
            let max_h = (rect.height() as f32).max(size * 1.4);
            let Ok(layout) = self.dw.CreateTextLayout(&wide, &fmt, max_w, max_h) else {
                return;
            };

            let mut starts: Vec<u32> = Vec::new();
            let mut pos = 0u32;
            for (i, ch) in text.chars().enumerate() {
                let n = ch.len_utf16() as u32;
                let char_alpha = ((shown - i as f32) / TYPE_SOFT_CHARS).clamp(0.0, 1.0);
                if char_alpha < 0.999 {
                    let mut faded = color;
                    faded.a *= char_alpha;
                    if let Ok(b) = self.target.CreateSolidColorBrush(&faded, None) {
                        let _ = layout.SetDrawingEffect(
                            &b,
                            DWRITE_TEXT_RANGE {
                                startPosition: pos,
                                length: n,
                            },
                        );
                    }
                }
                starts.push(pos);
                pos += n;
            }

            let Ok(main_brush) = self.target.CreateSolidColorBrush(&color, None) else {
                return;
            };
            self.target.DrawTextLayout(
                Vector2 {
                    X: rect.left as f32,
                    Y: rect.top as f32,
                },
                &layout,
                &main_brush,
                D2D1_DRAW_TEXT_OPTIONS_CLIP,
            );

            // Sliding glowing Skydive dot at the live typing tip
            if dot_alpha > 0.02 && !starts.is_empty() {
                let total = starts.len();
                let front = shown.clamp(0.0, total as f32);
                let idx_a = (front.floor() as usize).min(total - 1);
                let idx_b = (idx_a + 1).min(total - 1);
                let hit = |idx: usize| -> Option<(f32, f32)> {
                    let (mut px, mut py, mut m) = (0.0f32, 0.0f32, DWRITE_HIT_TEST_METRICS::default());
                    layout
                        .HitTestTextPosition(starts[idx], true, &mut px, &mut py, &mut m)
                        .ok()?;
                    Some((px, py + m.height * 0.5))
                };
                if let (Some(a), Some(b)) = (hit(idx_a), hit(idx_b)) {
                    let frac = front.fract();
                    let (gx, gy) = if (b.1 - a.1).abs() < 2.0 && b.0 > a.0 {
                        (a.0 + (b.0 - a.0) * frac, a.1)
                    } else {
                        a
                    };
                    let r = (size * 0.25).clamp(3.0, 5.5);
                    let cx = (rect.left as f32 + gx + r * 1.4).min(rect.right as f32 - r);
                    let cy = rect.top as f32 + gy;

                    // Soft outer glow halo
                    let mut halo = dot_color;
                    halo.a = 0.34 * dot_alpha;
                    if let Ok(hb) = self.target.CreateSolidColorBrush(&halo, None) {
                        self.target.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: cx, Y: cy },
                                radiusX: r * 2.1,
                                radiusY: r * 2.1,
                            },
                            &hb,
                        );
                    }
                    // Luminous inner orb
                    let mut core = dot_color;
                    core.a = 0.96 * dot_alpha;
                    if let Ok(cb) = self.target.CreateSolidColorBrush(&core, None) {
                        self.target.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: cx, Y: cy },
                                radiusX: r,
                                radiusY: r,
                            },
                            &cb,
                        );
                    }
                }
            }
        }
    }

    fn render(&mut self, model: &OverlayModel, layout: &ComputedLayout, anim: &AnimState, now: Instant) -> Result<()> {
        let b = layout.bounds;
        let w = b.width().max(1);
        let h = b.height().max(1);
        if self.dib.as_ref().is_none_or(|d| d.w < w || d.h < h) {
            let rw = ((w + 255) / 256) * 256;
            let rh = ((h + 255) / 256) * 256;
            self.dib = Some(Dib::new(rw, rh)?);
        }
        let dib = self.dib.as_ref().unwrap();
        let t = &self.target;
        let t_all = now.saturating_duration_since(anim.started).as_secs_f32();
        let pulse = 0.5 + 0.5 * (t_all * 3.1).sin();
        let elapsed = now.saturating_duration_since(anim.ann_at).as_secs_f32();
        let ann_p = stroke_progress(elapsed);

        unsafe {
            t.BindDC(
                dib.dc,
                &RECT {
                    left: 0,
                    top: 0,
                    right: dib.w,
                    bottom: dib.h,
                },
            )?;
            t.BeginDraw();
            t.Clear(Some(&D2D1_COLOR_F::default()));
            t.SetTransform(&Matrix3x2::translation(-b.left as f32, -b.top as f32));
            t.SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE);
            let brush = t.CreateSolidColorBrush(&rgba(124, 92, 255, 1.0), None)?;

            // 1. Progressive stroke-by-stroke annotations & luminous comet trail
            for (ann, &k) in model.annotations.iter().zip(&layout.annotation_scales) {
                match ann {
                    AnnotationSpec::Ellipse { rect, color, .. } => {
                        let points = ink_path(*rect, k, elapsed);
                        let Ok(path) = self.factory.CreatePathGeometry() else { continue };
                        let Ok(sink) = path.Open() else { continue };
                        sink.BeginFigure(points[0], D2D1_FIGURE_BEGIN_HOLLOW);
                        sink.AddLines(&points[1..]);
                        sink.EndFigure(D2D1_FIGURE_END_OPEN);
                        if sink.Close().is_err() {
                            continue;
                        }
                        // A dark keyline and fine light rim work on both paper and dark mode.
                        // Deliberately leave the interior transparent with no hook hit zones.
                        for (width, ink) in [
                            (5.4, rgba(18, 24, 39, 0.76)),
                            (3.9, rgba(255, 255, 255, 0.95)),
                            (2.6, ink_color(color)),
                        ] {
                            brush.SetColor(&ink);
                            t.DrawGeometry(&path, &brush, width * k, &self.stroke);
                        }
                    }
                    AnnotationSpec::Trail { points, .. } if points.len() >= 2 => {
                        let total = points.len().saturating_sub(1).max(1) as f32;
                        for (idx, win) in points.windows(2).enumerate() {
                            let frac = (idx + 1) as f32 / total;
                            brush.SetColor(&rgba(94, 234, 212, 0.16 + 0.58 * frac));
                            t.DrawLine(
                                Vector2 { X: win[0].0 as f32, Y: win[0].1 as f32 },
                                Vector2 { X: win[1].0 as f32, Y: win[1].1 as f32 },
                                &brush,
                                1.6 + 2.6 * frac,
                                &self.stroke,
                            );
                        }
                        if let Some(&(ex, ey)) = points.last() {
                            brush.SetColor(&rgba(94, 234, 212, 0.25));
                            t.FillEllipse(
                                &D2D1_ELLIPSE {
                                    point: Vector2 { X: ex as f32, Y: ey as f32 },
                                    radiusX: 13.0,
                                    radiusY: 13.0,
                                },
                                &brush,
                            );
                            brush.SetColor(&rgba(167, 139, 250, 0.96));
                            t.FillEllipse(
                                &D2D1_ELLIPSE {
                                    point: Vector2 { X: ex as f32, Y: ey as f32 },
                                    radiusX: 6.5,
                                    radiusY: 6.5,
                                },
                                &brush,
                            );
                        }
                    }
                    AnnotationSpec::Box { rect, label, .. } => {
                        let rr = D2D1_ROUNDED_RECT {
                            rect: D2D_RECT_F {
                                left: rect.left as f32,
                                top: rect.top as f32,
                                right: rect.right as f32,
                                bottom: rect.bottom as f32,
                            },
                            radiusX: 8.0,
                            radiusY: 8.0,
                        };
                        // Soft outer glow + crisp highlight rim
                        brush.SetColor(&rgba(94, 234, 212, 0.20 * ann_p));
                        t.DrawRoundedRectangle(&rr, &brush, 7.0, &self.stroke);
                        brush.SetColor(&rgba(139, 92, 246, 0.95 * ann_p));
                        t.DrawRoundedRectangle(&rr, &brush, 2.6, &self.stroke);
                        if !label.is_empty() {
                            let tag = RectPx {
                                left: rect.left,
                                top: rect.top - 26,
                                right: (rect.left + 168).max(rect.right),
                                bottom: rect.top - 4,
                            };
                            brush.SetColor(&rgba(15, 21, 38, 0.92 * ann_p));
                            t.FillRoundedRectangle(
                                &D2D1_ROUNDED_RECT {
                                    rect: D2D_RECT_F {
                                        left: tag.left as f32,
                                        top: tag.top as f32,
                                        right: tag.right as f32,
                                        bottom: tag.bottom as f32,
                                    },
                                    radiusX: 6.0,
                                    radiusY: 6.0,
                                },
                                &brush,
                            );
                            self.draw_text(label, tag, 11.5, rgba(224, 242, 254, ann_p), true, false);
                        }
                    }
                    AnnotationSpec::Arrow { from, to, label, .. } => {
                        let cur_x = from.0 as f32 + (to.0 - from.0) as f32 * ann_p;
                        let cur_y = from.1 as f32 + (to.1 - from.1) as f32 * ann_p;
                        // Dark soft edge for visibility on any background
                        brush.SetColor(&rgba(0, 0, 0, 0.28 * ann_p));
                        t.DrawLine(
                            Vector2 { X: from.0 as f32, Y: from.1 as f32 },
                            Vector2 { X: cur_x, Y: cur_y },
                            &brush,
                            6.5,
                            &self.stroke,
                        );
                        brush.SetColor(&rgba(94, 234, 212, 0.95 * ann_p));
                        t.DrawLine(
                            Vector2 { X: from.0 as f32, Y: from.1 as f32 },
                            Vector2 { X: cur_x, Y: cur_y },
                            &brush,
                            3.6,
                            &self.stroke,
                        );
                        // Arrowhead wings when nearly complete
                        let dx = (to.0 - from.0) as f32;
                        let dy = (to.1 - from.1) as f32;
                        let dist = dx.hypot(dy).max(1.0);
                        let (ux, uy) = (dx / dist, dy / dist);
                        let head = 12.0 * ann_p;
                        let left_pt = Vector2 {
                            X: cur_x - ux * head - uy * head * 0.55,
                            Y: cur_y - uy * head + ux * head * 0.55,
                        };
                        let right_pt = Vector2 {
                            X: cur_x - ux * head + uy * head * 0.55,
                            Y: cur_y - uy * head - ux * head * 0.55,
                        };
                        t.DrawLine(Vector2 { X: cur_x, Y: cur_y }, left_pt, &brush, 3.2, &self.stroke);
                        t.DrawLine(Vector2 { X: cur_x, Y: cur_y }, right_pt, &brush, 3.2, &self.stroke);
                        brush.SetColor(&rgba(167, 139, 250, 0.45 * ann_p));
                        t.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: cur_x, Y: cur_y },
                                radiusX: 9.0,
                                radiusY: 9.0,
                            },
                            &brush,
                        );
                        if !label.is_empty() {
                            let lr = RectPx {
                                left: from.0 - 8,
                                top: from.1 - 24,
                                right: from.0 + 170,
                                bottom: from.1,
                            };
                            self.draw_text(label, lr, 12.0, rgba(94, 234, 212, ann_p), true, false);
                        }
                    }
                    AnnotationSpec::NumberBadge { number, rect, .. } => {
                        let k = layout.ball_scale;
                        let bx = rect.left as f32;
                        let by = rect.top as f32;
                        brush.SetColor(&rgba(56, 189, 248, 0.34));
                        t.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: bx, Y: by },
                                radiusX: 19.0 * k,
                                radiusY: 19.0 * k,
                            },
                            &brush,
                        );
                        brush.SetColor(&rgba(14, 116, 144, 0.96));
                        t.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: bx, Y: by },
                                radiusX: 14.5 * k,
                                radiusY: 14.5 * k,
                            },
                            &brush,
                        );
                        let rad = (15.0 * k) as i32;
                        let nr = RectPx {
                            left: rect.left - rad,
                            top: rect.top - rad,
                            right: rect.left + rad,
                            bottom: rect.top + rad,
                        };
                        self.draw_text(&number.to_string(), nr, 14.0 * k, rgba(255, 255, 255, 1.0), true, true);
                    }
                    AnnotationSpec::VirtualCursor { x, y, label, clicking, .. } => {
                        let cx = *x as f32;
                        let cy = *y as f32;
                        // Outer cyan target halo (pulsing on click)
                        let halo_r = if *clicking { (22.0 + 6.0 * pulse) * k } else { (16.0 + 3.0 * pulse) * k };
                        brush.SetColor(&rgba(56, 189, 248, if *clicking { 0.38 } else { 0.24 }));
                        t.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: cx, Y: cy },
                                radiusX: halo_r,
                                radiusY: halo_r,
                            },
                            &brush,
                        );
                        // Crisp dark-rimmed cyan virtual pointer reticle + arrow stem
                        brush.SetColor(&rgba(15, 23, 42, 0.92));
                        t.FillEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: cx, Y: cy },
                                radiusX: 7.5 * k,
                                radiusY: 7.5 * k,
                            },
                            &brush,
                        );
                        brush.SetColor(&rgba(56, 189, 248, 0.98));
                        t.DrawEllipse(
                            &D2D1_ELLIPSE {
                                point: Vector2 { X: cx, Y: cy },
                                radiusX: 7.5 * k,
                                radiusY: 7.5 * k,
                            },
                            &brush,
                            2.2 * k,
                            None,
                        );
                        t.DrawLine(
                            Vector2 { X: cx + 5.0 * k, Y: cy + 5.0 * k },
                            Vector2 { X: cx + 16.0 * k, Y: cy + 16.0 * k },
                            &brush,
                            2.8 * k,
                            &self.stroke,
                        );
                        if !label.is_empty() {
                            let tag_w = ((label.chars().count() as f32 * 12.0 + 20.0).clamp(64.0, 190.0) * k) as i32;
                            let tag_h = (24.0 * k) as i32;
                            let tr = RectPx {
                                left: *x + (16.0 * k) as i32,
                                top: *y + (10.0 * k) as i32,
                                right: *x + (16.0 * k) as i32 + tag_w,
                                bottom: *y + (10.0 * k) as i32 + tag_h,
                            };
                            brush.SetColor(&rgba(15, 23, 42, 0.92));
                            t.FillRoundedRectangle(
                                &D2D1_ROUNDED_RECT {
                                    rect: D2D_RECT_F {
                                        left: tr.left as f32,
                                        top: tr.top as f32,
                                        right: tr.right as f32,
                                        bottom: tr.bottom as f32,
                                    },
                                    radiusX: 7.0 * k,
                                    radiusY: 7.0 * k,
                                },
                                &brush,
                            );
                            brush.SetColor(&rgba(56, 189, 248, 0.55));
                            t.DrawRoundedRectangle(
                                &D2D1_ROUNDED_RECT {
                                    rect: D2D_RECT_F {
                                        left: tr.left as f32,
                                        top: tr.top as f32,
                                        right: tr.right as f32,
                                        bottom: tr.bottom as f32,
                                    },
                                    radiusX: 7.0 * k,
                                    radiusY: 7.0 * k,
                                },
                                &brush,
                                1.1 * k,
                                None,
                            );
                            self.draw_text(label, tr, 12.0 * k, rgba(224, 242, 254, 0.98), true, true);
                        }
                    }
                    AnnotationSpec::Trail { .. } => {}
                }
            }

            // 2. Top Skydive floating orb (compact when idle) OR dark frosted live-captions/status pill
            if let Some(br) = layout.ball_rect {
                let k = layout.ball_scale;
                let rad = if layout.ball_compact { (br.width() as f32) * 0.5 } else { 23.0 * k };
                // Soft ambient shadow halo
                brush.SetColor(&rgba(4, 8, 20, 0.34));
                t.FillRoundedRectangle(
                    &D2D1_ROUNDED_RECT {
                        rect: D2D_RECT_F {
                            left: (br.left as f32) - 3.0 * k,
                            top: (br.top as f32) + 2.0 * k,
                            right: (br.right as f32) + 3.0 * k,
                            bottom: (br.bottom as f32) + 5.0 * k,
                        },
                        radiusX: rad + 2.0 * k,
                        radiusY: rad + 2.0 * k,
                    },
                    &brush,
                );
                // Dark semi-transparent body
                brush.SetColor(&rgba(15, 22, 36, 0.92));
                t.FillRoundedRectangle(
                    &D2D1_ROUNDED_RECT {
                        rect: D2D_RECT_F {
                            left: br.left as f32,
                            top: br.top as f32,
                            right: br.right as f32,
                            bottom: br.bottom as f32,
                        },
                        radiusX: rad,
                        radiusY: rad,
                    },
                    &brush,
                );
                // Restrained cyan-blue status hairline border
                let border_col = match model.ball.state.as_str() {
                    "followup" => rgba(52, 211, 153, 0.80),
                    "listening" | "continuous" => rgba(34, 211, 238, 0.78),
                    "processing" => rgba(56, 189, 248, 0.72),
                    "executing" => rgba(56, 189, 248, 0.85),
                    "stopped" => rgba(251, 113, 133, 0.78),
                    _ => rgba(56, 189, 248, 0.38),
                };
                brush.SetColor(&border_col);
                t.DrawRoundedRectangle(
                    &D2D1_ROUNDED_RECT {
                        rect: D2D_RECT_F {
                            left: br.left as f32,
                            top: br.top as f32,
                            right: br.right as f32,
                            bottom: br.bottom as f32,
                        },
                        radiusX: rad,
                        radiusY: rad,
                    },
                    &brush,
                    1.4 * k,
                    None,
                );

                let orb = layout.orb_rect.unwrap_or(br);
                let reversed = orb.left > br.left;
                let orb_cx = (orb.left + orb.right) as f32 * 0.5;
                let orb_cy = (br.top + br.bottom) as f32 * 0.5;
                let (orb_core, orb_halo) = match model.ball.state.as_str() {
                    "followup" => (rgba(52, 211, 153, 1.0), rgba(52, 211, 153, 0.22 + 0.12 * pulse)),
                    "listening" | "continuous" => (rgba(34, 211, 238, 1.0), rgba(34, 211, 238, 0.28 + 0.18 * pulse)),
                    "processing" => (rgba(56, 189, 248, 1.0), rgba(56, 189, 248, 0.28 + 0.16 * pulse)),
                    "executing" => (rgba(14, 165, 233, 1.0), rgba(56, 189, 248, 0.34 + 0.18 * pulse)),
                    "stopped" => (rgba(244, 63, 94, 1.0), rgba(244, 63, 94, 0.28)),
                    _ => (rgba(56, 189, 248, 0.92), rgba(56, 189, 248, 0.18 + 0.10 * pulse)),
                };
                brush.SetColor(&orb_halo);
                t.FillEllipse(
                    &D2D1_ELLIPSE {
                        point: Vector2 { X: orb_cx, Y: orb_cy },
                        radiusX: (13.0 + 2.5 * pulse) * k,
                        radiusY: (13.0 + 2.5 * pulse) * k,
                    },
                    &brush,
                );
                brush.SetColor(&orb_core);
                t.FillEllipse(
                    &D2D1_ELLIPSE {
                        point: Vector2 { X: orb_cx, Y: orb_cy },
                        radiusX: 9.2 * k,
                        radiusY: 9.2 * k,
                    },
                    &brush,
                );
                brush.SetColor(&rgba(255, 255, 255, 0.72));
                t.FillEllipse(
                    &D2D1_ELLIPSE {
                        point: Vector2 { X: orb_cx - 2.4 * k, Y: orb_cy - 2.4 * k },
                        radiusX: 2.5 * k,
                        radiusY: 2.5 * k,
                    },
                    &brush,
                );

                if !layout.ball_compact {
                    let mut text_left = br.left + (if reversed { 14.0 } else { 44.0 } * k) as i32;
                    if matches!(model.ball.state.as_str(), "processing" | "executing") {
                        for (idx, a) in thinking_dots(t_all).into_iter().enumerate() {
                            brush.SetColor(&rgba(56, 189, 248, a));
                            t.FillEllipse(
                                &D2D1_ELLIPSE {
                                    point: Vector2 {
                                        X: text_left as f32 + (idx as f32 * 8.0 * k),
                                        Y: orb_cy,
                                    },
                                    radiusX: 2.4 * k,
                                    radiusY: 2.4 * k,
                                },
                                &brush,
                            );
                        }
                        text_left += (28.0 * k) as i32;
                    }

                    let right_bound = layout
                        .quick_fix_rect
                        .or(layout.continuous_off_rect)
                        .or(layout.stop_rect)
                        .map(|s| s.left - (8.0 * k) as i32)
                        .unwrap_or(if reversed { orb.left } else { br.right - (14.0 * k) as i32 });
                    let tr = RectPx {
                        left: text_left,
                        top: br.top + (4.0 * k) as i32,
                        right: right_bound,
                        bottom: br.bottom - (4.0 * k) as i32,
                    };
                    // Show status on the very first frame. Only the reply body types in.
                    let size = if (tr.width() as f32) < 170.0 * k { 12.0 * k } else { 14.0 * k };
                    let caption = single_line(&ball_display_text(&model.ball), tr.width(), size);
                    let followup = model.ball.state == "followup";
                    let color = if followup { rgba(187, 247, 222, 1.0) } else { rgba(241, 245, 255, 0.98) };
                    self.draw_text(&caption, tr, size, color, followup, true);
                    if let Some(off) = layout.continuous_off_rect {
                        brush.SetColor(&rgba(13, 104, 94, 0.90));
                        t.FillRoundedRectangle(
                            &D2D1_ROUNDED_RECT {
                                rect: D2D_RECT_F {
                                    left: off.left as f32, top: off.top as f32,
                                    right: off.right as f32, bottom: off.bottom as f32,
                                },
                                radiusX: 12.0 * k,
                                radiusY: 12.0 * k,
                            },
                            &brush,
                        );
                        self.draw_text("常听中 ×", off, 12.5 * k, rgba(207, 255, 243, 1.0), true, true);
                    }

                    // Optional quick-fix button inside top pill (e.g. "授权当前窗口")
                    if let (Some(qr), Some(qlbl)) = (layout.quick_fix_rect, &model.ball.action_btn_label) {
                        brush.SetColor(&rgba(14, 116, 144, 0.92));
                        t.FillRoundedRectangle(
                            &D2D1_ROUNDED_RECT {
                                rect: D2D_RECT_F {
                                    left: qr.left as f32,
                                    top: qr.top as f32,
                                    right: qr.right as f32,
                                    bottom: qr.bottom as f32,
                                },
                                radiusX: 12.0 * k,
                                radiusY: 12.0 * k,
                            },
                            &brush,
                        );
                        self.draw_text(qlbl, qr, 12.0 * k, rgba(241, 245, 255, 0.98), true, true);
                    }

                    // Crisp Stop pill button
                    if let Some(sr) = layout.stop_rect {
                        brush.SetColor(&rgba(225, 29, 72, 0.90));
                        t.FillRoundedRectangle(
                            &D2D1_ROUNDED_RECT {
                                rect: D2D_RECT_F {
                                    left: sr.left as f32,
                                    top: sr.top as f32,
                                    right: sr.right as f32,
                                    bottom: sr.bottom as f32,
                                },
                                radiusX: 14.0 * k,
                                radiusY: 14.0 * k,
                            },
                            &brush,
                        );
                        let sq_x = (sr.left as f32) + 13.0 * k;
                        let sq_y = (sr.top + sr.bottom) as f32 * 0.5;
                        let sq_r = 3.5 * k;
                        brush.SetColor(&rgba(255, 255, 255, 0.95));
                        t.FillRectangle(
                            &D2D_RECT_F {
                                left: sq_x - sq_r,
                                top: sq_y - sq_r,
                                right: sq_x + sq_r,
                                bottom: sq_y + sq_r,
                            },
                            &brush,
                        );
                        let stop_lbl = RectPx {
                            left: sr.left + (18.0 * k) as i32,
                            top: sr.top,
                            right: sr.right - (4.0 * k) as i32,
                            bottom: sr.bottom,
                        };
                        self.draw_text("停止", stop_lbl, 12.5 * k, rgba(255, 255, 255, 1.0), true, true);
                    }
                }
            }

            // 3. Nearby Frosted Glass Reply Card with Skydive On-Screen Typing + Glowing Dot
            if let (Some(card), Some(cr)) = (&model.reply_card, layout.card_rect) {
                brush.SetColor(&rgba(4, 8, 20, 0.36));
                t.FillRoundedRectangle(
                    &D2D1_ROUNDED_RECT {
                        rect: D2D_RECT_F {
                            left: (cr.left - 2) as f32,
                            top: (cr.top + 3) as f32,
                            right: (cr.right + 2) as f32,
                            bottom: (cr.bottom + 7) as f32,
                        },
                        radiusX: 15.0,
                        radiusY: 15.0,
                    },
                    &brush,
                );
                brush.SetColor(&rgba(14, 19, 34, 0.94));
                t.FillRoundedRectangle(
                    &D2D1_ROUNDED_RECT {
                        rect: D2D_RECT_F {
                            left: cr.left as f32,
                            top: cr.top as f32,
                            right: cr.right as f32,
                            bottom: cr.bottom as f32,
                        },
                        radiusX: 14.0,
                        radiusY: 14.0,
                    },
                    &brush,
                );
                brush.SetColor(&rgba(125, 211, 252, 0.42));
                t.DrawRoundedRectangle(
                    &D2D1_ROUNDED_RECT {
                        rect: D2D_RECT_F {
                            left: cr.left as f32,
                            top: cr.top as f32,
                            right: cr.right as f32,
                            bottom: cr.bottom as f32,
                        },
                        radiusX: 14.0,
                        radiusY: 14.0,
                    },
                    &brush,
                    1.3,
                    None,
                );

                // Subtle divider line below header
                brush.SetColor(&rgba(148, 163, 184, 0.16));
                t.DrawLine(
                    Vector2 { X: (cr.left + 12) as f32, Y: (cr.top + 39) as f32 },
                    Vector2 { X: (cr.right - 12) as f32, Y: (cr.top + 39) as f32 },
                    &brush,
                    1.0,
                    None,
                );

                let title_r = RectPx {
                    left: cr.left + 14,
                    top: cr.top + 10,
                    right: layout.card_pin_rect.map(|r| r.left - 8).unwrap_or(cr.right - 14),
                    bottom: cr.top + 34,
                };
                self.draw_text(&card.title, title_r, 12.8, rgba(94, 234, 212, 0.96), true, false);

                let draw_btn = |r: RectPx, txt: &str, bg: D2D1_COLOR_F| {
                    brush.SetColor(&bg);
                    t.FillRoundedRectangle(
                        &D2D1_ROUNDED_RECT {
                            rect: D2D_RECT_F {
                                left: r.left as f32,
                                top: r.top as f32,
                                right: r.right as f32,
                                bottom: r.bottom as f32,
                            },
                            radiusX: 7.0,
                            radiusY: 7.0,
                        },
                        &brush,
                    );
                    self.draw_text(txt, r, 11.2, rgba(241, 245, 255, 0.96), false, true);
                };
                if let Some(pr) = layout.card_pin_rect {
                    draw_btn(
                        pr,
                        if card.pinned { "已固定" } else { "固定" },
                        if card.pinned {
                            rgba(124, 58, 237, 0.92)
                        } else {
                            rgba(51, 65, 85, 0.72)
                        },
                    );
                }
                if let Some(cpr) = layout.card_copy_rect {
                    draw_btn(cpr, "复制", rgba(51, 65, 85, 0.72));
                }
                if let Some(clr) = layout.card_close_rect {
                    draw_btn(clr, "关闭", rgba(51, 65, 85, 0.62));
                }

                let mut body_text = card.body.clone();
                if let (Some(before), Some(after)) = (&card.diff_before, &card.diff_after) {
                    body_text.push_str(&format!("\n原内容：{before}\n待替换：{after}"));
                }
                let (c_shown, c_dot) = typewriter_progress(
                    body_text.chars().count(),
                    anim.card_body_base,
                    now.saturating_duration_since(anim.card_body_at).as_secs_f32(),
                );
                let body_r = RectPx {
                    left: cr.left + 14,
                    top: cr.top + 46,
                    right: cr.right - 14,
                    bottom: layout.card_confirm_rect.map(|r| r.top - 10).unwrap_or(cr.bottom - 12),
                };
                self.draw_writing_text(
                    &body_text,
                    body_r,
                    13.2,
                    rgba(237, 242, 250, 0.98),
                    rgba(167, 139, 250, 1.0),
                    c_shown,
                    c_dot,
                    false,
                );

                if let Some(cfr) = layout.card_confirm_rect {
                    draw_btn(cfr, "本机确认", rgba(15, 118, 110, 0.95));
                }
                if let Some(rjr) = layout.card_reject_rect {
                    draw_btn(rjr, "取消", rgba(71, 85, 105, 0.85));
                }
            }

            t.EndDraw(None, None)?;
            let blend = BLENDFUNCTION {
                BlendOp: AC_SRC_OVER as u8,
                BlendFlags: 0,
                SourceConstantAlpha: 255,
                AlphaFormat: AC_SRC_ALPHA as u8,
            };
            let at = POINT {
                x: b.left,
                y: b.top,
            };
            UpdateLayeredWindow(
                self.hwnd,
                None,
                Some(&at),
                Some(&SIZE { cx: w, cy: h }),
                Some(dib.dc),
                Some(&POINT::default()),
                COLORREF(0),
                Some(&blend),
                ULW_ALPHA,
            )?;
            if !self.shown {
                let _ = SetWindowPos(
                    self.hwnd,
                    Some(HWND_TOPMOST),
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                );
                self.shown = true;
            }
        }
        Ok(())
    }
}

impl Drop for RealOverlayWindow {
    fn drop(&mut self) {
        let _ = unsafe { DestroyWindow(self.hwnd) };
    }
}

// Resolve drag motion on the render thread, never inside the low-level hook.
// The cursor stays in physical desktop pixels. Only the grab offset scales.
fn layout_frame(
    model: &mut OverlayModel,
    displays: &[Display],
    motion: Option<BallMotion>,
) -> (Option<ComputedLayout>, Option<OverlayPosition>) {
    let Some(m) = motion.filter(|_| model.ball.visible && !displays.is_empty()) else {
        return (compute_layout(model, displays), None);
    };
    let (x, y) = m.pointer;
    let d = displays[display_for_point(displays, x, y)];
    let work = d.work;
    let scale = (if model.ball.compact_idle && !model.ball.continuous_mic
        && model.ball.state == "idle" { 44.0 } else { 48.0 }) * d.scale_factor()
        / m.diameter.max(1) as f32;
    let mut cx = x - (m.offset.0 as f32 * scale).round() as i32;
    if let Some(width) = m.strip_width {
        // A caption drag anchors the bar, not its left end. When the orb
        // changes sides at the middle of the monitor, the grip stays put.
        let shift = ((width - m.diameter) as f32 * scale * 0.5).round() as i32;
        cx += if cx > work.center().0 { shift } else { -shift };
    }
    let old = model.ball.position.replace(OverlayPosition {
        x: cx.clamp(work.left, work.right - 1),
        y: (y - (m.offset.1 as f32 * scale).round() as i32).clamp(work.top, work.bottom - 1),
    });
    let layout = compute_layout(model, displays);
    let drop = layout.as_ref().and_then(|l| l.orb_rect).filter(|_| m.released).map(|orb| {
        let (x, y) = orb.center();
        OverlayPosition { x, y }
    });
    model.ball.position = drop.or(old);
    (layout, drop)
}

enum OverlayCmd {
    Render,
    Quit,
}

pub struct OverlayController {
    sim_mode: bool,
    model: Arc<Mutex<OverlayModel>>,
    zones: HitZones,
    tx: Option<Sender<OverlayCmd>>,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl OverlayController {
    pub fn start(sim_mode: bool, zones: HitZones, events: Arc<dyn Fn(HostEvent) + Send + Sync>) -> Self {
        let model = Arc::new(Mutex::new(OverlayModel::default()));
        if sim_mode {
            return Self {
                sim_mode: true,
                model,
                zones,
                tx: None,
                handle: None,
            };
        }
        let (tx, rx) = channel::<OverlayCmd>();
        let z = zones.clone();
        let shared = model.clone();
        let (notify, releases) = channel::<HostEvent>();
        std::thread::spawn(move || {
            for event in releases { events(event); }
        });
        let handle = std::thread::spawn(move || {
            let mut win = RealOverlayWindow::new().ok();
            let mut current = OverlayModel::default();
            let mut anim = AnimState::default();
            let mut displays = list_displays();
            let mut last_disp_poll = Instant::now();
            let mut dragging = false;

            loop {
                let now = Instant::now();
                let wait = if dragging || anim.needs_fast_tick(&current, now) {
                    Duration::from_millis(16) // 60 FPS during active Skydive typing/stroke animation
                } else if current.ball.visible {
                    Duration::from_millis(45) // gentle orb breathing when idle
                } else {
                    Duration::from_millis(120)
                };

                let mut dirty = false;
                match rx.recv_timeout(wait) {
                    Ok(OverlayCmd::Quit) | Err(RecvTimeoutError::Disconnected) => break,
                    Ok(OverlayCmd::Render) => {
                        dirty = true;
                        // Sample the newest model, including locally committed drops.
                        while let Ok(cmd) = rx.try_recv() {
                            if matches!(cmd, OverlayCmd::Quit) { return; }
                        }
                        current = shared.lock().unwrap().clone();
                        anim.sync_from_model(&current, Instant::now());
                    }
                    Err(RecvTimeoutError::Timeout) => {
                        let mut msg = MSG::default();
                        while unsafe { PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE) }.as_bool() {
                            unsafe { DispatchMessageW(&msg) };
                        }
                        if current.ball.visible || !current.annotations.is_empty() || current.reply_card.is_some() {
                            dirty = true;
                        }
                    }
                }

                if dirty {
                    if last_disp_poll.elapsed() > Duration::from_secs(2) {
                        let fresh = list_displays();
                        if !fresh.is_empty() {
                            displays = fresh;
                        }
                        last_disp_poll = Instant::now();
                    }
                    let motion = z.motion_frame();
                    dragging = current.ball.visible && motion.is_some_and(|m| !m.released);
                    let (layout, dropped) = layout_frame(&mut current, &displays, motion);
                    if let Some(pos) = dropped {
                        shared.lock().unwrap().ball.position = Some(pos);
                        let _ = notify.send(HostEvent::BallPosition { x: pos.x, y: pos.y });
                    }
                    if let Some(layout) = layout {
                        z.set_all(layout.hit_zones.clone());
                        if let Some(w) = win.as_mut() {
                            let _ = w.render(&current, &layout, &anim, Instant::now());
                        }
                    } else {
                        z.set_all(vec![]);
                        if let Some(w) = win.as_mut() {
                            w.hide();
                        }
                    }
                }
            }
        });
        Self {
            sim_mode: false,
            model,
            zones,
            tx: Some(tx),
            handle: Some(handle),
        }
    }

    pub fn update<F: FnOnce(&mut OverlayModel)>(&self, f: F) -> Option<ComputedLayout> {
        let snapshot = {
            let mut m = self.model.lock().unwrap();
            f(&mut m);
            m.clone()
        };
        let displays = list_displays();
        let layout = compute_layout(&snapshot, &displays);
        if self.sim_mode {
            self.zones.set_all(
                layout
                    .as_ref()
                    .map(|l| l.hit_zones.clone())
                    .unwrap_or_default(),
            );
        } else if let Some(tx) = &self.tx {
            let _ = tx.send(OverlayCmd::Render);
        }
        layout
    }

    pub fn card_body(&self, card_id: &str) -> Option<String> {
        let m = self.model.lock().unwrap();
        m.reply_card
            .as_ref()
            .filter(|c| c.card_id == card_id)
            .map(|c| c.body.clone())
    }
}

impl Drop for OverlayController {
    fn drop(&mut self) {
        if let Some(tx) = self.tx.take() {
            let _ = tx.send(OverlayCmd::Quit);
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_disp(x: i32, y: i32, w: u32, h: u32, scale: u32, primary: bool) -> Display {
        Display {
            x,
            y,
            w,
            h,
            work: RectPx {
                left: x,
                top: y,
                right: x + w as i32,
                bottom: y + h as i32 - 48,
            },
            dpi: scale * 96 / 100,
            scale,
            primary,
        }
    }

    #[test]
    fn dragging_the_orb_across_displays_keeps_the_grab_offset_and_only_saves_on_release() {
        use crate::input_hook::{GuardCore, GuardEv, MouseEv};
        use crate::keys::Combo;
        let displays = [mk_disp(0, 0, 1920, 1080, 100, true), mk_disp(-2560, -300, 2560, 1440, 200, false)];
        let mut model = OverlayModel {
            ball: BallState { visible: true, compact_idle: true, state: "idle".into(), ..Default::default() },
            ..Default::default()
        };
        let zones = HitZones::default();
        let mut core = GuardCore::new(Combo::parse("Ctrl+Alt+Esc").unwrap(), None, Arc::default(), zones.clone());
        let layout = compute_layout(&model, &displays).unwrap();
        let (x, y) = layout.orb_rect.unwrap().center();
        zones.set_all(layout.hit_zones);
        let now = Instant::now();
        let down = MouseEv::Button(0, true);
        let up = MouseEv::Button(0, false);
        let (ev, v) = core.mouse(down, (x + 4, y), false, now);
        assert!(v.hide && ev.is_none() && v.warp.is_none());
        for i in 1..=1000 {
            let (ev, v) = core.mouse(MouseEv::Move(-2, 0), (x - 2 * i, 250), false, now);
            assert!(ev.is_none() && !v.hide && v.warp.is_none());
        }
        let (live, drop) = layout_frame(&mut model, &displays, zones.motion_frame());
        let live = live.unwrap();
        assert_eq!(live.ball_scale, 2.0);
        assert_eq!(live.orb_rect.unwrap().center(), (x - 2000 - 8, 250));
        assert_eq!(drop, None);
        assert_eq!(model.ball.position, None);
        zones.set_all(live.hit_zones);
        let (ev, v) = core.mouse(up, (-1080, 266), false, now);
        assert!(ev.is_none() && v.hide && v.warp.is_none());
        let (_, drop) = layout_frame(&mut model, &displays, zones.motion_frame());
        let pos = OverlayPosition { x: -1088, y: 266 };
        assert_eq!(drop, Some(pos));
        assert_eq!(model.ball.position, Some(pos));
        assert_eq!(zones.motion_frame(), None);
        let mut saved = compute_layout(&model, &displays).unwrap();
        assert_eq!(saved.orb_rect.unwrap().center(), (pos.x, pos.y));
        zones.set_all(std::mem::take(&mut saved.hit_zones));
        assert!(core.mouse(down, (pos.x, pos.y), false, now).1.hide);
        let (ev, v) = core.mouse(up, (pos.x + 2, pos.y), false, now);
        assert!(v.hide);
        assert_eq!(ev, Some(GuardEv::Hit(HitAction::OpenInputBar)));
        assert!(zones.motion_frame().is_none());
        assert_eq!(compute_layout(&model, &displays[..1]).unwrap().ball_rect, layout.ball_rect);
    }

    #[test]
    fn dragging_caption_across_center_keeps_pointer_inside_and_reports_physical_orb_position() {
        let displays = [mk_disp(0, 0, 1920, 1080, 100, true)];
        let mut m = OverlayModel {
            ball: BallState {
                visible: true, state: "continuous".into(), action_label: "常听中".into(),
                continuous_mic: true, show_stop: true, ..Default::default()
            },
            ..Default::default()
        };
        let before = compute_layout(&m, &displays).unwrap().ball_rect.unwrap();
        let motion = BallMotion {
            pointer: (1460, 420), offset: (-36, 0), diameter: 48,
            strip_width: Some(before.width()), released: true,
        };
        let (after, position) = layout_frame(&mut m, &displays, Some(motion));
        let layout = after.unwrap();
        let bar = layout.ball_rect.unwrap();
        let (x, y) = layout.orb_rect.unwrap().center();
        assert!(bar.contains(1460, 420) && (bar.center().0 - 1496).abs() <= 1);
        assert_eq!(position, Some(OverlayPosition { x, y }));
        assert_eq!(compute_layout(&m, &displays).unwrap().ball_rect, Some(bar));
        let encoded = serde_json::to_value(HostEvent::BallPosition { x, y }).unwrap();
        assert_eq!(encoded, serde_json::json!({"event":"ball_position","x":x,"y":y}));
        let cmd = serde_json::json!({"type":"overlay_ball","visible":true,"position":position});
        match serde_json::from_value::<crate::protocol::Command>(cmd).unwrap() {
            crate::protocol::Command::OverlayBall { position: saved, .. } => assert_eq!(saved, position),
            _ => panic!("unexpected overlay command"),
        }
    }

    #[test]
    fn status_drag_clamps_to_all_edges_and_maintains_separate_stop_and_mic_targets() {
        use crate::input_hook::{GuardCore, GuardEv, MouseEv};
        use crate::keys::Combo;
        for (scale, width) in [(100, 1920), (125, 1680), (150, 1920), (200, 640)] {
            let d = mk_disp(-(width as i32), -360, width, 1200, scale, true);
            for x in [d.x, -1] {
                for y in [d.y, d.work.bottom - 1] {
                    let mut model = OverlayModel {
                        ball: BallState {
                            visible: true, state: "executing".into(), continuous_mic: true, show_stop: true,
                            action_label: "处理任务中".into(), position: Some(OverlayPosition { x, y }),
                            ..Default::default()
                        },
                        ..Default::default()
                    };
                    let l = compute_layout(&model, &[d]).unwrap();
                    let br = l.ball_rect.unwrap();
                    assert!(br.left >= d.work.left && br.right <= d.work.right);
                    assert!(br.top >= d.work.top && br.bottom <= d.work.bottom);
                    let orb = l.orb_rect.unwrap();
                    assert_eq!(orb.left == br.left, x == d.x);
                    let zones = HitZones::default();
                    zones.set_all(l.hit_zones);
                    let mut core = GuardCore::new(Combo::parse("Ctrl+Alt+Esc").unwrap(), None, Arc::default(), zones.clone());
                    let now = Instant::now();
                    let down = MouseEv::Button(0, true);
                    let up = MouseEv::Button(0, false);
                    let a = (if x == d.x { orb.right + 12 } else { br.left + 30 }, br.center().1);
                    assert_eq!(zones.at(a.0, a.1), Some(HitAction::BallGrip));
                    let (ev, v) = core.mouse(down, a, false, now);
                    assert!(ev.is_none() && v.hide);
                    let (ev, v) = core.mouse(up, l.stop_rect.unwrap().center(), false, now);
                    assert!(ev.is_none() && v.hide);
                    assert!(layout_frame(&mut model, &[d], zones.motion_frame()).1.is_some());
                    for (r, action) in [
                        (l.continuous_off_rect.unwrap(), HitAction::ContinuousOff),
                        (l.stop_rect.unwrap(), HitAction::Stop)
                    ] {
                        let (ev, v) = core.mouse(down, r.center(), false, now);
                        assert!(v.hide);
                        assert_eq!(ev, Some(GuardEv::Hit(action)));
                        assert!(core.mouse(up, r.center(), false, now).1.hide);
                        assert!(zones.motion_frame().is_none());
                    }
                }
            }
        }
    }

    #[test]
    fn ink_animation_clears_the_text_even_on_wide_lines() {
        for k in [1.0, 1.25, 1.5, 2.0] {
            for (w, h) in [(1, 1), (27, 34), (132, 25), (1650, 18), (510, 310)] {
                let r = RectPx { left: -1800, top: -350, right: -1800 + w, bottom: -350 + h };
                let path = ink_path(r, k, INK_ANIM_SEC);
                assert!(ink_path(r, k, 0.1).len() < path.len());
                assert_eq!(path, ink_path(r, k, 5.0));
                for segment in path.windows(2) {
                    for step in 0..=8 {
                        let t = step as f32 / 8.0;
                        let x = segment[0].X + (segment[1].X - segment[0].X) * t;
                        let y = segment[0].Y + (segment[1].Y - segment[0].Y) * t;
                        let dx = (r.left as f32 - x).max(x - r.right as f32);
                        let dy = (r.top as f32 - y).max(y - r.bottom as f32);
                        let clearance = dx.max(dy) / k;
                        assert!((2.7..=INK_PAD - 2.7).contains(&clearance),
                            "{r:?} scale {k} clearance {clearance}");
                    }
                }
            }
        }
        let color = ink_color("#23BC5F");
        assert_eq!((color.r, color.g, color.b), (35.0/255.0, 188.0/255.0, 95.0/255.0));
    }

    #[test]
    fn ink_is_click_through_on_the_target_monitor_and_restarts_only_for_new_targets() {
        let displays = [mk_disp(0, 0, 1920, 1080, 100, true), mk_disp(-2560, -200, 2560, 1440, 200, false)];
        let rect = RectPx { left: -1450, top: -170, right: -1270, bottom: -114 };
        let mut model = OverlayModel {
            annotations: vec![
                AnnotationSpec::Ellipse { id: "paper".into(), rect, color: String::new() },
                AnnotationSpec::VirtualCursor { id: "tip".into(), x: -1250, y: -90, label: String::new(), clicking: false },
            ],
            ..Default::default()
        };
        let layout = compute_layout(&model, &displays).unwrap();
        assert_eq!(layout.annotation_scales, [2.0, 2.0]);
        assert_eq!(layout.bounds.left, rect.left - 28);
        assert!(layout.hit_zones.is_empty());
        model.ball = BallState { visible: true, display_index: 1, show_stop: true, ..Default::default() };
        let layout = compute_layout(&model, &displays).unwrap();
        let br = layout.ball_rect.unwrap();
        assert!(br.right < rect.left || br.left > rect.right || br.top > rect.bottom);
        let mut anim = AnimState::default();
        let now = Instant::now();
        anim.sync_from_model(&model, now);
        if let AnnotationSpec::VirtualCursor { x, .. } = &mut model.annotations[1] { *x += 1 }
        let later = now + Duration::from_secs(1);
        anim.sync_from_model(&model, later);
        assert_eq!(anim.ann_at, now);
        if let AnnotationSpec::Ellipse { rect, .. } = &mut model.annotations[0] { rect.left += 1 }
        anim.sync_from_model(&model, later);
        assert_eq!(anim.ann_at, later);
    }

    #[test]
    fn orb_keeps_focus_during_work_and_can_never_open_the_mic() {
        let displays = [mk_disp(0, 0, 1920, 1080, 100, true)];
        for state in ["idle", "stopped", "continuous", "followup", "listening", "processing", "executing"] {
            for continuous_mic in [false, true] {
                let model = OverlayModel {
                    ball: BallState {
                        visible: true, state: state.into(), show_stop: true, continuous_mic,
                        action_label: "操作状态".into(), ..Default::default()
                    },
                    ..Default::default()
                };
                let layout = compute_layout(&model, &displays).unwrap();
                let zones = HitZones::default();
                zones.set_all(layout.hit_zones.clone());
                let rect = layout.ball_rect.unwrap();
                let expected = match state {
                    "processing" | "executing" | "listening" => HitAction::Inactive,
                    _ => HitAction::OpenInputBar,
                };
                assert_eq!(zones.at(rect.left + 24, rect.top + 24), Some(expected));
                let (x, y) = layout.stop_rect.unwrap().center();
                assert_eq!(zones.at(x, y), Some(HitAction::Stop));
                assert_eq!(layout.continuous_off_rect.is_some(), continuous_mic);
                if let Some(off) = layout.continuous_off_rect {
                    let (x, y) = off.center();
                    assert_eq!(zones.at(x, y), Some(HitAction::ContinuousOff));
                }
            }
        }
    }

    #[test]
    fn followup_caption_stays_visible_without_hiding_mic_or_stop() {
        let status = "可接着说 · 还可 3 轮";
        for (scale, width) in [(100, 1920), (125, 1366), (150, 1920), (200, 1280), (200, 640)] {
            let displays = [mk_disp(-(width as i32), 0, width, 1280, scale, false)];
            for state in ["idle", "continuous", "followup"] {
                let model = OverlayModel {
                    ball: BallState {
                        visible: true, state: state.into(), show_stop: true, continuous_mic: true,
                        action_label: status.into(), compact_idle: true, ..Default::default()
                    },
                    ..Default::default()
                };
                let layout = compute_layout(&model, &displays).unwrap();
                assert!(!layout.ball_compact);
                let pill = layout.ball_rect.unwrap();
                let mic = layout.continuous_off_rect.unwrap();
                let stop = layout.stop_rect.unwrap();
                assert!(pill.left >= displays[0].x && pill.right <= 0);
                assert!(mic.right < stop.left && stop.right <= pill.right);
                let k = layout.ball_scale;
                let available = mic.left - (8.0 * k) as i32 - pill.left - (44.0 * k) as i32;
                let size = if (available as f32) < 170.0 * k { 12.0 * k } else { 14.0 * k };
                assert_eq!(single_line(&ball_display_text(&model.ball), available, size), status);
            }
        }
    }

    #[test]
    fn status_precedes_long_transcripts_and_followup_drops_previous_words() {
        let mut ball = BallState {
            state: "processing".into(), action_label: "处理中".into(),
            transcript: "刚才的话".repeat(30), ..Default::default()
        };
        let caption = single_line(&ball_display_text(&ball), 200, 14.0);
        assert!(caption.starts_with("处理中 · ") && caption.ends_with('…'));
        ball.state = "followup".into();
        ball.action_label = "可接着说".into();
        assert_eq!(ball_display_text(&ball), "可接着说");
    }

    #[test]
    fn negative_monitor_and_mixed_dpi_layout_clamps_reply_card_and_stop_button() {
        let displays = vec![
            mk_disp(0, 0, 2560, 1440, 150, true),
            mk_disp(-1920, 0, 1920, 1080, 100, false),
        ];
        let model = OverlayModel {
            ball: BallState {
                visible: true,
                state: "executing".into(),
                transcript: "向下滚两屏".into(),
                action_label: "滚动中".into(),
                show_stop: true,
                continuous_mic: false,
                display_index: 1,
                position: None,
                compact_idle: false,
                action_btn_id: None,
                action_btn_label: None,
            },
            annotations: vec![AnnotationSpec::Arrow {
                id: "a1".into(),
                from: (-800, 300),
                to: (-600, 320),
                label: "搜索按钮".into(),
                color: "violet".into(),
            }],
            reply_card: Some(ReplyCardState {
                card_id: "card1".into(),
                position: None,
                anchor_rect: RectPx {
                    left: -200,
                    top: 300,
                    right: -50,
                    bottom: 340,
                },
                title: "按钮说明".into(),
                body: "点击后提交当前搜索词".into(),
                pinned: false,
                copyable: true,
                diff_before: None,
                diff_after: None,
                confirm_action_id: None,
                streaming: false,
                expanded: false,
                status_badge: None,
                action_btn_id: None,
                action_btn_label: None,
            }),
        };
        let layout = compute_layout(&model, &displays).unwrap();
        let br = layout.ball_rect.unwrap();
        assert!(br.left < -500 && br.right < 0, "ball centered on negative monitor: {br:?}");
        let sr = layout.stop_rect.unwrap();
        assert!(br.contains(sr.left + 2, sr.top + 2));
        let cr = layout.card_rect.unwrap();
        assert!(
            cr.left >= -1920 && cr.right <= 0,
            "card stays inside negative monitor work area: {cr:?}"
        );
        assert!(layout.hit_zones.iter().any(|(a, _)| matches!(a, HitAction::Stop)));
        assert!(layout.hit_zones.iter().any(|(a, _)| matches!(a, HitAction::CardPin(_))));
        assert!(layout.hit_zones.iter().any(|(a, _)| matches!(a, HitAction::CardCopy(_))));
        assert!(layout.hit_zones.iter().any(|(a, _)| matches!(a, HitAction::CardClose(_))));
    }

    #[test]
    fn skydive_typewriter_and_stroke_animations_progress_smoothly() {
        let (s0, d0) = typewriter_progress(20, 0.0, 0.0);
        assert_eq!(s0, 0.0);
        assert_eq!(d0, 1.0);

        let (s_mid, d_mid) = typewriter_progress(20, 0.0, 0.3);
        assert!(s_mid > 8.0 && s_mid < 15.0 && d_mid == 1.0);

        let (s_end, d_end) = typewriter_progress(20, 0.0, 2.0);
        assert!(s_end >= 20.0);
        assert_eq!(d_end, 0.0, "glowing dot fades out cleanly after typing finishes");

        assert_eq!(stroke_progress(0.0), 0.0);
        assert!(stroke_progress(0.15) > 0.5);
        assert_eq!(stroke_progress(1.0), 1.0);
    }
}
