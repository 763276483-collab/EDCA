//! Native Win32 Dark Translucent Floating Input Bar & Independent Expandable Reply Card.
//!
//! Designed for EDCA Skydive Phase 3:
//! - Bottom-centered floating input bar (640–820 logical px wide, narrow-screen margin, 18 logical px font,
//!   1–6 lines auto-expand then scroll, drag, resize, position persistence, Shift+Enter newline,
//!   Enter send, strict Chinese IME composition guard, focus-only-when-editing + target HWND handoff).
//! - Independent expandable reply card (480–680 logical px wide, layout-adaptive height up to 55% of
//!   monitor work area then vertical scroll, selectable & copyable rich text via RICHEDIT50W supporting
//!   paragraphs / headings / lists / code blocks, incremental streaming that preserves user scroll-up,
//!   pin / copy / expand / close / confirm / reject / quick-fix actions).
//! - Excluded from screen captures via `WDA_EXCLUDEFROMCAPTURE` (unless isolated QA screenshot env is set).
//! - Registers HWNDs with `OwnWindows` so interacting with our own UI never triggers false `UserTakeover`.
//!
//! Attribution:
//! - Native Win32 IME/focus-restore pattern inspired by SayHand `type_box.rs` (MIT, Copyright (c) 2026 Lenfaa).
//! - Bottom dark translucent floating bar & caption-to-card ergonomics inspired by MiniSkydive (Apache-2.0, MiG-NJU).
use crate::displays::{display_for_point, list as list_displays, Display, RectPx};
use crate::dock_style::{DockStyles, StyleRequest, TextStyle, BG_CARD, BG_FIELD, FG_MAIN};
use serde_json::{json, Value};
use crate::input_hook::OwnWindows;
use crate::overlay_ui::copy_to_clipboard;
use crate::protocol::{now_unix_ms, HostEvent, OverlayPosition};
use std::cell::{Cell, RefCell};
use std::ffi::c_void;
use std::mem::size_of;
use std::sync::mpsc::{channel, Sender};
use std::sync::Arc;
use std::time::{Duration, Instant};
use windows::core::{s, w, PCWSTR};
use windows::Win32::Foundation::*;
use windows::Win32::Graphics::Gdi::*;
use windows::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress, LoadLibraryW};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetCapture, GetKeyState, ReleaseCapture, SendInput, SetCapture, SetFocus, INPUT,
    INPUT_MOUSE, VK_CONTROL, VK_ESCAPE, VK_LBUTTON, VK_PROCESSKEY, VK_RBUTTON, VK_RETURN, VK_SHIFT,
};
use windows::Win32::UI::WindowsAndMessaging::*;

// Standard Win32 EDIT / RichEdit / IME constants (avoids extra Cargo feature flags for offline builds)
const ES_MULTILINE: u32 = 0x0004;
const ES_AUTOVSCROLL: u32 = 0x0040;
const ES_READONLY: u32 = 0x0800;
const ES_WANTRETURN: u32 = 0x1000;
const EN_CHANGE: u32 = 0x0300;
const EM_SETSEL: u32 = 0x00B1;
const EM_GETSEL: u32 = 0x00B0;
const EM_GETFIRSTVISIBLELINE: u32 = 0x00CE;
const EM_LINEINDEX: u32 = 0x00BB;
const EM_LINEFROMCHAR: u32 = 0x00C9;
const EM_EXLIMITTEXT: u32 = 0x0435;
const EM_GETLINECOUNT: u32 = 0x00BA;
const EM_LINESCROLL: u32 = 0x00B6;
const EM_REPLACESEL: u32 = 0x00C2;
const EM_SETLIMITTEXT: u32 = 0x00C5;
const EM_SETBKGNDCOLOR: u32 = 0x0443; // WM_USER + 67
const EM_SETCHARFORMAT: u32 = 0x0444; // WM_USER + 68
const EM_SETPARAFORMAT: u32 = 0x0447; // WM_USER + 71
const EM_GETSCROLLPOS: u32 = 0x04DD; // WM_USER + 221
const EM_SETSCROLLPOS: u32 = 0x04DE; // WM_USER + 222
const EM_AUTOURLDETECT: u32 = 0x045B;
const SCF_SELECTION: usize = 0x0001;
const SCF_ALL: usize = 0x0004;
const CFM_BOLD: u32 = 0x0000_0001;
const CFM_COLOR: u32 = 0x4000_0000;
const CFM_FACE: u32 = 0x2000_0000;
const CFM_SIZE: u32 = 0x8000_0000;
const CFM_BACKCOLOR: u32 = 0x0400_0000;
const CFE_BOLD: u32 = 0x0001;
const PFM_STARTINDENT: u32 = 0x0000_0001;
const PFM_SPACEBEFORE: u32 = 0x0000_0040;
const PFM_SPACEAFTER: u32 = 0x0000_0080;
const PFM_LINESPACING: u32 = 0x0000_0100;
const WM_IME_STARTCOMPOSITION: u32 = 0x010D;
const WM_IME_ENDCOMPOSITION: u32 = 0x010E;
const WM_APP_DOCK_CMD: u32 = WM_APP + 41;
const MIC_TIMER: usize = 43;
const CARD_DRAG_TIMER: usize = 44;
const WM_APP_CARD_LAYOUT: u32 = WM_APP + 45;
const MIC_HOLD: Duration = Duration::from_millis(500);

// Theme palette (dark semi-transparent surface, crisp light body text, restrained cyan-blue accents)
const BG_BAR: u32 = 0x0022_1710; // COLORREF BGR for #101722
const BG_HEADER: u32 = 0x002B_1D15; // #151D2B
const BG_BTN: u32 = 0x003F_2F22; // #222F3F
const BG_BTN_ACTIVE: u32 = 0x008A_5F0E; // #0E5F8A cyan-blue
const BG_BTN_CYAN: u32 = 0x00C8_8A0B; // #0B8AC8 bright cyan-blue
const BG_BTN_DANGER: u32 = 0x0048_25B9; // #B92548 red-rose
const BG_BTN_CONFIRM: u32 = 0x006E_760F; // #0F766E teal-emerald
const BG_CODE: u32 = 0x0038_281D; // #1D2838
const BORDER_SUBTLE: u32 = 0x0058_4433; // #334458
const BORDER_CYAN: u32 = 0x00EC_B822; // #22B8EC
const FG_TITLE: u32 = 0x00F8_DD38; // #38DDF8 cyan-blue accent
const FG_MUTED: u32 = 0x00B8_A394; // #94A3B8
const FG_WARN: u32 = 0x005C_C4F8; // #F8C45C
const FG_ERROR: u32 = 0x0088_78FB; // #FB7888
const FG_CODE: u32 = 0x00FC_E5BA; // #BAE5FC

#[repr(C)]
struct CharFormat2W {
    cb_size: u32,
    dw_mask: u32,
    dw_effects: u32,
    y_height: i32,
    y_offset: i32,
    cr_text_color: u32,
    b_char_set: u8,
    b_pitch_and_family: u8,
    sz_face_name: [u16; 32],
    w_weight: u16,
    s_spacing: i16,
    cr_back_color: u32,
    lcid: u32,
    dw_cookie: u32,
    s_style: i16,
    w_kerning: u16,
    b_underline_type: u8,
    b_animation: u8,
    b_rev_author: u8,
    b_underline_color: u8,
}

impl Default for CharFormat2W {
    fn default() -> Self {
        Self {
            cb_size: size_of::<CharFormat2W>() as u32,
            dw_mask: 0,
            dw_effects: 0,
            y_height: 0,
            y_offset: 0,
            cr_text_color: FG_MAIN,
            b_char_set: 1,
            b_pitch_and_family: 0,
            sz_face_name: [0u16; 32],
            w_weight: 400,
            s_spacing: 0,
            cr_back_color: BG_CARD,
            lcid: 0,
            dw_cookie: 0,
            s_style: 0,
            w_kerning: 0,
            b_underline_type: 0,
            b_animation: 0,
            b_rev_author: 0,
            b_underline_color: 0,
        }
    }
}

#[repr(C)]
struct ParaFormat2 {
    cb_size: u32,
    dw_mask: u32,
    w_number_ing: u16,
    w_effects: u16,
    dx_start_indent: i32,
    dx_right_indent: i32,
    dx_offset: i32,
    w_alignment: u16,
    c_tab_count: i16,
    rgx_tabs: [i32; 32],
    dy_space_before: i32,
    dy_space_after: i32,
    dy_line_spacing: i32,
    s_style: i16,
    b_line_spacing_rule: u8,
    b_outline_level: u8,
    w_shading_weight: u16,
    w_shading_style: u16,
    w_numbering_start: u16,
    w_numbering_style: u16,
    w_numbering_tab: u16,
    w_border_space: u16,
    w_border_width: u16,
    w_borders: u16,
}

impl Default for ParaFormat2 {
    fn default() -> Self {
        Self {
            cb_size: size_of::<ParaFormat2>() as u32,
            dw_mask: 0,
            w_number_ing: 0,
            w_effects: 0,
            dx_start_indent: 0,
            dx_right_indent: 0,
            dx_offset: 0,
            w_alignment: 0,
            c_tab_count: 0,
            rgx_tabs: [0i32; 32],
            dy_space_before: 0,
            dy_space_after: 0,
            dy_line_spacing: 0,
            s_style: 0,
            b_line_spacing_rule: 0,
            b_outline_level: 0,
            w_shading_weight: 0,
            w_shading_style: 0,
            w_numbering_start: 0,
            w_numbering_style: 0,
            w_numbering_tab: 0,
            w_border_space: 0,
            w_border_width: 0,
            w_borders: 0,
        }
    }
}

/// Checks if QA capture mode is explicitly opted-in for isolated screenshot verification.
/// In normal production runs, this is ALWAYS false and WDA_EXCLUDEFROMCAPTURE is strictly enforced.
pub fn capture_exclusion_enabled() -> bool {
    std::env::var("EDCA_SKYDIVE_TEST_NO_WDA")
        .map(|v| v.trim() != "1")
        .unwrap_or(true)
}

