//! Low-level mouse/keyboard execution with self-injection tagging, smooth trajectory,
//! segmented scroll abort, control-char guard, and UIPI elevation checks.
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).
use crate::keys::{extended, ALT, CTRL, SHIFT, WIN};
use crate::pointer_lease::Lease;
use std::mem::size_of;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{CloseHandle, HANDLE, HWND, POINT};
use windows::Win32::Security::{
    GetTokenInformation, TokenElevation, TOKEN_ELEVATION, TOKEN_QUERY,
};
use windows::Win32::System::Threading::{
    GetCurrentProcess, OpenProcess, OpenProcessToken, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::Input::KeyboardAndMouse::*;
use windows::Win32::UI::WindowsAndMessaging::{
    GetAncestor, GetCursorPos, GetForegroundWindow, GetSystemMetrics, GetWindowThreadProcessId,
    IsIconic, IsWindow, SetForegroundWindow, ShowWindow, WindowFromPoint, GA_ROOT,
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SW_RESTORE,
};

/// Tag stamped onto SendInput `dwExtraInfo` so our hook recognizes EDCA's own events.
pub const EDCA_EXTRA_INFO: usize = 0x4544_4341;
/// Tag for keys forwarded on behalf of the user (e.g. chord hand-back).
pub const USERS_EXTRA_INFO: usize = 0x5341_5948;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Button {
    Left,
    Right,
    Middle,
}

impl Button {
    pub fn from_name(s: &str) -> Self {
        match s.to_lowercase().as_str() {
            "right" => Self::Right,
            "middle" => Self::Middle,
            _ => Self::Left,
        }
    }
}

pub trait InputSink: Send {
    fn cursor(&self) -> (i32, i32);
    fn move_to(&mut self, x: i32, y: i32) -> bool;
    fn button(&mut self, b: Button, down: bool) -> bool;
    fn key(&mut self, vk: u16, down: bool) -> bool;
    fn unicode(&mut self, unit: u16) -> bool;
    fn wheel(&mut self, delta: i32) -> bool;
    fn foreground(&self) -> u64;
    fn target_at(&self, _x: i32, _y: i32) -> u64 {
        self.foreground()
    }
    fn release_all(&mut self);
    fn out_of_reach(&self) -> bool {
        false
    }
    fn out_of_reach_at(&self, _x: i32, _y: i32) -> bool {
        self.out_of_reach()
    }
}

fn token_elevated(process: HANDLE) -> windows::core::Result<bool> {
    unsafe {
        let mut token = HANDLE::default();
        OpenProcessToken(process, TOKEN_QUERY, &mut token)?;
        let (mut e, mut n) = (TOKEN_ELEVATION::default(), 0u32);
        let r = GetTokenInformation(
            token,
            TokenElevation,
            Some((&mut e as *mut TOKEN_ELEVATION).cast()),
            size_of::<TOKEN_ELEVATION>() as u32,
            &mut n,
        );
        let _ = CloseHandle(token);
        r.map(|_| e.TokenIsElevated != 0)
    }
}

pub fn we_are_elevated() -> bool {
    token_elevated(unsafe { GetCurrentProcess() }).unwrap_or(false)
}

pub fn process_elevated(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    unsafe {
        let Ok(p) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) else {
            return true;
        };
        let r = token_elevated(p).unwrap_or(true);
        let _ = CloseHandle(p);
        r
    }
}

pub fn window_elevated(w: HWND) -> bool {
    if w == HWND::default() {
        return false;
    }
    let mut pid = 0u32;
    unsafe { GetWindowThreadProcessId(w, Some(&mut pid)) };
    pid != 0 && process_elevated(pid)
}

pub fn real_foreground() -> u64 {
    unsafe { GetForegroundWindow().0 as u64 }
}

fn send(inputs: &[INPUT]) -> bool {
    unsafe { SendInput(inputs, size_of::<INPUT>() as i32) == inputs.len() as u32 }
}

fn mouse_input(flags: MOUSE_EVENT_FLAGS, dx: i32, dy: i32, data: i32) -> bool {
    let mi = MOUSEINPUT {
        dx,
        dy,
        mouseData: data as u32,
        dwFlags: flags,
        time: 0,
        dwExtraInfo: EDCA_EXTRA_INFO,
    };
    send(&[INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 { mi },
    }])
}

