//! Separate paths for an authorized foreground client and a one-shot, single-monitor read.
use crate::displays::{list as list_displays, Display, RectPx};
use crate::uia_observe::{capture_authorized_region, observe_window, is_sensitive_label,
    window_class_name, window_title_text, window_process_info};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};
use std::hash::{BuildHasher, Hasher, RandomState};
use base64::Engine as _;
use serde_json::{json, Value};
use windows::core::BOOL;
use windows::Win32::Foundation::{HWND, POINT, RECT};
use windows::Win32::Graphics::Gdi::{
    ClientToScreen, GetWindowRgnBox, NULLREGION, HDC, HBITMAP, HGDIOBJ, BITMAPINFO, BITMAPINFOHEADER,
    CreateCompatibleDC, CreateDIBSection, SelectObject, DeleteDC, DeleteObject, GdiFlush,
    DIB_RGB_COLORS, BI_RGB, StretchBlt, SetStretchBltMode, SetBrushOrgEx, HALFTONE, SRCCOPY,
};
use windows::Win32::UI::Input::KeyboardAndMouse::IsWindowEnabled;
use windows::Win32::UI::WindowsAndMessaging::{
    GetClientRect, GetForegroundWindow, GetWindow, GetWindowRect, GetWindowThreadProcessId,
    GetTopWindow, GetWindowDisplayAffinity, GetLayeredWindowAttributes, GetWindowLongW,
    IsIconic, IsWindowVisible, IsZoomed, GW_HWNDPREV, GW_HWNDNEXT, GWL_EXSTYLE, LWA_ALPHA,
    WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_NOREDIRECTIONBITMAP,
    GetAncestor, GA_ROOT, IsHungAppWindow, PW_RENDERFULLCONTENT, WindowFromPoint,
    GWL_STYLE, GW_OWNER, WS_CHILD, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, IsWindow,
};

#[link(name = "user32")]
extern "system" {
    fn PrintWindow(hwnd: HWND, dc: HDC, flags: u32) -> BOOL;
}

// DWM's exact frame excludes invisible resize borders. A failed cloak query
// never counts as evidence that a potentially sensitive window is hidden.
#[link(name = "dwmapi")]
extern "system" {
    fn DwmGetWindowAttribute(h: HWND, attr: u32, value: *mut core::ffi::c_void, size: u32) -> i32;
}

fn cloaked(h: HWND) -> bool {
    let mut flags = 0u32;
    unsafe {
        DwmGetWindowAttribute(h, 14 /* DWMWA_CLOAKED */, (&mut flags as *mut u32).cast(), 4) >= 0 && flags != 0
    }
}

pub fn monitor_for(window: RectPx, displays: &[Display]) -> Option<Display> {
    displays.iter().copied().filter(|d| d.overlap(window) > 0)
        .max_by_key(|d| (d.overlap(window), d.primary))
}

pub fn forbidden_app(name: &str) -> bool {
    matches!(name, "" | "powershell.exe" | "pwsh.exe" | "cmd.exe" | "windowsterminal.exe"
        | "wt.exe" | "conhost.exe" | "consent.exe" | "taskmgr.exe" | "regedit.exe" | "mmc.exe"
        | "logonui.exe" | "credentialuibroker.exe" | "lockapp.exe")
        || ["powershell", "keepass", "1password", "bitwarden"].iter().any(|s| name.contains(s))
}

fn clipped(a: RectPx, b: RectPx) -> Option<RectPx> {
    let r = RectPx { left: a.left.max(b.left), top: a.top.max(b.top),
        right: a.right.min(b.right), bottom: a.bottom.min(b.bottom) };
    (r.left < r.right && r.top < r.bottom).then_some(r)
}

// Maintain the uncovered parts of the monitor in top-to-bottom Z order.
// Subtract only a known opaque interior, never a translucent overlay or shadow.
fn subtract(open: &mut Vec<RectPx>, cover: RectPx) {
    let mut next = Vec::new();
    for r in open.drain(..) {
        if let Some(hit) = clipped(r, cover) {
            for strip in [
                RectPx { bottom: hit.top, ..r }, RectPx { top: hit.bottom, ..r },
                RectPx { left: r.left, right: hit.left, ..hit },
                RectPx { right: r.right, left: hit.right, ..hit },
            ] {
                if strip.left < strip.right && strip.top < strip.bottom {
                    next.push(strip);
                }
            }
        } else {
            next.push(r);
        }
    }
    *open = next;
}