fn apply_dwm_chrome(hwnd: HWND) {
    unsafe {
        if capture_exclusion_enabled() {
            let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
        }
        if let Ok(dwm) = LoadLibraryW(w!("dwmapi.dll")) {
            if let Some(proc_fn) = GetProcAddress(dwm, s!("DwmSetWindowAttribute")) {
                type DwmFn = unsafe extern "system" fn(HWND, u32, *const c_void, u32) -> i32;
                let set_attr: DwmFn = std::mem::transmute(proc_fn);
                let dark: i32 = 1;
                let _ = set_attr(hwnd, 20, &dark as *const i32 as *const c_void, 4);
                let round: i32 = 2; // DWMWCP_ROUND
                let _ = set_attr(hwnd, 33, &round as *const i32 as *const c_void, 4);
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Pure Geometry & Layout Calculators (100% unit-testable at 100/150/200% DPI)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
pub struct InputBarSpec {
    pub visible: bool,
    pub focus: bool,
    pub placeholder: String,
    pub saved_x: Option<i32>,
    pub saved_y: Option<i32>,
    pub saved_width: Option<i32>,
    pub status_text: String,
    pub status_level: String,
    pub action_btn_id: Option<String>,
    pub action_btn_label: Option<String>,
    pub display_index: usize,
}

impl Default for InputBarSpec {
    fn default() -> Self {
        Self {
            visible: false,
            focus: false,
            placeholder: "输入指令或提问（Enter 发送 · Shift+Enter 换行）".into(),
            saved_x: None,
            saved_y: None,
            saved_width: None,
            status_text: String::new(),
            status_level: "info".into(),
            action_btn_id: None,
            action_btn_label: None,
            display_index: 0,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct DockCardSpec {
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

impl DockCardSpec {
    fn is_note(&self) -> bool {
        self.card_id.starts_with("note_")
    }

    fn movable_as(&self, card_id: &str) -> bool {
        !card_id.trim().is_empty() && self.card_id == card_id && self.confirm_action_id.is_none()
    }

    // A note's first explicit position belongs only to this note. Subsequent
    // stream packets can still carry its original, pre-drag coordinates.
    fn inherit_note_position(&mut self, previous: Option<&Self>) {
        if self.is_note() {
            if let Some(old) = previous.filter(|old| old.card_id == self.card_id) {
                self.position = old.position.or(self.position);
            }
        }
    }
}

/// Computes DPI-scaled bottom-centered floating input bar bounds (640..=820 logical px, 1..=6 rows).
pub fn compute_input_bar_rect(
    disp: &Display,
    saved_x: Option<i32>,
    saved_y: Option<i32>,
    saved_logical_w: Option<i32>,
    rows: u32,
    has_status_strip: bool,
) -> (RectPx, i32) {
    input_bar_rect(disp, saved_x, saved_y, saved_logical_w, rows, has_status_strip, TextStyle::BAR)
}

fn input_bar_rect(
    disp: &Display, saved_x: Option<i32>, saved_y: Option<i32>, saved_logical_w: Option<i32>,
    rows: u32, has_status_strip: bool, style: TextStyle,
) -> (RectPx, i32) {
    let k = disp.scale_factor();
    let margin = (16.0 * k).round() as i32;
    let work = disp.work;
    let max_avail_w = (work.width() - margin * 2).max((260.0 * k).round() as i32);
    let desired_logical_w = saved_logical_w.unwrap_or(720).clamp(640, 820);
    let phys_w = ((desired_logical_w as f32) * k).round() as i32;
    let w = phys_w.min(max_avail_w);

    let clamped_rows = rows.clamp(1, 6) as f32;
    let line_h = (style.size as f32 * 1.45).ceil().max(26.) * k;
    let pad_v = 22.0 * k;
    let status_h = if has_status_strip { 30.0 * k } else { 0.0 };
    let h = ((clamped_rows * line_h + pad_v + status_h).round() as i32)
        .clamp((56.0 * k).round() as i32, (work.height() * 45 / 100).max((120.0 * k).round() as i32));

    let default_x = work.left + (work.width() - w) / 2;
    let default_y = work.bottom - h - (22.0 * k).round() as i32;

    let x = saved_x.unwrap_or(default_x).clamp(
        work.left + margin,
        (work.right - w - margin).max(work.left + margin),
    );
    let y = saved_y.unwrap_or(default_y).clamp(
        work.top + margin,
        (work.bottom - h - margin).max(work.top + margin),
    );
    let logical_w = ((w as f32) / k).round() as i32;
    (
        RectPx {
            left: x,
            top: y,
            right: x + w,
            bottom: y + h,
        },
        logical_w,
    )
}

/// Estimates display lines for Chinese/English mixed text given logical column width.
pub fn estimate_wrapped_lines(text: &str, logical_body_w: f32, font_logical_px: f32) -> usize {
    let chars_per_line = ((logical_body_w / (font_logical_px * 0.92)).floor() as usize).max(12);
    let mut lines = 0usize;
    for raw_line in text.split('\n') {
        let mut units = 0.0f32;
        for ch in raw_line.chars() {
            units += if ch.is_ascii() { 0.56 } else { 1.0 };
        }
        let need = (units / chars_per_line as f32).ceil() as usize;
        lines += need.max(1);
    }
    lines.max(1)
}

/// Computes DPI-scaled Reply Card rect (480..=680 logical px wide, adaptive height capped at 55% work area,
/// avoiding target anchor, input bar, and taskbar).
pub fn compute_reply_card_rect(
    card: &DockCardSpec,
    displays: &[Display],
    bar_rect: Option<RectPx>,
) -> (RectPx, bool) {
    reply_card_rect(card, displays, bar_rect, TextStyle::CARD)
}

fn reply_card_rect(
    card: &DockCardSpec, displays: &[Display], bar_rect: Option<RectPx>, style: TextStyle,
) -> (RectPx, bool) {
    let (ax, ay) = card.anchor_rect.center();
    let idx = match card.position {
        Some(pos) => display_for_point(displays, pos.x, pos.y),
        None => display_for_point(displays, ax, ay),
    };
    let disp = &displays[idx];
    let k = disp.scale_factor();
    let work = disp.work;
    let margin = (14.0 * k).round() as i32;

    let body_chars = card.body.chars().count();
    let has_code = card.body.contains("```");
    let target_logical_w = if card.expanded {
        680
    } else if has_code || body_chars > 220 {
        620
    } else if body_chars > 90 {
        560
    } else {
        480
    };
    let font_size = style.size as f32;
    let target_logical_w = (target_logical_w + (style.size.saturating_sub(16) as i32) * 10).min(680);
    let max_w = (work.width() - margin * 2).max((280.0 * k).round() as i32).min(work.width());
    let cw = ((target_logical_w as f32) * k).round().min(max_w as f32) as i32;
    let logical_w = (cw as f32) / k;

    let mut full_body = card.body.clone();
    if let (Some(b), Some(a)) = (&card.diff_before, &card.diff_after) {
        full_body.push_str(&format!("\n原内容：{b}\n待替换：{a}"));
    }
    let est_lines = estimate_wrapped_lines(&full_body, (logical_w - 48.0).max(120.0),
        font_size * if style.bold { 1.1 } else { 1.0 });
    let header_h = 44.0;
    let footer_h = if card.confirm_action_id.is_some() || card.action_btn_id.is_some() {
        46.0
    } else {
        14.0
    };
    let content_h = (est_lines as f32) * (font_size * 1.5 + 2.) + 22.0;
    let raw_h = ((header_h + content_h + footer_h) * k).round() as i32;
    let min_h = (128.0 * k).round() as i32;
    let max_h = ((work.height() as f32) * 0.55).round() as i32;
    let max_h = max_h.max(min_h);
    let ch = raw_h.clamp(min_h, max_h);
    // Once moved by hand, the top-left corner takes precedence over automatic
    // placement. Keep it still during streaming, except to stay on the monitor.
    if let Some(pos) = card.position {
        let rect = clamp_card(pos, cw, ch, work);
        return (rect, raw_h > rect.height() || rect.width() < cw);
    }
    let anchor = card.anchor_rect;
    let area = RectPx {
        left: work.left + margin, top: work.top + margin,
        right: work.right - margin, bottom: work.bottom - margin,
    };
    let min_w = cw.min((300.0 * k).round() as i32);
    let gap = (18.0 * k).round() as i32;
    let padded_anchor = RectPx {
        left: anchor.left.saturating_sub(gap), top: anchor.top.saturating_sub(gap),
        right: anchor.right.saturating_add(gap), bottom: anchor.bottom.saturating_add(gap),
    };
    let orb_bottom = work.top + (68.0 * k).round() as i32;
    let overlap_area = |a: RectPx, b: RectPx| -> i64 {
        let ox = (a.right.min(b.right) - a.left.max(b.left)).max(0) as i64;
        let oy = (a.bottom.min(b.bottom) - a.top.max(b.top)).max(0) as i64;
        ox * oy
    };

    // Search free strips on all four sides. On a narrow monitor a scrollable
    // shorter card above or below the line is preferable to covering the paper.
    let mut spaces = vec![area];
    for obstacle in [Some(padded_anchor), bar_rect].into_iter().flatten() {
        let mut next = Vec::new();
        for space in spaces {
            let l = space.left.max(obstacle.right);
            let r = space.right.min(obstacle.left);
            let t = space.top.max(obstacle.bottom);
            let b = space.bottom.min(obstacle.top);
            for free in [
                RectPx { left: l, ..space }, RectPx { right: r, ..space },
                RectPx { top: t, ..space }, RectPx { bottom: b, ..space },
            ] {
                if free.left < free.right && free.top < free.bottom
                    && free.width() >= min_w && free.height() >= min_h
                {
                    next.push(free);
                }
            }
            // An anchor may describe the entire window. Keep a fallback for
            // cases where there is no usable free region at all.
            next.push(space);
        }
        spaces = next;
    }

    let mut best = None;
    for space in spaces {
        let w = cw.min(space.width());
        let h = ch.min(space.height());
        let x = (ax - w / 2).clamp(space.left, space.right - w);
        let y = anchor.top.max(orb_bottom).clamp(space.top, space.bottom - h);
        let r = RectPx { left: x, top: y, right: x + w, bottom: y + h };
        let score = (
            overlap_area(r, anchor),
            overlap_area(r, padded_anchor),
            bar_rect.map_or(0, |br| overlap_area(r, br)),
            y < orb_bottom,
            -(w as i64 * h as i64),
        );
        if best.is_none_or(|(old, _)| score < old) {
            best = Some((score, r));
        }
    }
    let rect = best.unwrap().1;
    (rect, raw_h > rect.height() || rect.width() < cw)
}

fn clamp_card(pos: OverlayPosition, width: i32, height: i32, work: RectPx) -> RectPx {
    let width = width.min(work.width());
    let height = height.min(work.height());
    let left = pos.x.clamp(work.left, work.right - width);
    let top = pos.y.clamp(work.top, work.bottom - height);
    RectPx { left, top, right: left + width, bottom: top + height }
}

/// Distances are logical pixels. Move the actual card, which can be narrower
/// than the preferred size when the initial layout avoided a paper anchor.
fn moved_card_rect(current: RectPx, displays: &[Display], direction: &str, pixels: i32) -> Option<RectPx> {
    let (cx, cy) = current.center();
    let display = displays.get(display_for_point(displays, cx, cy))?;
    let work = display.work;
    let (w, h) = (current.width(), current.height());
    if w == 0 || h == 0 || w > work.width() || h > work.height() {
        return None;
    }
    let scale = display.scale_factor();
    let logical = if pixels > 0 { pixels } else { 80 };
    let step = ((logical as f32 * scale).round() as i32).max(1);
    let margin = (14.0 * scale).round() as i32;
    let mx = margin.min((work.width() - w) / 2);
    let my = margin.min((work.height() - h) / 2);
    let (x, y) = match direction {
        "left" => (current.left.saturating_sub(step), current.top),
        "right" => (current.left.saturating_add(step), current.top),
        "up" => (current.left, current.top.saturating_sub(step)),
        "down" => (current.left, current.top.saturating_add(step)),
        "top_left" => (work.left + mx, work.top + my),
        "top_right" => (work.right - w - mx, work.top + my),
        "bottom_left" => (work.left + mx, work.bottom - h - my),
        "bottom_right" => (work.right - w - mx, work.bottom - h - my),
        "center" => (work.left + (work.width() - w) / 2, work.top + (work.height() - h) / 2),
        "center_left" => (work.left + mx, work.top + (work.height() - h) / 2),
        "center_right" => (work.right - w - mx, work.top + (work.height() - h) / 2),
        "top" => (work.left + (work.width() - w) / 2, work.top + my),
        "bottom" => (work.left + (work.width() - w) / 2, work.bottom - h - my),
        _ => return None,
    };
    Some(clamp_card(OverlayPosition { x, y }, w, h, work))
}

struct CardDrag {
    cursor: (i32, i32),
    start: RectPx,
    scale: f32,
    displays: Vec<Display>,
    previous: Option<OverlayPosition>,
    moved: bool,
}

impl CardDrag {
    fn position(&self, x: i32, y: i32, display: &Display) -> OverlayPosition {
        let ratio = display.scale_factor() / self.scale;
        let grab_x = ((self.cursor.0 - self.start.left) as f32 * ratio).round() as i32;
        let grab_y = ((self.cursor.1 - self.start.top) as f32 * ratio).round() as i32;
        // Select the destination display by the user's hand. The prospective
        // top-left can still be on the old monitor while crossing its edge.
        let work = display.work;
        OverlayPosition {
            x: (x - grab_x).clamp(work.left, work.right - 1),
            y: (y - grab_y).clamp(work.top, work.bottom - 1),
        }
    }
}

/// Checks whether a Win32 RichEdit/Edit scrollbar is near the bottom (for streaming auto-scroll guard).
pub fn is_scroll_near_bottom(pos: i32, page: u32, max: i32, tolerance: i32) -> bool {
    if max <= 0 || page as i32 >= max {
        return true;
    }
    pos + (page as i32) + tolerance >= max
}

/// Parses lightweight Markdown blocks into styled segments for RichEdit formatting.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum TextSegmentKind {
    Heading,
    Paragraph,
    ListItem,
    CodeBlock,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StyledSegment {
    pub kind: TextSegmentKind,
    pub text: String,
}

pub fn parse_reply_segments(body: &str) -> Vec<StyledSegment> {
    let mut out = Vec::new();
    let mut in_code = false;
    let mut code_buf: Vec<String> = Vec::new();
    let mut para_buf: Vec<String> = Vec::new();

    let flush_para = |buf: &mut Vec<String>, out: &mut Vec<StyledSegment>| {
        if !buf.is_empty() {
            out.push(StyledSegment {
                kind: TextSegmentKind::Paragraph,
                text: buf.join("\n"),
            });
            buf.clear();
        }
    };

    for raw in body.replace("\r\n", "\n").lines() {
        let trimmed = raw.trim();
        if trimmed.starts_with("```") {
            if in_code {
                out.push(StyledSegment {
                    kind: TextSegmentKind::CodeBlock,
                    text: code_buf.join("\n"),
                });
                code_buf.clear();
                in_code = false;
            } else {
                flush_para(&mut para_buf, &mut out);
                in_code = true;
            }
            continue;
        }
        if in_code {
            code_buf.push(raw.to_string());
            continue;
        }
        if trimmed.is_empty() {
            flush_para(&mut para_buf, &mut out);
            continue;
        }
        if let Some(h) = trimmed.strip_prefix("### ").or_else(|| trimmed.strip_prefix("## ")).or_else(|| trimmed.strip_prefix("# ")) {
            flush_para(&mut para_buf, &mut out);
            out.push(StyledSegment {
                kind: TextSegmentKind::Heading,
                text: h.trim().to_string(),
            });
            continue;
        }
        let bullet = ["- ", "* ", "• "].into_iter().find_map(|p| trimmed.strip_prefix(p));
        let is_numbered = trimmed
            .split_once(". ")
            .map(|(n, _)| !n.is_empty() && n.len() <= 3 && n.chars().all(|c| c.is_ascii_digit()))
            .unwrap_or(false);
        if bullet.is_some() || is_numbered {
            flush_para(&mut para_buf, &mut out);
            let clean = if let Some(item) = bullet {
                format!("• {}", item.trim())
            } else {
                trimmed.to_string()
            };
            out.push(StyledSegment {
                kind: TextSegmentKind::ListItem,
                text: clean,
            });
            continue;
        }
        para_buf.push(raw.to_string());
    }
    if in_code && !code_buf.is_empty() {
        out.push(StyledSegment {
            kind: TextSegmentKind::CodeBlock,
            text: code_buf.join("\n"),
        });
    }
    flush_para(&mut para_buf, &mut out);
    if out.is_empty() && !body.is_empty() {
        out.push(StyledSegment {
            kind: TextSegmentKind::Paragraph,
            text: body.to_string(),
        });
    }
    out
}

// ---------------------------------------------------------------------------
// Controller Interface (runs on dedicated Win32 GUI thread when !sim_mode)
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MicMode {
    Unavailable,
    Off,
    Busy,
    On,
}

impl MicMode {
    pub fn from_ball(enabled: bool, continuous: bool, state: &str) -> Self {
        if continuous {
            Self::On // Immediate mute stays available during model and input work.
        } else if !enabled {
            Self::Unavailable
        } else if matches!(state, "processing" | "executing" | "listening") {
            Self::Busy
        } else {
            Self::Off
        }
    }

    pub fn after_stop(self) -> Self {
        if self == Self::Busy { Self::Off } else { self }
    }

    fn appearance(self, held: Option<Duration>) -> (&'static str, u32, u32) {
        match self {
            Self::Unavailable => ("仅文字", BG_BTN, FG_MUTED),
            Self::Busy => ("操作中", BG_BTN, FG_MUTED),
            Self::On => ("关闭常听", BG_BTN_CONFIRM, FG_MAIN),
            Self::Off => match held {
                None => ("长按开启常听", BG_BTN, FG_TITLE),
                Some(t) if t >= MIC_HOLD => ("松开即开启", BG_BTN_ACTIVE, FG_MAIN),
                Some(_) => ("继续按住…", BG_BTN, FG_WARN),
            },
        }
    }

    fn can_enable(self, held: Duration, inside: bool) -> bool {
        self == Self::Off && inside && held >= MIC_HOLD
    }
}

fn bar_layout(spec: &InputBarSpec, rows: u32, style: TextStyle, displays: &[Display]) -> (RectPx, i32) {
    let idx = spec.saved_x.zip(spec.saved_y)
        .map(|(x, y)| display_for_point(displays, x, y)).unwrap_or(spec.display_index);
    let disp = displays.get(idx).unwrap_or(&displays[0]);
    input_bar_rect(disp, spec.saved_x, spec.saved_y, spec.saved_width, rows,
        !spec.status_text.is_empty() || spec.action_btn_id.is_some(), style)
}

type StyleResult = Result<(Option<RectPx>, Option<RectPx>), &'static str>;

fn check_style_targets(patch: &StyleRequest, card: Option<&DockCardSpec>, bar_visible: bool)
    -> Result<(), &'static str> {
    if patch.card() && (patch.card_id.as_ref().is_some_and(|id| card.is_none_or(|c| !c.movable_as(id)))
        || patch.moves() && card.is_none()
        || card.is_some_and(|c| c.confirm_action_id.is_some())) {
        return Err("no_movable_card");
    }
    if patch.bar() && patch.moves() && !bar_visible { return Err("no_visible_input_bar"); }
    Ok(())
}

fn style_position(patch: &StyleRequest, current: RectPx, displays: &[Display]) -> Option<OverlayPosition> {
    patch.position.or_else(|| {
        let next = moved_card_rect(current, displays, patch.direction.as_deref()?, patch.pixels)?;
        Some(OverlayPosition { x: next.left, y: next.top })
    })
}

enum DockCmd {
    SetInputBar(InputBarSpec),
    SetMic(MicMode),
    SetReplyCard(Option<DockCardSpec>),
    Style { patch: StyleRequest, styles: DockStyles, deadline: Instant, reply: Sender<StyleResult> },
    MoveReplyCard {
        card_id: String,
        direction: String,
        pixels: i32,
        deadline: Instant,
        reply: Sender<Option<RectPx>>,
    },
    Clear { keep_pinned: bool },
    Quit,
}

pub struct FloatingDockController {
    sim_mode: bool,
    styles: DockStyles,
    sim_bar: std::sync::Mutex<InputBarSpec>,
    mic: MicMode,
    tx: Option<Sender<DockCmd>>,
    thread_id: u32,
    handle: Option<std::thread::JoinHandle<()>>,
    last_bar_rect: Arc<std::sync::Mutex<Option<RectPx>>>,
    last_card: Arc<std::sync::Mutex<Option<DockCardSpec>>>,
    card_position: Arc<std::sync::Mutex<Option<OverlayPosition>>>,
}

impl FloatingDockController {
    pub fn start(
        sim_mode: bool,
        own_windows: OwnWindows,
        event_sink: Arc<dyn Fn(HostEvent) + Send + Sync>,
    ) -> Self {
        let last_bar_rect = Arc::new(std::sync::Mutex::new(None));
        let last_card = Arc::new(std::sync::Mutex::new(None));
        let card_position = Arc::new(std::sync::Mutex::new(None));
        if sim_mode {
            return Self {
                sim_mode: true,
                styles: DockStyles::default(),
                sim_bar: Default::default(),
                mic: MicMode::Unavailable,
                tx: None,
                thread_id: 0,
                handle: None,
                last_bar_rect,
                last_card,
                card_position,
            };
        }
        let (tx, rx) = channel::<DockCmd>();
        let (tid_tx, tid_rx) = channel::<u32>();
        let bar_rect_clone = last_bar_rect.clone();
        let card_clone = last_card.clone();
        let position_clone = card_position.clone();

        let handle = std::thread::spawn(move || {
            run_dock_thread(rx, tid_tx, own_windows, event_sink, bar_rect_clone, card_clone, position_clone);
        });
        let thread_id = tid_rx.recv().unwrap_or(0);
        Self {
            sim_mode: false,
            styles: DockStyles::default(),
            sim_bar: Default::default(),
            mic: MicMode::Unavailable,
            tx: Some(tx),
            thread_id,
            handle: Some(handle),
            last_bar_rect,
            last_card,
            card_position,
        }
    }

    pub fn mic_mode(&self) -> MicMode {
        self.mic
    }

    pub fn update_mic(&mut self, mic: MicMode) {
        if self.mic == mic {
            return;
        }
        self.mic = mic;
        if let Some(tx) = &self.tx {
            if self.thread_id != 0 && tx.send(DockCmd::SetMic(mic)).is_ok() {
                let _ = unsafe { PostThreadMessageW(self.thread_id, WM_APP_DOCK_CMD, WPARAM(0), LPARAM(0)) };
            }
        }
    }

    pub fn update_input_bar(&self, spec: InputBarSpec) -> RectPx {
        let displays = list_displays();
        let (rect, _) = bar_layout(&spec, 1, self.styles.bar, &displays);
        if self.sim_mode { *self.sim_bar.lock().unwrap() = spec.clone(); }
        if spec.visible {
            *self.last_bar_rect.lock().unwrap() = Some(rect);
        } else {
            *self.last_bar_rect.lock().unwrap() = None;
        }
        if !self.sim_mode {
            if let Some(tx) = &self.tx {
                let _ = tx.send(DockCmd::SetInputBar(spec));
                if self.thread_id != 0 {
                    let _ = unsafe {
                        PostThreadMessageW(self.thread_id, WM_APP_DOCK_CMD, WPARAM(0), LPARAM(0))
                    };
                }
            }
        }
        rect
    }

    pub fn reset_card_position(&self) {
        *self.card_position.lock().unwrap() = None;
    }

    pub fn set_reply_card(&self, mut spec: Option<DockCardSpec>) -> Option<RectPx> {
        {
            let mut previous = self.last_card.lock().unwrap();
            if let Some(c) = spec.as_mut() {
                if c.is_note() {
                    c.inherit_note_position(previous.as_ref());
                } else {
                    // Local movement wins over queued stream packets and survives Clear.
                    let mut pos = self.card_position.lock().unwrap();
                    *pos = (*pos).or(c.position);
                    c.position = *pos;
                }
            }
            *previous = spec.clone();
        }
        let displays = list_displays();
        let bar_rect = *self.last_bar_rect.lock().unwrap();
        let rect = spec.as_ref().map(|c| reply_card_rect(c, &displays, bar_rect, self.styles.card).0);
        if !self.sim_mode {
            if let Some(tx) = &self.tx {
                let _ = tx.send(DockCmd::SetReplyCard(spec));
                if self.thread_id != 0 {
                    let _ = unsafe {
                        PostThreadMessageW(self.thread_id, WM_APP_DOCK_CMD, WPARAM(0), LPARAM(0))
                    };
                }
            }
        }
        rect
    }

    pub fn move_reply_card(&self, card_id: &str, direction: &str, pixels: i32) -> Option<RectPx> {
        if self.sim_mode {
            let displays = list_displays();
            let bar = *self.last_bar_rect.lock().unwrap();
            let mut current = self.last_card.lock().unwrap();
            let card = current.as_mut().filter(|c| c.movable_as(card_id))?;
            let rect = reply_card_rect(card, &displays, bar, self.styles.card).0;
            let next = moved_card_rect(rect, &displays, direction, pixels)?;
            card.position = Some(OverlayPosition { x: next.left, y: next.top });
            if !card.is_note() {
                *self.card_position.lock().unwrap() = card.position;
            }
            return Some(next);
        }
        // The HWND owner serializes this with close, manual drag, pin and
        // stream updates. Never re-send a cloned card to move a closed one.
        if self.thread_id == 0 {
            return None;
        }
        let (reply, result) = channel();
        let timeout = Duration::from_millis(750);
        self.tx.as_ref()?.send(DockCmd::MoveReplyCard {
            card_id: card_id.into(), direction: direction.into(), pixels,
            deadline: Instant::now() + timeout, reply,
        }).ok()?;
        unsafe { PostThreadMessageW(self.thread_id, WM_APP_DOCK_CMD, WPARAM(0), LPARAM(0)) }.ok()?;
        result.recv_timeout(timeout).ok().flatten()
    }

    fn apply_sim_style(&self, patch: &StyleRequest, styles: DockStyles) -> StyleResult {
        let displays = list_displays();
        let mut bar = self.sim_bar.lock().unwrap();
        let mut card = self.last_card.lock().unwrap();
        check_style_targets(patch, card.as_ref(), bar.visible)?;
        let bar_rect = if bar.visible {
            let (rect, _) = bar_layout(&bar, 1, styles.bar, &displays);
            if patch.bar() && patch.moves() {
                let pos = style_position(patch, rect, &displays).ok_or("invalid_overlay_position")?;
                bar.saved_x = Some(pos.x);
                bar.saved_y = Some(pos.y);
            }
            Some(bar_layout(&bar, 1, styles.bar, &displays).0)
        } else { None };
        *self.last_bar_rect.lock().unwrap() = bar_rect;
        let card_rect = if let Some(c) = card.as_mut() {
            if patch.card() && patch.moves() {
                let rect = reply_card_rect(c, &displays, bar_rect, styles.card).0;
                c.position = style_position(patch, rect, &displays);
                if c.position.is_none() { return Err("invalid_overlay_position"); }
                let actual = reply_card_rect(c, &displays, bar_rect, styles.card).0;
                c.position = Some(OverlayPosition { x: actual.left, y: actual.top });
                if !c.is_note() { *self.card_position.lock().unwrap() = c.position; }
            }
            Some(reply_card_rect(c, &displays, bar_rect, styles.card).0)
        } else { None };
        Ok((card_rect, bar_rect))
    }

    pub fn apply_style(&mut self, patch: StyleRequest) -> Result<Value, &'static str> {
        let styles = patch.updated(self.styles)?;
        let (card_rect, bar_rect) = if self.sim_mode {
            self.apply_sim_style(&patch, styles)?
        } else {
            let (reply, result) = channel();
            let timeout = Duration::from_millis(1000);
            if self.thread_id == 0 { return Err("overlay_unavailable"); }
            self.tx.as_ref().ok_or("overlay_unavailable")?.send(DockCmd::Style {
                patch, styles, deadline:Instant::now() + timeout, reply,
            }).map_err(|_| "overlay_unavailable")?;
            unsafe { PostThreadMessageW(self.thread_id, WM_APP_DOCK_CMD, WPARAM(0), LPARAM(0)) }
                .map_err(|_| "overlay_unavailable")?;
            result.recv_timeout(timeout).map_err(|_| "overlay_busy")??
        };
        self.styles = styles;
        Ok(json!({"card_rect":card_rect,"bar_rect":bar_rect,"card_style":styles.card.info(),
            "bar_style":styles.bar.info()}))
    }

    pub fn clear(&self, keep_pinned: bool) {
        {
            let mut g = self.last_card.lock().unwrap();
            if !keep_pinned || g.as_ref().is_none_or(|c| !c.pinned || c.confirm_action_id.is_some() || c.action_btn_id.is_some()) {
                *g = None;
            }
        }
        if !self.sim_mode {
            if let Some(tx) = &self.tx {
                let _ = tx.send(DockCmd::Clear { keep_pinned });
                if self.thread_id != 0 {
                    let _ = unsafe {
                        PostThreadMessageW(self.thread_id, WM_APP_DOCK_CMD, WPARAM(0), LPARAM(0))
                    };
                }
            }
        }
    }

    pub fn card_body(&self, card_id: &str) -> Option<String> {
        let g = self.last_card.lock().unwrap();
        g.as_ref()
            .filter(|c| c.card_id == card_id)
            .map(|c| c.body.clone())
    }
}

impl Drop for FloatingDockController {
    fn drop(&mut self) {
        if let Some(tx) = self.tx.take() {
            let _ = tx.send(DockCmd::Quit);
        }
        if self.thread_id != 0 {
            let _ = unsafe { PostThreadMessageW(self.thread_id, WM_QUIT, WPARAM(0), LPARAM(0)) };
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

// ---------------------------------------------------------------------------
// Win32 Native Implementation (runs strictly on the Dock UI thread)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct BtnRect {
    id: String,
    label: String,
    rect: RectPx,
    bg: u32,
    fg: u32,
}

struct DockUiState {
    styles: DockStyles,
    own_windows: OwnWindows,
    event_sink: Arc<dyn Fn(HostEvent) + Send + Sync>,
    shared_bar_rect: Arc<std::sync::Mutex<Option<RectPx>>>,
    shared_card: Arc<std::sync::Mutex<Option<DockCardSpec>>>,

    // Input Bar Window
    bar_hwnd: HWND,
    bar_edit: HWND,
    bar_edit_orig_proc: WNDPROC,
    bar_font: HFONT,
    bar_ui_font: HFONT,
    bar_field_brush: HBRUSH,
    bar_spec: InputBarSpec,
    bar_visible: bool,
    bar_rows: u32,
    bar_rect: RectPx,
    bar_logical_w: i32,
    bar_saved_x: Option<i32>,
    bar_saved_y: Option<i32>,
    bar_scale: f32,
    bar_buttons: Vec<BtnRect>,
    mic: MicMode,
    mic_hold: Option<Instant>,
    ime_composing: bool,
    prev_target_hwnd: u64,
    dragging_bar: bool,
    resizing_bar: bool,
    drag_start_cursor: (i32, i32),
    drag_start_rect: RectPx,

    // Reply Card Window
    card_hwnd: HWND,
    card_rich: HWND,
    card_is_richedit: bool,
    card_title_font: HFONT,
    card_ui_font: HFONT,
    card_body_font: HFONT,
    card_bg_brush: HBRUSH,
    card_spec: Option<DockCardSpec>,
    card_visible: bool,
    card_rect: RectPx,
    card_scale: f32,
    card_buttons: Vec<BtnRect>,
    card_rendered_id: String,
    card_rendered_body: String,
    card_rendered_streaming: bool,
    card_choices: CardChoices,
    rendered_style: TextStyle,
    card_copied_until: Option<std::time::Instant>,
    card_position: Arc<std::sync::Mutex<Option<OverlayPosition>>>,
    card_drag: Option<CardDrag>,
    pressed_card_button: Option<(String, String)>,
}

// These interactions happen on the native UI thread. A frame may already
// be queued in the pipe and must not undo a button the user just pressed.
#[derive(Default)]
struct CardChoices {
    closed_stream: Option<String>,
    pinned: Option<(String, bool)>,
    expanded: Option<(String, bool)>,
}

impl CardChoices {
    fn merge(&self, incoming: &mut Option<DockCardSpec>) {
        let Some(card) = incoming.as_mut() else { return };
        if card.confirm_action_id.is_some() {
            return;
        }
        if self.closed_stream.as_deref() == Some(&card.card_id) {
            *incoming = None;
            return;
        }
        if let Some((_, value)) = self.pinned.as_ref().filter(|(id, _)| *id == card.card_id) {
            card.pinned = *value;
        }
        if let Some((_, value)) = self.expanded.as_ref().filter(|(id, _)| *id == card.card_id) {
            card.expanded = *value;
        }
    }
}

impl DockUiState {
    fn commit_card_position(&mut self) -> Option<(Arc<dyn Fn(HostEvent) + Send + Sync>, OverlayPosition)> {
        let card = self.card_spec.as_mut()?;
        let pos = OverlayPosition { x: self.card_rect.left, y: self.card_rect.top };
        card.position = Some(pos);
        let mut shared = self.shared_card.lock().unwrap();
        if let Some(current) = shared.as_mut().filter(|c| c.card_id == card.card_id) {
            current.position = Some(pos);
        }
        if card.is_note() {
            return None; // Never persist a paper annotation as the default reply position.
        }
        *self.card_position.lock().unwrap() = Some(pos);
        Some((self.event_sink.clone(), pos))
    }
}

thread_local! {
    static DOCK_STATE: RefCell<Option<DockUiState>> = const { RefCell::new(None) };
    static BAR_EDIT_ORIG_PROC: Cell<WNDPROC> = const { Cell::new(None) };
    static IME_COMPOSING: Cell<bool> = const { Cell::new(false) };
    static BAR_FIELD_BRUSH: Cell<isize> = const { Cell::new(0) };
    static CARD_BG_BRUSH: Cell<isize> = const { Cell::new(0) };
    static BAR_STYLE: Cell<TextStyle> = const { Cell::new(TextStyle::BAR) };
    static CARD_STYLE: Cell<TextStyle> = const { Cell::new(TextStyle::CARD) };
}

fn read_edit_text(hwnd: HWND) -> String {
    unsafe {
        let len = GetWindowTextLengthW(hwnd);
        if len <= 0 {
            return String::new();
        }
        let mut buf = vec![0u16; len as usize + 1];
        let n = GetWindowTextW(hwnd, &mut buf);
        String::from_utf16_lossy(&buf[..n as usize]).replace("\r\n", "\n")
    }
}

fn set_window_text(hwnd: HWND, text: &str) {
    let wide: Vec<u16> = text.encode_utf16().chain(Some(0)).collect();
    unsafe {
        let _ = SetWindowTextW(hwnd, PCWSTR(wide.as_ptr()));
    }
}

fn make_font(px: f32, bold: bool, face: PCWSTR) -> HFONT {
    unsafe {
        CreateFontW(
            -(px.round() as i32).max(10),
            0,
            0,
            0,
            if bold { FW_SEMIBOLD.0 as i32 } else { FW_NORMAL.0 as i32 },
            0,
            0,
            0,
            DEFAULT_CHARSET,
            OUT_DEFAULT_PRECIS,
            CLIP_DEFAULT_PRECIS,
            CLEARTYPE_QUALITY,
            0,
            face,
        )
    }
}

fn set_cf_face(cf: &mut CharFormat2W, name: &str) {
    cf.sz_face_name = [0u16; 32];
    for (i, u) in name.encode_utf16().take(31).enumerate() {
        cf.sz_face_name[i] = u;
    }
}

unsafe fn rich_append_styled(
    rich: HWND,
    text: &str,
    pt_size: f32,
    color: u32,
    bold: bool,
    face: &str,
    back_color: Option<u32>,
    indent_twips: i32,
    space_after_twips: i32,
) {
    let end_pos = GetWindowTextLengthW(rich) as isize;
    SendMessageW(rich, EM_SETSEL, Some(WPARAM(end_pos as usize)), Some(LPARAM(end_pos)));
    let mut pf = ParaFormat2::default();
    pf.dw_mask = PFM_STARTINDENT | PFM_SPACEAFTER | PFM_SPACEBEFORE | PFM_LINESPACING;
    pf.dx_start_indent = indent_twips;
    pf.dy_space_before = 10;
    pf.dy_space_after = space_after_twips;
    pf.b_line_spacing_rule = 5; // multiple of 20ths of single spacing
    pf.dy_line_spacing = 23; // 1.15x for mixed Chinese and Latin text
    SendMessageW(rich, EM_SETPARAFORMAT, Some(WPARAM(0)), Some(LPARAM(&pf as *const _ as isize)));

    let mut cf = CharFormat2W::default();
    cf.dw_mask = CFM_COLOR | CFM_SIZE | CFM_FACE | CFM_BOLD | CFM_BACKCOLOR;
    cf.dw_effects = if bold { CFE_BOLD } else { 0 };
    cf.y_height = (pt_size * 20.0).round() as i32; // twips
    cf.cr_text_color = color;
    cf.cr_back_color = back_color.unwrap_or(BG_CARD);
    set_cf_face(&mut cf, face);
    SendMessageW(rich, EM_SETCHARFORMAT, Some(WPARAM(SCF_SELECTION)), Some(LPARAM(&cf as *const _ as isize)));

    let wide: Vec<u16> = text.replace('\n', "\r\n").encode_utf16().chain(Some(0)).collect();
    SendMessageW(rich, EM_REPLACESEL, Some(WPARAM(0)), Some(LPARAM(wide.as_ptr() as isize)));
}

unsafe fn render_rich_card_body(
    card_rich: HWND,
    card_is_richedit: bool,
    prev_rendered_id: &str,
    prev_rendered_body: &str,
    card: &DockCardSpec,
    preserve_scroll: bool,
    style: TextStyle,
    restyle: bool,
) -> (String, String) {
    let mut full_body = card.body.clone();
    if let (Some(b), Some(a)) = (&card.diff_before, &card.diff_after) {
        full_body.push_str(&format!("\n\n原内容：{b}\n待替换：{a}"));
    }

    let same_card = prev_rendered_id == card.card_id;
    if same_card && full_body == prev_rendered_body && !restyle {
        return (card.card_id.clone(), full_body);
    }
    let size_pt = style.size as f32 * 0.75; // logical 96 dpi pixels -> RichEdit points
    let mut selection = [0u32; 2];
    if preserve_scroll && same_card {
        SendMessageW(card_rich, EM_GETSEL, Some(WPARAM(selection.as_mut_ptr() as usize)),
            Some(LPARAM(selection.as_mut_ptr().add(1) as isize)));
    }
    // Check current scroll position BEFORE modifying text so streaming never yanks user scroll!
    let mut si = SCROLLINFO {
        cbSize: size_of::<SCROLLINFO>() as u32,
        fMask: SIF_ALL,
        ..Default::default()
    };
    let had_scroll = GetScrollInfo(card_rich, SB_VERT, &mut si).is_ok();
    let was_near_bottom = if had_scroll {
        is_scroll_near_bottom(si.nPos, si.nPage, si.nMax, 28)
    } else {
        true
    };
    let mut saved_scroll_pt = POINT::default();
    if card_is_richedit && preserve_scroll && (!was_near_bottom || selection[0] != selection[1]) {
        SendMessageW(
            card_rich,
            EM_GETSCROLLPOS,
            Some(WPARAM(0)),
            Some(LPARAM(&mut saved_scroll_pt as *mut POINT as isize)),
        );
    }

    let same_streaming_prefix = card_is_richedit && !restyle
        && prev_rendered_id == card.card_id
        && !prev_rendered_body.is_empty()
        && full_body.starts_with(prev_rendered_body)
        && card.streaming
        && !full_body.contains("```");

    if same_streaming_prefix {
        let delta = &full_body[prev_rendered_body.len()..];
        if !delta.is_empty() {
            rich_append_styled(card_rich, delta, size_pt, style.color, style.bold,
                "Microsoft YaHei UI", Some(style.background), 0, 100);
        }
    } else if card_is_richedit {
        set_window_text(card_rich, "");
        let segments = parse_reply_segments(&full_body);
        for (i, seg) in segments.iter().enumerate() {
            let nl = if i + 1 < segments.len() { "\n" } else { "" };
            match seg.kind {
                TextSegmentKind::Heading => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        size_pt + 1.0,
                        if style.color == FG_MAIN { FG_TITLE } else { style.color },
                        true,
                        "Microsoft YaHei UI",
                        Some(style.background),
                        0,
                        120,
                    );
                }
                TextSegmentKind::ListItem => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        size_pt,
                        style.color,
                        style.bold,
                        "Microsoft YaHei UI",
                        Some(style.background),
                        180,
                        70,
                    );
                }
                TextSegmentKind::CodeBlock => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        (size_pt - 0.75).max(9.0),
                        if style.color == FG_MAIN { FG_CODE } else { style.color },
                        style.bold,
                        "Consolas",
                        Some(if style.color == FG_MAIN { BG_CODE } else { style.background }),
                        140,
                        130,
                    );
                }
                TextSegmentKind::Paragraph => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        size_pt,
                        style.color,
                        style.bold,
                        "Microsoft YaHei UI",
                        Some(style.background),
                        0,
                        110,
                    );
                }
            }
        }
    } else {
        set_window_text(card_rich, &full_body.replace('\n', "\r\n"));
    }

    let keep_selection = preserve_scroll && same_card && selection[0] != selection[1];
    if keep_selection {
        SendMessageW(card_rich, EM_SETSEL, Some(WPARAM(selection[0] as usize)), Some(LPARAM(selection[1] as isize)));
    }
    if card_is_richedit {
        if preserve_scroll && (!was_near_bottom || keep_selection) {
            SendMessageW(
                card_rich,
                EM_SETSCROLLPOS,
                Some(WPARAM(0)),
                Some(LPARAM(&saved_scroll_pt as *const POINT as isize)),
            );
        } else if card.streaming || preserve_scroll && same_card && had_scroll && was_near_bottom {
            // Scroll smoothly to end only when user is already at bottom
            let end_pos = GetWindowTextLengthW(card_rich) as isize;
            SendMessageW(card_rich, EM_SETSEL, Some(WPARAM(end_pos as usize)), Some(LPARAM(end_pos)));
            SendMessageW(card_rich, EM_LINESCROLL, Some(WPARAM(0)), Some(LPARAM(i32::MAX as isize / 2)));
        } else {
            let top = POINT { x: 0, y: 0 };
            SendMessageW(
                card_rich,
                EM_SETSCROLLPOS,
                Some(WPARAM(0)),
                Some(LPARAM(&top as *const POINT as isize)),
            );
        }
    }
    (card.card_id.clone(), full_body)
}

