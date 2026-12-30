//! EDCA Skydive Trimmed Windows Executor Process.
//!
//! Strictly local execution & overlay sidecar derived from SayHand commit
//! `7e628357a21cf06a6713ba03131ba428dfce9b7b` (MIT):
//! - Zero networking / zero cloud accounts / zero memory DB / zero autostart.
//! - Communicates with EDCA Desktop over a user-scoped Windows Named Pipe (`--pipe`)
//!   or stdio (`--stdio`) using whitelisted JSON-Lines envelopes.
//! - Disconnect, TTL expiry, replay, focus drift, Ctrl+Alt+Esc, Stop button, or physical
//!   mouse/keyboard takeover immediately aborts active execution and releases all held keys.

#![allow(dead_code)]
mod chord;
mod displays;
mod dock_style;
mod floating_dock;
mod input;
mod input_hook;
mod keys;
mod overlay_ui;
mod paper_capture;
mod paper_ocr;
mod phrases;
mod pipe_ipc;
mod pointer_lease;
mod protocol;
mod uia_observe;

use crate::displays::{enable_per_monitor_dpi, list as list_displays};
use crate::floating_dock::{DockCardSpec, FloatingDockController, InputBarSpec, MicMode};
use crate::input::{
    execute_click, execute_move, execute_scroll_steps, execute_shortcut, execute_type_unicode,
    focus_window_verified, real_foreground, Button, InputSink, RealInput, SimState, SimulatedInput,
};
use crate::input_hook::{GuardEv, HitAction, HitZones, HookGuard, OwnWindows};
use crate::keys::{to_hold, Combo};
use crate::overlay_ui::{copy_to_clipboard, BallState, OverlayController, ReplyCardState};
use crate::pipe_ipc::UserScopedPipe;
use crate::pointer_lease::Lease;
use crate::protocol::{
    now_unix_ms, AnnotationSpec, AppActivation, Command, EnvelopeGuard, HostEvent, RequestEnvelope,
    ResponseEnvelope,
};
use crate::uia_observe::{
    capture_authorized_region, observe_window, read_focused_text, read_focused_text_after_type,
    set_control_text_direct,
};
use anyhow::Result;
use serde_json::{json, Value};
use std::io::{self, BufRead, Write};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

struct ExecutorEngine {
    sim_mode: bool,
    guard: EnvelopeGuard,
    stop_gen: Arc<AtomicU64>,
    lease: Arc<Lease>,
    zones: HitZones,
    own_windows: OwnWindows,
    overlay: OverlayController,
    dock: FloatingDockController,
    sink: Box<dyn InputSink>,
    sim_state: Option<Arc<Mutex<SimState>>>,
    frame_counter: u64,
    ptt_hotkey: String,
    stop_hotkey: String,
    allowed_hwnds: Vec<u64>,
    allowed_apps: Vec<String>,
    screen_on_request: bool,
    foreground_control: bool,
    // A completed foreground identity check or screen read can only grant passive overlays.
    last_screen: Option<(u64, u32, u64)>,
    continuous_watch: bool,
    hook: Option<HookGuard>,
    event_sink: Arc<dyn Fn(HostEvent) + Send + Sync>,
    /// Stores only the last typed text in RAM for verified single-turn replacement.
    last_written_text: String,
}

impl ExecutorEngine {
    fn new(
        sim_mode: bool,
        event_sink: Arc<dyn Fn(HostEvent) + Send + Sync>,
    ) -> Self {
        let stop_gen = Arc::new(AtomicU64::new(1));
        let lease = Arc::new(Lease::default());
        let zones = HitZones::default();
        let own_windows = OwnWindows::default();
        let overlay = OverlayController::start(sim_mode, zones.clone(), event_sink.clone());
        let dock = FloatingDockController::start(sim_mode, own_windows.clone(), event_sink.clone());
        let (sink, sim_state): (Box<dyn InputSink>, Option<Arc<Mutex<SimState>>>) = if sim_mode {
            let st = Arc::new(Mutex::new(SimState {
                cursor: (200, 200),
                foreground: 1001,
                ..Default::default()
            }));
            (Box::new(SimulatedInput::new(st.clone())), Some(st))
        } else {
            (Box::new(RealInput::default()), None)
        };

        Self {
            sim_mode,
            guard: EnvelopeGuard::default(),
            stop_gen,
            lease,
            zones,
            own_windows,
            overlay,
            dock,
            sink,
            sim_state,
            frame_counter: 0,
            ptt_hotkey: "F8".into(),
            stop_hotkey: "Ctrl+Alt+Esc".into(),
            allowed_hwnds: Vec::new(),
            allowed_apps: Vec::new(),
            screen_on_request: false,
            foreground_control: false,
            last_screen: None,
            continuous_watch: false,
            hook: None,
            event_sink,
            last_written_text: String::new(),
        }
    }

    fn install_hooks(&mut self) -> bool {
        self.hook = None;
        if self.sim_mode {
            return false;
        }
        let stop_combo = Combo::parse(&self.stop_hotkey)
            .unwrap_or_else(|_| Combo::parse("Ctrl+Alt+Esc").unwrap());
        let hold = to_hold(&self.ptt_hotkey);
        let ptt_name = self.ptt_hotkey.clone();
        let stop_gen = self.stop_gen.clone();
        let output = self.event_sink.clone();
        // A slow IPC reader must never block the Windows low-level hook thread.
        // Revocation stays synchronous; only event serialization runs off-thread.
        let (tx, rx) = std::sync::mpsc::channel::<HostEvent>();
        std::thread::spawn(move || {
            for event in rx {
                output(event);
            }
        });
        let sink = move |event| { let _ = tx.send(event); };
        let res = HookGuard::start(
            stop_combo,
            hold,
            self.lease.clone(),
            self.zones.clone(),
            self.own_windows.clone(),
            stop_gen.clone(),
            move |ev| {
                let ts_ms = now_unix_ms();
                match ev {
                    GuardEv::Talk(active) => sink(HostEvent::TalkState {
                        active,
                        hotkey: ptt_name.clone(),
                        ts_ms,
                    }),
                    GuardEv::NoTalk => sink(HostEvent::TalkCancelled { ts_ms }),
                    GuardEv::Stop => sink(HostEvent::EmergencyStop {
                        reason: "emergency_hotkey".into(),
                        ts_ms,
                        stop_gen: stop_gen.load(Ordering::SeqCst),
                    }),
                    GuardEv::Takeover(touch) => sink(HostEvent::UserTakeover {
                        touch: touch.as_str().into(),
                        ts_ms,
                        stop_gen: stop_gen.load(Ordering::SeqCst),
                    }),
                    GuardEv::Hit(hit) => match hit {
                        HitAction::Stop => sink(HostEvent::EmergencyStop {
                            reason: "overlay_stop_button".into(),
                            ts_ms,
                            stop_gen: stop_gen.load(Ordering::SeqCst),
                        }),
                        HitAction::Inactive | HitAction::BallGrip => {}
                        HitAction::ContinuousOff => sink(HostEvent::BallAction {
                            action: "continuous_off".into(),
                            ts_ms,
                        }),
                        HitAction::OpenInputBar => sink(HostEvent::BallAction {
                            action: "open_input".into(),
                            ts_ms,
                        }),
                        HitAction::HideBall => sink(HostEvent::BallAction {
                            action: "hide".into(),
                            ts_ms,
                        }),
                        HitAction::QuickFix(id) => sink(HostEvent::QuickAction {
                            action_id: id,
                            ts_ms,
                        }),
                        HitAction::CardPin(id) => sink(HostEvent::CardAction {
                            card_id: id,
                            action: "pin".into(),
                            ts_ms,
                        }),
                        HitAction::CardCopy(id) => sink(HostEvent::CardAction {
                            card_id: id,
                            action: "copy".into(),
                            ts_ms,
                        }),
                        HitAction::CardClose(id) => sink(HostEvent::CardAction {
                            card_id: id,
                            action: "close".into(),
                            ts_ms,
                        }),
                        HitAction::CardConfirm(id) => sink(HostEvent::CardAction {
                            card_id: id,
                            action: "confirm".into(),
                            ts_ms,
                        }),
                        HitAction::CardReject(id) => sink(HostEvent::CardAction {
                            card_id: id,
                            action: "reject".into(),
                            ts_ms,
                        }),
                    },
                }
            },
        );
        match res {
            Ok(h) => {
                self.hook = Some(h);
                hold.is_none()
            }
            Err(_) => true, // conflict / unavailable
        }
    }

    fn stop_everything(&mut self, reason: &str) -> u64 {
        self.last_screen = None;
        let g = self.stop_gen.fetch_add(1, Ordering::SeqCst) + 1;
        self.lease.revoke();
        self.sink.release_all();
        self.dock.clear(true);
        self.dock.update_mic(self.dock.mic_mode().after_stop());
        self.overlay.update(|m| {
            m.annotations.clear();
            if m.reply_card.as_ref().is_some_and(|c| !c.pinned || c.confirm_action_id.is_some() || c.action_btn_id.is_some()) {
                m.reply_card = None;
            }
            m.ball.transcript.clear();
            m.ball.action_btn_id = None;
            m.ball.action_btn_label = None;
            m.ball.state = "stopped".into();
            m.ball.action_label = if reason.starts_with("user_takeover_") {
                "已交还控制，等待下一条指令".into()
            } else {
                "本次操作已停止".into()
            };
        });
        g
    }

    fn current_fg(&self) -> u64 {
        if let Some(st) = &self.sim_state {
            st.lock().unwrap().foreground
        } else {
            real_foreground()
        }
    }