unsafe fn window_frame(h: HWND) -> Result<RectPx, &'static str> {
    let mut r = RECT::default();
    if DwmGetWindowAttribute(h, 9 /* DWMWA_EXTENDED_FRAME_BOUNDS */,
        (&mut r as *mut RECT).cast(), std::mem::size_of::<RECT>() as u32) < 0
    {
        GetWindowRect(h, &mut r).map_err(|_| "reading_not_visible")?;
    }
    Ok(RectPx { left: r.left, top: r.top, right: r.right, bottom: r.bottom })
}

fn protected(h: HWND) -> bool {
    let mut affinity = 0;
    unsafe { GetWindowDisplayAffinity(h, &mut affinity).is_ok() && affinity != 0 }
}

fn desktop_shell(app: &str, class: &str) -> bool {
    app == "explorer.exe" && matches!(class, "Progman" | "WorkerW" | "Shell_TrayWnd" | "Shell_SecondaryTrayWnd")
}

fn check_window(app: &str, title: &str, class: &str, elevated: bool, protected: bool) -> Result<(), &'static str> {
    if protected || forbidden_app(app) || is_sensitive_label(title) || is_sensitive_label(class)
        || is_sensitive_label(app)
    {
        return Err("sensitive_window_forbidden");
    }
    if elevated { return Err("elevated_window_forbidden"); }
    Ok(())
}

/// The caller resolves a spoken alias, never an arbitrary process command.
/// Recheck the actual top-level window before and after attempting activation.
pub(crate) fn activation_window(target: &crate::protocol::AppActivation) -> Result<(), &'static str> {
    let h = HWND(target.hwnd as *mut core::ffi::c_void);
    unsafe {
        if h.is_invalid() || !IsWindow(Some(h)).as_bool() || GetAncestor(h, GA_ROOT) != h
            || GetWindow(h, GW_OWNER).is_ok() || !IsWindowVisible(h).as_bool()
            || (GetWindowLongW(h, GWL_STYLE) as u32 & WS_CHILD.0) != 0
            || (GetWindowLongW(h, GWL_EXSTYLE) as u32 & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE).0) != 0
            || cloaked(h) || !IsWindowEnabled(h).as_bool() || IsHungAppWindow(h).as_bool() {
            return Err("target_window_unavailable");
        }
        let (pid, app) = window_process_info(h);
        if pid == 0 || pid != target.expected_pid || pid == std::process::id() || app != target.app_name {
            return Err("target_window_changed");
        }
        check_window(&app, &window_title_text(h), &window_class_name(h),
            crate::input::process_elevated(pid), protected(h))
    }
}

/// Validate a pointer operation without reading any pixels or changing focus.
/// Use the actual window under the requested point, not just the app name.
pub(crate) fn pointer_window(hwnd: u64, pid: u32, x: i32, y: i32) -> Result<u32, &'static str> {
    let root = HWND(hwnd as *mut core::ffi::c_void);
    unsafe {
        if root.is_invalid() || GetForegroundWindow() != root || IsIconic(root).as_bool()
            || !IsWindowVisible(root).as_bool() || cloaked(root) {
            return Err("foreground_window_changed");
        }
        let hit = WindowFromPoint(POINT { x, y });
        if hit.is_invalid() || GetAncestor(hit, GA_ROOT) != root {
            return Err("foreground_window_changed");
        }
        let (owner, app) = window_process_info(root);
        if owner == 0 || owner != pid || owner == std::process::id() {
            return Err("foreground_window_changed");
        }
        check_window(&app, &window_title_text(root), &window_class_name(root),
            crate::input::process_elevated(pid), protected(root))?;
        if !IsWindowEnabled(root).as_bool() || !IsWindowEnabled(hit).as_bool() {
            return Err("target_disabled");
        }
        let class = window_class_name(hit).to_lowercase();
        if is_sensitive_label(&class) { return Err("sensitive_control_forbidden"); }
        if (class == "edit" || class.starts_with("richedit")) && GetWindowLongW(hit, GWL_STYLE) & 0x20 != 0 {
            return Err("password_field_forbidden");
        }
        let mut hit_pid = 0;
        GetWindowThreadProcessId(hit, Some(&mut hit_pid));
        if hit_pid != pid {
            let (actual, child_app) = window_process_info(hit);
            if actual == 0 || actual != hit_pid { return Err("foreground_window_changed"); }
            check_window(&child_app, "", &class, crate::input::process_elevated(hit_pid), protected(hit))?;
        }
        Ok(hit_pid)
    }
}