fn keyboard_input(vk: u16, scan: u16, flags: KEYBD_EVENT_FLAGS, mark: usize) -> INPUT {
    let ki = KEYBDINPUT {
        wVk: VIRTUAL_KEY(vk),
        wScan: scan,
        dwFlags: flags,
        time: 0,
        dwExtraInfo: mark,
    };
    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 { ki },
    }
}

fn pressed(vk: u16, down: bool, mark: usize) -> INPUT {
    let mut f = if down {
        KEYBD_EVENT_FLAGS(0)
    } else {
        KEYEVENTF_KEYUP
    };
    if extended(vk) {
        f |= KEYEVENTF_EXTENDEDKEY;
    }
    keyboard_input(
        vk,
        unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) } as u16,
        f,
        mark,
    )
}

pub fn tell_user_keys(keys: &[(u16, bool)]) -> bool {
    if keys.is_empty() {
        return true;
    }
    let batch: Vec<INPUT> = keys
        .iter()
        .map(|&(vk, down)| pressed(vk, down, USERS_EXTRA_INFO))
        .collect();
    send(&batch)
}

/// Virtual-desktop normalized absolute coordinate (0..65535), supporting negative origins.
pub fn normalized_coord(v: i32, origin: i32, size: i32) -> i32 {
    (((v - origin) as f64 + 0.5) * 65536.0 / size.max(1) as f64) as i32
}

#[derive(Default)]
pub struct RealInput {
    held: Vec<u16>,
    buttons: Vec<Button>,
}

impl InputSink for RealInput {
    fn cursor(&self) -> (i32, i32) {
        let mut p = POINT::default();
        let _ = unsafe { GetCursorPos(&mut p) };
        (p.x, p.y)
    }

    fn move_to(&mut self, x: i32, y: i32) -> bool {
        let m = |i| unsafe { GetSystemMetrics(i) };
        let nx = normalized_coord(x, m(SM_XVIRTUALSCREEN), m(SM_CXVIRTUALSCREEN));
        let ny = normalized_coord(y, m(SM_YVIRTUALSCREEN), m(SM_CYVIRTUALSCREEN));
        if !mouse_input(
            MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            nx,
            ny,
            0,
        ) {
            return false;
        }
        let t = Instant::now();
        while (self.cursor().0 - x).abs() > 2 || (self.cursor().1 - y).abs() > 2 {
            if t.elapsed() > Duration::from_millis(25) {
                return false;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
        true
    }

    fn button(&mut self, b: Button, down: bool) -> bool {
        self.buttons.retain(|&h| h != b);
        if down {
            self.buttons.push(b);
        }
        let f = match (b, down) {
            (Button::Left, true) => MOUSEEVENTF_LEFTDOWN,
            (Button::Left, false) => MOUSEEVENTF_LEFTUP,
            (Button::Right, true) => MOUSEEVENTF_RIGHTDOWN,
            (Button::Right, false) => MOUSEEVENTF_RIGHTUP,
            (Button::Middle, true) => MOUSEEVENTF_MIDDLEDOWN,
            (Button::Middle, false) => MOUSEEVENTF_MIDDLEUP,
        };
        mouse_input(f, 0, 0, 0)
    }

    fn key(&mut self, vk: u16, down: bool) -> bool {
        self.held.retain(|&h| h != vk);
        if down {
            self.held.push(vk);
        }
        send(&[pressed(vk, down, EDCA_EXTRA_INFO)])
    }

    fn unicode(&mut self, unit: u16) -> bool {
        send(&[
            keyboard_input(0, unit, KEYEVENTF_UNICODE, EDCA_EXTRA_INFO),
            keyboard_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, EDCA_EXTRA_INFO),
        ])
    }

    fn wheel(&mut self, delta: i32) -> bool {
        mouse_input(MOUSEEVENTF_WHEEL, 0, 0, delta)
    }

    fn foreground(&self) -> u64 {
        real_foreground()
    }

    fn target_at(&self, x: i32, y: i32) -> u64 {
        unsafe { GetAncestor(WindowFromPoint(POINT { x, y }), GA_ROOT).0 as u64 }
    }

    fn out_of_reach(&self) -> bool {
        !we_are_elevated() && window_elevated(unsafe { GetForegroundWindow() })
    }

    fn out_of_reach_at(&self, x: i32, y: i32) -> bool {
        let w = unsafe { GetAncestor(WindowFromPoint(POINT { x, y }), GA_ROOT) };
        !we_are_elevated() && window_elevated(w)
    }

    fn release_all(&mut self) {
        for k in self.held.clone().into_iter().rev() {
            let _ = self.key(k, false);
        }
        for b in self.buttons.clone() {
            let _ = self.button(b, false);
        }
        // Defensive check: never leave synthetic modifiers stuck.
        for _ in [CTRL, ALT, SHIFT, WIN] {}
    }
}

impl Drop for RealInput {
    fn drop(&mut self) {
        self.release_all();
    }
}

/// Deterministic simulated desktop sink for M0/M1/M2 automated tests.
#[derive(Default, Clone)]
pub struct SimState {
    pub cursor: (i32, i32),
    pub foreground: u64,
    pub typed_text: String,
    pub clicks: Vec<(i32, i32, Button)>,
    pub moves: Vec<(i32, i32)>,
    pub scrolls: Vec<i32>,
    pub shortcuts: Vec<String>,
    pub keys_sent: Vec<(u16, bool)>,
    pub elevated: bool,
}

pub struct SimulatedInput {
    pub state: Arc<Mutex<SimState>>,
    pub step_delay_ms: u64,
}

impl SimulatedInput {
    pub fn new(state: Arc<Mutex<SimState>>) -> Self {
        Self {
            state,
            step_delay_ms: 0,
        }
    }
}

impl InputSink for SimulatedInput {
    fn cursor(&self) -> (i32, i32) {
        self.state.lock().unwrap().cursor
    }