unsafe fn layout_input_bar_tls(focus_now: bool) {
    struct BarLayoutPlan {
        bar_hwnd: HWND,
        bar_edit: HWND,
        rect: RectPx,
        edit_left: i32,
        edit_top: i32,
        edit_w: i32,
        edit_h: i32,
        new_font: Option<HFONT>,
        old_fonts: Option<(HFONT, HFONT)>,
    }

    let plan: Option<BarLayoutPlan> = DOCK_STATE.with(|cell| {
        let Ok(mut guard) = cell.try_borrow_mut() else {
            return None;
        };
        let st = guard.as_mut()?;
        let displays = list_displays();
        let idx = st.bar_saved_x.zip(st.bar_saved_y).map(|(x,y)| display_for_point(&displays,x,y))
            .unwrap_or(st.bar_spec.display_index);
        let disp = displays.get(idx).or_else(|| displays.first()).copied()?;
        let k = disp.scale_factor();
        let has_status = !st.bar_spec.status_text.is_empty() || st.bar_spec.action_btn_id.is_some();
        let saved_w = if st.bar_logical_w >= 640 {
            Some(st.bar_logical_w)
        } else {
            st.bar_spec.saved_width
        };
        let (rect, logical_w) = input_bar_rect(
            &disp,
            st.bar_saved_x.or(st.bar_spec.saved_x),
            st.bar_saved_y.or(st.bar_spec.saved_y),
            saved_w,
            st.bar_rows,
            has_status,
            st.styles.bar,
        );
        st.bar_rect = rect;
        st.bar_logical_w = logical_w;
        let mut new_font = None;
        let mut old_fonts = None;
        if (st.bar_scale - k).abs() > 0.05 {
            st.bar_scale = k;
            let nf = make_font(st.styles.bar.size as f32 * k, st.styles.bar.bold, w!("Microsoft YaHei UI"));
            let nuf = make_font(12.5 * k, true, w!("Microsoft YaHei UI"));
            old_fonts = Some((st.bar_font, st.bar_ui_font));
            st.bar_font = nf;
            st.bar_ui_font = nuf;
            new_font = Some(nf);
        }

        let w = rect.width();
        let h = rect.height();
        let status_h = if has_status { (30.0 * k).round() as i32 } else { 0 };
        let pad_x = (12.0 * k).round() as i32;
        let grip_w = (22.0 * k).round() as i32;
        let btn_h = (34.0 * k).round() as i32;
        let gap = (6.0 * k).round() as i32;
        let close_w = (30.0 * k).round() as i32;
        let send_w = (if w < (400.0 * k) as i32 { 44.0 * k } else { 66.0 * k }).round() as i32;
        let mic_w = (102.0 * k).round() as i32;
        let resize_pad = (10.0 * k).round() as i32;

        let edit_top = status_h + (10.0 * k).round() as i32;
        let edit_h = (h - edit_top - (10.0 * k).round() as i32).max((28.0 * k).round() as i32);
        let right_controls_w = mic_w + gap + send_w + gap + close_w + resize_pad;
        let edit_left = pad_x + grip_w;
        let edit_w = (w - edit_left - right_controls_w - gap).max(1);

        st.bar_buttons.clear();
        let btn_y = status_h + ((h - status_h - btn_h) / 2).max((8.0 * k).round() as i32);
        let mic_x = edit_left + edit_w + gap;
        let send_x = mic_x + mic_w + gap;
        let close_x = send_x + send_w + gap;
        st.bar_buttons.push(BtnRect {
            id: "mic".into(),
            label: String::new(), // actual mode and hold feedback are painted live
            rect: RectPx { left: mic_x, top: btn_y, right: mic_x + mic_w, bottom: btn_y + btn_h },
            bg: BG_BTN,
            fg: FG_TITLE,
        });
        st.bar_buttons.push(BtnRect {
            id: "send".into(),
            label: "发送".into(),
            rect: RectPx { left: send_x, top: btn_y, right: send_x + send_w, bottom: btn_y + btn_h },
            bg: BG_BTN_CYAN,
            fg: FG_MAIN,
        });
        st.bar_buttons.push(BtnRect {
            id: "close".into(),
            label: "×".into(),
            rect: RectPx { left: close_x, top: btn_y, right: close_x + close_w, bottom: btn_y + btn_h },
            bg: BG_BTN,
            fg: FG_MUTED,
        });

        if let (Some(aid), Some(albl)) = (&st.bar_spec.action_btn_id, &st.bar_spec.action_btn_label) {
            let aw = ((albl.chars().count() as f32 * 13.5 + 22.0) * k).round().clamp(84.0 * k, 200.0 * k) as i32;
            let ah = (22.0 * k).round() as i32;
            let ax = w - aw - (12.0 * k).round() as i32;
            let ay = (4.0 * k).round() as i32;
            st.bar_buttons.push(BtnRect {
                id: format!("quick:{aid}"),
                label: albl.clone(),
                rect: RectPx { left: ax, top: ay, right: ax + aw, bottom: ay + ah },
                bg: BG_BTN_ACTIVE,
                fg: FG_MAIN,
            });
        }
        *st.shared_bar_rect.lock().unwrap() = Some(rect);
        Some(BarLayoutPlan {
            bar_hwnd: st.bar_hwnd,
            bar_edit: st.bar_edit,
            rect,
            edit_left,
            edit_top,
            edit_w,
            edit_h,
            new_font,
            old_fonts,
        })
    });

    // Borrow is now COMPLETELY released before any Win32 window calls!
    let Some(p) = plan else {
        return;
    };
    if let Some(nf) = p.new_font {
        SendMessageW(p.bar_edit, WM_SETFONT, Some(WPARAM(nf.0 as usize)), Some(LPARAM(1)));
    }
    if let Some((of1, of2)) = p.old_fonts {
        let _ = DeleteObject(of1.into());
        let _ = DeleteObject(of2.into());
    }
    let _ = MoveWindow(p.bar_edit, p.edit_left, p.edit_top, p.edit_w, p.edit_h, true);
    let flags = if focus_now {
        SWP_SHOWWINDOW
    } else {
        SWP_NOACTIVATE | SWP_SHOWWINDOW
    };
    let _ = SetWindowPos(
        p.bar_hwnd,
        Some(HWND_TOPMOST),
        p.rect.left,
        p.rect.top,
        p.rect.width(),
        p.rect.height(),
        flags,
    );
    if focus_now {
        let _ = SendInput(&[INPUT { r#type: INPUT_MOUSE, ..Default::default() }], size_of::<INPUT>() as i32);
        let _ = SetForegroundWindow(p.bar_hwnd);
        let _ = SetFocus(Some(p.bar_edit));
    }
    let _ = InvalidateRect(Some(p.bar_hwnd), None, true);
}

unsafe fn layout_reply_card_tls(preserve_scroll: bool) {
    struct CardLayoutPlan {
        card_hwnd: HWND,
        card_rich: HWND,
        card_is_richedit: bool,
        card: Option<DockCardSpec>,
        style: TextStyle,
        restyle: bool,
        rect: RectPx,
        rich_x: i32,
        rich_y: i32,
        rich_w: i32,
        rich_h: i32,
        prev_id: String,
        prev_body: String,
        new_body_font: Option<HFONT>,
        old_fonts: Option<(HFONT, HFONT, HFONT)>,
    }

    let plan: Option<CardLayoutPlan> = DOCK_STATE.with(|cell| {
        let Ok(mut guard) = cell.try_borrow_mut() else {
            return None;
        };
        let st = guard.as_mut()?;
        let Some(mut card) = st.card_spec.clone() else {
            st.card_visible = false;
            return Some(CardLayoutPlan {
                card_hwnd: st.card_hwnd,
                card_rich: st.card_rich,
                card_is_richedit: st.card_is_richedit,
                card: None,
                style: st.styles.card,
                restyle: false,
                rect: st.card_rect,
                rich_x: 0,
                rich_y: 0,
                rich_w: 0,
                rich_h: 0,
                prev_id: String::new(),
                prev_body: String::new(),
                new_body_font: None,
                old_fonts: None,
            });
        };
        let displays = list_displays();
        let bar_r = if st.bar_visible { Some(st.bar_rect) } else { None };
        if !card.is_note() && !st.card_drag.as_ref().is_some_and(|drag| drag.moved) {
            card.position = *st.card_position.lock().unwrap();
        }
        let (rect, _needs_scroll) = reply_card_rect(&card, &displays, bar_r, st.styles.card);
        let disp = &displays[display_for_point(&displays, rect.center().0, rect.center().1)];
        let k = disp.scale_factor();
        st.card_rect = rect;

        let mut new_body_font = None;
        let mut old_fonts = None;
        let font_changed = st.styles.card != st.rendered_style || (st.card_scale - k).abs() > 0.05;
        let restyle = font_changed || (st.card_rendered_streaming && !card.streaming);
        if font_changed {
            st.card_scale = k;
            old_fonts = Some((st.card_title_font, st.card_ui_font, st.card_body_font));
            st.card_title_font = make_font(14.0 * k, true, w!("Microsoft YaHei UI"));
            st.card_ui_font = make_font(12.0 * k, false, w!("Microsoft YaHei UI"));
            st.card_body_font = make_font(st.styles.card.size as f32 * k, st.styles.card.bold, w!("Microsoft YaHei UI"));
            if !st.card_is_richedit {
                new_body_font = Some(st.card_body_font);
            }
        }

        let w = rect.width();
        let h = rect.height();
        let header_h = (42.0 * k).round() as i32;
        let has_footer = card.confirm_action_id.is_some() || card.action_btn_id.is_some();
        let footer_h = if has_footer { (44.0 * k).round() as i32 } else { (12.0 * k).round() as i32 };
        let pad = (14.0 * k).round() as i32;
        let body_h = (h - header_h - footer_h - (8.0 * k).round() as i32).max((48.0 * k).round() as i32);

        // Header buttons: [展开/收起] [复制] [固定/已固定] [关闭]
        st.card_buttons.clear();
        let btn_h = (26.0 * k).round() as i32;
        let btn_y = (8.0 * k).round() as i32;
        let gap = (6.0 * k).round() as i32;
        let mut rx = w - (10.0 * k).round() as i32;

        let mut push_right = |id: &str, label: &str, bw_log: f32, bg: u32, fg: u32| {
            let bw = (bw_log * k).round() as i32;
            rx -= bw;
            st.card_buttons.push(BtnRect {
                id: id.into(),
                label: label.into(),
                rect: RectPx { left: rx, top: btn_y, right: rx + bw, bottom: btn_y + btn_h },
                bg,
                fg,
            });
            rx -= gap;
        };

        push_right("close", "关闭", 46.0, BG_BTN, FG_MUTED);
        push_right(
            "pin",
            if card.pinned { "已固定" } else { "固定" },
            if card.pinned { 56.0 } else { 46.0 },
            if card.pinned { BG_BTN_ACTIVE } else { BG_BTN },
            FG_MAIN,
        );
        if card.copyable {
            let copied = st.card_copied_until.is_some_and(|t| t > std::time::Instant::now());
            push_right("copy", if copied { "已复制" } else { "复制" }, 50.0, if copied { BG_BTN_CONFIRM } else { BG_BTN }, FG_MAIN);
        }
        push_right("expand", if card.expanded { "收起" } else { "展开" }, 46.0, BG_BTN, FG_TITLE);

        if let Some(cid) = &card.confirm_action_id {
            let fy = h - footer_h + (6.0 * k).round() as i32;
            let fh = (30.0 * k).round() as i32;
            let cw1 = (108.0 * k).round() as i32;
            let cw2 = (74.0 * k).round() as i32;
            st.card_buttons.push(BtnRect {
                id: format!("confirm:{cid}"),
                label: "本机确认".into(),
                rect: RectPx { left: pad, top: fy, right: pad + cw1, bottom: fy + fh },
                bg: BG_BTN_CONFIRM,
                fg: FG_MAIN,
            });
            st.card_buttons.push(BtnRect {
                id: format!("reject:{cid}"),
                label: "取消".into(),
                rect: RectPx { left: pad + cw1 + gap, top: fy, right: pad + cw1 + gap + cw2, bottom: fy + fh },
                bg: BG_BTN_DANGER,
                fg: FG_MAIN,
            });
        } else if let (Some(aid), Some(albl)) = (&card.action_btn_id, &card.action_btn_label) {
            let fy = h - footer_h + (6.0 * k).round() as i32;
            let fh = (30.0 * k).round() as i32;
            let aw = ((albl.chars().count() as f32 * 14.0 + 28.0) * k).round().clamp(110.0 * k, 240.0 * k) as i32;
            st.card_buttons.push(BtnRect {
                id: format!("quick:{aid}"),
                label: albl.clone(),
                rect: RectPx { left: pad, top: fy, right: pad + aw, bottom: fy + fh },
                bg: BG_BTN_ACTIVE,
                fg: FG_MAIN,
            });
        }

        st.card_visible = true;
        Some(CardLayoutPlan {
            card_hwnd: st.card_hwnd,
            card_rich: st.card_rich,
            card_is_richedit: st.card_is_richedit,
            card: Some(card),
            style: st.styles.card,
            restyle,
            rect,
            rich_x: pad,
            rich_y: header_h + (4.0 * k).round() as i32,
            rich_w: (w - pad * 2).max(100),
            rich_h: body_h,
            prev_id: st.card_rendered_id.clone(),
            prev_body: st.card_rendered_body.clone(),
            new_body_font,
            old_fonts,
        })
    });

    // Borrow is COMPLETELY released before Win32 calls!
    let Some(p) = plan else {
        return;
    };
    let Some(card) = p.card else {
        let _ = ShowWindow(p.card_hwnd, SW_HIDE);
        return;
    };
    // Preserve the first visible character rather than a stale pixel offset
    // when a font-size change reflows the same long answer.
    let keep_view = p.restyle && preserve_scroll && p.prev_id == card.card_id;
    let anchor_char = if keep_view {
        let line = SendMessageW(p.card_rich, EM_GETFIRSTVISIBLELINE, None, None).0;
        SendMessageW(p.card_rich, EM_LINEINDEX, Some(WPARAM(line as usize)), None).0
    } else { -1 };
    if p.card_is_richedit && p.restyle {
        SendMessageW(p.card_rich, EM_SETBKGNDCOLOR, Some(WPARAM(0)), Some(LPARAM(p.style.background as isize)));
    }
    if let Some(nf) = p.new_body_font {
        SendMessageW(p.card_rich, WM_SETFONT, Some(WPARAM(nf.0 as usize)), Some(LPARAM(1)));
    }
    if let Some((of1, of2, of3)) = p.old_fonts {
        let _ = DeleteObject(of1.into());
        let _ = DeleteObject(of2.into());
        let _ = DeleteObject(of3.into());
    }
    let _ = MoveWindow(p.card_rich, p.rich_x, p.rich_y, p.rich_w, p.rich_h, true);
    let (rendered_id, rendered_body) = render_rich_card_body(
        p.card_rich,
        p.card_is_richedit,
        &p.prev_id,
        &p.prev_body,
        &card,
        preserve_scroll,
        p.style,
        p.restyle,
    );
    if anchor_char >= 0 {
        let line = SendMessageW(p.card_rich, EM_LINEFROMCHAR, Some(WPARAM(anchor_char as usize)), None).0;
        let first = SendMessageW(p.card_rich, EM_GETFIRSTVISIBLELINE, None, None).0;
        if line >= 0 && line != first {
            SendMessageW(p.card_rich, EM_LINESCROLL, Some(WPARAM(0)), Some(LPARAM(line - first)));
        }
    }
    DOCK_STATE.with(|cell| {
        if let Ok(mut guard) = cell.try_borrow_mut() {
            if let Some(st) = guard.as_mut() {
                st.card_rendered_id = rendered_id;
                st.card_rendered_body = rendered_body;
                st.card_rendered_streaming = card.streaming;
                st.rendered_style = p.style;
            }
        }
    });
    let _ = SetWindowPos(
        p.card_hwnd,
        Some(HWND_TOPMOST),
        p.rect.left,
        p.rect.top,
        p.rect.width(),
        p.rect.height(),
        SWP_NOACTIVATE | SWP_SHOWWINDOW,
    );
    let _ = InvalidateRect(Some(p.card_hwnd), None, true);
}

unsafe fn submit_bar_command_tls() {
    let info = DOCK_STATE.with(|cell| {
        let Ok(guard) = cell.try_borrow() else {
            return None;
        };
        let st = guard.as_ref()?;
        Some((st.bar_edit, st.bar_hwnd, st.prev_target_hwnd, st.event_sink.clone(), st.shared_bar_rect.clone()))
    });
    let Some((bar_edit, bar_hwnd, target_hwnd, event_sink, shared_bar_rect)) = info else {
        return;
    };
    let text = read_edit_text(bar_edit).trim().to_string();
    if text.is_empty() {
        return;
    }
    set_window_text(bar_edit, "");
    DOCK_STATE.with(|cell| {
        if let Ok(mut guard) = cell.try_borrow_mut() {
            if let Some(st) = guard.as_mut() {
                st.bar_rows = 1;
                st.bar_visible = false;
            }
        }
    });
    *shared_bar_rect.lock().unwrap() = None;
    if target_hwnd != 0 {
        let th = HWND(target_hwnd as *mut c_void);
        if IsWindow(Some(th)).as_bool() {
            let _ = SetForegroundWindow(th);
        }
    }
    let _ = ShowWindow(bar_hwnd, SW_HIDE);
    (event_sink)(HostEvent::BarVisibility { visible: false });
    (event_sink)(HostEvent::UserCommand {
        text,
        target_hwnd,
        source: "keyboard".into(),
        ts_ms: now_unix_ms(),
    });
}

unsafe fn paint_button(hdc: HDC, b: &BtnRect, font: HFONT, radius: i32) {
    let brush = CreateSolidBrush(COLORREF(b.bg));
    let pen = CreatePen(PS_SOLID, 1, COLORREF(b.bg));
    let old_b = SelectObject(hdc, brush.into());
    let old_p = SelectObject(hdc, pen.into());
    let _ = RoundRect(hdc, b.rect.left, b.rect.top, b.rect.right, b.rect.bottom, radius, radius);
    SelectObject(hdc, old_b);
    SelectObject(hdc, old_p);
    let _ = DeleteObject(brush.into());
    let _ = DeleteObject(pen.into());

    let old_f = SelectObject(hdc, font.into());
    SetBkMode(hdc, TRANSPARENT);
    SetTextColor(hdc, COLORREF(b.fg));
    let mut r = RECT {
        left: b.rect.left,
        top: b.rect.top,
        right: b.rect.right,
        bottom: b.rect.bottom,
    };
    let mut wide: Vec<u16> = b.label.encode_utf16().collect();
    DrawTextW(hdc, &mut wide, &mut r, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX);
    SelectObject(hdc, old_f);
}

unsafe extern "system" fn bar_edit_proc(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match m {
        WM_IME_STARTCOMPOSITION => IME_COMPOSING.set(true),
        WM_IME_ENDCOMPOSITION => IME_COMPOSING.set(false),
        _ => {}
    }
    let orig = BAR_EDIT_ORIG_PROC.get();

    if m == WM_KEYDOWN {
        let vk = (w.0 & 0xFFFF) as u16;
        let is_ime = IME_COMPOSING.get();
        if vk == VK_PROCESSKEY.0 || is_ime {
            // Let IME handle Enter/arrows/selection cleanly without accidental submit!
            return CallWindowProcW(orig, h, m, w, l);
        }
        if vk == VK_RETURN.0 {
            let shift_down = GetKeyState(VK_SHIFT.0 as i32) < 0;
            if !shift_down {
                submit_bar_command_tls();
                return LRESULT(0);
            }
        }
        if vk == VK_ESCAPE.0 {
            let hide_info = DOCK_STATE.with(|cell| {
                let Ok(mut g) = cell.try_borrow_mut() else {
                    return None;
                };
                let st = g.as_mut()?;
                st.bar_visible = false;
                *st.shared_bar_rect.lock().unwrap() = None;
                Some((st.bar_hwnd, st.prev_target_hwnd, st.event_sink.clone()))
            });
            if let Some((bar_hwnd, prev, sink)) = hide_info {
                let _ = ShowWindow(bar_hwnd, SW_HIDE);
                sink(HostEvent::BarVisibility { visible: false });
                if prev != 0 {
                    let th = HWND(prev as *mut c_void);
                    if IsWindow(Some(th)).as_bool() {
                        let _ = SetForegroundWindow(th);
                    }
                }
            }
            return LRESULT(0);
        }
        // Ctrl+A select all inside native EDIT
        if vk == b'A' as u16 && GetKeyState(VK_CONTROL.0 as i32) < 0 {
            SendMessageW(h, EM_SETSEL, Some(WPARAM(0)), Some(LPARAM(-1)));
            return LRESULT(0);
        }
    }
    if m == WM_CHAR && (w.0 as u16) == VK_RETURN.0 {
        let is_ime = IME_COMPOSING.get();
        let shift_down = GetKeyState(VK_SHIFT.0 as i32) < 0;
        if !is_ime && !shift_down {
            return LRESULT(0); // swallow beep
        }
    }

    let res = CallWindowProcW(orig, h, m, w, l);
    if m == WM_PAINT {
        let empty = GetWindowTextLengthW(h) == 0;
        let composing = IME_COMPOSING.get();
        if empty && !composing {
            let ph = DOCK_STATE.with(|cell| {
                let Ok(g) = cell.try_borrow() else {
                    return None;
                };
                let st = g.as_ref()?;
                Some((st.bar_font, st.bar_scale, st.bar_spec.placeholder.clone()))
            });
            if let Some((font, scale, placeholder)) = ph {
                let dc = GetDC(Some(h));
                let old_f = SelectObject(dc, font.into());
                SetBkMode(dc, TRANSPARENT);
                let style = BAR_STYLE.get();
                SetTextColor(dc, COLORREF(if style.background == BG_FIELD { FG_MUTED } else { style.color }));
                let mut rc = RECT::default();
                let _ = GetClientRect(h, &mut rc);
                rc.left += (4.0 * scale) as i32;
                let mut wide: Vec<u16> = placeholder.encode_utf16().collect();
                DrawTextW(dc, &mut wide, &mut rc, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX);
                SelectObject(dc, old_f);
                ReleaseDC(Some(h), dc);
            }
        }
    }
    res
}

// Only a deliberate press, held and released on this button, can open the mic.
// A lost capture, hidden bar or changed session state always cancels the gesture.
unsafe fn finish_mic_hold(h: HWND, release: Option<(i32, i32)>) -> bool {
    let captured = GetCapture() == h;
    let foreground = GetForegroundWindow() == h;
    let gesture = DOCK_STATE.with(|cell| {
        let mut guard = cell.try_borrow_mut().ok()?;
        let st = guard.as_mut()?;
        let held = st.mic_hold.take()?.elapsed();
        let inside = release.is_some_and(|(x, y)| {
            captured && foreground && st.bar_visible
                && st.bar_buttons.iter().any(|b| b.id == "mic" && b.rect.contains(x, y))
        });
        Some((st.event_sink.clone(), st.mic.can_enable(held, inside)))
    });
    let Some((sink, enable)) = gesture else { return false };
    let _ = KillTimer(Some(h), MIC_TIMER);
    if captured {
        let _ = ReleaseCapture();
    }
    let _ = InvalidateRect(Some(h), None, false);
    if enable {
        sink(HostEvent::BallAction { action: "continuous_on".into(), ts_ms: now_unix_ms() });
    }
    true
}

unsafe extern "system" fn bar_wnd_proc(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match m {
        WM_TIMER if w.0 == MIC_TIMER => {
            let _ = KillTimer(Some(h), MIC_TIMER);
            let _ = InvalidateRect(Some(h), None, false);
            return LRESULT(0);
        }
        WM_CAPTURECHANGED | WM_CANCELMODE => {
            finish_mic_hold(h, None);
        }
        WM_SHOWWINDOW if w.0 == 0 => {
            finish_mic_hold(h, None);
        }
        WM_ACTIVATE if w.0 & 0xffff == 0 => {
            finish_mic_hold(h, None);
        }
        WM_ERASEBKGND => return LRESULT(1),
        WM_CTLCOLOREDIT => {
            let dc = HDC(w.0 as *mut c_void);
            SetTextColor(dc, COLORREF(BAR_STYLE.get().color));
            SetBkColor(dc, COLORREF(BAR_STYLE.get().background));
            return LRESULT(BAR_FIELD_BRUSH.get());
        }
        WM_COMMAND if ((w.0 >> 16) as u32) == EN_CHANGE => {
            let edit_h = DOCK_STATE.with(|cell| {
                cell.try_borrow().ok().and_then(|g| g.as_ref().map(|s| s.bar_edit))
            });
            if let Some(eh) = edit_h {
                let lines = (SendMessageW(eh, EM_GETLINECOUNT, None, None).0 as u32).clamp(1, 6);
                let changed = DOCK_STATE.with(|cell| {
                    if let Ok(mut g) = cell.try_borrow_mut() {
                        if let Some(st) = g.as_mut() {
                            if lines != st.bar_rows {
                                st.bar_rows = lines;
                                return true;
                            }
                        }
                    }
                    false
                });
                if changed {
                    layout_input_bar_tls(false);
                }
                let _ = InvalidateRect(Some(eh), None, false);
            }
            return LRESULT(0);
        }
        WM_LBUTTONDOWN => {
            let x = (l.0 & 0xFFFF) as i16 as i32;
            let y = ((l.0 >> 16) & 0xFFFF) as i16 as i32;
            let mut action: Option<String> = None;
            let mut start_cap = false;
            DOCK_STATE.with(|cell| {
                if let Ok(mut g) = cell.try_borrow_mut() {
                    if let Some(st) = g.as_mut() {
                        if let Some(b) = st.bar_buttons.iter().find(|b| b.rect.contains(x, y)) {
                            if b.id == "mic" {
                                match st.mic {
                                    MicMode::On => action = Some("continuous_off".into()),
                                    MicMode::Off => {
                                        st.mic_hold = Some(Instant::now());
                                        start_cap = true;
                                        action = Some("hold_mic".into());
                                    }
                                    MicMode::Busy | MicMode::Unavailable => {}
                                }
                                return;
                            }
                            action = Some(b.id.clone());
                            return;
                        }
                        let mut pt = POINT::default();
                        let _ = GetCursorPos(&mut pt);
                        let w_px = st.bar_rect.width();
                        if x >= w_px - (12.0 * st.bar_scale) as i32 {
                            st.resizing_bar = true;
                        } else {
                            st.dragging_bar = true;
                        }
                        st.drag_start_cursor = (pt.x, pt.y);
                        st.drag_start_rect = st.bar_rect;
                        start_cap = true;
                    }
                }
            });
            if start_cap {
                let _ = SetCapture(h);
            }
            if let Some(act) = action {
                if act == "hold_mic" {
                    if GetCapture() != h {
                        finish_mic_hold(h, None);
                    } else {
                        let _ = SetTimer(Some(h), MIC_TIMER, MIC_HOLD.as_millis() as u32 + 10, None);
                        let _ = InvalidateRect(Some(h), None, false);
                    }
                } else if act == "send" {
                    submit_bar_command_tls();
                } else if act == "close" {
                    let bh = DOCK_STATE.with(|cell| {
                        let Ok(mut g) = cell.try_borrow_mut() else {
                            return None;
                        };
                        let st = g.as_mut()?;
                        st.bar_visible = false;
                        *st.shared_bar_rect.lock().unwrap() = None;
                        Some((st.bar_hwnd, st.event_sink.clone()))
                    });
                    if let Some((bar_hwnd, sink)) = bh {
                        let _ = ShowWindow(bar_hwnd, SW_HIDE);
                        sink(HostEvent::BarVisibility { visible: false });
                    }
                } else {
                    let sink = DOCK_STATE.with(|cell| {
                        cell.try_borrow().ok().and_then(|g| g.as_ref().map(|s| s.event_sink.clone()))
                    });
                    if let Some(event_sink) = sink {
                        if act == "continuous_off" {
                            (event_sink)(HostEvent::BallAction {
                                action: act,
                                ts_ms: now_unix_ms(),
                            });
                        } else if let Some(qid) = act.strip_prefix("quick:") {
                            (event_sink)(HostEvent::QuickAction {
                                action_id: qid.into(),
                                ts_ms: now_unix_ms(),
                            });
                        }
                    }
                }
            }
            return LRESULT(0);
        }
        WM_MOUSEMOVE => {
            let mx = (l.0 & 0xffff) as i16 as i32;
            let my = ((l.0 >> 16) & 0xffff) as i16 as i32;
            let left_button = DOCK_STATE.with(|cell| {
                cell.try_borrow().is_ok_and(|g| g.as_ref().is_some_and(|st| {
                    st.mic_hold.is_some()
                        && !st.bar_buttons.iter().any(|b| b.id == "mic" && b.rect.contains(mx, my))
                }))
            });
            if left_button {
                finish_mic_hold(h, None);
                return LRESULT(0);
            }
            let need_layout = DOCK_STATE.with(|cell| {
                let Ok(mut g) = cell.try_borrow_mut() else {
                    return false;
                };
                let Some(st) = g.as_mut() else {
                    return false;
                };
                if !st.dragging_bar && !st.resizing_bar {
                    return false;
                }
                let mut pt = POINT::default();
                let _ = GetCursorPos(&mut pt);
                let dx = pt.x - st.drag_start_cursor.0;
                let dy = pt.y - st.drag_start_cursor.1;
                if st.dragging_bar {
                    st.bar_saved_x = Some(st.drag_start_rect.left + dx);
                    st.bar_saved_y = Some(st.drag_start_rect.top + dy);
                } else if st.resizing_bar {
                    let new_phys_w = st.drag_start_rect.width() + dx;
                    let new_log_w = ((new_phys_w as f32) / st.bar_scale).round() as i32;
                    st.bar_logical_w = new_log_w.clamp(640, 820);
                }
                true
            });
            if need_layout {
                layout_input_bar_tls(false);
            }
            return LRESULT(0);
        }
        WM_LBUTTONUP => {
            let x = (l.0 & 0xffff) as i16 as i32;
            let y = ((l.0 >> 16) & 0xffff) as i16 as i32;
            if finish_mic_hold(h, Some((x, y))) {
                return LRESULT(0);
            }
            let ev = DOCK_STATE.with(|cell| {
                let Ok(mut g) = cell.try_borrow_mut() else {
                    return None;
                };
                let st = g.as_mut()?;
                if st.dragging_bar || st.resizing_bar {
                    st.dragging_bar = false;
                    st.resizing_bar = false;
                    return Some((st.event_sink.clone(), st.bar_rect.left, st.bar_rect.top, st.bar_logical_w));
                }
                None
            });
            if let Some((sink, lx, ly, lw)) = ev {
                let _ = ReleaseCapture();
                (sink)(HostEvent::BarLayout {
                    x: lx,
                    y: ly,
                    width: lw,
                    ts_ms: now_unix_ms(),
                });
            }
            return LRESULT(0);
        }
        WM_PAINT => {
            let mut ps = PAINTSTRUCT::default();
            let hdc = BeginPaint(h, &mut ps);
            DOCK_STATE.with(|cell| {
                if let Ok(g) = cell.try_borrow() {
                    if let Some(st) = g.as_ref() {
                        let mut rc = RECT::default();
                        let _ = GetClientRect(h, &mut rc);
                        let bg = CreateSolidBrush(COLORREF(BG_BAR));
                        FillRect(hdc, &rc, bg);
                        let _ = DeleteObject(bg.into());

                        // Outer crisp cyan-tinted dark border
                        let border_col = match st.bar_spec.status_level.as_str() {
                            "error" => FG_ERROR,
                            "warn" => FG_WARN,
                            "working" => BORDER_CYAN,
                            _ => BORDER_SUBTLE,
                        };
                        let pen = CreatePen(PS_SOLID, (1.5 * st.bar_scale).round().max(1.0) as i32, COLORREF(border_col));
                        let hollow = GetStockObject(HOLLOW_BRUSH);
                        let old_p = SelectObject(hdc, pen.into());
                        let old_b = SelectObject(hdc, hollow);
                        let _ = Rectangle(hdc, 0, 0, rc.right, rc.bottom);
                        SelectObject(hdc, old_p);
                        SelectObject(hdc, old_b);
                        let _ = DeleteObject(pen.into());

                        // Drag grip dots on left
                        let k = st.bar_scale;
                        let has_status = !st.bar_spec.status_text.is_empty() || st.bar_spec.action_btn_id.is_some();
                        let status_h = if has_status { (30.0 * k).round() as i32 } else { 0 };
                        let cy = status_h + (rc.bottom - status_h) / 2;
                        let dot_b = CreateSolidBrush(COLORREF(FG_MUTED));
                        for row in [-5i32, 0, 5] {
                            for col in [0i32, 5] {
                                let gx = (12.0 * k) as i32 + (col as f32 * k) as i32;
                                let gy = cy + (row as f32 * k) as i32;
                                let dr = RECT { left: gx, top: gy, right: gx + (2.5 * k).max(2.0) as i32, bottom: gy + (2.5 * k).max(2.0) as i32 };
                                FillRect(hdc, &dr, dot_b);
                            }
                        }
                        let _ = DeleteObject(dot_b.into());

                        // Status strip (if present)
                        if has_status {
                            let s_col = match st.bar_spec.status_level.as_str() {
                                "error" => FG_ERROR,
                                "warn" => FG_WARN,
                                "working" => FG_TITLE,
                                _ => FG_MUTED,
                            };
                            let old_f = SelectObject(hdc, st.bar_ui_font.into());
                            SetBkMode(hdc, TRANSPARENT);
                            SetTextColor(hdc, COLORREF(s_col));
                            let mut sr = RECT {
                                left: (14.0 * k) as i32,
                                top: (4.0 * k) as i32,
                                right: rc.right - (140.0 * k) as i32,
                                bottom: status_h,
                            };
                            let mut wide: Vec<u16> = st.bar_spec.status_text.encode_utf16().collect();
                            DrawTextW(hdc, &mut wide, &mut sr, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX);
                            SelectObject(hdc, old_f);
                        }

                        // Input field dark backdrop border
                        let mut er = RECT::default();
                        let _ = GetWindowRect(st.bar_edit, &mut er);
                        let mut pt_tl = POINT { x: er.left, y: er.top };
                        let mut pt_br = POINT { x: er.right, y: er.bottom };
                        let _ = ScreenToClient(h, &mut pt_tl);
                        let _ = ScreenToClient(h, &mut pt_br);
                        let pad_f = (4.0 * k) as i32;
                        let f_pen = CreatePen(PS_SOLID, 1, COLORREF(BORDER_SUBTLE));
                        let f_bg = CreateSolidBrush(COLORREF(st.styles.bar.background));
                        let op = SelectObject(hdc, f_pen.into());
                        let ob = SelectObject(hdc, f_bg.into());
                        let _ = RoundRect(hdc, pt_tl.x - pad_f, pt_tl.y - pad_f, pt_br.x + pad_f, pt_br.y + pad_f, (10.0 * k) as i32, (10.0 * k) as i32);
                        SelectObject(hdc, op);
                        SelectObject(hdc, ob);
                        let _ = DeleteObject(f_pen.into());
                        let _ = DeleteObject(f_bg.into());

                        // Render buttons
                        for btn in &st.bar_buttons {
                            let live;
                            let button = if btn.id == "mic" {
                                let (label, bg, fg) = st.mic.appearance(st.mic_hold.map(|t| t.elapsed()));
                                live = BtnRect { label: label.into(), bg, fg, ..btn.clone() };
                                &live
                            } else {
                                btn
                            };
                            paint_button(hdc, button, st.bar_ui_font, (10.0 * k) as i32);
                        }
                    }
                }
            });
            let _ = EndPaint(h, &ps);
            return LRESULT(0);
        }
        _ => {}
    }
    DefWindowProcW(h, m, w, l)
}

fn card_handle(st: &DockUiState, x: i32, y: i32) -> bool {
    st.card_visible && y >= 0 && y < (42.0 * st.card_scale).round() as i32
        && x >= 0 && x < st.card_rect.width()
        && !st.card_buttons.iter().any(|b| b.rect.contains(x, y))
}

/// Mutate only presentation state on the owning UI thread. Do not replay a
/// content packet, focus the edit, clear a draft or restart a microphone hold.
unsafe fn apply_style_tls(patch: &StyleRequest, styles: DockStyles, deadline: Instant) -> StyleResult {
    const BUSY: &str = "overlay_busy";
    let displays = list_displays();
    let (layout_bar, layout_card, edit, rich) = DOCK_STATE.with(|cell| {
        let mut g = cell.try_borrow_mut().map_err(|_| BUSY)?;
        let st = g.as_mut().ok_or("overlay_unavailable")?;
        let card = st.card_spec.as_ref().filter(|_| st.card_visible);
        check_style_targets(patch, card, st.bar_visible)?;
        let capture = GetCapture();
        if patch.bar() && (st.dragging_bar || st.resizing_bar || st.mic_hold.is_some()
            || IME_COMPOSING.get() || capture == st.bar_edit || capture == st.bar_hwnd) {
            return Err(BUSY);
        }
        if patch.card() && (st.card_drag.is_some() || st.pressed_card_button.is_some()
            || capture == st.card_rich || capture == st.card_hwnd) {
            return Err(BUSY);
        }
        if patch.card() && card.is_some_and(|c| {
            c.card_id != st.card_rendered_id || !IsWindowVisible(st.card_hwnd).as_bool()
                || IsIconic(st.card_hwnd).as_bool()
                || st.shared_card.lock().unwrap().as_ref().is_none_or(|s| s.card_id != c.card_id)
        }) {
            return Err("no_movable_card");
        }
        let bar_changed = styles.bar != st.styles.bar;
        let card_changed = styles.card != st.styles.card;
        let card_pos = if patch.card() && patch.moves() {
            let c = card.ok_or("no_movable_card")?;
            let br = st.bar_visible.then_some(st.bar_rect);
            let rect = reply_card_rect(c, &displays, br, styles.card).0;
            Some(style_position(patch, rect, &displays).ok_or("invalid_overlay_position")?)
        } else { None };
        if Instant::now() >= deadline { return Err(BUSY); }
        if let Some(pos) = card_pos {
            let spec = st.card_spec.as_mut().ok_or("no_movable_card")?;
            spec.position = Some(pos);
            if !spec.is_note() { *st.card_position.lock().unwrap() = Some(pos); }
        }
        if bar_changed {
            if st.styles.bar.size != styles.bar.size || st.styles.bar.bold != styles.bar.bold {
                st.bar_scale = 0.0; // Force recreation of the GDI input font at the current monitor DPI.
            }
            BAR_STYLE.set(styles.bar);
            if st.styles.bar.background != styles.bar.background {
                let brush = CreateSolidBrush(COLORREF(styles.bar.background));
                BAR_FIELD_BRUSH.set(brush.0 as isize);
                let _ = DeleteObject(std::mem::replace(&mut st.bar_field_brush, brush).into());
            }
        }
        if card_changed {
            CARD_STYLE.set(styles.card);
            if st.styles.card.background != styles.card.background {
                let brush = CreateSolidBrush(COLORREF(styles.card.background));
                CARD_BG_BRUSH.set(brush.0 as isize);
                let _ = DeleteObject(std::mem::replace(&mut st.card_bg_brush, brush).into());
            }
        }
        st.styles = styles;
        Ok((st.bar_visible && bar_changed, st.card_visible && (card_changed || card_pos.is_some()),
            st.bar_edit, st.card_rich))
    })?;
    if layout_bar {
        layout_input_bar_tls(false);
        let rows = (SendMessageW(edit, EM_GETLINECOUNT, None, None).0 as u32).clamp(1, 6);
        let changed = DOCK_STATE.with(|cell| {
            let mut g = cell.borrow_mut();
            g.as_mut().is_some_and(|st| std::mem::replace(&mut st.bar_rows, rows) != rows)
        });
        if changed { layout_input_bar_tls(false); }
        let _ = InvalidateRect(Some(edit), None, true);
    }
    if patch.bar() && patch.moves() {
        DOCK_STATE.with(|cell| {
            let mut guard = cell.borrow_mut();
            let st = guard.as_mut().ok_or("overlay_unavailable")?;
            let pos = style_position(patch, st.bar_rect, &displays).ok_or("invalid_overlay_position")?;
            st.bar_saved_x = Some(pos.x);
            st.bar_saved_y = Some(pos.y);
            Ok::<_, &'static str>(())
        })?;
        layout_input_bar_tls(false);
    }
    if layout_card {
        layout_reply_card_tls(true);
        let _ = InvalidateRect(Some(rich), None, true);
    }
    let (rects, event, sink) = DOCK_STATE.with(|cell| {
        let mut guard = cell.borrow_mut();
        let st = guard.as_mut().ok_or("overlay_unavailable")?;
        let event = if patch.moves() && patch.card() {
            st.commit_card_position().map(|(_, pos)| HostEvent::CardPosition { x: pos.x, y: pos.y })
        } else if patch.moves() && patch.bar() {
            Some(HostEvent::BarLayout { x: st.bar_rect.left, y: st.bar_rect.top,
                width: st.bar_logical_w, ts_ms: now_unix_ms() })
        } else { None };
        Ok::<_, &'static str>(((st.card_visible.then_some(st.card_rect), st.bar_visible.then_some(st.bar_rect)),
            event, st.event_sink.clone()))
    })?;
    if let Some(event) = event { sink(event); }
    Ok(rects)
}

unsafe fn move_reply_card_tls(
    card_id: &str, direction: &str, pixels: i32, deadline: Instant,
) -> Option<RectPx> {
    let hwnd = DOCK_STATE.with(|cell| {
        let guard = cell.try_borrow().ok()?;
        let st = guard.as_ref()?;
        if !st.card_visible || st.card_drag.is_some() || st.pressed_card_button.is_some()
            || st.card_rendered_id != card_id || !st.card_spec.as_ref()?.movable_as(card_id)
            || !st.shared_card.lock().unwrap().as_ref()?.movable_as(card_id)
            || GetCapture() == st.card_rich
        {
            return None;
        }
        Some(st.card_hwnd)
    })?;
    if !IsWindowVisible(hwnd).as_bool() || IsIconic(hwnd).as_bool() {
        return None;
    }
    let mut r = RECT::default();
    GetWindowRect(hwnd, &mut r).ok()?;
    let rect = RectPx { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
    let next = moved_card_rect(rect, &list_displays(), direction, pixels)?;
    if Instant::now() >= deadline {
        return None;
    }
    // Do not re-render RichEdit: keep the current body, selection and scroll.
    SetWindowPos(hwnd, None, next.left, next.top, 0, 0,
        SWP_NOACTIVATE | SWP_NOSIZE | SWP_NOZORDER).ok()?;
    let event = DOCK_STATE.with(|cell| {
        let mut guard = cell.borrow_mut();
        let st = guard.as_mut()?;
        st.card_rect = next;
        st.commit_card_position()
    });
    if let Some((sink, pos)) = event {
        sink(HostEvent::CardPosition { x: pos.x, y: pos.y });
    }
    Some(next)
}

unsafe fn move_card_drag(h: HWND) {
    let mut pt = POINT::default();
    if GetCursorPos(&mut pt).is_err() {
        return;
    }
    let next = DOCK_STATE.with(|cell| {
        let mut guard = cell.try_borrow_mut().ok()?;
        let st = guard.as_mut()?;
        let drag = st.card_drag.as_mut()?;
        if !st.card_visible || (!drag.moved
            && (pt.x - drag.cursor.0).abs().max((pt.y - drag.cursor.1).abs()) < 3)
        {
            return None;
        }
        let dest = &drag.displays[display_for_point(&drag.displays, pt.x, pt.y)];
        let pos = drag.position(pt.x, pt.y, dest);
        let rect = clamp_card(pos, st.card_rect.width(), st.card_rect.height(), dest.work);
        let relayout = !drag.moved || (dest.scale_factor() - st.card_scale).abs() > 0.05
            || !dest.bounds().contains(st.card_rect.left, st.card_rect.top);
        if rect == st.card_rect && !relayout {
            return None;
        }
        drag.moved = true;
        st.card_spec.as_mut()?.position = Some(pos);
        st.card_rect = rect;
        Some((rect, relayout))
    });
    if let Some((r, relayout)) = next {
        if relayout {
            layout_reply_card_tls(true);
        } else {
            let _ = SetWindowPos(h, None, r.left, r.top, 0, 0,
                SWP_NOACTIVATE | SWP_NOSIZE | SWP_NOZORDER);
        }
    }
}

unsafe fn finish_card_drag(h: HWND, commit: bool) {
    let mut restore = false;
    let result = DOCK_STATE.with(|cell| {
        let mut guard = cell.try_borrow_mut().ok()?;
        let st = guard.as_mut()?;
        st.pressed_card_button = None;
        let drag = st.card_drag.take()?;
        if !drag.moved {
            return None;
        }
        if !commit {
            st.card_spec.as_mut()?.position = drag.previous;
            restore = st.card_visible;
            return None;
        }
        st.commit_card_position()
    });
    let _ = KillTimer(Some(h), CARD_DRAG_TIMER);
    if GetCapture() == h {
        let _ = ReleaseCapture();
    }
    if restore {
        let _ = PostMessageW(Some(h), WM_APP_CARD_LAYOUT, WPARAM(0), LPARAM(0));
    }
    if let Some((sink, pos)) = result {
        sink(HostEvent::CardPosition { x: pos.x, y: pos.y });
    }
}

unsafe extern "system" fn card_wnd_proc(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match m {
        // Keep the document active while still delivering the original button press.
        WM_MOUSEACTIVATE => return LRESULT(MA_NOACTIVATE as isize),
        WM_SETCURSOR if w.0 == h.0 as usize => {
            let mut pt = POINT::default();
            if GetCursorPos(&mut pt).is_ok() && ScreenToClient(h, &mut pt).as_bool()
                && DOCK_STATE.with(|cell| cell.try_borrow().is_ok_and(|g| {
                    g.as_ref().is_some_and(|s| card_handle(s, pt.x, pt.y))
                }))
            {
                if let Ok(cursor) = LoadCursorW(None, IDC_SIZEALL) {
                    SetCursor(Some(cursor));
                    return LRESULT(1);
                }
            }
        }
        WM_TIMER if w.0 == CARD_DRAG_TIMER => {
            // Non-activating windows may miss moves or release outside their
            // client area. Track only an existing header drag until button-up.
            let key = if GetSystemMetrics(SM_SWAPBUTTON) != 0 { VK_RBUTTON } else { VK_LBUTTON };
            if GetAsyncKeyState(key.0 as i32) < 0 {
                move_card_drag(h);
            } else {
                finish_card_drag(h, true);
            }
            return LRESULT(0);
        }
        WM_CAPTURECHANGED | WM_CANCELMODE => {
            finish_card_drag(h, false);
        }
        WM_SHOWWINDOW if w.0 == 0 => {
            finish_card_drag(h, false);
        }
        WM_DPICHANGED | WM_DISPLAYCHANGE | WM_SETTINGCHANGE => {
            if m == WM_DISPLAYCHANGE {
                finish_card_drag(h, false);
            }
            let _ = PostMessageW(Some(h), WM_APP_CARD_LAYOUT, WPARAM(0), LPARAM(0));
            return LRESULT(0);
        }
        WM_APP_CARD_LAYOUT => {
            if DOCK_STATE.with(|cell| cell.try_borrow().is_ok_and(|g| {
                g.as_ref().is_some_and(|st| st.card_visible)
            })) {
                layout_reply_card_tls(true);
            }
            return LRESULT(0);
        }
        WM_ERASEBKGND => return LRESULT(1),
        WM_CTLCOLORSTATIC | WM_CTLCOLOREDIT => {
            let dc = HDC(w.0 as *mut c_void);
            SetTextColor(dc, COLORREF(CARD_STYLE.get().color));
            SetBkColor(dc, COLORREF(CARD_STYLE.get().background));
            return LRESULT(CARD_BG_BRUSH.get());
        }
        WM_LBUTTONDOWN => {
            let x = (l.0 & 0xFFFF) as i16 as i32;
            let y = ((l.0 >> 16) & 0xFFFF) as i16 as i32;
            let press = DOCK_STATE.with(|cell| {
                let mut guard = cell.try_borrow_mut().ok()?;
                let st = guard.as_mut()?;
                let card = st.card_spec.as_ref()?;
                st.pressed_card_button = None;
                if let Some(b) = st.card_buttons.iter().find(|b| b.rect.contains(x, y)) {
                    st.pressed_card_button = Some((card.card_id.clone(), b.id.clone()));
                    return Some(false);
                }
                if !card_handle(st, x, y) {
                    return None;
                }
                let mut pt = POINT::default();
                GetCursorPos(&mut pt).ok()?;
                st.card_drag = Some(CardDrag {
                    cursor: (pt.x, pt.y),
                    start: st.card_rect,
                    scale: st.card_scale,
                    displays: list_displays(),
                    previous: card.position,
                    moved: false,
                });
                Some(true)
            });
            if let Some(dragging) = press {
                let _ = SetCapture(h);
                if dragging {
                    let _ = SetTimer(Some(h), CARD_DRAG_TIMER, 16, None);
                }
            }
            return LRESULT(0);
        }
        WM_LBUTTONUP => {
            let x = (l.0 & 0xFFFF) as i16 as i32;
            let y = ((l.0 >> 16) & 0xFFFF) as i16 as i32;
            // A drag ending over a command, or a newly arrived card replacing
            // the pressed one, must never fire an action or confirmation.
            move_card_drag(h);
            let hit_id = DOCK_STATE.with(|cell| {
                let mut guard = cell.try_borrow_mut().ok()?;
                let st = guard.as_mut()?;
                let (cid, id) = st.pressed_card_button.take()?;
                (st.card_drag.is_none() && st.card_visible && GetCapture() == h
                    && st.card_spec.as_ref()?.card_id == cid
                    && st.card_buttons.iter().any(|b| b.id == id && b.rect.contains(x, y)))
                    .then_some(id)
            });
            finish_card_drag(h, true);
            if let Some(act) = hit_id {
                let mut need_relayout = false;
                let mut hide_hwnd: Option<HWND> = None;
                let mut emit_ev: Option<(Arc<dyn Fn(HostEvent) + Send + Sync>, HostEvent)> = None;
                let mut copy_text: Option<String> = None;

                DOCK_STATE.with(|cell| {
                    if let Ok(mut g) = cell.try_borrow_mut() {
                        if let Some(st) = g.as_mut() {
                            let cid = st
                                .card_spec
                                .as_ref()
                                .map(|c| c.card_id.clone())
                                .unwrap_or_default();
                            if act == "close" {
                                if st.card_spec.as_ref().is_some_and(|c| c.streaming) {
                                    st.card_choices.closed_stream = Some(cid.clone());
                                }
                                st.card_spec = None;
                                *st.shared_card.lock().unwrap() = None;
                                st.card_visible = false;
                                hide_hwnd = Some(st.card_hwnd);
                                emit_ev = Some((
                                    st.event_sink.clone(),
                                    HostEvent::CardAction {
                                        card_id: cid,
                                        action: "close".into(),
                                        ts_ms: now_unix_ms(),
                                    },
                                ));
                            } else if act == "copy" {
                                if let Some(c) = &st.card_spec {
                                    copy_text = Some(c.body.clone());
                                    st.card_copied_until =
                                        Some(std::time::Instant::now() + std::time::Duration::from_secs(2));
                                    need_relayout = true;
                                    emit_ev = Some((
                                        st.event_sink.clone(),
                                        HostEvent::CardAction {
                                            card_id: cid,
                                            action: "copy".into(),
                                            ts_ms: now_unix_ms(),
                                        },
                                    ));
                                }
                            } else if act == "pin" {
                                if let Some(c) = &mut st.card_spec {
                                    c.pinned = !c.pinned;
                                    st.card_choices.pinned = Some((cid.clone(), c.pinned));
                                    *st.shared_card.lock().unwrap() = Some(c.clone());
                                }
                                need_relayout = true;
                                emit_ev = Some((
                                    st.event_sink.clone(),
                                    HostEvent::CardAction {
                                        card_id: cid,
                                        action: "pin".into(),
                                        ts_ms: now_unix_ms(),
                                    },
                                ));
                            } else if act == "expand" {
                                if let Some(c) = &mut st.card_spec {
                                    c.expanded = !c.expanded;
                                    st.card_choices.expanded = Some((cid.clone(), c.expanded));
                                    *st.shared_card.lock().unwrap() = Some(c.clone());
                                }
                                need_relayout = true;
                            } else if let Some(confirm_id) = act.strip_prefix("confirm:") {
                                emit_ev = Some((
                                    st.event_sink.clone(),
                                    HostEvent::CardAction {
                                        card_id: confirm_id.into(),
                                        action: "confirm".into(),
                                        ts_ms: now_unix_ms(),
                                    },
                                ));
                            } else if let Some(reject_id) = act.strip_prefix("reject:") {
                                emit_ev = Some((
                                    st.event_sink.clone(),
                                    HostEvent::CardAction {
                                        card_id: reject_id.into(),
                                        action: "reject".into(),
                                        ts_ms: now_unix_ms(),
                                    },
                                ));
                            } else if let Some(qid) = act.strip_prefix("quick:") {
                                emit_ev = Some((
                                    st.event_sink.clone(),
                                    HostEvent::QuickAction {
                                        action_id: qid.into(),
                                        ts_ms: now_unix_ms(),
                                    },
                                ));
                            }
                        }
                    }
                });
                if let Some(txt) = copy_text {
                    let _ = copy_to_clipboard(&txt);
                }
                if let Some(ch) = hide_hwnd {
                    let _ = ShowWindow(ch, SW_HIDE);
                }
                if need_relayout {
                    layout_reply_card_tls(true);
                }
                if let Some((sink, ev)) = emit_ev {
                    (sink)(ev);
                }
            }
            return LRESULT(0);
        }
        WM_MOUSEMOVE => {
            move_card_drag(h);
            return LRESULT(0);
        }
        WM_PAINT => {
            let mut ps = PAINTSTRUCT::default();
            let hdc = BeginPaint(h, &mut ps);
            DOCK_STATE.with(|cell| {
                if let Ok(g) = cell.try_borrow() {
                    if let Some(st) = g.as_ref() {
                        let k = st.card_scale;
                        let mut rc = RECT::default();
                        let _ = GetClientRect(h, &mut rc);
                        let bg = CreateSolidBrush(COLORREF(st.styles.card.background));
                        FillRect(hdc, &rc, bg);
                        let _ = DeleteObject(bg.into());

                        // Header strip
                        let header_h = (42.0 * k).round() as i32;
                        let hbg = CreateSolidBrush(COLORREF(BG_HEADER));
                        let hrc = RECT { left: 0, top: 0, right: rc.right, bottom: header_h };
                        FillRect(hdc, &hrc, hbg);
                        let _ = DeleteObject(hbg.into());

                        // Outer border + header divider
                        let bpen = CreatePen(PS_SOLID, (1.2 * k).round().max(1.0) as i32, COLORREF(BORDER_SUBTLE));
                        let op = SelectObject(hdc, bpen.into());
                        let ob = SelectObject(hdc, GetStockObject(HOLLOW_BRUSH));
                        let _ = Rectangle(hdc, 0, 0, rc.right, rc.bottom);
                        let _ = MoveToEx(hdc, 0, header_h, None);
                        let _ = LineTo(hdc, rc.right, header_h);
                        SelectObject(hdc, op);
                        SelectObject(hdc, ob);
                        let _ = DeleteObject(bpen.into());

                        if let Some(card) = &st.card_spec {
                            let min_btn_x = st
                                .card_buttons
                                .iter()
                                .filter(|b| b.rect.top < header_h)
                                .map(|b| b.rect.left)
                                .min()
                                .unwrap_or(rc.right - (12.0 * k) as i32);
                            let old_f = SelectObject(hdc, st.card_title_font.into());
                            SetBkMode(hdc, TRANSPARENT);
                            SetTextColor(hdc, COLORREF(FG_TITLE));
                            let mut title_text = card.title.clone();
                            if card.streaming {
                                title_text.push_str(" · 生成中…");
                            } else if let Some(badge) = &card.status_badge {
                                if !badge.is_empty() {
                                    title_text.push_str(&format!(" · {badge}"));
                                }
                            }
                            let mut tr = RECT {
                                left: (14.0 * k) as i32,
                                top: 0,
                                right: (min_btn_x - (8.0 * k) as i32).max((80.0 * k) as i32),
                                bottom: header_h,
                            };
                            let mut wide: Vec<u16> = title_text.encode_utf16().collect();
                            DrawTextW(hdc, &mut wide, &mut tr, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX);
                            SelectObject(hdc, old_f);
                        }

                        for btn in &st.card_buttons {
                            paint_button(hdc, btn, st.card_ui_font, (8.0 * k) as i32);
                        }
                    }
                }
            });
            let _ = EndPaint(h, &ps);
            return LRESULT(0);
        }
        _ => {}
    }
    DefWindowProcW(h, m, w, l)
}

fn run_dock_thread(
    rx: std::sync::mpsc::Receiver<DockCmd>,
    tid_tx: Sender<u32>,
    own_windows: OwnWindows,
    event_sink: Arc<dyn Fn(HostEvent) + Send + Sync>,
    shared_bar_rect: Arc<std::sync::Mutex<Option<RectPx>>>,
    shared_card: Arc<std::sync::Mutex<Option<DockCardSpec>>>,
    card_position: Arc<std::sync::Mutex<Option<OverlayPosition>>>,
) {
    unsafe {
        let Ok(module) = GetModuleHandleW(None) else {
            let _ = tid_tx.send(0);
            return;
        };
        let has_richedit = LoadLibraryW(w!("Msftedit.dll")).is_ok();
        let bar_cls = w!("edca_skydive_input_bar");
        let card_cls = w!("edca_skydive_reply_card");

        RegisterClassW(&WNDCLASSW {
            lpfnWndProc: Some(bar_wnd_proc),
            hInstance: module.into(),
            lpszClassName: bar_cls,
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            ..Default::default()
        });
        RegisterClassW(&WNDCLASSW {
            lpfnWndProc: Some(card_wnd_proc),
            hInstance: module.into(),
            lpszClassName: card_cls,
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            ..Default::default()
        });

        let displays = list_displays();
        let k = displays.first().map(|d| d.scale_factor()).unwrap_or(1.0);

        let bar_field_brush = CreateSolidBrush(COLORREF(BG_FIELD));
        let card_bg_brush = CreateSolidBrush(COLORREF(BG_CARD));
        BAR_FIELD_BRUSH.set(bar_field_brush.0 as isize);
        CARD_BG_BRUSH.set(card_bg_brush.0 as isize);

        let bar_ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED;
        let Ok(bar_hwnd) = CreateWindowExW(
            bar_ex,
            bar_cls,
            w!("EDCA Skydive Input"),
            WS_POPUP | WS_CLIPCHILDREN,
            0,
            0,
            (720.0 * k) as i32,
            (62.0 * k) as i32,
            None,
            None,
            Some(module.into()),
            None,
        ) else {
            let _ = tid_tx.send(0);
            return;
        };
        apply_dwm_chrome(bar_hwnd);
        let _ = SetLayeredWindowAttributes(bar_hwnd, COLORREF(0), 242, LWA_ALPHA);

        let edit_style = WS_CHILD
            | WS_VISIBLE
            | WINDOW_STYLE(ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN);
        let Ok(bar_edit) = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("EDIT"),
            None,
            edit_style,
            24,
            10,
            400,
            34,
            Some(bar_hwnd),
            None,
            Some(module.into()),
            None,
        ) else {
            let _ = DestroyWindow(bar_hwnd);
            let _ = tid_tx.send(0);
            return;
        };
        let bar_font = make_font(18.0 * k, false, w!("Microsoft YaHei UI"));
        let bar_ui_font = make_font(12.5 * k, true, w!("Microsoft YaHei UI"));
        SendMessageW(bar_edit, WM_SETFONT, Some(WPARAM(bar_font.0 as usize)), Some(LPARAM(0)));
        SendMessageW(bar_edit, EM_SETLIMITTEXT, Some(WPARAM(16384)), Some(LPARAM(0)));
        let orig_proc_raw = SetWindowLongPtrW(bar_edit, GWLP_WNDPROC, bar_edit_proc as *const () as isize);
        let bar_edit_orig_proc: WNDPROC = std::mem::transmute(orig_proc_raw);
        BAR_EDIT_ORIG_PROC.set(bar_edit_orig_proc);

        // Reply Card window (non-activating by default, selectable & scrollable RICHEDIT50W)
        let card_ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE;
        let Ok(card_hwnd) = CreateWindowExW(
            card_ex,
            card_cls,
            w!("EDCA Skydive Reply"),
            WS_POPUP | WS_CLIPCHILDREN,
            0,
            0,
            (580.0 * k) as i32,
            (240.0 * k) as i32,
            None,
            None,
            Some(module.into()),
            None,
        ) else {
            let _ = DestroyWindow(bar_hwnd);
            let _ = tid_tx.send(0);
            return;
        };
        apply_dwm_chrome(card_hwnd);
        let _ = SetLayeredWindowAttributes(card_hwnd, COLORREF(0), 244, LWA_ALPHA);

        let rich_cls = if has_richedit { w!("RICHEDIT50W") } else { w!("EDIT") };
        let rich_style = WS_CHILD
            | WS_VISIBLE
            | WS_VSCROLL
            | WINDOW_STYLE(ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY);
        let Ok(card_rich) = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            rich_cls,
            None,
            rich_style,
            14,
            46,
            550,
            180,
            Some(card_hwnd),
            None,
            Some(module.into()),
            None,
        ) else {
            let _ = DestroyWindow(card_hwnd);
            let _ = DestroyWindow(bar_hwnd);
            let _ = tid_tx.send(0);
            return;
        };
        let card_title_font = make_font(14.0 * k, true, w!("Microsoft YaHei UI"));
        let card_ui_font = make_font(12.0 * k, false, w!("Microsoft YaHei UI"));
        let card_body_font = make_font(TextStyle::CARD.size as f32 * k, false, w!("Microsoft YaHei UI"));
        if has_richedit {
            SendMessageW(card_rich, EM_EXLIMITTEXT, Some(WPARAM(0)), Some(LPARAM(2_000_000)));
            SendMessageW(card_rich, EM_SETBKGNDCOLOR, Some(WPARAM(0)), Some(LPARAM(BG_CARD as isize)));
            SendMessageW(card_rich, EM_AUTOURLDETECT, Some(WPARAM(0)), Some(LPARAM(0)));
        } else {
            SendMessageW(card_rich, WM_SETFONT, Some(WPARAM(card_body_font.0 as usize)), Some(LPARAM(0)));
        }

        own_windows.set_all(vec![
            bar_hwnd.0 as u64,
            bar_edit.0 as u64,
            card_hwnd.0 as u64,
            card_rich.0 as u64,
        ]);

        DOCK_STATE.with(|cell| {
            *cell.borrow_mut() = Some(DockUiState {
                styles: DockStyles::default(),
                rendered_style: TextStyle::CARD,
                own_windows: own_windows.clone(),
                event_sink,
                shared_bar_rect,
                shared_card,
                bar_hwnd,
                bar_edit,
                bar_edit_orig_proc,
                bar_font,
                bar_ui_font,
                bar_field_brush,
                bar_spec: InputBarSpec::default(),
                bar_visible: false,
                bar_rows: 1,
                bar_rect: RectPx { left: 0, top: 0, right: 0, bottom: 0 },
                bar_logical_w: 720,
                bar_saved_x: None,
                bar_saved_y: None,
                bar_scale: k,
                bar_buttons: Vec::new(),
                mic: MicMode::Unavailable,
                mic_hold: None,
                ime_composing: false,
                prev_target_hwnd: 0,
                dragging_bar: false,
                resizing_bar: false,
                drag_start_cursor: (0, 0),
                drag_start_rect: RectPx { left: 0, top: 0, right: 0, bottom: 0 },
                card_hwnd,
                card_rich,
                card_is_richedit: has_richedit,
                card_title_font,
                card_ui_font,
                card_body_font,
                card_bg_brush,
                card_spec: None,
                card_visible: false,
                card_rect: RectPx { left: 0, top: 0, right: 0, bottom: 0 },
                card_scale: k,
                card_buttons: Vec::new(),
                card_rendered_id: String::new(),
                card_rendered_body: String::new(),
                card_rendered_streaming: false,
                card_choices: CardChoices::default(),
                card_copied_until: None,
                card_position,
                card_drag: None,
                pressed_card_button: None,
            });
        });

        // Force message queue creation BEFORE advertising thread_id so PostThreadMessageW never drops!
        let mut init_msg = MSG::default();
        let _ = PeekMessageW(&mut init_msg, None, WM_USER, WM_USER, PM_NOREMOVE);
        let tid = windows::Win32::System::Threading::GetCurrentThreadId();
        let _ = tid_tx.send(tid);

        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            let mut should_quit = false;
            while let Ok(cmd) = rx.try_recv() {
                match cmd {
                    DockCmd::Quit => {
                        should_quit = true;
                        break;
                    }
                    DockCmd::SetInputBar(spec) => {
                        finish_mic_hold(bar_hwnd, None);
                        let vis = spec.visible;
                        let focus = spec.focus;
                        let hide_hwnd = DOCK_STATE.with(|cell| {
                            let Ok(mut g) = cell.try_borrow_mut() else {
                                return None;
                            };
                            let st = g.as_mut()?;
                            if vis && !st.bar_visible {
                                let fg = GetForegroundWindow().0 as u64;
                                if fg != 0 && !st.own_windows.contains_hwnd(fg) {
                                    st.prev_target_hwnd = fg;
                                }
                            }
                            if let Some(sw) = spec.saved_width {
                                st.bar_logical_w = sw.clamp(640, 820);
                            }
                            if spec.saved_x.is_some() {
                                st.bar_saved_x = spec.saved_x;
                            }
                            if spec.saved_y.is_some() {
                                st.bar_saved_y = spec.saved_y;
                            }
                            st.bar_spec = spec;
                            st.bar_visible = vis;
                            if !vis {
                                *st.shared_bar_rect.lock().unwrap() = None;
                                return Some(st.bar_hwnd);
                            }
                            None
                        });
                        if vis {
                            layout_input_bar_tls(focus);
                        } else if let Some(bh) = hide_hwnd {
                            let _ = ShowWindow(bh, SW_HIDE);
                        }
                        DOCK_STATE.with(|cell| {
                            if let Some(st) = cell.borrow().as_ref() {
                                (st.event_sink)(HostEvent::BarVisibility { visible: st.bar_visible });
                            }
                        });
                    }
                    DockCmd::SetMic(mode) => {
                        finish_mic_hold(bar_hwnd, None);
                        DOCK_STATE.with(|cell| {
                            if let Some(st) = cell.borrow_mut().as_mut() {
                                st.mic = mode;
                            }
                        });
                        let _ = InvalidateRect(Some(bar_hwnd), None, false);
                    }
                    DockCmd::MoveReplyCard { card_id, direction, pixels, deadline, reply } => {
                        let moved = move_reply_card_tls(&card_id, &direction, pixels, deadline);
                        let _ = reply.send(moved);
                    }
                    DockCmd::Style { patch, styles, deadline, reply } => {
                        let _ = reply.send(apply_style_tls(&patch, styles, deadline));
                    }
                    DockCmd::SetReplyCard(mut spec) => {
                        let closed = DOCK_STATE.with(|cell| {
                            let guard = cell.borrow();
                            let Some(st) = guard.as_ref() else { return true };
                            let mut latest = st.shared_card.lock().unwrap();
                            st.card_choices.merge(&mut latest);
                            let incoming = spec.is_some();
                            st.card_choices.merge(&mut spec);
                            incoming && spec.is_none()
                        });
                        if closed { continue; }
                        let preserve = DOCK_STATE.with(|cell| {
                            let g = cell.borrow();
                            let previous = g.as_ref().and_then(|st| st.card_spec.as_ref());
                            previous.zip(spec.as_ref()).is_some_and(|(old, new)| old.card_id == new.card_id)
                        });
                        if !preserve {
                            finish_card_drag(card_hwnd, false);
                        }
                        DOCK_STATE.with(|cell| {
                            let mut g = cell.borrow_mut();
                            let Some(st) = g.as_mut() else { return };
                            if let Some(new) = spec.as_mut() {
                                new.inherit_note_position(st.card_spec.as_ref());
                                if preserve && st.card_drag.as_ref().is_some_and(|drag| drag.moved) {
                                    new.position = st.card_spec.as_ref().and_then(|c| c.position);
                                }
                            }
                            st.card_spec = spec;
                        });
                        layout_reply_card_tls(preserve);
                    }
                    DockCmd::Clear { keep_pinned } => {
                        finish_mic_hold(bar_hwnd, None);
                        let hide_hwnd = DOCK_STATE.with(|cell| {
                            let Ok(mut g) = cell.try_borrow_mut() else {
                                return None;
                            };
                            let st = g.as_mut()?;
                            if !keep_pinned || st.card_spec.as_ref().is_none_or(|c| !c.pinned || c.confirm_action_id.is_some() || c.action_btn_id.is_some()) {
                                st.card_spec = None;
                                st.card_buttons.clear();
                                st.card_rendered_id.clear();
                                st.card_rendered_body.clear();
                                st.card_visible = false;
                                return Some(st.card_hwnd);
                            }
                            None
                        });
                        if let Some(ch) = hide_hwnd {
                            let _ = ShowWindow(ch, SW_HIDE);
                        }
                    }
                }
            }
            if should_quit {
                break;
            }
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        own_windows.set_all(vec![]);
        let taken = DOCK_STATE.with(|cell| cell.borrow_mut().take());
        if let Some(st) = taken {
            let _ = DestroyWindow(st.card_hwnd);
            let _ = DestroyWindow(st.bar_hwnd);
            let _ = DeleteObject(st.bar_font.into());
            let _ = DeleteObject(st.bar_ui_font.into());
            let _ = DeleteObject(st.bar_field_brush.into());
            let _ = DeleteObject(st.card_title_font.into());
            let _ = DeleteObject(st.card_ui_font.into());
            let _ = DeleteObject(st.card_body_font.into());
            let _ = DeleteObject(st.card_bg_brush.into());
        }
        BAR_FIELD_BRUSH.set(0);
        CARD_BG_BRUSH.set(0);
        BAR_EDIT_ORIG_PROC.set(None);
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
                bottom: y + h as i32 - (48 * scale / 100) as i32,
            },
            dpi: scale * 96 / 100,
            scale,
            primary,
        }
    }

    #[test]
    fn mic_hold_is_deliberate_and_off_always_available_while_active() {
        let off = MicMode::from_ball(true, false, "idle");
        assert_eq!(off.appearance(None).0, "长按开启常听");
        assert!(!off.can_enable(Duration::from_millis(499), true));
        assert!(!off.can_enable(MIC_HOLD, false));
        assert!(off.can_enable(MIC_HOLD, true));
        assert_eq!(off.appearance(Some(MIC_HOLD)).0, "松开即开启");
        let disabled = MicMode::from_ball(false, false, "idle");
        assert!(!disabled.can_enable(MIC_HOLD, true));
        assert_eq!(disabled.after_stop(), MicMode::Unavailable);
        for state in ["processing", "executing", "listening"] {
            let busy = MicMode::from_ball(true, false, state);
            assert!(!busy.can_enable(MIC_HOLD, true));
            assert_eq!(busy.after_stop(), MicMode::Off);
        }
        for state in ["idle", "continuous", "followup", "processing", "executing", "listening", "stopped"] {
            let on = MicMode::from_ball(true, true, state);
            assert_eq!(on.appearance(None).0, "关闭常听");
            assert!(!on.can_enable(MIC_HOLD, true));
            assert_eq!(on.after_stop(), MicMode::On);
        }
    }

    #[test]
    fn input_bar_scales_across_100_150_200_dpi_and_clamps_narrow_and_negative_screens() {
        for (scale, w, h) in [(100, 1920, 1080), (150, 2240, 1400), (200, 3840, 2160)] {
            let d = mk_disp(0, 0, w, h, scale, true);
            let (r1, lw) = compute_input_bar_rect(&d, None, None, None, 1, false);
            assert!((640..=820).contains(&lw), "scale {scale} logical width {lw}");
            assert!(r1.bottom <= d.work.bottom, "stays above taskbar at {scale}%");
            let (r6, _) = compute_input_bar_rect(&d, None, None, Some(800), 6, true);
            assert!(r6.height() > r1.height(), "expands cleanly up to 6 rows");
            let (r9, _) = compute_input_bar_rect(&d, None, None, Some(800), 9, true);
            assert_eq!(r9.height(), r6.height(), "clamps auto-expand at 6 lines before scrolling");
        }
        // Negative monitor & narrow screen margin
        let neg = mk_disp(-1280, 0, 1280, 800, 200, false);
        let (rn, _) = compute_input_bar_rect(&neg, None, None, Some(820), 2, false);
        assert!(rn.left >= neg.work.left + 32 && rn.right <= neg.work.right - 32);
    }

    #[test]
    fn reply_card_width_480_to_680_and_scrolls_above_55_percent_work_area() {
        let displays = vec![mk_disp(0, 0, 2240, 1400, 150, true)];
        let short_card = DockCardSpec {
            card_id: "c_short".into(),
            position: None,
            anchor_rect: RectPx { left: 200, top: 200, right: 420, bottom: 250 },
            title: "简短回答".into(),
            body: "这是一个简洁回答。".into(),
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
        };
        let (rs, scroll_s) = compute_reply_card_rect(&short_card, &displays, None);
        let lw_s = (rs.width() as f32 / 1.5).round() as i32;
        assert!((480..=680).contains(&lw_s), "short logical width={lw_s}");
        assert!(!scroll_s);

        let long_body = (1..=45)
            .map(|i| format!("- 第 {i} 条详细分析说明：支持长回复滚动、段落排版、列表与代码块，不再强制 140 字截断。"))
            .collect::<Vec<_>>()
            .join("\n");
        let long_card = DockCardSpec {
            card_id: "c_long".into(),
            body: long_body,
            expanded: true,
            ..short_card
        };
        let (rl, scroll_l) = compute_reply_card_rect(&long_card, &displays, None);
        let lw_l = (rl.width() as f32 / 1.5).round() as i32;
        assert_eq!(lw_l, 680);
        assert!(scroll_l, "long reply triggers scrolling past 55% work area");
        let max_55 = ((displays[0].work.height() as f32) * 0.55).round() as i32;
        assert!(rl.height() <= max_55 + 2);
        for scale in [100, 150, 200] {
            let ds = [mk_disp(-1920, -50, 1920, 1080, scale, true)];
            let large = TextStyle { size:36, bold:true, ..TextStyle::CARD };
            let (r, scrolls) = reply_card_rect(&long_card, &ds, None, large);
            assert!(scrolls && r.left >= ds[0].work.left && r.right <= ds[0].work.right);
            assert!(r.height() <= (ds[0].work.height() as f32 * 0.55).round() as i32);
            let small_bar = input_bar_rect(&ds[0], None, None, None, 1, false, TextStyle::BAR).0;
            let large_bar = input_bar_rect(&ds[0], None, None, None, 1, false, large).0;
            assert!(large_bar.height() > small_bar.height());
            assert!(large_bar.bottom <= ds[0].work.bottom);
        }
    }

    #[test]
    fn voice_move_uses_actual_size_scaled_steps_and_current_monitor_work_area() {
        let displays = [
            mk_disp(0, 0, 1920, 1080, 100, true),
            mk_disp(-1800, -200, 1800, 1600, 150, false),
        ];
        let start = RectPx { left: -1300, top: 120, right: -750, bottom: 348 };
        let work = displays[1].work;
        let moved = |dir, px| moved_card_rect(start, &displays, dir, px).unwrap();
        for (dir, dx, dy) in [("left", -60, 0), ("right", 60, 0), ("up", 0, -60), ("down", 0, 60)] {
            let r = moved(dir, 40);
            assert_eq!((r.left, r.top), (start.left + dx, start.top + dy));
            assert_eq!((r.width(), r.height()), (start.width(), start.height()));
        }
        assert_eq!(moved("left", 0).left, start.left - 120);
        assert_eq!(moved("right", i32::MAX).right, work.right);
        assert_eq!(moved("up", i32::MAX).top, work.top);
        assert_eq!(moved("down", 3000).bottom, work.bottom);
        for dir in ["top_left", "top_right", "bottom_left", "bottom_right"] {
            let r = moved(dir, 0);
            assert_eq!(if dir.ends_with("left") { r.left - work.left } else { work.right - r.right }, 21);
            assert_eq!(if dir.starts_with("top") { r.top - work.top } else { work.bottom - r.bottom }, 21);
        }
        assert_eq!(moved("center", 0).center(), work.center());
        assert_eq!(moved_card_rect(start, &displays, "other", 10), None);
        assert_eq!(moved_card_rect(start, &[], "left", 10), None);
    }

    #[test]
    fn voice_move_checks_current_card_and_keeps_note_positions_separate() {
        let dock = FloatingDockController::start(true, OwnWindows::default(), Arc::new(|_| {}));
        let mut card = DockCardSpec {
            card_id: "answer".into(), position: Some(OverlayPosition { x: 120, y: 200 }),
            anchor_rect: RectPx { left: 0, top: 0, right: 60, bottom: 40 },
            title: "回答".into(), body: "原始内容".into(), pinned: false, copyable: true,
            diff_before: None, diff_after: None, confirm_action_id: Some("check".into()), streaming: false,
            expanded: false, status_badge: None, action_btn_id: None, action_btn_label: None,
        };
        dock.set_reply_card(Some(card.clone()));
        assert!(dock.move_reply_card("answer", "left", 40).is_none());
        card.confirm_action_id = None;
        dock.set_reply_card(Some(card.clone()));
        assert!(dock.move_reply_card("stale", "right", 20).is_none());
        let moved = dock.move_reply_card("answer", "top_left", 0).unwrap();
        assert_eq!(dock.card_body("answer").as_deref(), Some("原始内容"));
        card.streaming = true;
        card.body.push_str("继续");
        assert_eq!(dock.set_reply_card(Some(card.clone())), Some(moved));

        let mut note = DockCardSpec {
            card_id: "note_one".into(), position: Some(OverlayPosition { x: 70, y: 80 }), ..card.clone()
        };
        let position = || dock.last_card.lock().unwrap().as_ref().unwrap().position;
        dock.set_reply_card(Some(note.clone()));
        assert_eq!(position(), note.position);
        let moved_note = dock.move_reply_card("note_one", "bottom_right", 0).unwrap();
        assert_eq!(dock.set_reply_card(Some(note.clone())), Some(moved_note));
        note.card_id = "note_two".into();
        dock.set_reply_card(Some(note.clone()));
        assert_eq!(position(), note.position);
        assert_eq!(dock.set_reply_card(Some(card)), Some(moved));
        dock.clear(false);
        assert!(dock.move_reply_card("answer", "center", 0).is_none());
        assert!(dock.card_body("answer").is_none());
    }

    #[test]
    fn queued_frames_respect_local_pin_expand_close_without_touching_new_cards() {
        let original = DockCardSpec {
            card_id: "reply_1".into(), anchor_rect: RectPx { left: 5, top: 7, right: 8, bottom: 9 },
            position: None, title: "回复".into(), body: "新的正文".into(), pinned: false,
            copyable: true, diff_before: None, diff_after: None, confirm_action_id: None,
            streaming: false, expanded: true, status_badge: Some("fast".into()),
            action_btn_id: Some("retry".into()), action_btn_label: Some("重答".into()),
        };
        let mut choices = CardChoices {
            pinned: Some(("reply_1".into(), true)),
            expanded: Some(("reply_1".into(), false)),
            ..Default::default()
        };
        let mut finished = Some(original.clone());
        choices.merge(&mut finished);
        assert_eq!(finished.as_ref().unwrap(), &DockCardSpec { pinned: true, expanded: false, ..original.clone() });
        choices.closed_stream = Some("reply_1".into());
        choices.merge(&mut finished);
        assert!(finished.is_none());
        let other = Some(DockCardSpec { card_id: "reply_2".into(), ..original.clone() });
        let mut copy = other.clone();
        choices.merge(&mut copy);
        assert_eq!(copy, other);
        let confirmation = Some(DockCardSpec { confirm_action_id: Some("cfm".into()), ..original });
        let mut pending = confirmation.clone();
        choices.merge(&mut pending);
        assert_eq!(pending, confirmation);
    }

    #[test]
    fn input_visibility_event_contains_no_draft_or_window_information() {
        let ev = HostEvent::BarVisibility { visible: false };
        assert_eq!(serde_json::to_value(ev).unwrap(),
                   serde_json::json!({"event":"bar_visibility","visible":false}));
    }

    #[test]
    fn dragged_card_stays_on_selected_monitor_during_stream_and_followup() {
        let displays = [
            mk_disp(0, 0, 1920, 1080, 100, true),
            mk_disp(-1800, -200, 1800, 1600, 150, false),
        ];
        let drag = CardDrag {
            cursor: (140, 120),
            start: RectPx { left: 100, top: 100, right: 580, bottom: 300 },
            scale: 1.0,
            displays: displays.to_vec(),
            previous: None,
            moved: true,
        };
        let pos = drag.position(-1440, 80, &displays[1]);
        assert_eq!((pos.x, pos.y), (-1500, 50));
        let mut spec = DockCardSpec {
            card_id: "stream".into(), anchor_rect: drag.start, position: Some(pos),
            title: "回复".into(), body: "第一句".into(), pinned: false, copyable: true,
            diff_before: None, diff_after: None, confirm_action_id: None, streaming: true,
            expanded: false, status_badge: None, action_btn_id: None, action_btn_label: None,
        };
        let (r, _) = compute_reply_card_rect(&spec, &displays, None);
        assert_eq!((r.left, r.top, r.width()), (-1500, 50, 720));
        spec.body = "A long paragraph.\n".repeat(70);
        spec.streaming = false;
        spec.card_id = "followup".into();
        let (expanded, scroll) = compute_reply_card_rect(&spec, &displays, None);
        assert_eq!((expanded.left, expanded.top), (r.left, r.top));
        assert!(scroll && expanded.right <= 0);
        // A disconnected external monitor must never strand the title bar.
        let (recovered, _) = compute_reply_card_rect(&spec, &displays[..1], None);
        assert!(recovered.left >= 0 && recovered.bottom <= displays[0].work.bottom);
        let event = HostEvent::CardPosition { x: pos.x, y: pos.y };
        assert_eq!(serde_json::to_value(event).unwrap(),
                   serde_json::json!({"event":"card_position","x":-1500,"y":50}));
    }

    #[test]
    fn dragged_card_stays_inside_work_area_even_for_extreme_saved_positions() {
        let work = RectPx { left: -750, top: -200, right: -50, bottom: 500 };
        let pos = OverlayPosition { x: i32::MAX, y: i32::MAX };
        let r = clamp_card(pos, 450, 250, work);
        assert_eq!((r.right, r.bottom), (work.right, work.bottom));
        assert_eq!(clamp_card(pos, 1920, 1080, work), work);
        let pos = OverlayPosition { x: i32::MIN, y: i32::MIN };
        let r = clamp_card(pos, 450, 250, work);
        assert_eq!((r.left, r.top), (work.left, work.top));
    }

    #[test]
    fn reading_card_avoids_text_and_bar_above_below_and_at_screen_edges() {
        for scale in [100, 125, 150, 200] {
            let k = |v: i32| v * scale as i32 / 100;
            let displays = [
                mk_disp(0, 0, 1920, 1080, 100, true),
                mk_disp(-k(900), -k(100), k(900) as u32, k(760) as u32, scale, false),
            ];
            let work = displays[1].work;
            let (bar, _) = compute_input_bar_rect(&displays[1], None, None, None, 1, false);
            for y in [-100, 185, 460] {
                let target = RectPx { left: -k(875), top: k(y), right: -k(25), bottom: k(y + 36) };
                let spec = DockCardSpec {
                    card_id: "paper".into(), anchor_rect: target, title: "阅读".into(),
                    position: None,
                    body: "A long paragraph.\n".repeat(40), pinned: false, copyable: true,
                    diff_before: None, diff_after: None, confirm_action_id: None, streaming: false,
                    expanded: true, status_badge: None, action_btn_id: None, action_btn_label: None,
                };
                let (r, scroll) = compute_reply_card_rect(&spec, &displays, Some(bar));
                assert!(scroll && r.bottom <= bar.top && r.top >= work.top, "{r:?}");
                assert!(r.left >= work.left && r.right <= work.right);
                assert!(r.bottom <= target.top - k(14) || r.top >= target.bottom + k(14),
                    "ink must remain visible at {scale}%: {r:?}, {target:?}");
            }
        }
    }

    #[test]
    fn message_only_richedit_restyles_unicode_without_losing_content_or_selection() {
        // A message-only HWND has no desktop surface, z-order or activation.
        // Exercise the real RICHEDIT50W implementation, using only synthetic text.
        struct HiddenEdit(HWND);
        impl Drop for HiddenEdit {
            fn drop(&mut self) { unsafe { let _ = DestroyWindow(self.0); } }
        }
        unsafe {
            let _library = LoadLibraryW(w!("Msftedit.dll")).expect("Windows RichEdit");
            let hidden = HiddenEdit(CreateWindowExW(
                WINDOW_EX_STYLE(0), w!("RICHEDIT50W"), None,
                WS_CHILD | WS_VSCROLL | WINDOW_STYLE(ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY),
                0, 0, 440, 140, Some(HWND_MESSAGE), None,
                Some(GetModuleHandleW(None).unwrap().into()), None,
            ).expect("message-only RichEdit"));
            let edit = hidden.0;
            assert!(!IsWindowVisible(edit).as_bool());
            let mut card = DockCardSpec {
                card_id:"hidden".into(), position:None,
                anchor_rect:RectPx { left:0, top:0, right:1, bottom:1 },
                title:"回答".into(), body:"# 标题\n• 答案一\n• 答案二📝\n普通段落".into(),
                pinned:false, copyable:true, diff_before:None, diff_after:None,
                confirm_action_id:None, streaming:true, expanded:false, status_badge:None,
                action_btn_id:None, action_btn_label:None,
            };
            let (id, body) = render_rich_card_body(edit, true, "", "", &card, false, TextStyle::CARD, false);
            let expected = "标题\n• 答案一\n• 答案二📝\n普通段落";
            assert_eq!(read_edit_text(edit), expected);
            let dark = TextStyle { size:24, bold:true, color:0, background:0x00fc_f8f5 };
            SendMessageW(edit, EM_SETSEL, Some(WPARAM(4)), Some(LPARAM(6)));
            SendMessageW(edit, EM_SETBKGNDCOLOR, Some(WPARAM(0)), Some(LPARAM(dark.background as isize)));
            let (_, body) = render_rich_card_body(edit, true, &id, &body, &card, true, dark, true);
            assert_eq!(read_edit_text(edit), expected);
            let sel = SendMessageW(edit, EM_GETSEL, None, None).0;
            assert_eq!((sel & 0xffff, (sel >> 16) & 0xffff), (4, 6));
            let read_selection = || {
                let mut cf = CharFormat2W::default();
                const EM_GETCHARFORMAT: u32 = 0x043A;
                SendMessageW(edit, EM_GETCHARFORMAT, Some(WPARAM(SCF_SELECTION)),
                    Some(LPARAM(&mut cf as *mut _ as isize)));
                (cf.cr_text_color, cf.cr_back_color, cf.y_height, cf.dw_effects & CFE_BOLD)
            };
            assert_eq!(read_selection(), (0, dark.background, 24 * 15, CFE_BOLD));
            card.body.push_str("追加内容");
            let (_, body) = render_rich_card_body(edit, true, &id, &body, &card, true, dark, false);
            assert_eq!(read_edit_text(edit), format!("{expected}追加内容"));
            card.streaming = false;
            card.body.push_str("\n```text\nhello\n```");
            render_rich_card_body(edit, true, &id, &body, &card, true, TextStyle::CARD, true);
            assert_eq!(read_edit_text(edit), format!("{expected}追加内容\nhello"));
            assert_eq!(read_selection(), (FG_MAIN, BG_CARD, 16 * 15, 0));
            // A scrollable answer follows incoming text only while the user
            // remains at the bottom. No system mouse or input is involved.
            card.body = "很长的分段正文。\n".repeat(100);
            card.body.push_str("结尾");
            card.streaming = true;
            let (_, body) = render_rich_card_body(edit, true, "", "", &card, false, TextStyle::CARD, false);
            let top_line = || SendMessageW(edit, EM_GETFIRSTVISIBLELINE, None, None).0;
            assert!(top_line() > 80, "first visible line after auto-scroll: {}", top_line());
            SendMessageW(edit, EM_LINESCROLL, None, Some(LPARAM(-40)));
            let before = top_line();
            assert!((40..70).contains(&before), "first visible line after scroll-up: {before}");
            card.body.push_str("追加的段落");
            render_rich_card_body(edit, true, &id, &body, &card, true, TextStyle::CARD, false);
            assert!((top_line() - before).abs() <= 1, "append jumped from {before} to {}", top_line());
            assert_eq!(read_edit_text(edit), card.body);
            assert!(!IsWindowVisible(edit).as_bool());
        }
    }

    #[test]
    fn chinese_bullets_preserve_unicode_text_across_reformatting() {
        let parsed = parse_reply_segments("• 第一项：调字号\n  •   第二项📝\n- 颜色\n* 第四项\n1. 顺序\n•无空格");
        assert_eq!(parsed.len(), 6);
        for (i, expected) in ["• 第一项：调字号","• 第二项📝","• 颜色","• 第四项","1. 顺序"].iter().enumerate() {
            assert_eq!(parsed[i].kind, TextSegmentKind::ListItem);
            assert_eq!(&parsed[i].text, expected);
            assert_eq!(parse_reply_segments(&parsed[i].text)[0].text, *expected);
        }
        assert_eq!(parsed[5].kind, TextSegmentKind::Paragraph);
        assert_eq!(parsed[5].text, "•无空格");
    }

    #[test]
    fn markdown_segments_parse_headings_lists_and_codeblocks() {
        let md = "# 总结\n第一段说明。\n\n- 要点一\n- 要点二\n\n```python\nprint('hi')\n```";
        let segs = parse_reply_segments(md);
        assert_eq!(segs.len(), 5);
        assert_eq!(segs[0].kind, TextSegmentKind::Heading);
        assert_eq!(segs[1].kind, TextSegmentKind::Paragraph);
        assert_eq!(segs[2].kind, TextSegmentKind::ListItem);
        assert_eq!(segs[4].kind, TextSegmentKind::CodeBlock);
        assert_eq!(segs[4].text, "print('hi')");
    }

    #[test]
    fn streaming_scroll_guard_respects_user_scroll_up() {
        assert!(is_scroll_near_bottom(900, 120, 1000, 28));
        assert!(!is_scroll_near_bottom(200, 120, 1000, 28));
    }
}