#[derive(PartialEq, Eq)]
struct ScreenView {
    rect: RectPx,
    target_title: String,
    visible: Vec<(u64, u32, RectPx, String)>,
}

fn screen_view(hwnd: u64, pid: u32, expected: RectPx) -> Result<ScreenView, &'static str> {
    let target = HWND(hwnd as *mut core::ffi::c_void);
    let snap = observe_window(0, 0, 0);
    if pid == 0 || snap.hwnd != hwnd || snap.pid != pid || snap.window_rect != expected {
        return Err("foreground_window_changed");
    }
    check_window(&snap.app_name, &snap.window_title, &snap.window_class, snap.is_elevated, protected(target))?;
    if snap.blocked_reason.is_some() { return Err("sensitive_window_forbidden"); }
    if let Err(reason) = crate::uia_observe::check_reading_focus(target, pid) {
        if reason != "focus_unverified" || !desktop_shell(&snap.app_name, &snap.window_class) {
            return Err(reason);
        }
    }
    let screen = monitor_for(snap.window_rect, &list_displays()).ok_or("reading_not_visible")?.bounds();
    let mut open = vec![screen];
    let mut visible = Vec::new();
    let mut found_target = false;
    unsafe {
        let mut next = GetTopWindow(None).ok();
        let mut seen = std::collections::HashSet::new();
        while let Some(h) = next {
            if seen.len() >= 4096 || !seen.insert(h.0 as usize) || open.len() > 4096 {
                return Err("reading_not_visible");
            }
            next = GetWindow(h, GW_HWNDNEXT).ok();
            if !IsWindowVisible(h).as_bool() || IsIconic(h).as_bool() || cloaked(h) { continue; }
            let frame = window_frame(h)?;
            let Some(r) = clipped(screen, frame) else { continue };
            if !open.iter().any(|area| clipped(*area, r).is_some()) { continue; }
            let style = GetWindowLongW(h, GWL_EXSTYLE) as u32;
            if style & WS_EX_LAYERED.0 != 0 {
                let (mut alpha, mut flags) = (255, Default::default());
                if GetLayeredWindowAttributes(h, None, Some(&mut alpha), Some(&mut flags)).is_ok()
                    && flags.0 & LWA_ALPHA.0 != 0 && alpha == 0 { continue; }
            }
            let region = GetWindowRgnBox(h, &mut RECT::default());
            if region == NULLREGION { continue; }
            let (owner, app) = window_process_info(h);
            if owner == std::process::id() { continue; } // our capture-excluded windows never count as covers
            let class = window_class_name(h);
            let title = window_title_text(h);
            if let Err(reason) = check_window(&app, &title, &class, crate::input::process_elevated(owner), protected(h)) {
                // A protected foreground target is always a hard stop. A separate
                // application prevents reading the desktop, not the target's own DC.
                return Err(if h != target && owner != pid && owner != 0 {
                    "reading_external_overlay"
                } else { reason });
            }
            if h == target {
                if owner != pid || app != snap.app_name { return Err("foreground_window_changed"); }
                found_target = true;
            }
            visible.push((h.0 as u64, owner, r, title));
            if style & (WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0 | WS_EX_NOREDIRECTIONBITMAP.0) == 0
                && region.0 == 0 && !desktop_shell(&app, &class)
            {
                // Exclude rounded corners from the area counted as fully opaque.
                let inset = if IsZoomed(h).as_bool() { 0 } else { 12 };
                subtract(&mut open, RectPx { left: frame.left + inset, right: frame.right - inset, ..frame });
                subtract(&mut open, RectPx { top: frame.top + inset, bottom: frame.bottom - inset, ..frame });
                if open.is_empty() { break; }
            }
        }
        if !found_target || GetForegroundWindow() != target { return Err("foreground_window_changed"); }
    }
    Ok(ScreenView { rect: screen, target_title: snap.window_title, visible })
}

type Bitmap = (u32, u32, u32, String);
type Reading = (RectPx, Bitmap, bool);