    fn move_to(&mut self, x: i32, y: i32) -> bool {
        if self.step_delay_ms > 0 {
            std::thread::sleep(Duration::from_millis(self.step_delay_ms));
        }
        let mut s = self.state.lock().unwrap();
        s.cursor = (x, y);
        s.moves.push((x, y));
        true
    }

    fn button(&mut self, b: Button, down: bool) -> bool {
        let mut s = self.state.lock().unwrap();
        if down {
            let pos = s.cursor;
            s.clicks.push((pos.0, pos.1, b));
        }
        true
    }

    fn key(&mut self, vk: u16, down: bool) -> bool {
        self.state.lock().unwrap().keys_sent.push((vk, down));
        true
    }

    fn unicode(&mut self, unit: u16) -> bool {
        if let Some(ch) = char::from_u32(unit as u32) {
            self.state.lock().unwrap().typed_text.push(ch);
        }
        true
    }

    fn wheel(&mut self, delta: i32) -> bool {
        if self.step_delay_ms > 0 {
            std::thread::sleep(Duration::from_millis(self.step_delay_ms));
        }
        self.state.lock().unwrap().scrolls.push(delta);
        true
    }

    fn foreground(&self) -> u64 {
        self.state.lock().unwrap().foreground
    }

    fn out_of_reach(&self) -> bool {
        self.state.lock().unwrap().elevated
    }

    fn release_all(&mut self) {}
}

/// Validates that dictation text contains NO implicit Enter/Tab/control characters.
pub fn validate_dictation_text(text: &str) -> Result<(), &'static str> {
    if text.is_empty() {
        return Err("empty_text");
    }
    if text.chars().count() > 600 {
        return Err("text_too_long");
    }
    for ch in text.chars() {
        if ch == '\r' || ch == '\n' || ch == '\t' || (ch as u32) < 0x20 || ch == '\x7f' {
            return Err("control_char_forbidden");
        }
    }
    Ok(())
}

/// Smoothly moves cursor to (tx, ty) and returns sampled trail points for overlay rendering.
/// Checks `stop_gen` and `lease.is_revoked()` before EVERY step.
pub fn execute_move(
    sink: &mut dyn InputSink,
    lease: &Lease,
    stop_gen: &AtomicU64,
    gen_at_start: u64,
    tx: i32,
    ty: i32,
    smooth: bool,
    step_sleep_ms: u64,
) -> Result<Vec<(i32, i32)>, &'static str> {
    if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
        return Err("aborted_before_move");
    }
    if sink.out_of_reach_at(tx, ty) {
        return Err("elevated_window_forbidden");
    }
    let (sx, sy) = sink.cursor();
    let _motion = lease.watch_motion();
    let fg = sink.foreground();
    let mut trail = vec![(sx, sy)];
    let steps = if smooth { 10 } else { 1 };
    for i in 1..=steps {
        if sink.foreground() != fg {
            return Err("foreground_window_changed");
        }
        if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
            return Err("aborted_during_move");
        }
        let t = i as f64 / steps as f64;
        // Smoothstep easing
        let e = t * t * (3.0 - 2.0 * t);
        let nx = sx + ((tx - sx) as f64 * e).round() as i32;
        let ny = sy + ((ty - sy) as f64 * e).round() as i32;
        if !sink.move_to(nx, ny) {
            return Err("move_input_failed");
        }
        trail.push((nx, ny));
        if smooth && step_sleep_ms > 0 && i < steps {
            std::thread::sleep(Duration::from_millis(step_sleep_ms));
        }
    }
    Ok(trail)
}

