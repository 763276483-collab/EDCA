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
mod floating_dock;
mod input;
mod input_hook;
mod keys;
mod overlay_ui;
mod phrases;
mod pipe_ipc;
mod pointer_lease;
mod protocol;
mod uia_observe;

use crate::displays::{enable_per_monitor_dpi, list as list_displays};
use crate::floating_dock::{DockCardSpec, FloatingDockController, InputBarSpec};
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
    now_unix_ms, AnnotationSpec, Command, EnvelopeGuard, HostEvent, RequestEnvelope,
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
        let overlay = OverlayController::start(sim_mode, zones.clone());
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
                        HitAction::ToggleMic => sink(HostEvent::BallAction {
                            action: "toggle_mic".into(),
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
        let g = self.stop_gen.fetch_add(1, Ordering::SeqCst) + 1;
        self.lease.revoke();
        self.sink.release_all();
        self.dock.clear(true);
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
                "已停止，等待下一条指令".into()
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

    fn verify_target(&self, req: &RequestEnvelope, gen: u64) -> Result<(), &'static str> {
        let (hwnd, needs_hook) = match &req.command {
            Command::FocusWindow { hwnd } => (*hwnd, true),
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
            _ => return Ok(()),
        };
        if req.expected_stop_gen.is_some_and(|expected| expected != gen) {
            return Err("stale_stop_generation");
        }
        if needs_hook && !self.sim_mode && self.hook.is_none() {
            return Err("input_guard_unavailable");
        }
        if hwnd == 0 {
            return Err("invalid_target_hwnd");
        }
        if !self.allowed_hwnds.contains(&hwnd) {
            let app = if self.sim_mode {
                String::from("notepad.exe")
            } else {
                let h = windows::Win32::Foundation::HWND(hwnd as *mut core::ffi::c_void);
                crate::uia_observe::window_process_info(h).1
            };
            if app.is_empty() || !self.allowed_apps.contains(&app) {
                return Err("app_not_in_session_whitelist");
            }
        }
        if self.stop_gen.load(Ordering::SeqCst) != gen {
            return Err("stale_stop_generation");
        }
        Ok(())
    }

    fn handle_request(&mut self, req: RequestEnvelope) -> (ResponseEnvelope, bool) {
        let t0 = Instant::now();
        let gen = self.stop_gen.load(Ordering::SeqCst);
        let now = now_unix_ms();
        let fg = self.current_fg();

        if let Err(code) = self.guard.validate(&req, now, fg, !self.sim_mode)
            .and_then(|_| self.verify_target(&req, gen)) {
            return (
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
            );
        }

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
                ptt_hotkey,
                stop_hotkey,
                continuous_watch,
            } => {
                let reuse_hooks = self.hook.is_some() && self.ptt_hotkey == ptt_hotkey
                    && self.stop_hotkey == stop_hotkey && self.guard.active_session_id == req.session_id;
                self.guard.bind_session(&req.session_id);
                self.allowed_hwnds = allowed_hwnds;
                self.allowed_apps = allowed_apps.into_iter().map(|s| s.to_lowercase()).collect();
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
                }))
            }
            Command::SessionReset => {
                self.stop_everything("session_reset");
                self.guard.bind_session("");
                self.allowed_hwnds.clear();
                self.allowed_apps.clear();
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
            Command::ObserveUia { hwnd, max_controls } => {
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
                    let snap = observe_window(hwnd, max_controls, self.frame_counter);
                    serde_json::to_value(snap).map_err(|_| "serialize_failed".into())
                }.map(|mut data| {
                    data["stop_gen"] = json!(gen);
                    data
                })
            }
            Command::CaptureRegion {
                hwnd,
                rect,
                authorized,
                max_dim,
            } => {
                if !authorized {
                    Err("capture_not_authorized".into())
                } else {
                    self.frame_counter += 1;
                    if self.sim_mode {
                        Ok(json!({
                            "hwnd": hwnd,
                            "frame_id": self.frame_counter,
                            "rect": rect,
                            "width": rect.width().max(1),
                            "height": rect.height().max(1),
                            "dpi": 96,
                            "image_bmp_base64": ""
                        }))
                    } else {
                        capture_authorized_region(rect, authorized, max_dim)
                            .map(|(w, h, dpi, b64)| {
                                json!({
                                    "hwnd": hwnd,
                                    "frame_id": self.frame_counter,
                                    "rect": rect,
                                    "width": w,
                                    "height": h,
                                    "dpi": dpi,
                                    "image_bmp_base64": b64,
                                })
                            })
                            .map_err(|e| e.into())
                    }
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
                compact_idle,
                action_btn_id,
                action_btn_label,
            } => {
                let layout = self.overlay.update(|m| {
                    m.ball = BallState {
                        visible,
                        state,
                        transcript,
                        action_label,
                        show_stop,
                        continuous_mic,
                        display_index,
                        compact_idle,
                        action_btn_id,
                        action_btn_label,
                    };
                });
                Ok(json!({
                    "visible": visible,
                    "has_stop_zone": layout.as_ref().and_then(|l| l.stop_rect).is_some(),
                    "compact": layout.as_ref().is_some_and(|l| l.ball_compact),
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
            Command::OverlayAnnotate { annotations } => {
                let count = annotations.len();
                self.overlay.update(|m| {
                    m.annotations = annotations;
                });
                Ok(json!({ "annotations_count": count }))
            }
            Command::OverlayReplyCard {
                card_id,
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
                let card_rect = if self.sim_mode {
                    let layout = self.overlay.update(|m| {
                        m.reply_card = Some(ReplyCardState {
                            card_id: card_id.clone(),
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
                    self.dock.set_reply_card(Some(dock_spec));
                    layout.as_ref().and_then(|l| l.card_rect)
                } else {
                    self.overlay.update(|m| {
                        m.reply_card = None;
                    });
                    self.dock.set_reply_card(Some(dock_spec))
                };
                Ok(json!({
                    "card_id": card_id,
                    "card_rect": card_rect,
                }))
            }
            Command::OverlayClear { keep_pinned } => {
                self.overlay.update(|m| {
                    m.annotations.clear();
                    if !keep_pinned || m.reply_card.as_ref().is_none_or(|c| !c.pinned) {
                        m.reply_card = None;
                    }
                });
                self.dock.clear(keep_pinned);
                Ok(json!({ "cleared": true }))
            }
            Command::FocusWindow { hwnd } => {
                if self.sim_mode {
                    if let Some(st) = &self.sim_state {
                        st.lock().unwrap().foreground = hwnd;
                    }
                    Ok(json!({ "focused": true, "hwnd": hwnd }))
                } else {
                    focus_window_verified(hwnd)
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
            x: 908, y: 162, button: "left".into(), return_pointer: false
        };
        let observe = || Command::ObserveUia { hwnd: 1001, max_controls: 2 };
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