    fn activate_app(&self, target: &AppActivation, gen: u64, expiry: u64) -> Result<Value, &'static str> {
        if !self.foreground_control || !target.is_known_app() {
            return Err("activation_not_authorized");
        }
        if self.continuous_watch { return Err("continuous_watch_only_allows_point_and_move"); }
        if !self.sim_mode && self.hook.is_none() { return Err("input_guard_unavailable"); }
        let verify = || {
            if let Some(sim) = &self.sim_state {
                if target.hwnd != 1001 || target.expected_pid != 4242 || target.app_name != "notepad.exe" {
                    return Err("target_window_changed");
                }
                if sim.lock().unwrap().elevated { return Err("elevated_window_forbidden"); }
            } else {
                paper_capture::activation_window(target)?;
            }
            if now_unix_ms() > expiry { return Err("request_expired"); }
            if self.stop_gen.load(Ordering::SeqCst) != gen { return Err("stale_stop_generation"); }
            Ok(())
        };
        if let Some(sim) = &self.sim_state {
            verify()?;
            sim.lock().unwrap().foreground = target.hwnd;
            verify()?;
        } else {
            input::activate_window_verified(target, verify)?;
        }
        if self.current_fg() != target.hwnd { return Err("focus_restore_failed"); }
        Ok(json!({"focused":true, "hwnd":target.hwnd, "pid":target.expected_pid,
            "app_name":target.app_name, "stop_gen":gen}))
    }

    fn verify_target(&self, req: &RequestEnvelope, gen: u64) -> Result<Option<uia_observe::ObservedControl>, &'static str> {
        if matches!(req.command, Command::OverlayStyle(_)) && req.expected_stop_gen.is_some_and(|g| g != gen) {
            return Err("stale_stop_generation");
        }
        if matches!(req.command, Command::ActivateApp(_)) {
            // This command never adds the target to either authorization list.
            if req.expected_stop_gen != Some(gen) { return Err("stale_stop_generation"); }
            return Ok(None);
        }
        let mut screen_only = false;
        let point = match req.command {
            Command::PointControl { x, y, expected_pid }
            | Command::MoveCursor { x, y, expected_pid: Some(expected_pid), .. }
            | Command::ClickAt { x, y, expected_pid: Some(expected_pid), .. }
            | Command::ScrollSteps { x, y, expected_pid: Some(expected_pid), .. } => Some((x, y, expected_pid)),
            _ => None,
        };
        let (hwnd, needs_hook) = match &req.command {
            Command::CaptureRegion { preview_only: true, whole_screen: false, .. } =>
                return Err("capture_not_authorized"),
            Command::CaptureRegion { hwnd, authorized, reading_pid, whole_screen: true, .. } => {
                if !self.screen_on_request || !authorized || !reading_pid.is_some_and(|pid| pid > 0) {
                    return Err("capture_not_authorized");
                }
                if *hwnd == 0 || *hwnd != req.window_hwnd || *hwnd != self.current_fg() {
                    return Err("foreground_window_changed");
                }
                if self.sim_state.as_ref().is_some_and(|s| s.lock().unwrap().elevated) {
                    return Err("elevated_window_forbidden");
                }
                screen_only = true;
                (*hwnd, false)
            }
            Command::OverlayAnnotate { .. } | Command::OverlayReplyCard { .. }
                if req.window_hwnd != 0 => (req.window_hwnd, false),
            Command::CaptureRegion { hwnd, reading_pid: Some(_), .. } if *hwnd != req.window_hwnd =>
                return Err("foreground_window_changed"),
            Command::FocusWindow { hwnd } => (*hwnd, true),
            Command::PointControl { .. } => (req.window_hwnd, false),
            Command::MoveCursor { .. } | Command::ClickAt { .. } | Command::ScrollSteps { .. } => (req.window_hwnd, true),
            Command::TypeUnicode { expect_hwnd, .. }
            | Command::ReplaceLastUtterance { expect_hwnd, .. }
            | Command::PressShortcut { expect_hwnd, .. } => {
                if *expect_hwnd != req.window_hwnd {
                    return Err("foreground_window_changed");
                }
                (*expect_hwnd, true)
            }
            Command::ReadFocusText { hwnd, .. } | Command::CaptureRegion { hwnd, authorized: true, .. } => (*hwnd, false),
            _ => return Ok(None),
        };
        if point.is_some() && req.expected_stop_gen.is_none() { return Err("missing_stop_generation"); }
        if req.expected_stop_gen.is_some_and(|expected| expected != gen) {
            return Err("stale_stop_generation");
        }
        if needs_hook && !self.sim_mode && self.hook.is_none() {
            return Err("input_guard_unavailable");
        }
        if hwnd == 0 {
            return Err("invalid_target_hwnd");
        }
        if screen_only || !self.allowed_hwnds.contains(&hwnd) {
            let (pid, app) = if self.sim_mode {
                (4242, String::from("notepad.exe"))
            } else {
                let h = windows::Win32::Foundation::HWND(hwnd as *mut core::ffi::c_void);
                crate::uia_observe::window_process_info(h)
            };
            if let Command::CaptureRegion { reading_pid: Some(expected), .. } = &req.command {
                if *expected != pid || pid == 0 { return Err("foreground_window_changed"); }
            }
            let passive_overlay = self.screen_on_request
                && self.last_screen == Some((hwnd, pid, gen)) && self.current_fg() == hwnd
                && matches!(&req.command, Command::OverlayAnnotate { .. } | Command::OverlayReplyCard {
                    confirm_action_id: None, action_btn_id: None, ..
                });
            let pointer_only = self.foreground_control && point.is_some();
            if app.is_empty() || !(screen_only || passive_overlay || pointer_only || self.allowed_apps.contains(&app)) {
                return Err("app_not_in_session_whitelist");
            }
        }
        let control = if let Some((x, y, pid)) = point {
            if pid == 0 || hwnd != self.current_fg() { return Err("foreground_window_changed"); }
            let ctrl = self.sink.inspect_point(hwnd, pid, x, y)?;
            if matches!(req.command, Command::ClickAt { .. }) && ctrl.risk_level != "safe" {
                return Err("unsafe_click_target");
            }
            if now_unix_ms() > req.expires_at_ms { return Err("request_expired"); }
            if self.current_fg() != hwnd { return Err("foreground_window_changed"); }
            Some(ctrl)
        } else { None };
        if self.stop_gen.load(Ordering::SeqCst) != gen {
            return Err("stale_stop_generation");
        }
        Ok(control)
    }

    fn handle_request(&mut self, req: RequestEnvelope) -> (ResponseEnvelope, bool) {
        let t0 = Instant::now();
        let gen = self.stop_gen.load(Ordering::SeqCst);
        let now = now_unix_ms();
        let fg = self.current_fg();

        let verified = match self.guard.validate(&req, now, fg, !self.sim_mode)
            .and_then(|_| self.verify_target(&req, gen)) {
            Ok(verified) => verified,
            Err(code) => return (
                ResponseEnvelope {
                    ok: false,
                    action_id: req.action_id,
                    session_id: req.session_id,
                    frame_id: self.frame_counter,
                    elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
                    error_code: Some(code.into()),
                    data: None,
                },
                false,
            ),
        };

        let action_id = req.action_id.clone();
        let session_id = req.session_id.clone();
        let mut should_exit = false;

        let result: Result<Value, String> = match req.command {
            Command::Ping => Ok(json!({
                "pong": true,
                "sim_mode": self.sim_mode,
                "stop_gen": self.stop_gen.load(Ordering::SeqCst),
                "displays": list_displays(),
                "cursor": self.sink.cursor(),
                "foreground_hwnd": fg,
            })),
            Command::SessionBind {
                allowed_hwnds,
                allowed_apps,
                screen_on_request,
                foreground_control,
                ptt_hotkey,
                stop_hotkey,
                continuous_watch,
            } => {
                let reuse_hooks = self.hook.is_some() && self.ptt_hotkey == ptt_hotkey
                    && self.stop_hotkey == stop_hotkey && self.guard.active_session_id == req.session_id;
                self.guard.bind_session(&req.session_id);
                self.allowed_hwnds = allowed_hwnds;
                self.allowed_apps = allowed_apps.into_iter().map(|s| s.to_lowercase()).collect();
                self.screen_on_request = screen_on_request;
                self.foreground_control = foreground_control;
                self.last_screen = None;
                self.ptt_hotkey = ptt_hotkey;
                self.stop_hotkey = stop_hotkey;
                self.continuous_watch = continuous_watch;
                self.lease.reset_for_new_turn();
                let hotkey_conflict = if reuse_hooks { to_hold(&self.ptt_hotkey).is_none() } else { self.install_hooks() };
                Ok(json!({
                    "bound": true,
                    "stop_gen": self.stop_gen.load(Ordering::SeqCst),
                    "session_id": req.session_id,
                    "ptt_hotkey": self.ptt_hotkey,
                    "stop_hotkey": self.stop_hotkey,
                    "hotkey_conflict": hotkey_conflict,
                    "displays": list_displays(),
                    "continuous_watch": self.continuous_watch,
                    "foreground_control": self.foreground_control,
                }))
            }
            Command::SessionReset => {
                self.stop_everything("session_reset");
                self.dock.update_mic(MicMode::Unavailable);
                self.guard.bind_session("");
                self.allowed_hwnds.clear();
                self.allowed_apps.clear();
                self.screen_on_request = false;
                self.foreground_control = false;
                self.last_screen = None;
                self.hook = None;
                self.overlay.update(|m| {
                    m.ball.visible = false;
                    m.annotations.clear();
                    m.reply_card = None;
                });
                self.dock.update_input_bar(InputBarSpec {
                    visible: false,
                    ..Default::default()
                });
                self.dock.clear(false);
                Ok(json!({ "reset": true }))
            }
            Command::PointControl { expected_pid, .. } => {
                if let Some(ctrl) = verified {
                    let mut control = json!(ctrl);
                    control["control_type"] = json!(ctrl.role);
                    Ok(json!({"hwnd":req.window_hwnd, "pid":expected_pid, "stop_gen":gen, "control":control}))
                } else {
                    Err("point_control_unavailable".into())
                }
            }
            Command::ObserveUia { hwnd, max_controls, reading } => {
                self.frame_counter += 1;
                if self.sim_mode {
                    let displays = list_displays();
                    let d = displays[0];
                    let clicked = self.sim_state.as_ref().and_then(|s| s.lock().unwrap().clicks.last().copied());
                    Ok(json!({
                        "hwnd": if hwnd != 0 { hwnd } else { fg },
                        "pid": 4242,
                        "app_name": "notepad.exe",
                        "window_class": "Notepad",
                        "window_rect": { "left": 100, "top": 100, "right": 1300, "bottom": 850 },
                        "display_index": 0,
                        "dpi": d.dpi,
                        "scale": d.scale,
                        "frame_id": self.frame_counter,
                        "is_elevated": false,
                        "is_sensitive_window": false,
                        "blocked_reason": null,
                        "controls": [
                            {
                                "control_id": "ctrl_1",
                                "name": "右边的搜索框",
                                "role": "search",
                                "class_name": "Edit",
                                "rect": { "left": 860, "top": 140, "right": 1220, "bottom": 184 },
                                "hwnd": 2001,
                                "is_password": false,
                                "is_enabled": true,
                                "has_focus": matches!(clicked, Some((860..=1220, 140..=184, _))),
                                "is_sensitive": false,
                                "risk_level": "safe",
                                "value_preview_len": 0
                            },
                            {
                                "control_id": "ctrl_2",
                                "name": "同步按钮",
                                "role": "button",
                                "class_name": "Button",
                                "rect": { "left": 700, "top": 140, "right": 820, "bottom": 184 },
                                "hwnd": 2002,
                                "is_password": false,
                                "is_enabled": true,
                                "has_focus": matches!(clicked, Some((700..=820, 140..=184, _))),
                                "is_sensitive": false,
                                "risk_level": "safe",
                                "value_preview_len": 0
                            }
                        ]
                    }))
                } else {
                    let snap = if reading {
                        uia_observe::observe_reading_window(hwnd, max_controls, self.frame_counter)
                    } else {
                        observe_window(hwnd, max_controls, self.frame_counter)
                    };
                    serde_json::to_value(snap).map_err(|_| "serialize_failed".into())
                }.map(|mut data| {
                    if self.sim_mode {
                        if let Some(controls) = data["controls"].as_array_mut() {
                            controls.truncate(max_controls);
                        }
                        data["monitor_work_rect"] = json!({"left":0,"top":0,"right":1920,"bottom":1040});
                        data["monitor_rect"] = json!({"left":0,"top":0,"right":1920,"bottom":1080});
                    } else if let Ok(r) = serde_json::from_value(data["window_rect"].clone()) {
                        if let Some(display) = paper_capture::monitor_for(r, &list_displays()) {
                            data["monitor_work_rect"] = json!(display.work);
                            data["monitor_rect"] = json!(display.bounds());
                        }
                    }
                    if max_controls == 0 {
                        let pid = data["pid"].as_u64().unwrap_or_default() as u32;
                        if self.screen_on_request && fg != 0 && data["hwnd"] == fg
                            && self.current_fg() == fg && pid != 0 && data["blocked_reason"].is_null()
                            && !paper_capture::forbidden_app(data["app_name"].as_str().unwrap_or_default())
                        {
                            self.last_screen = Some((fg, pid, gen));
                        }
                    }
                    data["stop_gen"] = json!(gen);
                    data
                })
            }
            Command::CaptureRegion {
                hwnd,
                rect,
                authorized,
                max_dim,
                reading_pid,
                whole_screen,
                preview_only,
            } => {
                self.last_screen = None;
                if !authorized {
                    Err("capture_not_authorized".into())
                } else {
                    self.frame_counter += 1;
                    if self.sim_mode && whole_screen && rect != (displays::RectPx {
                        left: 100, top: 100, right: 1300, bottom: 850,
                    }) {
                        Err("foreground_window_changed".into())
                    } else if self.sim_mode && preview_only {
                        let rect = displays::RectPx { left: 0, top: 0, right: 1920, bottom: 1080 };
                        Ok(paper_capture::preview(hwnd, rect, false, 192, 108, &vec![0; 192 * 108 * 4]))
                    } else if self.sim_mode {
                        let rect = if whole_screen {
                            displays::RectPx { left: 0, top: 0, right: 1920, bottom: 1080 }
                        } else { rect };
                        Ok(json!({
                            "hwnd": hwnd,
                            "frame_id": self.frame_counter,
                            "rect": rect,
                            "reading_ocr_unavailable": whole_screen,
                            "reading_window_only": false,
                            "width": rect.width().max(1),
                            "height": rect.height().max(1),
                            "dpi": 96,
                            "image_bmp_base64": ""
                        }))
                    } else {
                        let capture = if whole_screen {
                            paper_capture::capture_screen(hwnd, reading_pid.unwrap_or(0), rect, max_dim,
                                self.stop_gen.clone(), gen, preview_only)
                        } else if let Some(pid) = reading_pid {
                            paper_capture::capture(hwnd, pid, rect, max_dim, &self.stop_gen, gen)
                                .map(|(r, data)| (r, data, false))
                        } else {
                            capture_authorized_region(rect, authorized, max_dim)
                                .map(|data| (rect, data, false))
                        };
                        capture
                            .and_then(|(rect, (w, h, dpi, b64), window_only)| {
                                if preview_only {
                                    return paper_capture::preview_bitmap(hwnd, rect, window_only, w, h, &b64);
                                }
                                let mut lines = Vec::new();
                                let mut ocr_unavailable = false;
                                if reading_pid.is_some() {
                                    // Keep WinRT isolated from the input/overlay apartment. A slow
                                    // local recognizer must never hold the executor indefinitely.
                                    let (tx, rx) = std::sync::mpsc::sync_channel(1);
                                    let pixels = b64.clone();
                                    let _ = std::thread::Builder::new().name("paper-ocr".into()).spawn(move || {
                                        let _ = tx.send(paper_ocr::read_lines_checked(&pixels, rect));
                                    });
                                    let budget_ms = if whole_screen { 1950 } else { 620 };
                                    match rx.recv_timeout(std::time::Duration::from_millis(budget_ms)) {
                                        Ok(Some(results)) => lines = results,
                                        _ => ocr_unavailable = true,
                                    }
                                }
                                if whole_screen && lines.iter().any(|l| l["blocked"] == true) {
                                    return Err("sensitive_control_forbidden");
                                }
                                Ok(json!({
                                    "hwnd": hwnd,
                                    "reading_lines": lines,
                                    "reading_window_only": window_only,
                                    "reading_ocr_unavailable": ocr_unavailable,
                                    "frame_id": self.frame_counter,
                                    "rect": rect,
                                    "width": w,
                                    "height": h,
                                    "dpi": dpi,
                                    "image_bmp_base64": b64,
                                }))
                            })
                            .map_err(String::from)
                    }
                    .and_then(|data| {
                        if let Some(pid) = reading_pid.filter(|_| whole_screen) {
                            if self.current_fg() != hwnd || self.stop_gen.load(Ordering::SeqCst) != gen {
                                return Err("foreground_window_changed".into());
                            }
                            self.last_screen = Some((hwnd, pid, gen));
                        }
                        Ok(data)
                    })
                }
            }
            Command::ReadFocusText { hwnd, control_hwnd } => {
                let text = if let Some(st) = &self.sim_state {
                    Some(st.lock().unwrap().typed_text.clone())
                } else {
                    read_focused_text(hwnd, control_hwnd)
                };
                match text {
                    Some(t) => Ok(json!({ "text": t, "text_len": t.chars().count() })),
                    None => Err("readback_unavailable".into()),
                }
            }
            Command::OverlayBall {
                visible,
                state,
                transcript,
                action_label,
                show_stop,
                continuous_mic,
                display_index,
                position,
                compact_idle,
                action_btn_id,
                action_btn_label,
            } => {
                self.dock.update_mic(MicMode::from_ball(
                    !self.ptt_hotkey.is_empty(), continuous_mic, &state,
                ));
                let layout = self.overlay.update(|m| {
                    m.ball = BallState {
                        visible,
                        state,
                        transcript,
                        action_label,
                        show_stop,
                        continuous_mic,
                        display_index,
                        position,
                        compact_idle,
                        action_btn_id,
                        action_btn_label,
                    };
                });
                Ok(json!({
                    "visible": visible,
                    "has_stop_zone": layout.as_ref().and_then(|l| l.stop_rect).is_some(),
                    "compact": layout.as_ref().is_some_and(|l| l.ball_compact),
                    "orb_rect": layout.as_ref().and_then(|l| l.orb_rect),
                    "ball_rect": layout.as_ref().and_then(|l| l.ball_rect),
                }))
            }
            Command::OverlayInputBar {
                visible,
                focus,
                placeholder,
                saved_x,
                saved_y,
                saved_width,
                status_text,
                status_level,
                action_btn_id,
                action_btn_label,
                display_index,
            } => {
                let spec = InputBarSpec {
                    visible,
                    focus,
                    placeholder: if placeholder.is_empty() {
                        InputBarSpec::default().placeholder
                    } else {
                        placeholder
                    },
                    saved_x,
                    saved_y,
                    saved_width,
                    status_text,
                    status_level: if status_level.is_empty() {
                        "info".into()
                    } else {
                        status_level
                    },
                    action_btn_id,
                    action_btn_label,
                    display_index,
                };
                let bar_rect = self.dock.update_input_bar(spec);
                Ok(json!({
                    "visible": visible,
                    "bar_rect": bar_rect,
                }))
            }
            Command::OverlayStyle(request) => self.dock.apply_style(request).map_err(String::from),
            Command::OverlayMoveCard { card_id, direction, pixels } => {
                self.dock.move_reply_card(&card_id, &direction, pixels.clamp(0, 2000))
                    .map(|rect| json!({"card_rect": rect}))
                    .ok_or_else(|| "no_movable_card".into())
            }
            Command::OverlayResetPositions => {
                self.dock.reset_card_position();
                self.overlay.update(|m| { m.ball.position = None; });
                Ok(json!({ "reset": true }))
            }
            Command::OverlayAnnotate { annotations } => {
                let count = annotations.len();
                self.overlay.update(|m| {
                    m.annotations = annotations;
                });
                Ok(json!({ "annotations_count": count }))
            }
            Command::OverlayReplyCard {
                card_id,
                position,
                anchor_rect,
                title,
                body,
                pinned,
                copyable,
                diff_before,
                diff_after,
                confirm_action_id,
                streaming,
                expanded,
                status_badge,
                action_btn_id,
                action_btn_label,
            } => {
                let dock_spec = DockCardSpec {
                    card_id: card_id.clone(),
                    position,
                    anchor_rect,
                    title: title.clone(),
                    body: body.clone(),
                    pinned,
                    copyable,
                    diff_before: diff_before.clone(),
                    diff_after: diff_after.clone(),
                    confirm_action_id: confirm_action_id.clone(),
                    streaming,
                    expanded,
                    status_badge: status_badge.clone(),
                    action_btn_id: action_btn_id.clone(),
                    action_btn_label: action_btn_label.clone(),
                };
                // In real mode, interactive selectable/scrollable Reply Card lives in FloatingDockController
                // (never duplicated onto the click-through D2D overlay); in sim_mode keep D2D layout parity.
                if self.sim_mode {
                    self.overlay.update(|m| {
                        m.reply_card = Some(ReplyCardState {
                            card_id: card_id.clone(),
                            position,
                            anchor_rect,
                            title,
                            body,
                            pinned,
                            copyable,
                            diff_before,
                            diff_after,
                            confirm_action_id,
                            streaming,
                            expanded,
                            status_badge,
                            action_btn_id,
                            action_btn_label,
                        });
                    });
                } else {
                    self.overlay.update(|m| {
                        m.reply_card = None;
                    });
                }
                // The same calculation accounts for the input bar in both modes.
                let card_rect = self.dock.set_reply_card(Some(dock_spec));
                Ok(json!({
                    "card_id": card_id,
                    "card_rect": card_rect,
                }))
            }
            Command::OverlayClear { keep_pinned } => {
                self.overlay.update(|m| {
                    m.annotations.clear();
                    if !keep_pinned || m.reply_card.as_ref().is_none_or(|c| !c.pinned || c.confirm_action_id.is_some() || c.action_btn_id.is_some()) {
                        m.reply_card = None;
                    }
                });
                self.dock.clear(keep_pinned);
                Ok(json!({ "cleared": true }))
            }
            Command::ActivateApp(target) => {
                self.activate_app(&target, gen, req.expires_at_ms).map_err(String::from)
            }
            Command::FocusWindow { hwnd } => {
                if self.sim_mode {
                    if let Some(st) = &self.sim_state {
                        st.lock().unwrap().foreground = hwnd;
                    }
                    Ok(json!({ "focused": true, "hwnd": hwnd }))
                } else {
                    focus_window_verified(hwnd, || Ok(()))
                        .map(|h| json!({ "focused": true, "hwnd": h }))
                        .map_err(|e| e.into())
                }
            }
            Command::PressShortcut { keys, expect_hwnd } => {
                if self.continuous_watch {
                    Err("continuous_watch_only_allows_point_and_move".into())
                } else {
                    self.lease.reset_for_new_turn();
                    execute_shortcut(
                        self.sink.as_mut(),
                        &self.lease,
                        &self.stop_gen,
                        gen,
                        &keys,
                        expect_hwnd,
                    )
                    .map(|norm| {
                        if let Some(st) = &self.sim_state {
                            st.lock().unwrap().shortcuts.push(norm.clone());
                        }
                        json!({ "shortcut": norm, "executed": true })
                    })
                    .map_err(|e| e.into())
                }
            }
            Command::MoveCursor {
                x,
                y,
                expected_pid,
                smooth,
                keep_position,
            } => {
                self.lease.reset_for_new_turn();
                let step_ms = if self.sim_mode { 0 } else { 10 };
                match execute_move(
                    self.sink.as_mut(),
                    &self.lease,
                    &self.stop_gen,
                    gen,
                    x,
                    y,
                    smooth,
                    step_ms,
                    expected_pid.map(|pid| (req.window_hwnd, pid)),
                ) {
                    Ok(trail) => {
                        self.overlay.update(|m| {
                            m.annotations.push(AnnotationSpec::Trail {
                                id: "pointer_trail".into(),
                                points: trail.clone(),
                                color: "violet".into(),
                            });
                        });
                        Ok(json!({
                            "cursor": self.sink.cursor(),
                            "kept_position": keep_position,
                            "clicked": false,
                            "trail_points": trail.len(),
                        }))
                    }
                    Err(e) => Err(e.into()),
                }
            }
            Command::ClickAt {
                x,
                y,
                expected_pid,
                button,
                return_pointer,
            } => {
                if self.continuous_watch {
                    Err("continuous_watch_only_allows_point_and_move".into())
                } else {
                    self.lease.reset_for_new_turn();
                    let btn = Button::from_name(&button);
                    let hold_ms = if self.sim_mode { 0 } else { 18 };
                    execute_click(
                        self.sink.as_mut(),
                        &self.lease,
                        &self.stop_gen,
                        gen,
                        x,
                        y,
                        btn,
                        return_pointer,
                        hold_ms,
                        req.window_hwnd,
                        expected_pid.map(|pid| input::ClickBinding {
                            pid, expires_at_ms: req.expires_at_ms, control: verified,
                        }),
                    )
                    .map(|_| {
                        json!({
                            "clicked": true,
                            "x": x,
                            "y": y,
                            "cursor_after": self.sink.cursor(),
                        })
                    })
                    .map_err(|e| e.into())
                }
            }
            Command::TypeUnicode {
                text,
                expect_hwnd,
                control_hwnd,
            } => {
                if self.continuous_watch {
                    Err("continuous_watch_only_allows_point_and_move".into())
                } else {
                    self.lease.reset_for_new_turn();
                    match execute_type_unicode(
                        self.sink.as_mut(),
                        &self.lease,
                        &self.stop_gen,
                        gen,
                        &text,
                        expect_hwnd,
                    ) {
                        Ok(typed) => {
                            self.last_written_text = text.clone();
                            let verified = if let Some(st) = &self.sim_state {
                                st.lock().unwrap().typed_text.contains(&text)
                            } else {
                                read_focused_text_after_type(expect_hwnd, control_hwnd, &text).1
                            };
                            Ok(json!({
                                "typed_chars": typed,
                                "verified": verified,
                                "enter_sent": false,
                            }))
                        }
                        Err((e, typed)) => Err(format!("{e}:{typed}")),
                    }
                }
            }
            Command::ReplaceLastUtterance {
                expect_hwnd,
                control_hwnd,
                old_text,
                new_text,
            } => {
                if self.continuous_watch {
                    Err("continuous_watch_only_allows_point_and_move".into())
                } else if let Err(e) = crate::input::validate_dictation_text(&new_text) {
                    Err(e.into())
                } else {
                    let current = if let Some(st) = &self.sim_state {
                        Some(st.lock().unwrap().typed_text.clone())
                    } else {
                        read_focused_text(expect_hwnd, control_hwnd)
                    };
                    match current {
                        None => Err("readback_unavailable".into()),
                        Some(actual) => {
                            // Verify the previously written utterance is still intact before replacing!
                            if self.stop_gen.load(Ordering::SeqCst) != gen {
                                Err("stale_stop_generation".into())
                            } else if old_text.is_empty() || old_text != self.last_written_text || actual.matches(&old_text).count() != 1 {
                                Ok(json!({
                                    "replaced": false,
                                    "reason": "content_changed",
                                    "actual_text": actual,
                                    "expected_old": old_text,
                                    "proposed_new": new_text,
                                }))
                            } else {
                                let updated = actual.replacen(&old_text, &new_text, 1);
                                let ok = if let Some(st) = &self.sim_state {
                                    st.lock().unwrap().typed_text = updated.clone();
                                    true
                                } else {
                                    set_control_text_direct(expect_hwnd, control_hwnd, &updated)
                                };
                                if ok {
                                    self.last_written_text = new_text.clone();
                                    Ok(json!({
                                        "replaced": true,
                                        "verified": true,
                                        "new_len": updated.chars().count(),
                                    }))
                                } else {
                                    Err("replace_write_failed".into())
                                }
                            }
                        }
                    }
                }
            }
            Command::ScrollSteps {
                x,
                y,
                expected_pid,
                delta_per_step,
                steps,
                interval_ms,
            } => {
                if self.continuous_watch {
                    Err("continuous_watch_only_allows_point_and_move".into())
                } else {
                    self.lease.reset_for_new_turn();
                    match execute_scroll_steps(
                        self.sink.as_mut(),
                        &self.lease,
                        &self.stop_gen,
                        gen,
                        x,
                        y,
                        delta_per_step,
                        steps,
                        interval_ms,
                        expected_pid.map(|pid| (req.window_hwnd, pid)),
                    ) {
                        Ok(done) => Ok(json!({ "steps_done": done, "stopped": false })),
                        Err((e, done)) => Ok(json!({
                            "steps_done": done,
                            "stopped": true,
                            "stop_reason": e,
                        })),
                    }
                }
            }
            Command::StopAll { reason } => {
                let g = self.stop_everything(&reason);
                Ok(json!({ "stopped": true, "stop_gen": g, "reason": reason }))
            }
            Command::Shutdown => {
                self.stop_everything("shutdown");
                self.hook = None;
                should_exit = true;
                Ok(json!({ "shutdown": true }))
            }
        };

        let resp = match result {
            Ok(data) => ResponseEnvelope {
                ok: true,
                action_id,
                session_id,
                frame_id: self.frame_counter,
                elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
                error_code: None,
                data: Some(data),
            },
            Err(err) => ResponseEnvelope {
                ok: false,
                action_id,
                session_id,
                frame_id: self.frame_counter,
                elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
                error_code: Some(err),
                data: None,
            },
        };
        (resp, should_exit)
    }

    fn handle_local_card_copy(&self, card_id: &str) {
        if let Some(body) = self.dock.card_body(card_id).or_else(|| self.overlay.card_body(card_id)) {
            let _ = copy_to_clipboard(&body);
        }
    }
}