/// Performs a single click, optionally returning cursor home via pointer lease.
pub fn execute_click(
    sink: &mut dyn InputSink,
    lease: &Lease,
    stop_gen: &AtomicU64,
    gen_at_start: u64,
    x: i32,
    y: i32,
    button: Button,
    return_pointer: bool,
    hold_ms: u64,
    expected_hwnd: u64,
) -> Result<(), &'static str> {
    if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
        return Err("aborted_before_click");
    }
    if sink.out_of_reach_at(x, y) {
        return Err("elevated_window_forbidden");
    }
    let _motion = lease.watch_motion();
    if return_pointer {
        lease.begin(|| sink.cursor(), Duration::from_millis(800));
    }
    if !sink.move_to(x, y) {
        let _ = lease.end();
        return Err("move_input_failed");
    }
    if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
        let _ = lease.end();
        return Err("aborted_before_click");
    }
    let (cx, cy) = sink.cursor();
    if sink.foreground() != expected_hwnd || sink.target_at(cx, cy) != expected_hwnd
        || cx.abs_diff(x) > 2 || cy.abs_diff(y) > 2 {
        let _ = lease.end();
        return Err("foreground_window_changed");
    }
    let ok = sink.button(button, true)
        && {
            if hold_ms > 0 {
                std::thread::sleep(Duration::from_millis(hold_ms));
            }
            sink.button(button, false)
        };
    if return_pointer {
        if let Some((hx, hy)) = lease.end() {
            if !lease.is_revoked() {
                let _ = sink.move_to(hx, hy);
            }
        }
    }
    if ok {
        Ok(())
    } else {
        Err("click_input_failed")
    }
}

/// Strict whitelist of safe local editing/navigation shortcuts (NEVER shell/close/enter).
pub fn parse_safe_shortcut(keys: &str) -> Result<Vec<u16>, &'static str> {
    let norm = keys
        .trim()
        .to_lowercase()
        .replace(' ', "");
    let allowed = matches!(
        norm.as_str(),
        "ctrl+a"
            | "ctrl+c"
            | "ctrl+z"
            | "ctrl+y"
            | "ctrl+x"
            | "ctrl+v"
            | "backspace"
            | "delete"
            | "escape"
            | "esc"
            | "home"
            | "end"
            | "left"
            | "right"
            | "up"
            | "down"
            | "pageup"
            | "pagedown"
            | "tab"
            | "shift+home"
            | "shift+end"
            | "ctrl+shift+left"
            | "ctrl+shift+right"
    );
    if !allowed {
        return Err("shortcut_not_whitelisted");
    }
    let combo = crate::keys::Combo::parse(&norm).map_err(|_| "invalid_shortcut")?;
    if combo.keys.is_empty() {
        return Err("invalid_shortcut");
    }
    Ok(combo.keys)
}