// PrintWindow is synchronous and can block in another process. Bound both
// caller latency and the number of abandoned native calls to one per executor.
pub(crate) fn bounded<T: Send + 'static>(
    busy: &'static AtomicBool,
    budget: Duration,
    job: impl FnOnce(Instant) -> Result<T, &'static str> + Send + 'static,
) -> Result<T, &'static str> {
    if busy.swap(true, Ordering::AcqRel) { return Err("reading_capture_busy"); }
    struct Release(&'static AtomicBool);
    impl Drop for Release {
        fn drop(&mut self) { self.0.store(false, Ordering::Release); }
    }
    let guard = Release(busy);
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    let deadline = Instant::now() + budget;
    std::thread::Builder::new().name("screen-read".into()).spawn(move || {
        let result = job(deadline);
        drop(guard);
        if Instant::now() <= deadline { let _ = tx.send(result); }
    }).map_err(|_| "reading_capture_failed")?;
    rx.recv_timeout(budget).map_err(|_| "reading_capture_timeout")?
}

pub fn capture_screen(
    hwnd: u64, pid: u32, expected: RectPx, max_dim: u32, stop: Arc<AtomicU64>, generation: u64,
    preview_only: bool,
) -> Result<Reading, &'static str> {
    static BUSY: AtomicBool = AtomicBool::new(false);
    let budget = Duration::from_millis(if preview_only { 440 } else { 1200 });
    let limit = if preview_only { 200 } else { max_dim };
    bounded(&BUSY, budget, move |deadline| {
        let check = || {
            if stop.load(Ordering::SeqCst) != generation { return Err("stale_stop_generation"); }
            if Instant::now() > deadline { return Err("reading_capture_timeout"); }
            if unsafe { GetForegroundWindow().0 as u64 } != hwnd { return Err("foreground_window_changed"); }
            Ok(())
        };
        check()?;
        let result = match screen_view(hwnd, pid, expected) {
            Ok(before) => {
                check()?;
                let data = capture_authorized_region(before.rect, true, limit)?;
                check()?;
                if screen_view(hwnd, pid, expected)? != before { return Err("foreground_window_changed"); }
                (before.rect, data, false)
            }
            Err("reading_external_overlay") => {
                check()?;
                let before = isolated_target(hwnd, pid, expected)?;
                check()?;
                let bitmap = paint_window(hwnd, pid, expected, before.rect, before.dpi, limit, check)?;
                check()?;
                if isolated_target(hwnd, pid, expected)? != before { return Err("foreground_window_changed"); }
                (before.rect, bitmap, true)
            }
            Err(reason) => return Err(reason),
        };
        check()?;
        Ok(result)
    })
}

#[derive(PartialEq, Eq)]
struct TargetView {
    rect: RectPx,
    dpi: u32,
    title: String,
    app: String,
    class: String,
}

fn safe_to_print(h: HWND, pid: u32) -> Result<(), &'static str> {
    unsafe {
        let mut actual = 0;
        let mut affinity = 0;
        if h.is_invalid() || pid == 0 || GetForegroundWindow() != h || GetAncestor(h, GA_ROOT) != h
            || GetWindowThreadProcessId(h, Some(&mut actual)) == 0 || actual != pid {
            return Err("foreground_window_changed");
        }
        if IsIconic(h).as_bool() || !IsWindowVisible(h).as_bool() || cloaked(h) || IsHungAppWindow(h).as_bool() {
            return Err("reading_not_visible");
        }
        // Never ask an application to render itself if its capture policy is unknown.
        if GetWindowDisplayAffinity(h, &mut affinity).is_err() || affinity != 0 {
            return Err("sensitive_window_forbidden");
        }
    }
    Ok(())
}

fn isolated_target(hwnd: u64, pid: u32, expected: RectPx) -> Result<TargetView, &'static str> {
    let h = HWND(hwnd as *mut core::ffi::c_void);
    safe_to_print(h, pid)?;
    let snap = observe_window(0, 0, 0);
    if snap.hwnd != hwnd || snap.pid != pid || snap.window_rect != expected {
        return Err("foreground_window_changed");
    }
    check_window(&snap.app_name, &snap.window_title, &snap.window_class, snap.is_elevated, protected(h))?;
    if snap.blocked_reason.is_some() || desktop_shell(&snap.app_name, &snap.window_class) {
        return Err("sensitive_window_forbidden");
    }
    crate::uia_observe::check_window_only_focus(h, pid)?;
    let d = monitor_for(expected, &list_displays()).ok_or("reading_not_visible")?;
    let rect = clipped(expected, d.bounds()).filter(|r| r.width() >= 128 && r.height() >= 96)
        .ok_or("reading_not_visible")?;
    Ok(TargetView { rect, dpi: d.dpi, title: snap.window_title, app: snap.app_name, class: snap.window_class })
}

