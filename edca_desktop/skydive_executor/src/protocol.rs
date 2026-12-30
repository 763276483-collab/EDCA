//! Whitelisted JSON-Lines IPC protocol for EDCA <-> Skydive Executor over user-scoped Named Pipe.
use crate::displays::{Display, RectPx};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{HashSet, VecDeque};
use std::time::{SystemTime, UNIX_EPOCH};

pub fn now_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RequestEnvelope {
    pub session_id: String,
    pub action_id: String,
    #[serde(default)]
    pub window_hwnd: u64,
    #[serde(default)]
    pub frame_id: u64,
    /// Unix epoch milliseconds; 0 is only allowed for ping/stop_all/shutdown.
    #[serde(default)]
    pub expires_at_ms: u64,
    /// Native generation captured before planning; physical takeover invalidates it.
    #[serde(default)]
    pub expected_stop_gen: Option<u64>,
    pub command: Command,
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct OverlayPosition {
    pub x: i32,
    pub y: i32,
}

/// Only an existing top-level window can be activated. Do not accept paths,
/// arguments, shell verbs or a fallback command from IPC.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AppActivation {
    pub hwnd: u64,
    pub expected_pid: u32,
    pub app_name: String,
}

impl AppActivation {
    pub fn is_known_app(&self) -> bool {
        matches!(self.app_name.as_str(),
            "gemini.exe" | "notepad.exe" | "weixin.exe" | "wechat.exe" | "qq.exe" |
            "msedge.exe" | "chrome.exe" | "firefox.exe" | "winword.exe" | "excel.exe" |
            "powerpnt.exe" | "code.exe" | "chatgpt.exe" | "codex.exe" | "wps.exe" |
            "feishu.exe" | "telegram.exe" | "obsidian.exe" | "zotero.exe")
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Command {
    Ping,
    SessionBind {
        #[serde(default)]
        allowed_hwnds: Vec<u64>,
        #[serde(default)]
        allowed_apps: Vec<String>,
        #[serde(default)]
        screen_on_request: bool,
        #[serde(default)]
        foreground_control: bool,
        #[serde(default = "default_ptt")]
        ptt_hotkey: String,
        #[serde(default = "default_stop")]
        stop_hotkey: String,
        #[serde(default)]
        continuous_watch: bool,
    },
    SessionReset,
    ObserveUia {
        #[serde(default)]
        hwnd: u64,
        #[serde(default = "default_max_controls")]
        max_controls: usize,
        #[serde(default)]
        reading: bool,
    },
    CaptureRegion {
        #[serde(default)]
        hwnd: u64,
        rect: RectPx,
        #[serde(default)]
        authorized: bool,
        #[serde(default = "default_max_dim")]
        max_dim: u32,
        #[serde(default)]
        reading_pid: Option<u32>,
        #[serde(default)]
        whole_screen: bool,
        #[serde(default)]
        preview_only: bool,
    },
    ReadFocusText {
        #[serde(default)]
        hwnd: u64,
        #[serde(default)]
        control_hwnd: u64,
    },
    OverlayBall {
        visible: bool,
        #[serde(default)]
        state: String, // idle | listening | processing | executing | stopped | continuous | followup
        #[serde(default)]
        transcript: String,
        #[serde(default)]
        action_label: String,
        #[serde(default = "default_true")]
        show_stop: bool,
        #[serde(default)]
        continuous_mic: bool,
        #[serde(default)]
        display_index: usize,
        /// Physical screen coordinates of the orb itself, independent of caption width.
        #[serde(default)]
        position: Option<OverlayPosition>,
        #[serde(default)]
        compact_idle: bool,
        #[serde(default)]
        action_btn_id: Option<String>,
        #[serde(default)]
        action_btn_label: Option<String>,
    },
    OverlayInputBar {
        visible: bool,
        #[serde(default)]
        focus: bool,
        #[serde(default)]
        placeholder: String,
        #[serde(default)]
        saved_x: Option<i32>,
        #[serde(default)]
        saved_y: Option<i32>,
        #[serde(default)]
        saved_width: Option<i32>,
        #[serde(default)]
        status_text: String,
        #[serde(default)]
        status_level: String, // info | working | success | warn | error
        #[serde(default)]
        action_btn_id: Option<String>,
        #[serde(default)]
        action_btn_label: Option<String>,
        #[serde(default)]
        display_index: usize,
    },
    OverlayAnnotate {
        annotations: Vec<AnnotationSpec>,
    },
    OverlayReplyCard {
        card_id: String,
        anchor_rect: RectPx,
        #[serde(default)]
        position: Option<OverlayPosition>,
        title: String,
        body: String,
        #[serde(default)]
        pinned: bool,
        #[serde(default = "default_true")]
        copyable: bool,
        #[serde(default)]
        diff_before: Option<String>,
        #[serde(default)]
        diff_after: Option<String>,
        #[serde(default)]
        confirm_action_id: Option<String>,
        #[serde(default)]
        streaming: bool,
        #[serde(default)]
        expanded: bool,
        #[serde(default)]
        status_badge: Option<String>,
        #[serde(default)]
        action_btn_id: Option<String>,
        #[serde(default)]
        action_btn_label: Option<String>,
    },
    OverlayResetPositions,
    OverlayStyle(crate::dock_style::StyleRequest),
    OverlayMoveCard {
        card_id: String,
        direction: String,
        #[serde(default)]
        pixels: i32,
    },
    OverlayClear {
        #[serde(default)]
        keep_pinned: bool,
    },
    FocusWindow {
        hwnd: u64,
    },
    ActivateApp(AppActivation),
    PointControl {
        x: i32,
        y: i32,
        expected_pid: u32,
    },
    PressShortcut {
        keys: String,
        #[serde(default)]
        expect_hwnd: u64,
    },
    MoveCursor {
        x: i32,
        y: i32,
        #[serde(default)]
        expected_pid: Option<u32>,
        #[serde(default = "default_true")]
        smooth: bool,
        /// Explicit moves MUST keep system mouse at target (true).
        #[serde(default = "default_true")]
        keep_position: bool,
    },
    ClickAt {
        x: i32,
        y: i32,
        #[serde(default)]
        expected_pid: Option<u32>,
        #[serde(default = "default_button")]
        button: String,
        /// Delegated clicks may return pointer home when true.
        #[serde(default)]
        return_pointer: bool,
    },
    TypeUnicode {
        text: String,
        #[serde(default)]
        expect_hwnd: u64,
        #[serde(default)]
        control_hwnd: u64,
    },
    ReplaceLastUtterance {
        #[serde(default)]
        expect_hwnd: u64,
        #[serde(default)]
        control_hwnd: u64,
        old_text: String,
        new_text: String,
    },
    ScrollSteps {
        x: i32,
        y: i32,
        #[serde(default)]
        expected_pid: Option<u32>,
        /// Negative scrolls down, positive scrolls up (Win32 wheel delta per step, e.g., -120).
        delta_per_step: i32,
        steps: u32,
        #[serde(default = "default_scroll_interval")]
        interval_ms: u64,
    },
    StopAll {
        #[serde(default = "default_stop_reason")]
        reason: String,
    },
    Shutdown,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum AnnotationSpec {
    /// A click-through ink stroke outside the text bounds, in physical screen pixels.
    Ellipse {
        id: String,
        #[serde(deserialize_with = "read_ellipse_bounds")]
        rect: RectPx,
        #[serde(default)]
        color: String,
    },
    Box {
        id: String,
        rect: RectPx,
        #[serde(default)]
        label: String,
        #[serde(default)]
        color: String,
    },
    Arrow {
        id: String,
        from: (i32, i32),
        to: (i32, i32),
        #[serde(default)]
        label: String,
        #[serde(default)]
        color: String,
    },
    NumberBadge {
        id: String,
        number: u32,
        rect: RectPx,
        #[serde(default)]
        label: String,
    },
    Trail {
        id: String,
        points: Vec<(i32, i32)>,
        #[serde(default)]
        color: String,
    },
    VirtualCursor {
        id: String,
        x: i32,
        y: i32,
        #[serde(default)]
        label: String,
        #[serde(default)]
        clicking: bool,
    },
}

fn read_ellipse_bounds<'de, D: serde::Deserializer<'de>>(input: D) -> Result<RectPx, D::Error> {
    let rect = RectPx::deserialize(input)?;
    if rect.right.checked_sub(rect.left).is_none_or(|w| w <= 0)
        || rect.bottom.checked_sub(rect.top).is_none_or(|h| h <= 0)
    {
        return Err(serde::de::Error::custom("empty or invalid ellipse bounds"));
    }
    Ok(rect)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ResponseEnvelope {
    pub ok: bool,
    pub action_id: String,
    pub session_id: String,
    pub frame_id: u64,
    pub elapsed_ms: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub data: Option<Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum HostEvent {
    Ready {
        pid: u32,
        sim_mode: bool,
        ptt_hotkey: String,
        stop_hotkey: String,
        hotkey_conflict: bool,
        displays: Vec<Display>,
    },
    TalkState {
        active: bool,
        hotkey: String,
        ts_ms: u64,
    },
    TalkCancelled {
        ts_ms: u64,
    },
    EmergencyStop {
        reason: String,
        ts_ms: u64,
        stop_gen: u64,
    },
    UserTakeover {
        touch: String,
        ts_ms: u64,
        stop_gen: u64,
    },
    CardAction {
        card_id: String,
        action: String, // pin | unpin | copy | close | confirm | reject
        ts_ms: u64,
    },
    CardPosition {
        x: i32,
        y: i32,
    },
    BallAction {
        action: String, // stop | continuous_on | continuous_off | hide | open_input
        ts_ms: u64,
    },
    BallPosition {
        x: i32,
        y: i32,
    },
    UserCommand {
        text: String,
        target_hwnd: u64,
        source: String, // keyboard
        ts_ms: u64,
    },
    BarVisibility {
        visible: bool,
    },
    BarLayout {
        x: i32,
        y: i32,
        width: i32,
        ts_ms: u64,
    },
    QuickAction {
        action_id: String,
        ts_ms: u64,
    },
}

fn default_ptt() -> String {
    "F8".into()
}
fn default_stop() -> String {
    "Ctrl+Alt+Esc".into()
}
fn default_max_controls() -> usize {
    64
}
fn default_max_dim() -> u32 {
    1080
}
fn default_true() -> bool {
    true
}
fn default_button() -> String {
    "left".into()
}
fn default_scroll_interval() -> u64 {
    45
}
fn default_stop_reason() -> String {
    "host_stop".into()
}

/// Replay & TTL & session validator.
pub struct EnvelopeGuard {
    pub active_session_id: String,
    pub last_frame_id: u64,
    seen_ids: HashSet<String>,
    seen_order: VecDeque<String>,
}

impl Default for EnvelopeGuard {
    fn default() -> Self {
        Self {
            active_session_id: String::new(),
            last_frame_id: 0,
            seen_ids: HashSet::new(),
            seen_order: VecDeque::new(),
        }
    }
}

impl EnvelopeGuard {
    pub fn bind_session(&mut self, session_id: &str) {
        self.active_session_id = session_id.to_string();
        self.last_frame_id = 0;
        self.seen_ids.clear();
        self.seen_order.clear();
    }

    pub fn validate(
        &mut self,
        req: &RequestEnvelope,
        now_ms: u64,
        current_fg_hwnd: u64,
        enforce_fg: bool,
    ) -> Result<(), &'static str> {
        if req.action_id.trim().is_empty() || req.action_id.len() > 96 {
            return Err("invalid_action_id");
        }
        // Ping, StopAll, Shutdown, SessionBind are always allowed without strict session match.
        let is_control_meta = matches!(
            req.command,
            Command::Ping | Command::StopAll { .. } | Command::Shutdown | Command::SessionBind { .. }
        );

        // Replay protection for all non-ping commands.
        if !matches!(req.command, Command::Ping | Command::StopAll { .. }) {
            if self.seen_ids.contains(&req.action_id) {
                return Err("replayed_action_id");
            }
            self.seen_ids.insert(req.action_id.clone());
            self.seen_order.push_back(req.action_id.clone());
            while self.seen_order.len() > 1024 {
                if let Some(old) = self.seen_order.pop_front() {
                    self.seen_ids.remove(&old);
                }
            }
        }

        if !is_control_meta {
            if self.active_session_id.is_empty() || req.session_id != self.active_session_id {
                return Err("session_mismatch");
            }
            if req.expires_at_ms > 0 && now_ms > req.expires_at_ms {
                return Err("request_expired");
            }
        }

        // Only an explicit activation can reference a background target here.
        if let Command::ActivateApp(target) = &req.command {
            if req.expires_at_ms == 0 { return Err("missing_ttl"); }
            if req.expected_stop_gen.is_none() { return Err("missing_stop_generation"); }
            if target.hwnd == 0 || target.hwnd != req.window_hwnd || target.expected_pid == 0 {
                return Err("target_window_changed");
            }
        }
        // Input-mutating commands require non-zero TTL and matching foreground window when requested.
        let is_input_cmd = matches!(
            req.command,
            Command::MoveCursor { .. }
                | Command::ClickAt { .. }
                | Command::TypeUnicode { .. }
                | Command::ReplaceLastUtterance { .. }
                | Command::ScrollSteps { .. }
                | Command::PressShortcut { .. }
        );
        let bound_view = matches!(req.command, Command::CaptureRegion { reading_pid: Some(_), .. }
            | Command::PointControl { .. }
            | Command::CaptureRegion { whole_screen: true, .. })
            || (req.window_hwnd != 0 && matches!(req.command,
                Command::OverlayAnnotate { .. } | Command::OverlayReplyCard { .. }));
        if is_input_cmd || bound_view {
            if req.expires_at_ms == 0 {
                return Err("missing_ttl");
            }
            if now_ms > req.expires_at_ms {
                return Err("request_expired");
            }
            if enforce_fg && (req.window_hwnd == 0 || req.window_hwnd != current_fg_hwnd) {
                return Err("foreground_window_changed");
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_req(session_id: &str, action_id: &str, expires_at_ms: u64, window_hwnd: u64, command: Command) -> RequestEnvelope {
        RequestEnvelope {
            session_id: session_id.into(),
            action_id: action_id.into(),
            window_hwnd,
            frame_id: 1,
            expires_at_ms,
            expected_stop_gen: None,
            command,
        }
    }

    #[test]
    fn rejects_expired_replayed_wrong_session_and_focus_mismatch() {
        let mut g = EnvelopeGuard::default();
        g.bind_session("sess_1");

        // Expired request
        let exp = mk_req("sess_1", "a1", 900, 100, Command::MoveCursor { x: 10, y: 10, expected_pid: None, smooth: true, keep_position: true });
        assert_eq!(g.validate(&exp, 1000, 100, true), Err("request_expired"));

        // Replay of a1
        let rep = mk_req("sess_1", "a1", 2000, 100, Command::MoveCursor { x: 10, y: 10, expected_pid: None, smooth: true, keep_position: true });
        assert_eq!(g.validate(&rep, 1000, 100, true), Err("replayed_action_id"));

        // Wrong session
        let wrong = mk_req("sess_2", "a2", 2000, 100, Command::MoveCursor { x: 10, y: 10, expected_pid: None, smooth: true, keep_position: true });
        assert_eq!(g.validate(&wrong, 1000, 100, true), Err("session_mismatch"));

        // Focus mismatch
        let fg = mk_req("sess_1", "a3", 2000, 100, Command::MoveCursor { x: 10, y: 10, expected_pid: None, smooth: true, keep_position: true });
        assert_eq!(g.validate(&fg, 1000, 999, true), Err("foreground_window_changed"));

        let missing = mk_req("sess_1", "a5", 2000, 100, Command::MoveCursor { x: 10, y: 10, expected_pid: None, smooth: true, keep_position: true });
        assert_eq!(g.validate(&missing, 1000, 0, true), Err("foreground_window_changed"));

        // Valid
        let ok = mk_req("sess_1", "a4", 2000, 100, Command::MoveCursor { x: 10, y: 10, expected_pid: None, smooth: true, keep_position: true });
        assert_eq!(g.validate(&ok, 1000, 100, true), Ok(()));
    }

    #[test]
    fn unknown_command_rejected_by_serde_whitelist() {
        let raw = r#"{"session_id":"s","action_id":"1","command":{"type":"run_shell","cmd":"calc"}}"#;
        assert!(serde_json::from_str::<RequestEnvelope>(raw).is_err());
    }
}