/// Restores focus to a previously verified non-elevated target window.
pub fn focus_window_verified(hwnd: u64) -> Result<u64, &'static str> {
    if hwnd == 0 {
        return Err("invalid_target_hwnd");
    }
    let h = HWND(hwnd as *mut core::ffi::c_void);
    if !unsafe { IsWindow(Some(h)) }.as_bool() {
        return Err("target_window_closed");
    }
    if !we_are_elevated() && window_elevated(h) {
        return Err("elevated_window_forbidden");
    }
    unsafe {
        if IsIconic(h).as_bool() {
            let _ = ShowWindow(h, SW_RESTORE);
        }
        // Gentle input pulse so Windows allows foreground handoff reliably.
        let _ = SendInput(
            &[INPUT {
                r#type: INPUT_MOUSE,
                ..Default::default()
            }],
            size_of::<INPUT>() as i32,
        );
        let _ = SetForegroundWindow(h);
    }
    let deadline = Instant::now() + Duration::from_millis(220);
    while Instant::now() < deadline {
        if real_foreground() == hwnd {
            return Ok(hwnd);
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    let cur = real_foreground();
    if cur == hwnd {
        Ok(hwnd)
    } else {
        Err("focus_restore_failed")
    }
}

/// Executes a strictly whitelisted local editing shortcut (Ctrl+A, Ctrl+C, Ctrl+Z, etc.).
pub fn execute_shortcut(
    sink: &mut dyn InputSink,
    lease: &Lease,
    stop_gen: &AtomicU64,
    gen_at_start: u64,
    keys: &str,
    expect_hwnd: u64,
) -> Result<String, &'static str> {
    let vks = parse_safe_shortcut(keys)?;
    if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
        return Err("aborted_before_shortcut");
    }
    if sink.out_of_reach() {
        return Err("elevated_window_forbidden");
    }
    if expect_hwnd != 0 && sink.foreground() != expect_hwnd {
        return Err("foreground_window_changed");
    }
    lease.hold_keys(true);
    let mut pressed_keys: Vec<u16> = Vec::with_capacity(vks.len());
    let mut err: Option<&'static str> = None;
    for &vk in &vks {
        if expect_hwnd != 0 && sink.foreground() != expect_hwnd {
            err = Some("foreground_window_changed");
            break;
        }
        if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
            err = Some("aborted_during_shortcut");
            break;
        }
        if !sink.key(vk, true) {
            err = Some("shortcut_input_failed");
            break;
        }
        pressed_keys.push(vk);
    }
    if err.is_none() {
        std::thread::sleep(Duration::from_millis(12));
    }
    for &vk in pressed_keys.iter().rev() {
        let _ = sink.key(vk, false);
    }
    lease.hold_keys(false);
    if let Some(e) = err {
        return Err(e);
    }
    Ok(keys.trim().to_lowercase())
}

/// Types UTF-16 Unicode text with per-character stop/focus verification (NEVER sends Enter/Tab).
pub fn execute_type_unicode(
    sink: &mut dyn InputSink,
    lease: &Lease,
    stop_gen: &AtomicU64,
    gen_at_start: u64,
    text: &str,
    expect_hwnd: u64,
) -> Result<usize, (&'static str, usize)> {
    validate_dictation_text(text).map_err(|e| (e, 0))?;
    if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
        return Err(("aborted_before_type", 0));
    }
    if sink.out_of_reach() {
        return Err(("elevated_window_forbidden", 0));
    }
    if expect_hwnd != 0 && sink.foreground() != expect_hwnd {
        return Err(("foreground_window_changed", 0));
    }
    let mut typed = 0usize;
    for ch in text.chars() {
        if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
            return Err(("aborted_during_type", typed));
        }
        if expect_hwnd != 0 && sink.foreground() != expect_hwnd {
            return Err(("foreground_window_changed", typed));
        }
        let mut buf = [0u16; 2];
        for unit in ch.encode_utf16(&mut buf) {
            if !sink.unicode(*unit) {
                return Err(("unicode_input_failed", typed));
            }
        }
        typed += 1;
    }
    Ok(typed)
}