// Both surfaces are private, top-down memory DIBs. No GetDC(NULL), screen
// coordinates as a blit source, cursor compositing, or fallback to screen pixels.
struct Surface {
    dc: HDC,
    bitmap: HBITMAP,
    previous: HGDIOBJ,
    bits: *mut u8,
    w: i32,
    h: i32,
}

impl Surface {
    fn new(w: i32, h: i32) -> Result<Self, &'static str> {
        if !(1..=16384).contains(&w) || !(1..=16384).contains(&h) || w * h > 33_554_432 {
            return Err("invalid_capture_dimensions");
        }
        let info = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w, biHeight: -h, biPlanes: 1, biBitCount: 32, biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        unsafe {
            let dc = CreateCompatibleDC(None);
            if dc.is_invalid() { return Err("capture_dc_failed"); }
            let mut ptr = std::ptr::null_mut();
            let Ok(bitmap) = CreateDIBSection(Some(dc), &info, DIB_RGB_COLORS, &mut ptr, None, 0) else {
                let _ = DeleteDC(dc);
                return Err("capture_dc_failed");
            };
            let previous = SelectObject(dc, bitmap.into());
            if previous.is_invalid() || ptr.is_null() {
                let _ = DeleteDC(dc);
                let _ = DeleteObject(bitmap.into());
                return Err("capture_dc_failed");
            }
            let bits = ptr.cast::<u8>();
            std::ptr::write_bytes(bits, 0, (w * h * 4) as usize);
            Ok(Self { dc, bitmap, previous, bits, w, h })
        }
    }

    fn cropped(&self, window: RectPx, visible: RectPx, dpi: u32, limit: u32) -> Result<Bitmap, &'static str> {
        if clipped(window, visible) != Some(visible) || window.width() != self.w || window.height() != self.h {
            return Err("invalid_capture_dimensions");
        }
        let (w, h) = crate::uia_observe::capture_size(visible, limit)?;
        let dest = Self::new(w, h)?;
        unsafe {
            if SetStretchBltMode(dest.dc, HALFTONE) == 0 { return Err("capture_blt_failed"); }
            let _ = SetBrushOrgEx(dest.dc, 0, 0, None);
            if !StretchBlt(dest.dc, 0, 0, w, h, Some(self.dc),
                visible.left - window.left, visible.top - window.top,
                visible.width(), visible.height(), SRCCOPY).as_bool() || !GdiFlush().as_bool() {
                return Err("capture_blt_failed");
            }
            let raw = std::slice::from_raw_parts(dest.bits, (w * h * 4) as usize);
            if !has_content(raw, w as usize, h as usize) { return Err("reading_window_blank"); }
            Ok((w as u32, h as u32, dpi, crate::uia_observe::encode_bitmap(w, h, raw)))
        }
    }
}

impl Drop for Surface {
    fn drop(&mut self) {
        unsafe {
            SelectObject(self.dc, self.previous);
            let _ = DeleteObject(self.bitmap.into());
            let _ = DeleteDC(self.dc);
        }
    }
}

// Check the interior. Some accelerated windows draw just their title bar
// into the memory DC while leaving the entire document black or white.
fn has_content(raw: &[u8], w: usize, h: usize) -> bool {
    if w < 8 || h < 8 || raw.len() != w * h * 4 { return false; }
    let mut histogram = [0usize; 256];
    let mut count = 0;
    for y in (h / 6..h - h / 12).step_by((h / 320).max(1)) {
        for x in (w / 12..w - w / 12).step_by((w / 420).max(1)) {
            let i = (y * w + x) * 4;
            let luma = (raw[i] as usize + 2 * raw[i + 1] as usize + raw[i + 2] as usize) / 4;
            histogram[luma] += 1;
            count += 1;
        }
    }
    let peak = (0..256usize).max_by_key(|&i| histogram[i]).unwrap();
    let contrast: usize = (0..256usize).filter(|i| i.abs_diff(peak) >= 12).map(|i| histogram[i]).sum();
    contrast >= (count / 1000).max(8)
}

