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
use crate::input_hook::OwnWindows;
use crate::overlay_ui::copy_to_clipboard;
use crate::protocol::{now_unix_ms, HostEvent};
use std::cell::{Cell, RefCell};
use std::ffi::c_void;
use std::mem::size_of;
use std::sync::mpsc::{channel, Sender};
use std::sync::Arc;
use windows::core::{s, w, PCWSTR};
use windows::Win32::Foundation::*;
use windows::Win32::Graphics::Gdi::*;
use windows::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress, LoadLibraryW};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetKeyState, ReleaseCapture, SendInput, SetCapture, SetFocus, INPUT, INPUT_MOUSE, VK_CONTROL,
    VK_ESCAPE, VK_PROCESSKEY, VK_RETURN, VK_SHIFT,
};
use windows::Win32::UI::WindowsAndMessaging::*;

// Standard Win32 EDIT / RichEdit / IME constants (avoids extra Cargo feature flags for offline builds)
const ES_MULTILINE: u32 = 0x0004;
const ES_AUTOVSCROLL: u32 = 0x0040;
const ES_READONLY: u32 = 0x0800;
const ES_WANTRETURN: u32 = 0x1000;
const EN_CHANGE: u32 = 0x0300;
const EM_SETSEL: u32 = 0x00B1;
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

// Theme palette (dark semi-transparent surface, crisp light body text, restrained cyan-blue accents)
const BG_BAR: u32 = 0x0022_1710; // COLORREF BGR for #101722
const BG_FIELD: u32 = 0x002C_1E16; // #161E2C
const BG_CARD: u32 = 0x0021_1610; // #101621
const BG_HEADER: u32 = 0x002B_1D15; // #151D2B
const BG_BTN: u32 = 0x003F_2F22; // #222F3F
const BG_BTN_ACTIVE: u32 = 0x008A_5F0E; // #0E5F8A cyan-blue
const BG_BTN_CYAN: u32 = 0x00C8_8A0B; // #0B8AC8 bright cyan-blue
const BG_BTN_DANGER: u32 = 0x0048_25B9; // #B92548 red-rose
const BG_BTN_CONFIRM: u32 = 0x006E_760F; // #0F766E teal-emerald
const BG_CODE: u32 = 0x0038_281D; // #1D2838
const BORDER_SUBTLE: u32 = 0x0058_4433; // #334458
const BORDER_CYAN: u32 = 0x00EC_B822; // #22B8EC
const FG_MAIN: u32 = 0x00FC_F5EF; // #EFF5FC crisp light body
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
            placeholder: "输入指令或提问（Enter 发送 · Shift+Enter 换行 · F8 说话）".into(),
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

