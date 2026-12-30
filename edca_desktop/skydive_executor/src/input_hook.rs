//! Global low-level keyboard & mouse guard (Push-to-Talk F8, Ctrl+Alt+Esc stop,
//! overlay click-through hit zones, and instant user-takeover abort).
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).
use crate::chord::Chord;
use crate::displays::RectPx;
use crate::input::{tell_user_keys, EDCA_EXTRA_INFO, USERS_EXTRA_INFO};
use crate::keys::{modifier, Combo, Hold, ALT, CTRL, ESC, MOUSE4, MOUSE5, RIGHT_ALT, SHIFT};
use crate::pointer_lease::{Lease, Verdict};
use anyhow::{anyhow, Result};
use std::cell::RefCell;
use std::collections::VecDeque;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{LPARAM, LRESULT, POINT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
use windows::Win32::UI::WindowsAndMessaging::*;

pub const REPEATS: Duration = Duration::from_millis(1500);
const VOLUME: std::ops::RangeInclusive<u16> = 0xAD..=0xB7;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Touch {
    Key,
    Button,
    Wheel,
    MouseDrag,
}

impl Touch {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Key => "key",
            Self::Button => "button",
            Self::Wheel => "wheel",
            Self::MouseDrag => "mouse_drag",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HitAction {
    Stop,
    ContinuousOff,
    Inactive, // swallow a busy orb click without activating an underlying app
    OpenInputBar,
    BallGrip, // non-button area of the status strip
    HideBall,
    QuickFix(String),
    CardPin(String),
    CardCopy(String),
    CardClose(String),
    CardConfirm(String),
    CardReject(String),
}

/// Shared registry of our own interactive floating UI window HWNDs (input bar / reply card).
/// User clicks/typing inside our own floating UI do NOT trigger false `UserTakeover`.
#[derive(Clone, Default)]
pub struct OwnWindows(Arc<Mutex<Vec<u64>>>);

impl OwnWindows {
    pub fn set_all(&self, hwnds: Vec<u64>) {
        *self.0.lock().unwrap() = hwnds.into_iter().filter(|&h| h != 0).collect();
    }

    pub fn contains_hwnd(&self, hwnd: u64) -> bool {
        if hwnd == 0 {
            return false;
        }
        self.0.lock().unwrap().contains(&hwnd)
    }

    pub fn is_foreground_own(&self) -> bool {
        let fg = unsafe { GetForegroundWindow().0 as u64 };
        self.contains_hwnd(fg)
    }

    pub fn is_point_own(&self, x: i32, y: i32) -> bool {
        let w = unsafe { WindowFromPoint(POINT { x, y }) };
        let root = unsafe { GetAncestor(w, GA_ROOT) };
        self.contains_hwnd(w.0 as u64) || self.contains_hwnd(root.0 as u64)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BallMotion {
    pub pointer: (i32, i32),
    pub offset: (i32, i32),
    pub diameter: i32,
    pub strip_width: Option<i32>,
    pub released: bool,
}

#[derive(Clone, Copy)]
struct BallPress {
    start: (i32, i32),
    orb: RectPx,
    strip: Option<RectPx>,
    opens_input: bool,
    dragging: bool,
}

#[derive(Clone, Default)]
pub struct HitZones {
    targets: Arc<Mutex<Vec<(HitAction, RectPx)>>>,
    motion: Arc<Mutex<VecDeque<BallMotion>>>,
}

impl HitZones {
    pub fn set_all(&self, zones: Vec<(HitAction, RectPx)>) {
        *self.targets.lock().unwrap() = zones;
    }

    pub fn at(&self, x: i32, y: i32) -> Option<HitAction> {
        self.press_at((x, y)).map(|(hit, _)| hit)
    }

    fn press_at(&self, start: (i32, i32)) -> Option<(HitAction, Option<BallPress>)> {
        let zones = self.targets.lock().unwrap();
        let (hit, target) = zones.iter().find(|(_, r)| r.contains(start.0, start.1))?;
        let press = match hit {
            HitAction::OpenInputBar | HitAction::Inactive | HitAction::BallGrip => {
                let (_, orb) = zones.iter().find(|(a, _)| matches!(a, HitAction::OpenInputBar | HitAction::Inactive))?;
                Some(BallPress {
                    start, orb: *orb, strip: (*hit == HitAction::BallGrip).then_some(*target),
                    opens_input: *hit == HitAction::OpenInputBar, dragging: false,
                })
            }
            _ => None,
        };
        Some((hit.clone(), press))
    }

    // Coalesce mouse reports locally. The renderer samples the latest position
    // once per frame, while each physical release survives until consumed.
    fn move_ball(&self, press: BallPress, pointer: (i32, i32), released: bool) {
        let (x, y) = press.strip.unwrap_or(press.orb).center();
        let mut q = self.motion.lock().unwrap();
        if q.back().is_some_and(|p| !p.released) {
            q.pop_back();
        }
        q.push_back(BallMotion {
            pointer,
            offset: (press.start.0 - x, press.start.1 - y),
            diameter: press.orb.height(),
            strip_width: press.strip.map(RectPx::width),
            released,
        });
    }

    pub fn motion_frame(&self) -> Option<BallMotion> {
        let mut q = self.motion.lock().unwrap();
        let m = *q.front()?;
        if m.released {
            q.pop_front();
        }
        Some(m)
    }

    fn cancel_drag(&self) {
        self.motion.lock().unwrap().retain(|m| m.released);
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum GuardEv {
    Takeover(Touch),
    Stop,
    Talk(bool),
    NoTalk,
    Hit(HitAction),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MouseEv {
    Move(i32, i32),
    Button(u8, bool),
    Wheel,
}

/// Pure testable hook decision state machine.
pub struct GuardCore {
    stop_combo: Combo,
    lease: Arc<Lease>,
    zones: HitZones,
    last_esc: Option<Instant>,
    swallowed: Option<u16>,
    stop_down: Option<u16>,
    talk: Option<u16>,
    talking: bool,
    cancelled_hold: bool,
    chord: Option<Chord>,
    ours: u8,
    hidden_buttons: u8,
    ball_press: Option<BallPress>,
    last_cursor: Option<(i32, i32)>,
}

impl GuardCore {
    pub fn new(stop_combo: Combo, talk: Option<Hold>, lease: Arc<Lease>, zones: HitZones) -> Self {
        let (talk_key, chord) = match talk {
            Some(Hold::Key(k)) => (Some(k), None),
            Some(Hold::Mods(m)) => (None, Some(Chord::new(m))),
            None => (None, None),
        };
        Self {
            stop_combo,
            lease,
            zones,
            last_esc: None,
            swallowed: None,
            stop_down: None,
            talk: talk_key,
            talking: false,
            cancelled_hold: false,
            chord,
            ours: 0,
            hidden_buttons: 0,
            ball_press: None,
            last_cursor: None,
        }
    }

    fn half_of_altgr(&self, vk: u16, scan: u32) -> bool {
        self.talk == Some(RIGHT_ALT) && vk == 0xA2 && scan == 0x21D
    }

    fn emergency(&self, vk: u16, held: u8) -> bool {
        let captured = self.chord.as_ref().map_or(0, Chord::captured);
        let ptt = if self.talking { self.talk.map_or(0, modifier) } else { 0 };
        let mods = held | captured | ptt;
        // PTT may have swallowed one or both modifiers before Windows saw them.
        (vk == ESC && mods & 3 == 3)
            || (self.stop_combo.mods == mods && self.stop_combo.main() == Some(vk))
    }

    fn cancel_hold(&mut self) -> bool {
        let was_held = std::mem::take(&mut self.talking);
        self.cancelled_hold |= was_held;
        was_held || self.chord.as_mut().is_some_and(Chord::cancel)
    }

    pub fn press(
        &mut self,
        (vk, scan): (u16, u32),
        down: bool,
        injected: bool,
        held: u8,
        now: Instant,
    ) -> (Vec<GuardEv>, bool, Vec<(u16, bool)>) {
        if !injected && self.half_of_altgr(vk, scan) {
            return (vec![], true, vec![]);
        }
        if !injected && self.stop_down == Some(vk) {
            if !down {
                self.stop_down = None;
            }
            return (vec![], true, vec![]);
        }
        if !injected && down && self.emergency(vk, held) {
            self.stop_down = Some(vk);
            self.last_esc = None;
            self.lease.revoke();
            let mut events = vec![GuardEv::Stop];
            if self.cancel_hold() {
                events.push(GuardEv::NoTalk);
            }
            return (events, true, vec![]);
        }
        let alone = vk == ESC || VOLUME.contains(&vk);
        let (mut step, mut held) = (crate::chord::Step::default(), held);
        if !injected {
            if let Some(c) = &mut self.chord {
                if modifier(vk) != 0 {
                    let s = c.modifier(vk, scan, down, held, now);
                    return (s.evs, s.hide, s.tell);
                }
                if down && !alone {
                    step = c.other(vk, now);
                    if !step.tell.is_empty() {
                        held |= c.known();
                    }
                }
            }
        }
        let (ev, hide) = self.key(vk, down, injected, held, now);
        if hide {
            step.tell.pop();
        }
        let stopped = ev == Some(GuardEv::Stop);
        step.evs.extend(ev);
        if stopped && self.cancel_hold() {
            step.evs.push(GuardEv::NoTalk);
        }
        (step.evs, hide || step.hide, step.tell)
    }

    pub fn key(
        &mut self,
        vk: u16,
        down: bool,
        injected: bool,
        held: u8,
        now: Instant,
    ) -> (Option<GuardEv>, bool) {
        if injected {
            self.ours = if down {
                self.ours | modifier(vk)
            } else {
                self.ours & !modifier(vk)
            };
            return (None, false);
        }
        if modifier(vk) != 0 && self.talk != Some(vk) {
            return (None, false);
        }
        self.ours &= held;
        // Push-to-talk key (e.g., F8)
        if self.talk == Some(vk) {
            if self.cancelled_hold {
                self.cancelled_hold = down;
                return (None, true);
            }
            if !down && std::mem::take(&mut self.talking) {
                return (Some(GuardEv::Talk(false)), true);
            }
            if down && (self.talking || (held & !self.ours) == 0 || self.lease.keys_held()) {
                let first = !std::mem::replace(&mut self.talking, true);
                return (first.then_some(GuardEv::Talk(true)), true);
            }
        }
        if !down {
            let hide = self.swallowed == Some(vk);
            if hide {
                self.swallowed = None;
            }
            return (None, hide);
        }
        if self.swallowed == Some(vk) {
            return (None, true);
        }
        let hide = self.lease.keys_held();
        if hide {
            self.swallowed = Some(vk);
        }
        if vk == ESC {
            let twice = self
                .last_esc
                .is_some_and(|t| now - t <= Duration::from_secs(1));
            self.last_esc = (!twice).then_some(now);
            if twice {
                self.lease.revoke();
                return (Some(GuardEv::Stop), hide);
            }
        }
        if VOLUME.contains(&vk) {
            return (None, hide);
        }
        self.lease.revoke();
        (Some(GuardEv::Takeover(Touch::Key)), hide)
    }

    pub fn mouse(
        &mut self,
        m: MouseEv,
        at: (i32, i32),
        injected: bool,
        now: Instant,
    ) -> (Option<GuardEv>, Verdict) {
        if injected {
            self.last_cursor = Some(at);
            return (None, Verdict::default());
        }
        if matches!(m, MouseEv::Move(..) | MouseEv::Button(0, false)) {
            if let Some(mut press) = self.ball_press.take() {
                self.last_cursor = Some(at);
                let threshold = ((press.orb.height() + 5) / 11).max(3) as u32;
                press.dragging |= at.0.abs_diff(press.start.0).max(at.1.abs_diff(press.start.1)) >= threshold;
                let released = m == MouseEv::Button(0, false);
                if press.dragging {
                    self.zones.move_ball(press, at, released);
                }
                if released {
                    self.hidden_buttons &= !1;
                    let click = !press.dragging && press.opens_input
                        && self.zones.at(at.0, at.1) == Some(HitAction::OpenInputBar);
                    return (click.then_some(GuardEv::Hit(HitAction::OpenInputBar)),
                        Verdict { hide: true, ..Default::default() });
                }
                // Keep passing physical motion to Windows and the existing
                // takeover guard; the application never saw the button-down.
                self.ball_press = Some(press);
            }
        }
        if let MouseEv::Button(b @ 3.., down) = m {
            let want = if b == 3 { MOUSE4 } else { MOUSE5 };
            if self.talk == Some(want) {
                let cancelled = self.cancelled_hold;
                self.cancelled_hold &= down;
                let was = std::mem::replace(&mut self.talking, down && !cancelled);
                return (
                    (!cancelled && was != down).then_some(GuardEv::Talk(down)),
                    Verdict {
                        hide: down || was || cancelled,
                        warp: None,
                        revoked_control: false,
                    },
                );
            }
        }
        match m {
            MouseEv::Move(dx, dy) => {
                self.last_cursor = Some(at);
                let v = self.lease.on_move((dx, dy), now);
                if v.revoked_control {
                    return (Some(GuardEv::Takeover(Touch::MouseDrag)), v);
                }
                (None, v)
            }
            MouseEv::Button(b, false) => {
                let hide = (self.hidden_buttons & (1 << b)) != 0;
                self.hidden_buttons &= !(1 << b);
                (
                    None,
                    Verdict {
                        hide,
                        warp: None,
                        revoked_control: false,
                    },
                )
            }
            MouseEv::Button(b, true) => {
                let hand = self.lease.home().unwrap_or(at);
                if b == 0 {
                    if let Some((hit, press)) = self.zones.press_at(hand) {
                        self.hidden_buttons |= 1;
                        self.ball_press = press;
                        if self.ball_press.is_some() {
                            self.last_cursor = Some(at);
                            return (None, Verdict { hide: true, ..Default::default() });
                        }
                        if matches!(hit, HitAction::Stop) {
                            self.lease.revoke();
                        }
                        return (
                            Some(GuardEv::Hit(hit)),
                            Verdict {
                                hide: true,
                                warp: None,
                                revoked_control: false,
                            },
                        );
                    }
                }
                let v = self.lease.on_press(now);
                (Some(GuardEv::Takeover(Touch::Button)), v)
            }
            MouseEv::Wheel => {
                let v = self.lease.on_press(now);
                (Some(GuardEv::Takeover(Touch::Wheel)), v)
            }
        }
    }
}

fn held_mods() -> u8 {
    [CTRL, ALT, SHIFT, 0x5B, 0x5C]
        .into_iter()
        .filter(|&k| unsafe { GetAsyncKeyState(k as i32) } < 0)
        .fold(0, |m, k| m | modifier(k))
}

type SinkFn = Box<dyn Fn(GuardEv)>;

thread_local! {
    static HOOK_STATE: RefCell<Option<(GuardCore, OwnWindows, Arc<AtomicU64>, SinkFn)>> = const { RefCell::new(None) };
}

unsafe extern "system" fn key_proc(code: i32, w: WPARAM, l: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        let k = unsafe { &*(l.0 as *const KBDLLHOOKSTRUCT) };
        let injected = (k.flags.0 & (LLKHF_INJECTED.0 | LLKHF_LOWER_IL_INJECTED.0)) != 0;
        let down = matches!(w.0 as u32, WM_KEYDOWN | WM_SYSKEYDOWN);
        let user_forwarded = injected && k.dwExtraInfo == USERS_EXTRA_INFO;
        let self_injected = injected && k.dwExtraInfo == EDCA_EXTRA_INFO;
        if !user_forwarded {
            let (hide, tell) = HOOK_STATE.with(|cell| {
                let mut borrow = cell.borrow_mut();
                let Some((core, own_wins, stop_gen, sink)) = borrow.as_mut() else {
                    return (false, vec![]);
                };
                let mods = held_mods();
                // While user is actively typing in our own floating input bar or copying from our reply card,
                // preserve emergency stop (Ctrl+Alt+Esc) and PTT, but do NOT trigger false UserTakeover!
                let in_own = !injected && own_wins.is_foreground_own();
                if in_own {
                    let vk = k.vkCode as u16;
                    let is_stop_combo = (down && core.emergency(vk, mods)) || core.stop_down == Some(vk);
                    let is_ptt = core.talk == Some(vk)
                        || core.chord.as_ref().is_some_and(|c| c.captured() != 0);
                    if !is_stop_combo && !is_ptt && core.swallowed != Some(vk) {
                        return (false, vec![]);
                    }
                }
                let (evs, hide, tell) = core.press(
                    (k.vkCode as u16, k.scanCode),
                    down,
                    injected || self_injected,
                    mods,
                    Instant::now(),
                );
                for ev in evs {
                    if matches!(ev, GuardEv::Stop | GuardEv::Takeover(_)) {
                        stop_gen.fetch_add(1, Ordering::SeqCst);
                    }
                    sink(ev);
                }
                (hide, tell)
            });
            if !tell.is_empty() {
                let _ = tell_user_keys(&tell);
            }
            if hide {
                return LRESULT(1);
            }
        }
    }
    unsafe { CallNextHookEx(None, code, w, l) }
}

unsafe extern "system" fn mouse_proc(code: i32, w: WPARAM, l: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        let m = unsafe { &*(l.0 as *const MSLLHOOKSTRUCT) };
        let injected = (m.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED)) != 0
            || m.dwExtraInfo == EDCA_EXTRA_INFO;
        let msg = w.0 as u32;
        let ev = match msg {
            WM_MOUSEMOVE => Some(MouseEv::Move(0, 0)),
            WM_LBUTTONDOWN => Some(MouseEv::Button(0, true)),
            WM_LBUTTONUP => Some(MouseEv::Button(0, false)),
            WM_RBUTTONDOWN => Some(MouseEv::Button(1, true)),
            WM_RBUTTONUP => Some(MouseEv::Button(1, false)),
            WM_MBUTTONDOWN => Some(MouseEv::Button(2, true)),
            WM_MBUTTONUP => Some(MouseEv::Button(2, false)),
            WM_XBUTTONDOWN | WM_XBUTTONUP => {
                let xb = (m.mouseData >> 16) as u16;
                let btn = if xb == 1 { 3 } else { 4 };
                Some(MouseEv::Button(btn, msg == WM_XBUTTONDOWN))
            }
            WM_MOUSEWHEEL | WM_MOUSEHWHEEL => Some(MouseEv::Wheel),
            _ => None,
        };
        if let Some(mev) = ev {
            let hide = HOOK_STATE.with(|cell| {
                let mut borrow = cell.borrow_mut();
                let Some((core, own_wins, stop_gen, sink)) = borrow.as_mut() else {
                    return false;
                };
                let at = (m.pt.x, m.pt.y);
                // Let normal mouse clicks/drags/scrolls inside our own floating input bar & reply card work natively!
                let releasing = matches!(mev, MouseEv::Button(_, false));
                if !injected && !releasing && core.ball_press.is_none() && own_wins.is_point_own(at.0, at.1) {
                    core.last_cursor = Some(at);
                    return false;
                }
                let adjusted = match mev {
                    MouseEv::Move(_, _) => {
                        let prev = core.last_cursor.unwrap_or(at);
                        MouseEv::Move(at.0 - prev.0, at.1 - prev.1)
                    }
                    other => other,
                };
                let (gev, verdict) = core.mouse(adjusted, at, injected, Instant::now());
                if let Some(ev) = gev {
                    if matches!(
                        ev,
                        GuardEv::Stop | GuardEv::Takeover(_) | GuardEv::Hit(HitAction::Stop)
                    ) {
                        stop_gen.fetch_add(1, Ordering::SeqCst);
                    }
                    let cancel = matches!(ev, GuardEv::Hit(HitAction::Stop)) && core.cancel_hold();
                    sink(ev);
                    if cancel {
                        sink(GuardEv::NoTalk);
                    }
                }
                verdict.hide
            });
            if hide {
                return LRESULT(1);
            }
        }
    }
    unsafe { CallNextHookEx(None, code, w, l) }
}

pub struct HookGuard {
    thread_id: u32,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl HookGuard {
    pub fn start(
        stop_combo: Combo,
        talk: Option<Hold>,
        lease: Arc<Lease>,
        zones: HitZones,
        own_wins: OwnWindows,
        stop_gen: Arc<AtomicU64>,
        on_event: impl Fn(GuardEv) + Send + 'static,
    ) -> Result<Self> {
        let (tx, rx) = std::sync::mpsc::channel::<Result<u32>>();
        let handle = std::thread::spawn(move || {
            let tid = unsafe { GetCurrentThreadId() };
            let core = GuardCore::new(stop_combo, talk, lease, zones);
            HOOK_STATE.with(|c| {
                *c.borrow_mut() = Some((core, own_wins, stop_gen, Box::new(on_event)));
            });
            let module = unsafe { GetModuleHandleW(None).ok() };
            let kh = unsafe {
                SetWindowsHookExW(WH_KEYBOARD_LL, Some(key_proc), module.map(Into::into), 0)
            };
            let mh = unsafe {
                SetWindowsHookExW(WH_MOUSE_LL, Some(mouse_proc), module.map(Into::into), 0)
            };
            match (kh, mh) {
                (Ok(kh), Ok(mh)) => {
                    let mut msg = MSG::default();
                    // Create the thread queue before announcing success. An immediate
                    // close must be able to post WM_QUIT and release both hooks.
                    let _ = unsafe { PeekMessageW(&mut msg, None, 0, 0, PM_NOREMOVE) };
                    let connected = tx.send(Ok(tid)).is_ok();
                    while connected && unsafe { GetMessageW(&mut msg, None, 0, 0) }.0 > 0 {
                        let _ = unsafe { TranslateMessage(&msg) };
                        unsafe { DispatchMessageW(&msg) };
                    }
                    let _ = unsafe { UnhookWindowsHookEx(mh) };
                    let _ = unsafe { UnhookWindowsHookEx(kh) };
                }
                (kh_res, mh_res) => {
                    if let Ok(kh) = kh_res {
                        let _ = unsafe { UnhookWindowsHookEx(kh) };
                    }
                    if let Ok(mh) = mh_res {
                        let _ = unsafe { UnhookWindowsHookEx(mh) };
                    }
                    let _ = tx.send(Err(anyhow!("failed to install low-level hooks")));
                }
            }
            HOOK_STATE.with(|c| {
                if let Some((core, ..)) = c.borrow_mut().take() {
                    core.zones.cancel_drag();
                }
            });
        });
        let tid = rx
            .recv_timeout(Duration::from_secs(2))
            .map_err(|_| anyhow!("hook thread startup timeout"))??;
        Ok(Self {
            thread_id: tid,
            handle: Some(handle),
        })
    }
}

impl Drop for HookGuard {
    fn drop(&mut self) {
        if self.thread_id != 0 {
            let _ = unsafe { PostThreadMessageW(self.thread_id, WM_QUIT, WPARAM(0), LPARAM(0)) };
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::keys::F8;

    #[test]
    fn hold_has_one_press_and_no_late_release_after_stop() {
        let lease = Arc::new(Lease::default());
        let mut core = GuardCore::new(Combo::parse("Ctrl+F12").unwrap(), Some(Hold::Key(F8)), lease.clone(), HitZones::default());
        let t = Instant::now();
        assert!(core.press((F8, 0), true, true, 0, t).0.is_empty());
        assert_eq!(core.press((F8, 0), true, false, 0, t).0, vec![GuardEv::Talk(true)]);
        let later = t + Duration::from_secs(8);
        assert!(core.press((F8, 0), true, false, 0, later).0.is_empty());
        assert_eq!(core.press((ESC, 0), true, false, 3, later).0, vec![GuardEv::Stop, GuardEv::NoTalk]);
        assert!(lease.is_revoked());
        assert!(core.press((ESC, 0), false, false, 0, later).1);
        for down in [true, false] {
            let (events, hide, _) = core.press((F8, 0), down, false, 0, later);
            assert!(hide && events.is_empty());
        }
        assert_eq!(core.press((F8, 0), true, false, 0, later).0, vec![GuardEv::Talk(true)]);
    }

    #[test]
    fn emergency_remains_available_when_ptt_owns_modifiers() {
        let mut core = GuardCore::new(Combo::parse("Ctrl+Alt+Esc").unwrap(), Some(Hold::Mods(3)), Arc::default(), HitZones::default());
        let t = Instant::now();
        core.press((CTRL, 0), true, false, 0, t);
        assert_eq!(core.press((ALT, 0), true, false, 1, t).0, vec![GuardEv::Talk(true)]);
        assert_eq!(core.press((ESC, 0), true, false, 0, t).0, vec![GuardEv::Stop, GuardEv::NoTalk]);
        for vk in [ALT, CTRL] {
            assert!(core.press((vk, 0), false, false, 0, t).0.is_empty());
        }
    }

    #[test]
    fn f8_ptt_ctrl_alt_esc_stop_and_hit_zones_work() {
        let lease = Arc::new(Lease::default());
        let zones = HitZones::default();
        zones.set_all(vec![
            (
                HitAction::Stop,
                RectPx {
                    left: 900,
                    top: 10,
                    right: 980,
                    bottom: 44,
                },
            ),
            (
                HitAction::CardCopy("c1".into()),
                RectPx {
                    left: 300,
                    top: 300,
                    right: 360,
                    bottom: 330,
                },
            ),
        ]);
        let stop = Combo::parse("Ctrl+Alt+Esc").unwrap();
        let mut core = GuardCore::new(stop, Some(Hold::Key(F8)), lease.clone(), zones);
        let now = Instant::now();

        // Press & release F8
        let (evs, hide, _) = core.press((F8, 0), true, false, 0, now);
        assert_eq!(evs, vec![GuardEv::Talk(true)]);
        assert!(hide);
        let (evs, hide, _) = core.press((F8, 0), false, false, 0, now + Duration::from_millis(200));
        assert_eq!(evs, vec![GuardEv::Talk(false)]);
        assert!(hide);

        // Ctrl+Alt+Esc always triggers Stop
        let (evs, hide, _) = core.press((ESC, 0), true, false, 3, now + Duration::from_millis(300));
        assert_eq!(evs, vec![GuardEv::Stop]);
        assert!(hide);

        // Clicking stop button intercepts click without takeover
        let (ev, v) = core.mouse(MouseEv::Button(0, true), (920, 20), false, now);
        assert_eq!(ev, Some(GuardEv::Hit(HitAction::Stop)));
        assert!(v.hide);

        // Clicking copy on reply card intercepts click without stealing focus
        let (ev, v) = core.mouse(MouseEv::Button(0, true), (320, 315), false, now);
        assert_eq!(ev, Some(GuardEv::Hit(HitAction::CardCopy("c1".into()))));
        assert!(v.hide);

        // Clicking outside overlay triggers immediate Takeover
        let (ev, _) = core.mouse(MouseEv::Button(0, true), (50, 50), false, now);
        assert_eq!(ev, Some(GuardEv::Takeover(Touch::Button)));
    }
}