fn paint_window(
    hwnd: u64, pid: u32, window: RectPx, visible: RectPx, dpi: u32, limit: u32,
    check: impl Fn() -> Result<(), &'static str>,
) -> Result<Bitmap, &'static str> {
    let h = HWND(hwnd as *mut core::ffi::c_void);
    let surface = Surface::new(window.width(), window.height())?;
    check()?;
    safe_to_print(h, pid)?;
    unsafe {
        if !PrintWindow(h, surface.dc, PW_RENDERFULLCONTENT).as_bool() || !GdiFlush().as_bool() {
            return Err("reading_capture_failed");
        }
    }
    check()?;
    safe_to_print(h, pid)?;
    surface.cropped(window, visible, dpi, limit)
}

pub fn preview_bitmap(
    hwnd: u64, rect: RectPx, window_only: bool, w: u32, h: u32, bitmap: &str,
) -> Result<Value, &'static str> {
    if w == 0 || h == 0 || w.max(h) > 200 { return Err("invalid_capture_dimensions"); }
    let data = base64::engine::general_purpose::STANDARD.decode(bitmap).map_err(|_| "capture_blt_failed")?;
    if data.len() != 54 + (w * h * 4) as usize { return Err("capture_blt_failed"); }
    Ok(preview(hwnd, rect, window_only, w as usize, h as usize, &data[54..]))
}

// Process-local keys keep comparisons stable only inside the current executor.
// Ignore the DIB's unused alpha byte so uninitialized alpha cannot trigger a change.
pub fn preview(hwnd: u64, rect: RectPx, window_only: bool, w: usize, h: usize, raw: &[u8]) -> Value {
    static KEY: OnceLock<RandomState> = OnceLock::new();
    let key = KEY.get_or_init(RandomState::new);
    let mut whole = key.build_hasher();
    let mut tiles = Vec::with_capacity(96);
    for row in 0..8 {
        for col in 0..12 {
            let mut tile = key.build_hasher();
            for y in row * h / 8..(row + 1) * h / 8 {
                for x in col * w / 12..(col + 1) * w / 12 {
                    let i = (y * w + x) * 4;
                    tile.write(&raw[i..i + 3]);
                }
            }
            whole.write_u64(tile.finish());
            tiles.push(tile.finish() as u32);
        }
    }
    json!({"hwnd": hwnd, "rect": rect, "reading_window_only": window_only,
        "fingerprint": format!("{:016x}", whole.finish()), "tile_hashes": tiles})
}

fn client_view(hwnd: u64, pid: u32, expected: RectPx) -> Result<(RectPx, String), &'static str> {
    let window = HWND(hwnd as *mut core::ffi::c_void);
    let snapshot = observe_window(0, 0, 0);
    if pid == 0 || snapshot.hwnd != hwnd || snapshot.pid != pid || snapshot.window_rect != expected
        || snapshot.is_elevated || snapshot.is_sensitive_window || snapshot.blocked_reason.is_some() {
        return Err("foreground_window_changed");
    }
    unsafe {
        let mut bounds = RECT::default();
        let mut offset = POINT::default();
        if IsIconic(window).as_bool() || !IsWindowVisible(window).as_bool() || cloaked(window) || protected(window)
            || GetClientRect(window, &mut bounds).is_err() || !ClientToScreen(window, &mut offset).as_bool() {
            return Err("reading_not_visible");
        }
        let client = RectPx {left: offset.x, top: offset.y,
            right: offset.x.saturating_add(bounds.right), bottom: offset.y.saturating_add(bounds.bottom)};
        let view = clipped(client, expected).and_then(|area| {
            list_displays().iter().filter_map(|d| clipped(area, d.work))
                .max_by_key(|r| r.width() as i64 * r.height() as i64)
        }).filter(|r| r.width() >= 128 && r.height() >= 96).ok_or("reading_not_visible")?;

        // The GDI source is the desktop. Fail closed on unrelated windows above
        // this one, including always-on-top tools and transient menus.
        let mut current = window;
        for _ in 0..512 {
            let Ok(next) = GetWindow(current, GW_HWNDPREV) else {
                if GetForegroundWindow() != window { return Err("foreground_window_changed"); }
                return Ok((view, snapshot.window_title));
            };
            current = next;
            if !IsWindowVisible(next).as_bool() || IsIconic(next).as_bool() || cloaked(next) { continue; }
            let mut owner = 0;
            GetWindowThreadProcessId(next, Some(&mut owner));
            if owner == std::process::id() { continue; } // EDCA's own capture-excluded overlays
            let mut r = RECT::default();
            GetWindowRect(next, &mut r).map_err(|_| "reading_not_visible")?;
            if clipped(view, RectPx {left:r.left, top:r.top, right:r.right, bottom:r.bottom}).is_some() {
                return Err("reading_not_visible");
            }
        }
        Err("reading_not_visible")
    }
}