/// Computes DPI-scaled bottom-centered floating input bar bounds (640..=820 logical px, 1..=6 rows).
pub fn compute_input_bar_rect(
    disp: &Display,
    saved_x: Option<i32>,
    saved_y: Option<i32>,
    saved_logical_w: Option<i32>,
    rows: u32,
    has_status_strip: bool,
) -> (RectPx, i32) {
    let k = disp.scale_factor();
    let margin = (16.0 * k).round() as i32;
    let work = disp.work;
    let max_avail_w = (work.width() - margin * 2).max((260.0 * k).round() as i32);
    let desired_logical_w = saved_logical_w.unwrap_or(720).clamp(640, 820);
    let phys_w = ((desired_logical_w as f32) * k).round() as i32;
    let w = phys_w.min(max_avail_w);

    let clamped_rows = rows.clamp(1, 6) as f32;
    let line_h = 26.0 * k;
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
    let (ax, ay) = card.anchor_rect.center();
    let idx = display_for_point(displays, ax, ay);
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
    let max_w = (work.width() - margin * 2).max((280.0 * k).round() as i32);
    let cw = ((target_logical_w as f32) * k).round().min(max_w as f32) as i32;
    let logical_w = (cw as f32) / k;

    let mut full_body = card.body.clone();
    if let (Some(b), Some(a)) = (&card.diff_before, &card.diff_after) {
        full_body.push_str(&format!("\n原内容：{b}\n待替换：{a}"));
    }
    let est_lines = estimate_wrapped_lines(&full_body, (logical_w - 36.0).max(200.0), 15.5);
    let header_h = 44.0;
    let footer_h = if card.confirm_action_id.is_some() || card.action_btn_id.is_some() {
        46.0
    } else {
        14.0
    };
    let content_h = (est_lines as f32) * 23.5 + 22.0;
    let raw_h = ((header_h + content_h + footer_h) * k).round() as i32;
    let min_h = (128.0 * k).round() as i32;
    let max_h = ((work.height() as f32) * 0.55).round() as i32;
    let max_h = max_h.max(min_h);
    let needs_scroll = raw_h > max_h;
    let ch = raw_h.clamp(min_h, max_h);

    let gap = (14.0 * k).round() as i32;
    // Candidate positions: prefer right of target, then left of target, then above input bar, then top-right free area.
    let mut candidates: Vec<(i32, i32)> = Vec::new();
    if card.anchor_rect.right + gap + cw <= work.right - margin {
        candidates.push((card.anchor_rect.right + gap, card.anchor_rect.top));
    }
    if card.anchor_rect.left - gap - cw >= work.left + margin {
        candidates.push((card.anchor_rect.left - gap - cw, card.anchor_rect.top));
    }
    if let Some(br) = bar_rect {
        let bx = br.left + (br.width() - cw) / 2;
        let by = br.top - ch - gap;
        candidates.push((bx, by));
    }
    candidates.push((work.right - cw - margin, work.top + (68.0 * k).round() as i32));

    let overlap_area = |a: RectPx, b: RectPx| -> i64 {
        let ox = (a.right.min(b.right) - a.left.max(b.left)).max(0) as i64;
        let oy = (a.bottom.min(b.bottom) - a.top.max(b.top)).max(0) as i64;
        ox * oy
    };

    let mut best_rect = RectPx {
        left: work.left + margin,
        top: work.top + margin,
        right: work.left + margin + cw,
        bottom: work.top + margin + ch,
    };
    let mut best_penalty = i64::MAX;
    for (cx, cy) in candidates {
        let clamped_x = cx.clamp(work.left + margin, (work.right - cw - margin).max(work.left + margin));
        let clamped_y = cy.clamp(work.top + margin, (work.bottom - ch - margin).max(work.top + margin));
        let r = RectPx {
            left: clamped_x,
            top: clamped_y,
            right: clamped_x + cw,
            bottom: clamped_y + ch,
        };
        let mut pen = overlap_area(r, card.anchor_rect) * 3;
        if let Some(br) = bar_rect {
            pen += overlap_area(r, br) * 5;
        }
        if pen < best_penalty {
            best_penalty = pen;
            best_rect = r;
        }
    }

    (best_rect, needs_scroll)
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
        let is_bullet = trimmed.starts_with("- ") || trimmed.starts_with("* ") || trimmed.starts_with("• ");
        let is_numbered = trimmed
            .split_once(". ")
            .map(|(n, _)| !n.is_empty() && n.len() <= 3 && n.chars().all(|c| c.is_ascii_digit()))
            .unwrap_or(false);
        if is_bullet || is_numbered {
            flush_para(&mut para_buf, &mut out);
            let clean = if is_bullet {
                format!("• {}", trimmed[2..].trim())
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

enum DockCmd {
    SetInputBar(InputBarSpec),
    SetReplyCard(Option<DockCardSpec>),
    Clear { keep_pinned: bool },
    Quit,
}

pub struct FloatingDockController {
    sim_mode: bool,
    tx: Option<Sender<DockCmd>>,
    thread_id: u32,
    handle: Option<std::thread::JoinHandle<()>>,
    last_bar_rect: Arc<std::sync::Mutex<Option<RectPx>>>,
    last_card: Arc<std::sync::Mutex<Option<DockCardSpec>>>,
}

impl FloatingDockController {
    pub fn start(
        sim_mode: bool,
        own_windows: OwnWindows,
        event_sink: Arc<dyn Fn(HostEvent) + Send + Sync>,
    ) -> Self {
        let last_bar_rect = Arc::new(std::sync::Mutex::new(None));
        let last_card = Arc::new(std::sync::Mutex::new(None));
        if sim_mode {
            return Self {
                sim_mode: true,
                tx: None,
                thread_id: 0,
                handle: None,
                last_bar_rect,
                last_card,
            };
        }
        let (tx, rx) = channel::<DockCmd>();
        let (tid_tx, tid_rx) = channel::<u32>();
        let bar_rect_clone = last_bar_rect.clone();
        let card_clone = last_card.clone();

        let handle = std::thread::spawn(move || {
            run_dock_thread(rx, tid_tx, own_windows, event_sink, bar_rect_clone, card_clone);
        });
        let thread_id = tid_rx.recv().unwrap_or(0);
        Self {
            sim_mode: false,
            tx: Some(tx),
            thread_id,
            handle: Some(handle),
            last_bar_rect,
            last_card,
        }
    }

    pub fn update_input_bar(&self, spec: InputBarSpec) -> RectPx {
        let displays = list_displays();
        let disp = displays
            .get(spec.display_index)
            .or_else(|| displays.first())
            .copied()
            .unwrap();
        let (rect, _) = compute_input_bar_rect(
            &disp,
            spec.saved_x,
            spec.saved_y,
            spec.saved_width,
            1,
            !spec.status_text.is_empty() || spec.action_btn_id.is_some(),
        );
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

    pub fn set_reply_card(&self, spec: Option<DockCardSpec>) -> Option<RectPx> {
        let displays = list_displays();
        let bar_rect = *self.last_bar_rect.lock().unwrap();
        let rect = spec.as_ref().map(|c| compute_reply_card_rect(c, &displays, bar_rect).0);
        *self.last_card.lock().unwrap() = spec.clone();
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
    card_copied_until: Option<std::time::Instant>,
    dragging_card: bool,
    card_drag_start_cursor: (i32, i32),
    card_drag_start_rect: RectPx,
}

thread_local! {
    static DOCK_STATE: RefCell<Option<DockUiState>> = const { RefCell::new(None) };
    static BAR_EDIT_ORIG_PROC: Cell<WNDPROC> = const { Cell::new(None) };
    static IME_COMPOSING: Cell<bool> = const { Cell::new(false) };
    static BAR_FIELD_BRUSH: Cell<isize> = const { Cell::new(0) };
    static CARD_BG_BRUSH: Cell<isize> = const { Cell::new(0) };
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
) -> (String, String) {
    let mut full_body = card.body.clone();
    if let (Some(b), Some(a)) = (&card.diff_before, &card.diff_after) {
        full_body.push_str(&format!("\n\n原内容：{b}\n待替换：{a}"));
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
    if card_is_richedit && preserve_scroll && !was_near_bottom {
        SendMessageW(
            card_rich,
            EM_GETSCROLLPOS,
            Some(WPARAM(0)),
            Some(LPARAM(&mut saved_scroll_pt as *mut POINT as isize)),
        );
    }

    let same_streaming_prefix = card_is_richedit
        && prev_rendered_id == card.card_id
        && !prev_rendered_body.is_empty()
        && full_body.starts_with(prev_rendered_body)
        && card.streaming
        && !full_body.contains("```");

    if same_streaming_prefix {
        let delta = &full_body[prev_rendered_body.len()..];
        if !delta.is_empty() {
            rich_append_styled(card_rich, delta, 11.5, FG_MAIN, false, "Microsoft YaHei UI", None, 0, 100);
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
                        12.5,
                        FG_TITLE,
                        true,
                        "Microsoft YaHei UI",
                        None,
                        0,
                        120,
                    );
                }
                TextSegmentKind::ListItem => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        11.5,
                        FG_MAIN,
                        false,
                        "Microsoft YaHei UI",
                        None,
                        180,
                        70,
                    );
                }
                TextSegmentKind::CodeBlock => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        10.5,
                        FG_CODE,
                        false,
                        "Consolas",
                        Some(BG_CODE),
                        140,
                        130,
                    );
                }
                TextSegmentKind::Paragraph => {
                    rich_append_styled(
                        card_rich,
                        &format!("{}{nl}", seg.text),
                        11.5,
                        FG_MAIN,
                        false,
                        "Microsoft YaHei UI",
                        None,
                        0,
                        110,
                    );
                }
            }
        }
    } else {
        set_window_text(card_rich, &full_body.replace('\n', "\r\n"));
    }

    if card_is_richedit {
        if preserve_scroll && !was_near_bottom {
            SendMessageW(
                card_rich,
                EM_SETSCROLLPOS,
                Some(WPARAM(0)),
                Some(LPARAM(&saved_scroll_pt as *const POINT as isize)),
            );
        } else if card.streaming {
            // Scroll smoothly to end only when user is already at bottom
            let end_pos = GetWindowTextLengthW(card_rich) as isize;
            SendMessageW(card_rich, EM_SETSEL, Some(WPARAM(end_pos as usize)), Some(LPARAM(end_pos)));
            SendMessageW(card_rich, EM_LINESCROLL, Some(WPARAM(0)), Some(LPARAM(1000)));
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
        let disp = displays
            .get(st.bar_spec.display_index)
            .or_else(|| displays.first())
            .copied()?;
        let k = disp.scale_factor();
        let has_status = !st.bar_spec.status_text.is_empty() || st.bar_spec.action_btn_id.is_some();
        let saved_w = if st.bar_logical_w >= 640 {
            Some(st.bar_logical_w)
        } else {
            st.bar_spec.saved_width
        };
        let (rect, logical_w) = compute_input_bar_rect(
            &disp,
            st.bar_saved_x.or(st.bar_spec.saved_x),
            st.bar_saved_y.or(st.bar_spec.saved_y),
            saved_w,
            st.bar_rows,
            has_status,
        );
        st.bar_rect = rect;
        st.bar_logical_w = logical_w;
        let mut new_font = None;
        let mut old_fonts = None;
        if (st.bar_scale - k).abs() > 0.05 {
            st.bar_scale = k;
            let nf = make_font(18.0 * k, false, w!("Microsoft YaHei UI"));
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
        let send_w = (66.0 * k).round() as i32;
        let mic_w = (46.0 * k).round() as i32;
        let resize_pad = (10.0 * k).round() as i32;

        let edit_top = status_h + (10.0 * k).round() as i32;
        let edit_h = (h - edit_top - (10.0 * k).round() as i32).max((28.0 * k).round() as i32);
        let right_controls_w = mic_w + gap + send_w + gap + close_w + resize_pad;
        let edit_left = pad_x + grip_w;
        let edit_w = (w - edit_left - right_controls_w - gap).max((180.0 * k).round() as i32);

        st.bar_buttons.clear();
        let btn_y = status_h + ((h - status_h - btn_h) / 2).max((8.0 * k).round() as i32);
        let mic_x = edit_left + edit_w + gap;
        let send_x = mic_x + mic_w + gap;
        let close_x = send_x + send_w + gap;
        st.bar_buttons.push(BtnRect {
            id: "mic".into(),
            label: "F8".into(),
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
        let Some(card) = st.card_spec.clone() else {
            st.card_visible = false;
            return Some(CardLayoutPlan {
                card_hwnd: st.card_hwnd,
                card_rich: st.card_rich,
                card_is_richedit: st.card_is_richedit,
                card: None,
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
        let (rect, _needs_scroll) = compute_reply_card_rect(&card, &displays, bar_r);
        let disp = &displays[display_for_point(&displays, rect.center().0, rect.center().1)];
        let k = disp.scale_factor();
        st.card_rect = rect;

        let mut new_body_font = None;
        let mut old_fonts = None;
        if (st.card_scale - k).abs() > 0.05 {
            st.card_scale = k;
            old_fonts = Some((st.card_title_font, st.card_ui_font, st.card_body_font));
            st.card_title_font = make_font(14.0 * k, true, w!("Microsoft YaHei UI"));
            st.card_ui_font = make_font(12.0 * k, false, w!("Microsoft YaHei UI"));
            st.card_body_font = make_font(15.5 * k, false, w!("Microsoft YaHei UI"));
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
    );
    DOCK_STATE.with(|cell| {
        if let Ok(mut guard) = cell.try_borrow_mut() {
            if let Some(st) = guard.as_mut() {
                st.card_rendered_id = rendered_id;
                st.card_rendered_body = rendered_body;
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
                Some((st.bar_hwnd, st.prev_target_hwnd))
            });
            if let Some((bar_hwnd, prev)) = hide_info {
                let _ = ShowWindow(bar_hwnd, SW_HIDE);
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
                SetTextColor(dc, COLORREF(FG_MUTED));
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

unsafe extern "system" fn bar_wnd_proc(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match m {
        WM_ERASEBKGND => return LRESULT(1),
        WM_CTLCOLOREDIT => {
            let dc = HDC(w.0 as *mut c_void);
            SetTextColor(dc, COLORREF(FG_MAIN));
            SetBkColor(dc, COLORREF(BG_FIELD));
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
                if act == "send" {
                    submit_bar_command_tls();
                } else if act == "close" {
                    let bh = DOCK_STATE.with(|cell| {
                        let Ok(mut g) = cell.try_borrow_mut() else {
                            return None;
                        };
                        let st = g.as_mut()?;
                        st.bar_visible = false;
                        *st.shared_bar_rect.lock().unwrap() = None;
                        Some(st.bar_hwnd)
                    });
                    if let Some(bar_hwnd) = bh {
                        let _ = ShowWindow(bar_hwnd, SW_HIDE);
                    }
                } else {
                    let sink = DOCK_STATE.with(|cell| {
                        cell.try_borrow().ok().and_then(|g| g.as_ref().map(|s| s.event_sink.clone()))
                    });
                    if let Some(event_sink) = sink {
                        if act == "mic" {
                            (event_sink)(HostEvent::BallAction {
                                action: "toggle_mic".into(),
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
                        let f_bg = CreateSolidBrush(COLORREF(BG_FIELD));
                        let op = SelectObject(hdc, f_pen.into());
                        let ob = SelectObject(hdc, f_bg.into());
                        let _ = RoundRect(hdc, pt_tl.x - pad_f, pt_tl.y - pad_f, pt_br.x + pad_f, pt_br.y + pad_f, (10.0 * k) as i32, (10.0 * k) as i32);
                        SelectObject(hdc, op);
                        SelectObject(hdc, ob);
                        let _ = DeleteObject(f_pen.into());
                        let _ = DeleteObject(f_bg.into());

                        // Render buttons
                        for btn in &st.bar_buttons {
                            paint_button(hdc, btn, st.bar_ui_font, (10.0 * k) as i32);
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

unsafe extern "system" fn card_wnd_proc(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match m {
        WM_ERASEBKGND => return LRESULT(1),
        WM_CTLCOLORSTATIC | WM_CTLCOLOREDIT => {
            let dc = HDC(w.0 as *mut c_void);
            SetTextColor(dc, COLORREF(FG_MAIN));
            SetBkColor(dc, COLORREF(BG_CARD));
            return LRESULT(CARD_BG_BRUSH.get());
        }
        WM_LBUTTONDOWN => {
            let x = (l.0 & 0xFFFF) as i16 as i32;
            let y = ((l.0 >> 16) & 0xFFFF) as i16 as i32;
            let mut hit_id: Option<String> = None;
            let mut start_cap = false;
            DOCK_STATE.with(|cell| {
                if let Ok(mut g) = cell.try_borrow_mut() {
                    if let Some(st) = g.as_mut() {
                        if let Some(b) = st.card_buttons.iter().find(|b| b.rect.contains(x, y)) {
                            hit_id = Some(b.id.clone());
                            return;
                        }
                        if y <= (42.0 * st.card_scale) as i32 {
                            let mut pt = POINT::default();
                            let _ = GetCursorPos(&mut pt);
                            st.dragging_card = true;
                            st.card_drag_start_cursor = (pt.x, pt.y);
                            st.card_drag_start_rect = st.card_rect;
                            start_cap = true;
                        }
                    }
                }
            });
            if start_cap {
                let _ = SetCapture(h);
            }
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
            let move_to = DOCK_STATE.with(|cell| {
                let Ok(mut g) = cell.try_borrow_mut() else {
                    return None;
                };
                let st = g.as_mut()?;
                if !st.dragging_card {
                    return None;
                }
                let mut pt = POINT::default();
                let _ = GetCursorPos(&mut pt);
                let nx = st.card_drag_start_rect.left + (pt.x - st.card_drag_start_cursor.0);
                let ny = st.card_drag_start_rect.top + (pt.y - st.card_drag_start_cursor.1);
                let w = st.card_drag_start_rect.width();
                let h = st.card_drag_start_rect.height();
                st.card_rect = RectPx { left: nx, top: ny, right: nx + w, bottom: ny + h };
                Some((st.card_hwnd, nx, ny, w, h))
            });
            if let Some((ch, nx, ny, w, h)) = move_to {
                let _ = SetWindowPos(ch, Some(HWND_TOPMOST), nx, ny, w, h, SWP_NOACTIVATE);
            }
            return LRESULT(0);
        }
        WM_LBUTTONUP => {
            let stop_cap = DOCK_STATE.with(|cell| {
                if let Ok(mut g) = cell.try_borrow_mut() {
                    if let Some(st) = g.as_mut() {
                        if st.dragging_card {
                            st.dragging_card = false;
                            return true;
                        }
                    }
                }
                false
            });
            if stop_cap {
                let _ = ReleaseCapture();
            }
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
                        let bg = CreateSolidBrush(COLORREF(BG_CARD));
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
        let card_body_font = make_font(15.5 * k, false, w!("Microsoft YaHei UI"));
        if has_richedit {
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
                card_copied_until: None,
                dragging_card: false,
                card_drag_start_cursor: (0, 0),
                card_drag_start_rect: RectPx { left: 0, top: 0, right: 0, bottom: 0 },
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
                    }
                    DockCmd::SetReplyCard(spec) => {
                        let preserve = DOCK_STATE.with(|cell| {
                            let Ok(mut g) = cell.try_borrow_mut() else {
                                return false;
                            };
                            let Some(st) = g.as_mut() else {
                                return false;
                            };
                            let p = match (&st.card_spec, &spec) {
                                (Some(old), Some(new)) => old.card_id == new.card_id,
                                _ => false,
                            };
                            st.card_spec = spec;
                            p
                        });
                        layout_reply_card_tls(preserve);
                    }
                    DockCmd::Clear { keep_pinned } => {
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