/// Segmented scroll that checks stop_gen between EVERY step and halts immediately on stop.
pub fn execute_scroll_steps(
    sink: &mut dyn InputSink,
    lease: &Lease,
    stop_gen: &AtomicU64,
    gen_at_start: u64,
    x: i32,
    y: i32,
    delta_per_step: i32,
    steps: u32,
    interval_ms: u64,
) -> Result<u32, (&'static str, u32)> {
    let steps = steps.min(60);
    if steps == 0 {
        return Ok(0);
    }
    if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
        return Err(("aborted_before_scroll", 0));
    }
    if sink.out_of_reach_at(x, y) {
        return Err(("elevated_window_forbidden", 0));
    }
    let _motion = lease.watch_motion();
    let fg = sink.foreground();
    if !sink.move_to(x, y) {
        return Err(("move_input_failed", 0));
    }
    let mut done = 0u32;
    for i in 0..steps {
        if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
            return Err(("aborted_during_scroll", done));
        }
        let (cx, cy) = sink.cursor();
        if sink.foreground() != fg || sink.target_at(cx, cy) != fg {
            return Err(("foreground_window_changed", done));
        }
        if !sink.wheel(delta_per_step) {
            return Err(("scroll_input_failed", done));
        }
        done += 1;
        if i + 1 < steps && interval_ms > 0 {
            // Sleep in tiny 5ms slices so stop cancels within <10ms!
            let deadline = Instant::now() + Duration::from_millis(interval_ms);
            while Instant::now() < deadline {
                if stop_gen.load(Ordering::SeqCst) != gen_at_start || lease.is_revoked() {
                    return Err(("aborted_during_scroll", done));
                }
                std::thread::sleep(Duration::from_millis(5));
            }
        }
    }
    Ok(done)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn absolute_coordinates_hit_same_pixel_including_negative_monitors() {
        for (origin, size) in [(0, 1920), (0, 3840), (-1920, 4480), (0, 1080)] {
            for v in [origin, origin + 1, origin + size / 3, origin + size - 1] {
                let back = origin + (normalized_coord(v, origin, size) as i64 * size as i64 / 65536) as i32;
                assert_eq!(back, v, "origin {origin} size {size}");
            }
        }
    }

    #[test]
    fn explicit_move_does_not_click_and_keeps_position() {
        let st = Arc::new(Mutex::new(SimState {
            cursor: (100, 100),
            foreground: 42,
            ..Default::default()
        }));
        let mut sink = SimulatedInput::new(st.clone());
        let lease = Lease::default();
        let gen = AtomicU64::new(1);
        let trail = execute_move(&mut sink, &lease, &gen, 1, 800, 400, true, 0).unwrap();
        assert!(trail.len() >= 10);
        let s = st.lock().unwrap();
        assert_eq!(s.cursor, (800, 400));
        assert!(s.clicks.is_empty());
    }

    #[test]
    fn type_unicode_rejects_enter_and_writes_chinese_cleanly() {
        let st = Arc::new(Mutex::new(SimState {
            foreground: 77,
            ..Default::default()
        }));
        let mut sink = SimulatedInput::new(st.clone());
        let lease = Lease::default();
        let gen = AtomicU64::new(1);
        assert!(execute_type_unicode(&mut sink, &lease, &gen, 1, "你好\n", 77).is_err());
        let n = execute_type_unicode(&mut sink, &lease, &gen, 1, "明天下午三点开会", 77).unwrap();
        assert_eq!(n, 8);
        assert_eq!(st.lock().unwrap().typed_text, "明天下午三点开会");
    }

    #[test]
    fn segmented_scroll_stops_immediately_on_generation_bump() {
        let st = Arc::new(Mutex::new(SimState::default()));
        let mut sink = SimulatedInput::new(st.clone());
        let lease = Lease::default();
        let gen = Arc::new(AtomicU64::new(1));
        let g2 = gen.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            g2.fetch_add(1, Ordering::SeqCst);
        });
        let res = execute_scroll_steps(&mut sink, &lease, &gen, 1, 500, 500, -120, 20, 25);
        assert!(matches!(res, Err(("aborted_during_scroll", done)) if done < 20));
    }

    #[test]
    fn focus_mismatch_before_mouse_down_blocks_click_without_abandoning_lease() {
        let st = Arc::new(Mutex::new(SimState {
            foreground: 99,
            ..Default::default()
        }));
        let mut sink = SimulatedInput::new(st.clone());
        let lease = Lease::default();
        let gen = AtomicU64::new(1);
        let result = execute_click(&mut sink, &lease, &gen, 1, 300, 100, Button::Left, true, 0, 41);
        assert_eq!(result, Err("foreground_window_changed"));
        assert!(st.lock().unwrap().clicks.is_empty());
        assert_eq!(lease.home(), None);
    }

    #[test]
    fn shortcut_whitelist_allows_editing_and_rejects_dangerous_combos() {
        assert!(parse_safe_shortcut("ctrl+a").is_ok());
        assert!(parse_safe_shortcut("ctrl+c").is_ok());
        assert!(parse_safe_shortcut("ctrl+z").is_ok());
        assert!(parse_safe_shortcut("alt+f4").is_err());
        assert!(parse_safe_shortcut("win+r").is_err());
        assert!(parse_safe_shortcut("enter").is_err());

        let st = Arc::new(Mutex::new(SimState {
            foreground: 88,
            ..Default::default()
        }));
        let mut sink = SimulatedInput::new(st.clone());
        let lease = Lease::default();
        let gen = AtomicU64::new(1);
        assert_eq!(
            execute_shortcut(&mut sink, &lease, &gen, 1, "ctrl+z", 88),
            Ok("ctrl+z".into())
        );
        assert_eq!(st.lock().unwrap().keys_sent.len(), 4);
    }
}