fn main() -> Result<()> {
    enable_per_monitor_dpi();
    let args: Vec<String> = std::env::args().collect();
    let sim_mode = args.iter().any(|a| a == "--sim");
    let use_stdio = args.iter().any(|a| a == "--stdio");
    let pipe_arg = args
        .windows(2)
        .find(|w| w[0] == "--pipe")
        .map(|w| w[1].clone());

    if let Some(pipe_name) = pipe_arg {
        let mut pipe = UserScopedPipe::create_and_wait(&pipe_name)?;
        // Events over stdout JSONL while request/response uses the user-scoped Named Pipe.
        let out_lock = Arc::new(Mutex::new(()));
        let ol = out_lock.clone();
        let event_sink: Arc<dyn Fn(HostEvent) + Send + Sync> = Arc::new(move |ev| {
            let _g = ol.lock().unwrap();
            if let Ok(line) = serde_json::to_string(&ev) {
                let _ = writeln!(io::stdout(), "{line}");
                let _ = io::stdout().flush();
            }
        });
        let mut engine = ExecutorEngine::new(sim_mode, event_sink.clone());
        event_sink(HostEvent::Ready {
            pid: std::process::id(),
            sim_mode,
            ptt_hotkey: engine.ptt_hotkey.clone(),
            stop_hotkey: engine.stop_hotkey.clone(),
            hotkey_conflict: false,
            displays: list_displays(),
        });

        let mut buf = Vec::new();
        while let Ok(Some(line)) = pipe.read_line(&mut buf) {
            if line.is_empty() {
                continue;
            }
            let (resp, exit) = match serde_json::from_str::<RequestEnvelope>(&line) {
                Ok(req) => engine.handle_request(req),
                Err(_) => (
                    ResponseEnvelope {
                        ok: false,
                        action_id: String::new(),
                        session_id: String::new(),
                        frame_id: engine.frame_counter,
                        elapsed_ms: 0.0,
                        error_code: Some("invalid_or_unlisted_command".into()),
                        data: None,
                    },
                    false,
                ),
            };
            if let Ok(s) = serde_json::to_string(&resp) {
                let _ = pipe.write_line(&s);
            }
            if exit {
                break;
            }
        }
        // Pipe disconnected -> immediately stop and release everything!
        engine.stop_everything("pipe_disconnected");
        return Ok(());
    }

    // Default / --stdio JSON-Lines mode
    let _ = use_stdio;
    let out_lock = Arc::new(Mutex::new(()));
    let ol = out_lock.clone();
    let event_sink: Arc<dyn Fn(HostEvent) + Send + Sync> = Arc::new(move |ev| {
        let _g = ol.lock().unwrap();
        if let Ok(line) = serde_json::to_string(&ev) {
            let _ = writeln!(io::stderr(), "{line}");
            let _ = io::stderr().flush();
        }
    });
    let mut engine = ExecutorEngine::new(sim_mode, event_sink.clone());
    event_sink(HostEvent::Ready {
        pid: std::process::id(),
        sim_mode,
        ptt_hotkey: engine.ptt_hotkey.clone(),
        stop_hotkey: engine.stop_hotkey.clone(),
        hotkey_conflict: false,
        displays: list_displays(),
    });

    let stdin = io::stdin();
    for line in stdin.lock().lines().map_while(Result::ok) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let (resp, exit) = match serde_json::from_str::<RequestEnvelope>(trimmed) {
            Ok(req) => engine.handle_request(req),
            Err(_) => (
                ResponseEnvelope {
                    ok: false,
                    action_id: String::new(),
                    session_id: String::new(),
                    frame_id: engine.frame_counter,
                    elapsed_ms: 0.0,
                    error_code: Some("invalid_or_unlisted_command".into()),
                    data: None,
                },
                false,
            ),
        };
        if let Ok(s) = serde_json::to_string(&resp) {
            let _g = out_lock.lock().unwrap();
            let _ = writeln!(io::stdout(), "{s}");
            let _ = io::stdout().flush();
        }
        if exit {
            break;
        }
    }
    engine.stop_everything("stdin_disconnected");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn style_in_place_survives_streaming_without_touching_the_mic_or_reopening_closed_windows() {
        let mut engine = ExecutorEngine::new(true, Arc::new(|_| {}));
        let mut seq = 0;
        let mut send = |e: &mut ExecutorEngine, command: Value| {
            seq += 1;
            e.handle_request(serde_json::from_value(json!({
                "session_id":"style", "action_id":format!("style{seq}"),
                "expires_at_ms":now_unix_ms()+10000, "expected_stop_gen":1, "command":command,
            })).unwrap()).0
        };
        let query = json!({"type":"overlay_style"});
        assert_eq!(send(&mut engine, query.clone()).error_code.as_deref(), Some("session_mismatch"));
        assert!(send(&mut engine, json!({"type":"session_bind"})).ok);
        assert!(send(&mut engine, json!({"type":"overlay_ball","visible":true,
            "continuous_mic":true,"state":"continuous"})).ok);
        let mode = engine.dock.mic_mode();
        let patch = json!({"type":"overlay_style","font_size":24,"bold":true,"text_color":"#000000"});
        let initial = send(&mut engine, patch).data.unwrap();
        assert!(initial["card_rect"].is_null() && initial["bar_rect"].is_null());
        assert_eq!(initial["card_style"]["font_size"], 24);
        assert_eq!(initial["card_style"]["text_color"], "#000000");
        assert_eq!(initial["card_style"]["bold"], true);
        assert_eq!(initial["bar_style"]["font_size"], 18);
        assert_ne!(initial["card_style"]["background_color"], "#101621");
        let mut card = json!({"type":"overlay_reply_card","card_id":"a","title":"回答",
            "anchor_rect":{"left":65,"right":125,"top":80,"bottom":120},
            "body":"# 说明\n- 这是正文", "streaming":true,"pinned":true,"copyable":true});
        assert!(send(&mut engine, card.clone()).ok);
        let bar = send(&mut engine, json!({"type":"overlay_input_bar","visible":true})).data.unwrap();
        let move_and_resize = json!({"type":"overlay_style","card_id":"a","font_size":20,
            "direction":"top_left","text_color":"#ABCDEF"});
        let adjusted = send(&mut engine, move_and_resize).data.unwrap();
        assert_eq!(adjusted["card_style"]["bold"], true);
        assert_eq!(adjusted["card_style"]["font_size"], 20);
        assert_eq!(adjusted["card_style"]["text_color"], "#ABCDEF");
        assert_eq!(engine.dock.card_body("a").as_deref(), Some("# 说明\n- 这是正文"));
        let updated = "# 说明\n- 这是正文\n接下来的内容".repeat(128);
        card["body"] = json!(updated);
        card["streaming"] = json!(false);
        let more = send(&mut engine, card.clone()).data.unwrap();
        assert_eq!(more["card_rect"]["left"], adjusted["card_rect"]["left"]);
        assert_eq!(more["card_rect"]["top"], adjusted["card_rect"]["top"]);
        assert_eq!(engine.dock.card_body("a"), Some(updated.clone()));
        let bar_update = send(&mut engine, json!({"type":"overlay_style","target":"input_bar",
            "font_size":36, "direction":"top_right", "bold":true})).data.unwrap();
        assert_eq!(bar_update["card_style"], adjusted["card_style"]);
        assert_eq!(bar_update["bar_style"]["font_size"], 36);
        assert_ne!(bar_update["bar_rect"], bar["bar_rect"]);
        for (bad, reason) in [
            (json!({"font_size":37}), "invalid_font_size"),
            (json!({"font_size":11}), "invalid_font_size"),
            (json!({"text_color":"#ZZ1122"}), "invalid_text_color"),
            (json!({"card_id":"closed", "font_size":13}), "no_movable_card"),
            (json!({"target":"both","direction":"center"}), "invalid_overlay_position"),
            (json!({"direction":"somewhere"}), "invalid_overlay_position"),
        ] {
            let mut request = bad;
            request["type"] = json!("overlay_style");
            assert_eq!(send(&mut engine, request).error_code.as_deref(), Some(reason));
        }
        let unchanged = send(&mut engine, query.clone()).data.unwrap();
        assert_eq!(unchanged["card_style"], adjusted["card_style"]);
        assert_eq!(unchanged["bar_style"], bar_update["bar_style"]);
        assert_eq!(engine.dock.mic_mode(), mode);
        assert!(send(&mut engine, json!({"type":"overlay_clear","keep_pinned":true})).ok);
        assert_eq!(engine.dock.card_body("a"), Some(updated));
        assert!(send(&mut engine, json!({"type":"overlay_clear"})).ok);
        let reset = send(&mut engine, json!({"type":"overlay_style","target":"both","reset":true})).data.unwrap();
        assert!(reset["card_rect"].is_null());
        assert_eq!(reset["card_style"]["font_size"], 16);
        assert_eq!(reset["bar_style"]["font_size"], 18);
        assert_eq!(engine.dock.mic_mode(), mode);
        assert!(engine.dock.card_body("a").is_none());
        assert_eq!(send(&mut engine,json!({"type":"overlay_style","direction":"left"})).error_code.as_deref(),
            Some("no_movable_card"));
    }

    #[test]
    fn named_activation_only_restores_a_verified_running_window_with_no_other_grants() {
        let mut engine = ExecutorEngine::new(true, Arc::new(|_| {}));
        let state = engine.sim_state.clone().unwrap();
        state.lock().unwrap().foreground = 1002;
        let mut seq = 0;
        let mut req = |cmd: Value| -> RequestEnvelope {
            seq += 1;
            serde_json::from_value(json!({
                "session_id":"activation", "action_id":format!("app{seq}"), "window_hwnd":1001,
                "frame_id":0, "expires_at_ms":now_unix_ms()+10000,
                "expected_stop_gen":1, "command":cmd
            })).unwrap()
        };
        let deny = |e: &mut ExecutorEngine, r: RequestEnvelope, reason: &str| {
            let result = e.handle_request(r).0;
            assert_eq!(result.error_code.as_deref(), Some(reason));
            assert!(!result.ok && result.data.is_none());
        };
        let bind = json!({"type":"session_bind","foreground_control":true});
        let activate = json!({"type":"activate_app","hwnd":1001,"expected_pid":4242,"app_name":"notepad.exe"});
        deny(&mut engine, req(activate.clone()), "session_mismatch");
        assert!(engine.handle_request(req(json!({"type":"session_bind","allowed_apps":["notepad.exe"]}))).0.ok);
        deny(&mut engine, req(activate.clone()), "activation_not_authorized");
        assert!(engine.handle_request(req(json!({"type":"session_bind","foreground_control":true,
            "continuous_watch":true}))).0.ok);
        deny(&mut engine, req(activate.clone()), "continuous_watch_only_allows_point_and_move");
        assert!(engine.handle_request(req(bind)).0.ok);
        let mut missing = req(activate.clone());
        missing.expected_stop_gen = None;
        deny(&mut engine, missing, "missing_stop_generation");
        let mut stale = req(activate.clone());
        stale.expected_stop_gen = Some(0);
        deny(&mut engine, stale, "stale_stop_generation");
        let mut mismatch = req(activate.clone());
        mismatch.window_hwnd = 1002;
        deny(&mut engine, mismatch, "target_window_changed");
        for (ttl, reason) in [(0, "missing_ttl"), (1, "request_expired")] {
            let mut expired = req(activate.clone());
            expired.expires_at_ms = ttl;
            deny(&mut engine, expired, reason);
        }
        for (key, value, reason) in [
            ("expected_pid", json!(0), "target_window_changed"),
            ("expected_pid", json!(123), "target_window_changed"),
            ("hwnd", json!(0), "target_window_changed"),
            ("app_name", json!("gemini.exe"), "target_window_changed"),
            ("app_name", json!("cmd.exe"), "activation_not_authorized"),
            ("app_name", json!("other.exe"), "activation_not_authorized"),
            ("app_name", json!("dir/notepad.exe"), "activation_not_authorized"),
            ("app_name", json!("notepad.exe test"), "activation_not_authorized"),
        ] {
            let mut bad = activate.clone();
            bad[key] = value;
            deny(&mut engine, req(bad), reason);
        }
        for key in ["args", "path", "command"] {
            let mut extra = activate.clone();
            extra[key] = json!("unrecognized");
            assert!(serde_json::from_value::<Command>(extra).is_err());
        }
        state.lock().unwrap().elevated = true;
        deny(&mut engine, req(activate.clone()), "elevated_window_forbidden");
        state.lock().unwrap().elevated = false;
        assert_eq!(engine.current_fg(), 1002);
        // Real-mode envelope validation must permit the one *background* request.
        let mut guard = EnvelopeGuard::default();
        guard.bind_session("activation");
        assert!(guard.validate(&req(activate.clone()), now_unix_ms(), 1002, true).is_ok());
        let action = req(activate.clone());
        let reply = engine.handle_request(action.clone()).0;
        assert_eq!(reply.data.unwrap(), json!({"focused":true,"hwnd":1001,"pid":4242,
            "app_name":"notepad.exe","stop_gen":1}));
        assert_eq!(engine.current_fg(), 1001);
        deny(&mut engine, action, "replayed_action_id");
        for cmd in [
            json!({"type":"focus_window","hwnd":1001}),
            json!({"type":"click_at","x":750,"y":160}),
            json!({"type":"type_unicode","expect_hwnd":1001,"text":"abc"}),
        ] {
            deny(&mut engine, req(cmd), "app_not_in_session_whitelist");
        }
        engine.stop_everything("test");
        state.lock().unwrap().foreground = 1002;
        deny(&mut engine, req(activate), "stale_stop_generation");
        let s = state.lock().unwrap();
        assert_eq!(s.foreground, 1002);
        assert!(s.moves.is_empty() && s.clicks.is_empty() && s.keys_sent.is_empty() && s.typed_text.is_empty());
    }

    #[test]
    fn foreground_control_is_opt_in_and_limited_to_bound_pointer_actions() {
        let mut engine = ExecutorEngine::new(true, Arc::new(|_| {}));
        let state = engine.sim_state.clone().unwrap();
        let mut seq = 0;
        let mut req = |cmd: Value| -> RequestEnvelope {
            seq += 1;
            serde_json::from_value(json!({
                "session_id":"fg", "action_id":format!("fg{seq}"), "window_hwnd":1001,
                "frame_id":0, "expires_at_ms":now_unix_ms()+10000,
                "expected_stop_gen":1, "command":cmd
            })).unwrap()
        };
        let deny = |eng: &mut ExecutorEngine, req: RequestEnvelope, reason: &str| {
            let r = eng.handle_request(req).0;
            assert_eq!(r.error_code.as_deref(), Some(reason));
            assert!(!r.ok && r.data.is_none());
        };
        let point = json!({"type":"point_control","x":750,"y":160,"expected_pid":4242});
        let click = json!({"type":"click_at","x":750,"y":160,"expected_pid":4242,"return_pointer":true});
        let movement = json!({"type":"move_cursor","x":900,"y":160,"expected_pid":4242,"smooth":false});
        let scroll = json!({"type":"scroll_steps","x":900,"y":160,"expected_pid":4242,
            "steps":1,"interval_ms":0,"delta_per_step":-120});
        let legacy = json!({"type":"click_at","x":750,"y":160});
        deny(&mut engine, req(point.clone()), "session_mismatch");
        assert!(engine.handle_request(req(json!({"type":"session_bind"}))).0.ok);
        deny(&mut engine, req(point.clone()), "app_not_in_session_whitelist");
        deny(&mut engine, req(click.clone()), "app_not_in_session_whitelist");
        assert!(engine.handle_request(req(json!({"type":"session_bind","foreground_control":true}))).0.ok);
        let obs = engine.handle_request(req(json!({"type":"observe_uia","max_controls":64}))).0.data.unwrap();
        assert_eq!(obs["monitor_rect"]["right"], 1920);
        assert_eq!(obs["monitor_work_rect"]["bottom"], 1040);
        let info = engine.handle_request(req(point.clone())).0.data.unwrap();
        assert_eq!(info["hwnd"], 1001);
        assert_eq!(info["pid"], 4242);
        assert_eq!(info["stop_gen"], 1);
        assert_eq!(info["control"]["name"], "同步按钮");
        assert_eq!(info["control"]["control_type"], "button");
        assert_eq!(info["control"]["risk_level"], "safe");
        let window = json!({"left":100,"top":100,"right":1300,"bottom":850});
        for cmd in [
            legacy.clone(),
            json!({"type":"move_cursor","x":900,"y":160}),
            json!({"type":"scroll_steps","x":900,"y":160,"delta_per_step":-120,"steps":1}),
            json!({"type":"type_unicode","text":"abc","expect_hwnd":1001}),
            json!({"type":"press_shortcut","keys":"Ctrl+A","expect_hwnd":1001}),
            json!({"type":"replace_last_utterance","old_text":"x","new_text":"y","expect_hwnd":1001}),
            json!({"type":"read_focus_text","hwnd":1001}),
            json!({"type":"focus_window","hwnd":1001}),
            json!({"type":"capture_region","hwnd":1001,"authorized":true,"rect":window}),
        ] {
            deny(&mut engine, req(cmd), "app_not_in_session_whitelist");
        }
        deny(&mut engine, req(json!({"type":"capture_region","hwnd":1001,"authorized":true,
            "rect":window,"whole_screen":true,"reading_pid":4242})), "capture_not_authorized");
        for cmd in [&point, &click, &movement, &scroll] {
            let mut missing = req(cmd.clone());
            missing.expected_stop_gen = None;
            deny(&mut engine, missing, "missing_stop_generation");
            let mut stale = req(cmd.clone());
            stale.expected_stop_gen = Some(0);
            deny(&mut engine, stale, "stale_stop_generation");
            let mut expired = req(cmd.clone());
            expired.expires_at_ms = 0;
            deny(&mut engine, expired, "missing_ttl");
            let mut switched = req(cmd.clone());
            switched.window_hwnd = 1002;
            deny(&mut engine, switched, "foreground_window_changed");
            for (field, value) in [("expected_pid", 0), ("expected_pid", 4567), ("x", 1300), ("y", 850)] {
                let mut changed = cmd.clone();
                changed[field] = json!(value);
                deny(&mut engine, req(changed), "foreground_window_changed");
            }
            state.lock().unwrap().elevated = true;
            deny(&mut engine, req(cmd.clone()), "elevated_window_forbidden");
            state.lock().unwrap().elevated = false;
        }
        for (x, risk) in [(550, "confirm_required"), (820, "unknown")] {
            let mut probe = point.clone();
            probe["x"] = json!(x);
            assert_eq!(engine.handle_request(req(probe)).0.data.unwrap()["control"]["risk_level"], risk);
            let mut unsafe_click = click.clone();
            unsafe_click["x"] = json!(x);
            deny(&mut engine, req(unsafe_click), "unsafe_click_target");
        }
        {
            let s = state.lock().unwrap();
            assert!(s.moves.is_empty() && s.clicks.is_empty() && s.scrolls.is_empty());
            assert!(s.typed_text.is_empty() && s.keys_sent.is_empty());
        }
        assert!(engine.handle_request(req(click.clone())).0.ok);
        assert!(engine.handle_request(req(movement.clone())).0.ok);
        assert_eq!(engine.handle_request(req(scroll.clone())).0.data.unwrap()["steps_done"], 1);
        assert_eq!(state.lock().unwrap().clicks, vec![(750,160,Button::Left)]);
        assert_eq!(state.lock().unwrap().scrolls, vec![-120]);
        assert!(engine.handle_request(req(json!({"type":"session_bind","foreground_control":true,
            "continuous_watch":true}))).0.ok);
        deny(&mut engine, req(click.clone()), "continuous_watch_only_allows_point_and_move");
        deny(&mut engine, req(scroll), "continuous_watch_only_allows_point_and_move");
        assert!(engine.handle_request(req(movement)).0.ok);
        assert!(engine.handle_request(req(json!({"type":"session_bind","allowed_apps":["notepad.exe"]}))).0.ok);
        assert!(!engine.foreground_control);
        // A PID still opts into strict checks even on an explicitly authorized app.
        let mut guarded = click;
        guarded["x"] = json!(550);
        deny(&mut engine, req(guarded), "unsafe_click_target");
        assert!(engine.handle_request(req(legacy)).0.ok);
    }

    #[test]
    fn single_screen_read_requires_an_explicit_authorized_foreground_and_no_input_authority() {
        let mut engine = ExecutorEngine::new(true, Arc::new(|_| {}));
        let mut seq = 0;
        let mut request = |hwnd: u64, cmd: Value| -> RequestEnvelope {
            seq += 1;
            serde_json::from_value(json!({
                "session_id":"screen", "action_id":format!("req{seq}"), "window_hwnd":hwnd,
                "frame_id":0, "expires_at_ms":now_unix_ms()+10000,
                "expected_stop_gen":1, "command":cmd
            })).unwrap()
        };
        let window = json!({"left":100,"top":100,"right":1300,"bottom":850});
        let read = json!({"type":"capture_region","hwnd":1001,"reading_pid":4242,
            "whole_screen":true,"authorized":true,"rect":window});
        let bind = json!({"type":"session_bind","screen_on_request":true});
        let deny = |eng: &mut ExecutorEngine, req: RequestEnvelope, reason: &str| {
            let result = eng.handle_request(req).0;
            assert_eq!(result.error_code.as_deref(), Some(reason));
            assert!(!result.ok && result.data.is_none());
        };
        deny(&mut engine, request(1001, read.clone()), "session_mismatch");
        assert!(engine.handle_request(request(0, json!({"type":"session_bind"}))).0.ok);
        deny(&mut engine, request(1001, read.clone()), "capture_not_authorized");
        assert!(engine.handle_request(request(0, bind)).0.ok);
        let obs = engine.handle_request(request(0, json!({"type":"observe_uia","max_controls":0}))).0.data.unwrap();
        assert_eq!(obs["controls"], json!([]));
        assert_eq!(obs["monitor_work_rect"]["bottom"], 1040);
        let card = json!({"type":"overlay_reply_card","card_id":"label","title":"Reading","body":"Test","anchor_rect":window});
        assert!(engine.handle_request(request(1001, card.clone())).0.ok);
        let mut active = card;
        active["confirm_action_id"] = json!("x");
        deny(&mut engine, request(1001, active), "app_not_in_session_whitelist");
        let mut no_ttl = request(1001, read.clone());
        no_ttl.expires_at_ms = 0;
        deny(&mut engine, no_ttl, "missing_ttl");
        let mut stale = request(1001, read.clone());
        stale.expected_stop_gen = Some(0);
        deny(&mut engine, stale, "stale_stop_generation");
        for (field, value, error) in [
            ("reading_pid", Value::Null, "capture_not_authorized"),
            ("reading_pid", json!(0), "capture_not_authorized"),
            ("authorized", json!(false), "capture_not_authorized"),
            ("reading_pid", json!(1001), "foreground_window_changed"),
            ("hwnd", json!(1002), "foreground_window_changed"),
            ("rect", json!({"left":0,"top":0,"right":1920,"bottom":1080}), "foreground_window_changed"),
            ("whole_screen", json!(false), "app_not_in_session_whitelist"),
        ] {
            let mut cmd = read.clone();
            cmd[field] = value;
            deny(&mut engine, request(1001, cmd), error);
        }
        let state = engine.sim_state.clone().unwrap();
        state.lock().unwrap().foreground = 1002;
        deny(&mut engine, request(1001, read.clone()), "foreground_window_changed");
        state.lock().unwrap().foreground = 1001;
        state.lock().unwrap().elevated = true;
        deny(&mut engine, request(1001, read.clone()), "elevated_window_forbidden");
        state.lock().unwrap().elevated = false;
        let answer = engine.handle_request(request(1001, read.clone())).0.data.unwrap();
        assert_eq!(answer["rect"], json!({"left":0,"top":0,"right":1920,"bottom":1080}));
        assert_eq!(answer["reading_ocr_unavailable"], true);
        assert_eq!(answer["reading_window_only"], false);
        let mut preview = read.clone();
        preview["preview_only"] = json!(true);
        let thumb = engine.handle_request(request(1001, preview.clone())).0.data.unwrap();
        assert_eq!(thumb.as_object().unwrap().len(), 5);
        assert!(thumb.get("reading_lines").is_none() && thumb.get("image_bmp_base64").is_none());
        assert_eq!(thumb["tile_hashes"].as_array().unwrap().len(), 96);
        assert_eq!(thumb["fingerprint"].as_str().unwrap().len(), 16);
        preview["whole_screen"] = json!(false);
        deny(&mut engine, request(1001, preview), "capture_not_authorized");
        assert!(engine.handle_request(request(1001, json!({"type":"overlay_annotate","annotations":[]}))).0.ok);
        for cmd in [
            json!({"type":"capture_region","hwnd":1001,"authorized":true,"rect":window}),
            json!({"type":"read_focus_text","hwnd":1001}),
            json!({"type":"focus_window","hwnd":1001}),
            json!({"type":"move_cursor","x":20,"y":20}),
            json!({"type":"click_at","x":20,"y":20}),
            json!({"type":"press_shortcut","keys":"Ctrl+V","expect_hwnd":1001}),
            json!({"type":"type_unicode","text":"test","expect_hwnd":1001}),
            json!({"type":"replace_last_utterance","old_text":"a","new_text":"b","expect_hwnd":1001}),
            json!({"type":"scroll_steps","x":20,"y":30,"steps":1,"delta_per_step":120}),
        ] {
            deny(&mut engine, request(1001, cmd), "app_not_in_session_whitelist");
        }
        assert!(engine.allowed_apps.is_empty() && engine.allowed_hwnds.is_empty());
        assert!(engine.handle_request(request(0, json!({"type":"session_bind"}))).0.ok);
        deny(&mut engine, request(1001, read), "capture_not_authorized");
        let st = state.lock().unwrap();
        assert!(st.moves.is_empty() && st.clicks.is_empty() && st.keys_sent.is_empty()
            && st.scrolls.is_empty() && st.typed_text.is_empty() && st.shortcuts.is_empty());
    }

    #[test]
    fn paper_overlay_is_visual_only_and_clears_ink_independently_of_a_pinned_reply() {
        let mut eng = ExecutorEngine::new(true, Arc::new(|_| {}));
        eng.guard.bind_session("paper");
        eng.allowed_hwnds = vec![1001];
        let req = |id: &str, command: Value| -> RequestEnvelope {
            serde_json::from_value(json!({
                "session_id": "paper", "action_id": id, "expires_at_ms": now_unix_ms() + 5000,
                "window_hwnd": 1001, "frame_id": 0, "expected_stop_gen": 1, "command": command,
            })).unwrap()
        };
        let rect = json!({"left": 140, "top": 155, "right": 386, "bottom": 180});
        let ink = json!({"type": "overlay_annotate", "annotations": [
            {"kind": "ellipse", "id": "ink", "rect": rect, "color": "#ff403a"},
            {"kind": "virtual_cursor", "id": "tip", "x": 401, "y": 192}
        ]});
        let mut invalid = ink.clone();
        invalid["annotations"][0]["rect"]["right"] = json!(140);
        assert!(serde_json::from_value::<Command>(invalid).is_err());
        let answer = eng.handle_request(req("draw", ink.clone())).0;
        assert_eq!(answer.data.unwrap()["annotations_count"], 2);
        assert!(eng.zones.at(141, 155).is_none());
        let card = json!({"type": "overlay_reply_card", "card_id": "ref",
            "title": "阅读", "body": "Sample", "anchor_rect": rect, "pinned": true});
        assert!(eng.handle_request(req("reply", card)).0.ok);
        let clear = json!({"type": "overlay_clear", "keep_pinned": true});
        assert!(eng.handle_request(req("clear", clear)).0.ok);
        eng.overlay.update(|model| assert!(model.annotations.is_empty()));
        assert_eq!(eng.dock.card_body("ref").as_deref(), Some("Sample"));
        assert!(eng.handle_request(req("again", ink)).0.ok);
        let reset = json!({"type": "overlay_clear", "keep_pinned": false});
        assert!(eng.handle_request(req("reset", reset)).0.ok);
        assert!(eng.overlay.update(|_| {}).is_none());
        assert!(eng.dock.card_body("ref").is_none());
        let s = eng.sim_state.as_ref().unwrap().lock().unwrap();
        assert_eq!((s.cursor, s.foreground), ((200, 200), 1001));
        assert!(s.moves.is_empty() && s.clicks.is_empty() && s.scrolls.is_empty()
            && s.typed_text.is_empty() && s.keys_sent.is_empty() && s.shortcuts.is_empty());
    }

    #[test]
    fn followup_protocol_syncs_dock_and_orb_without_starting_real_input() {
        let mut eng = ExecutorEngine::new(true, Arc::new(|_| {}));
        eng.guard.bind_session("sim");
        let ball = |state: &str, continuous: bool| -> RequestEnvelope {
            serde_json::from_value(json!({
                "session_id": "sim", "action_id": state, "expires_at_ms": now_unix_ms() + 5000,
                "window_hwnd": 0, "frame_id": 0,
                "command": {
                    "type": "overlay_ball", "state": state, "visible": true,
                    "action_label": "可接着说 · 还可 3 轮", "continuous_mic": continuous,
                    "compact_idle": true
                }
            })).unwrap()
        };
        let first = eng.handle_request(ball("followup", true)).0;
        assert!(first.ok);
        let data = first.data.unwrap();
        assert_eq!(data["has_stop_zone"], true);
        assert_eq!(data["compact"], false);
        assert_eq!(eng.dock.mic_mode(), MicMode::On);
        eng.stop_everything("emergency_hotkey");
        assert_eq!(eng.dock.mic_mode(), MicMode::On);
        assert!(eng.handle_request(ball("processing", false)).0.ok);
        assert_eq!(eng.dock.mic_mode(), MicMode::Busy);
        eng.stop_everything("emergency_hotkey");
        assert_eq!(eng.dock.mic_mode(), MicMode::Off);
        assert!(eng.sim_state.as_ref().unwrap().lock().unwrap().clicks.is_empty());
    }

    #[test]
    fn stopped_or_unauthorized_turn_never_restarts_input() {
        let mut eng = ExecutorEngine::new(true, Arc::new(|_| {}));
        eng.guard.bind_session("test");
        let request = |id: &str, command, expected_stop_gen| RequestEnvelope {
            session_id: "test".into(),
            action_id: id.into(),
            window_hwnd: 1001,
            frame_id: 0,
            expires_at_ms: now_unix_ms() + 5000,
            expected_stop_gen,
            command,
        };
        let click = || Command::ClickAt {
            x: 908, y: 162, button: "left".into(), return_pointer: false, expected_pid: None,
        };
        let observe = || Command::ObserveUia { hwnd: 1001, max_controls: 2, reading: false };
        let denied = eng.handle_request(request("denied", click(), None)).0;
        assert_eq!(denied.error_code.as_deref(), Some("app_not_in_session_whitelist"));
        eng.allowed_apps.push("notepad.exe".into());
        let snapshot = eng.handle_request(request("obs", observe(), None)).0.data.unwrap();
        let before = snapshot["stop_gen"].as_u64().unwrap();
        let after = eng.stop_everything("emergency_hotkey");
        let stale = eng.handle_request(request("late", click(), Some(before))).0;
        assert_eq!(stale.error_code.as_deref(), Some("stale_stop_generation"));
        assert!(eng.sim_state.as_ref().unwrap().lock().unwrap().clicks.is_empty());
        assert!(eng.handle_request(request("fresh", click(), Some(after))).0.ok);
        let focused = eng.handle_request(request("updated", observe(), None)).0.data.unwrap();
        assert_eq!(focused["controls"][0]["has_focus"], true);
    }

    #[test]
    fn m0_isolation_zero_network_account_memory_or_autostart_crates() {
        let cargo_toml = include_str!("../Cargo.toml");
        for forbidden in [
            "reqwest",
            "tokio-tungstenite",
            "webrtc",
            "openh264",
            "opus",
            "webview2",
            "cpal",
            "chrono",
        ] {
            assert!(
                !cargo_toml.contains(forbidden),
                "M0 isolation violation: forbidden crate {forbidden} found in Cargo.toml"
            );
        }
    }

    #[test]
    fn m0_simulated_end_to_end_protocol_flow_and_correction_diff() {
        let evs = Arc::new(Mutex::new(Vec::<HostEvent>::new()));
        let evs_c = evs.clone();
        let mut eng = ExecutorEngine::new(
            true,
            Arc::new(move |e| {
                evs_c.lock().unwrap().push(e);
            }),
        );
        let ttl = now_unix_ms() + 30_000;

        // 1. Bind session
        let (r, _) = eng.handle_request(RequestEnvelope {
            session_id: "sess_m0".into(),
            action_id: "bind_1".into(),
            window_hwnd: 1001,
            frame_id: 0,
            expires_at_ms: ttl,
            expected_stop_gen: None,
            command: Command::SessionBind {
                allowed_hwnds: vec![1001],
                allowed_apps: vec!["notepad.exe".into()],
                screen_on_request: false,
                foreground_control: false,
                ptt_hotkey: "F8".into(),
                stop_hotkey: "Ctrl+Alt+Esc".into(),
                continuous_watch: false,
            },
        });
        assert!(r.ok);

        // 2. Move cursor (explicit move -> keeps position, NO click)
        let (r, _) = eng.handle_request(RequestEnvelope {
            session_id: "sess_m0".into(),
            action_id: "mv_1".into(),
            window_hwnd: 1001,
            frame_id: 1,
            expires_at_ms: ttl,
            expected_stop_gen: None,
            command: Command::MoveCursor {
                x: 900,
                y: 160,
                expected_pid: None,
                smooth: true,
                keep_position: true,
            },
        });
        assert!(r.ok);
        assert_eq!(r.data.unwrap()["clicked"], false);

        // 3. Click + Type Chinese without Enter
        let (r, _) = eng.handle_request(RequestEnvelope {
            session_id: "sess_m0".into(),
            action_id: "ty_1".into(),
            window_hwnd: 1001,
            frame_id: 2,
            expires_at_ms: ttl,
            expected_stop_gen: None,
            command: Command::TypeUnicode {
                text: "明天下午三点开会".into(),
                expect_hwnd: 1001,
                control_hwnd: 2001,
            },
        });
        assert!(r.ok);
        assert_eq!(r.data.unwrap()["verified"], true);

        // 4. Replace last utterance when intact -> succeeds
        let (r, _) = eng.handle_request(RequestEnvelope {
            session_id: "sess_m0".into(),
            action_id: "rep_1".into(),
            window_hwnd: 1001,
            frame_id: 3,
            expires_at_ms: ttl,
            expected_stop_gen: None,
            command: Command::ReplaceLastUtterance {
                expect_hwnd: 1001,
                control_hwnd: 2001,
                old_text: "明天下午三点开会".into(),
                new_text: "明天下午四点开会".into(),
            },
        });
        assert!(r.ok);
        assert_eq!(r.data.unwrap()["replaced"], true);

        // 5. Modify text externally -> Replace detects change and refuses blind overwrite!
        eng.sim_state.as_ref().unwrap().lock().unwrap().typed_text = "用户自己改成了五点".into();
        let (r, _) = eng.handle_request(RequestEnvelope {
            session_id: "sess_m0".into(),
            action_id: "rep_2".into(),
            window_hwnd: 1001,
            frame_id: 4,
            expires_at_ms: ttl,
            expected_stop_gen: None,
            command: Command::ReplaceLastUtterance {
                expect_hwnd: 1001,
                control_hwnd: 2001,
                old_text: "明天下午四点开会".into(),
                new_text: "明天下午六点开会".into(),
            },
        });
        assert!(r.ok);
        let data = r.data.unwrap();
        assert_eq!(data["replaced"], false);
        assert_eq!(data["reason"], "content_changed");
    }
}