pub fn capture(hwnd: u64, pid: u32, expected: RectPx, max_dim: u32, stop: &AtomicU64, generation: u64)
    -> Result<(RectPx, (u32, u32, u32, String)), &'static str> {
    let before = client_view(hwnd, pid, expected)?;
    if stop.load(Ordering::SeqCst) != generation { return Err("stale_stop_generation"); }
    let data = capture_authorized_region(before.0, true, max_dim)?;
    if client_view(hwnd, pid, expected)? != before || stop.load(Ordering::SeqCst) != generation {
        return Err("foreground_window_changed");
    }
    Ok((before.0, data))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn private_dib_crops_offscreen_pixels_scales_and_rejects_blank_frames() {
        let window = RectPx { left:-2200, top:-80, right:-1400, bottom:520 };
        let monitor = RectPx { left:-1920, top:0, right:0, bottom:1080 };
        let view = clipped(window, monitor).unwrap();
        assert_eq!(view.width(), 520);
        assert_eq!(view.height(), 520);
        assert!(Surface::new(16384, 16384).is_err());
        let dib = Surface::new(window.width(), window.height()).unwrap();
        let paint = |pattern: bool| unsafe {
            let raw = std::slice::from_raw_parts_mut(dib.bits, (dib.w * dib.h * 4) as usize);
            for (i, p) in raw.chunks_exact_mut(4).enumerate() {
                let x = i as i32 % dib.w;
                let y = i as i32 / dib.w;
                if x < 280 || y < 80 {
                    // Synthetic red area outside the screen must never reach the output.
                    p.copy_from_slice(&[0, 0, 255, 255]);
                } else {
                    let g = if pattern && ((x / 16 + y / 16) % 2 == 0) { 24 } else { 240 };
                    p.copy_from_slice(&[g, g, g, 255]);
                }
            }
        };
        assert_eq!(dib.cropped(window, view, 144, 200).unwrap_err(), "reading_window_blank");
        paint(false);
        assert_eq!(dib.cropped(window, view, 144, 200).unwrap_err(), "reading_window_blank");
        paint(true);
        let (w, h, dpi, bmp) = dib.cropped(window, view, 144, 200).unwrap();
        assert_eq!((w,h,dpi), (200,200,144));
        let decoded = base64::engine::general_purpose::STANDARD.decode(&bmp).unwrap();
        assert!(decoded[54..].chunks_exact(4).all(|p| p[0] == p[1] && p[1] == p[2]));
        let data = preview_bitmap(7, view, true, w, h, &bmp).unwrap();
        assert_eq!(data["reading_window_only"], true);
        assert_eq!(data["rect"], json!(view));
        assert_eq!(data.as_object().unwrap().len(), 5);
        assert!(data.get("image_bmp_base64").is_none());
        assert!(data.get("reading_lines").is_none());
        let outside = RectPx { right: window.right + 1, ..view };
        assert!(dib.cropped(window, outside, 144, 200).is_err());
    }

    #[test]
    fn blank_document_with_nonempty_title_bar_is_not_a_usable_repaint() {
        let mut image = vec![0u8; 200 * 160 * 4];
        for p in image[..200 * 20 * 4].chunks_exact_mut(4) { p.fill(240); }
        assert!(!has_content(&image, 200, 160));
        image[200 * 50 * 4..200 * 60 * 4].fill(5);
        assert!(!has_content(&image, 200, 160));
        image[200 * 80 * 4..200 * 100 * 4].fill(200);
        assert!(has_content(&image, 200, 160));
    }

    #[test]
    fn preview_hashes_are_row_major_and_ignore_unused_alpha_bytes() {
        let r = RectPx { left:-1000, top:-200, right:920, bottom:1080 };
        let mut data = vec![80; 192 * 128 * 4];
        let fingerprint = |data: &[u8]| preview(7, r, false, 192, 128, data);
        let old = fingerprint(&data);
        assert_eq!(old["tile_hashes"].as_array().unwrap().len(), 96);
        assert_eq!(old["fingerprint"].as_str().unwrap().len(), 16);
        for i in (3..data.len()).step_by(4) { data[i] = 0; }
        assert_eq!(fingerprint(&data), old);
        data[(16 * 5 * 192 + 3 * 16) * 4] = 255;
        let changed = fingerprint(&data);
        assert_ne!(old["fingerprint"], changed["fingerprint"]);
        let diff: Vec<_> = (0..96usize)
            .filter(|&i| changed["tile_hashes"][i] != old["tile_hashes"][i]).collect();
        assert_eq!(diff, vec![5 * 12 + 3]);
    }

    #[test]
    fn blocked_painter_times_out_does_not_queue_or_return_late_data() {
        static BUSY: AtomicBool = AtomicBool::new(false);
        let (tx, rx) = std::sync::mpsc::channel();
        let timed = bounded(&BUSY, Duration::from_millis(15), move |_| {
            let _ = rx.recv_timeout(Duration::from_secs(2));
            Ok(123)
        });
        assert_eq!(timed, Err("reading_capture_timeout"));
        assert_eq!(bounded(&BUSY, Duration::from_millis(30), |_| Ok(1)), Err("reading_capture_busy"));
        tx.send(()).unwrap();
        let until = Instant::now() + Duration::from_secs(1);
        while BUSY.load(Ordering::Acquire) && Instant::now() < until {
            std::thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(bounded(&BUSY, Duration::from_secs(1), |_| Ok(4)), Ok(4));
    }

    #[test]
    fn only_largest_intersection_is_sampled_including_taskbar_and_negative_coordinates() {
        let d = Display {
            x: -1920, y: -80, w: 1920, h: 1080,
            work: RectPx { left:-1920,top:-80,right:0,bottom:936 },
            dpi:144, scale:150, primary:false,
        };
        let primary = Display { x:0, y:0, primary:true, ..d };
        let target = RectPx { left:-710,top:15,right:210,bottom:890 };
        let selected = monitor_for(target, &[primary,d]).unwrap();
        assert_eq!(selected, d);
        assert_eq!(selected.bounds().bottom, 1000);
        assert_eq!(selected.work.bottom, 936);
        assert!(monitor_for(RectPx {left:3100,right:3200,..target}, &[primary,d]).is_none());
    }

    #[test]
    fn covered_windows_are_ignored_but_even_a_single_exposed_pixel_still_counts() {
        let screen = RectPx { left:0,top:0,right:1920,bottom:1080 };
        let protected = RectPx { left:15,top:90,right:510,bottom:700 };
        let mut open = vec![screen];
        subtract(&mut open, RectPx {right:509,..protected});
        subtract(&mut open, RectPx {top:91,..protected});
        let remaining: Vec<_> = open.iter().filter_map(|r| clipped(*r, protected)).collect();
        assert_eq!(remaining, [RectPx {left:509,top:90,right:510,bottom:91}]);
        subtract(&mut open, protected);
        assert!(open.iter().all(|r| clipped(*r, protected).is_none()));
        assert!(open.iter().any(|r| r.contains(1919,1079)));
        subtract(&mut open, screen);
        assert!(open.is_empty());
    }

    #[test]
    fn protected_titles_processes_and_privilege_are_rejected_but_regular_shell_is_allowed() {
        assert!(check_window("explorer.exe", "", "Shell_TrayWnd", false, false).is_ok());
        assert!(check_window("reader.exe", "PDF", "Viewer", false, false).is_ok());
        for app in ["", "cmd.exe", "pwsh.exe", "keepassxc.exe", "consent.exe", "regedit.exe"] {
            assert!(check_window(app, "", "", false, false).is_err());
        }
        assert!(check_window("reader.exe", "验证码", "", false, false).is_err());
        assert!(check_window("reader.exe", "", "Password", false, false).is_err());
        assert!(check_window("reader.exe", "", "", true, false).is_err());
        assert!(check_window("reader.exe", "", "", false, true).is_err());
    }

    #[test]
    fn never_capture_outside_the_visible_client() {
        let a = RectPx { left: -1928, top: -8, right: 8, bottom: 1100 };
        let b = RectPx { left: -1920, top: 0, right: 0, bottom: 1040 };
        assert_eq!(clipped(a, b), Some(b));
        assert_eq!(clipped(b, RectPx {left:0, top:0, right:600, bottom:300}), None);
    }
}
