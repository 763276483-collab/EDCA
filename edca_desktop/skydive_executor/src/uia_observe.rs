//! Local UI Automation observation, sensitive/password/CAPTCHA guard, focus text readback,
//! and strictly-authorized on-demand cropped screen capture.
use crate::displays::{display_for_point, list as list_displays, RectPx};
use crate::input::window_elevated;
use base64::Engine as _;
use serde::{Deserialize, Serialize};
use std::mem::size_of;
use std::time::{Duration, Instant};
use windows::core::{Interface, BOOL};
use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM, POINT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::*;
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED,
};
use windows::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::Accessibility::*;
use windows::Win32::UI::WindowsAndMessaging::*;

const ES_PASSWORD: i32 = 0x0020;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ObservedControl {
    pub control_id: String,
    pub name: String,
    pub role: String,
    pub class_name: String,
    pub rect: RectPx,
    pub hwnd: u64,
    pub is_password: bool,
    pub is_enabled: bool,
    pub has_focus: bool,
    pub is_sensitive: bool,
    pub risk_level: String, // safe | confirm_required | blocked | unknown
    pub value_preview_len: usize,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ObservationSnapshot {
    pub hwnd: u64,
    pub pid: u32,
    pub app_name: String,
    pub window_class: String,
    #[serde(default)]
    pub window_title: String,
    pub window_rect: RectPx,
    pub display_index: usize,
    pub dpi: u32,
    pub scale: u32,
    pub frame_id: u64,
    pub is_elevated: bool,
    pub is_sensitive_window: bool,
    pub blocked_reason: Option<String>,
    #[serde(default)]
    pub page_summary: Vec<String>,
    pub controls: Vec<ObservedControl>,
}

const SENSITIVE_TITLE_KEYWORDS: &[&str] = &[
    "password",
    "密码",
    "验证码",
    "captcha",
    "recaptcha",
    "turnstile",
    "人机验证",
    "安全验证",
    "银行",
    "bank",
    "user account control",
    "用户帐户控制",
    "bitwarden",
    "1password",
    "keepass",
];

const RISKY_BUTTON_KEYWORDS: &[&str] = &[
    "发送", "send", "提交", "submit", "删除", "delete", "移除", "remove", "清空", "付款", "支付",
    "pay", "checkout", "购买", "下单", "转账", "确认支付", "卸载", "格式化",
];

pub fn is_sensitive_label(s: &str) -> bool {
    let lower = s.to_lowercase();
    SENSITIVE_TITLE_KEYWORDS.iter().any(|k| lower.contains(k))
}

pub fn classify_control_risk(name: &str, role: &str, is_password: bool) -> &'static str {
    if is_password || is_sensitive_label(name) {
        return "blocked";
    }
    let lower = name.to_lowercase();
    if RISKY_BUTTON_KEYWORDS.iter().any(|k| lower.contains(k)) {
        return "confirm_required";
    }
    match role {
        "edit" | "search" | "document" | "textbox" | "combobox" => "safe",
        "button" | "link" | "tab" | "menuitem" => {
            let trimmed = name.trim();
            let has_alnum = trimmed.chars().any(|c| c.is_alphanumeric());
            if trimmed.is_empty() || !has_alnum {
                "unknown"
            } else {
                "safe"
            }
        }
        _ => "unknown",
    }
}

pub fn window_class_name(hwnd: HWND) -> String {
    let mut buf = [0u16; 128];
    let n = unsafe { GetClassNameW(hwnd, &mut buf) } as usize;
    String::from_utf16_lossy(&buf[..n])
}

pub fn window_title_text(hwnd: HWND) -> String {
    let mut buf = [0u16; 256];
    let n = unsafe { GetWindowTextW(hwnd, &mut buf) }.max(0) as usize;
    String::from_utf16_lossy(&buf[..n])
}

pub fn window_process_info(hwnd: HWND) -> (u32, String) {
    let mut pid = 0u32;
    unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid)) };
    if pid == 0 {
        return (0, String::new());
    }
    let name = unsafe {
        let Ok(p) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) else {
            return (pid, String::new());
        };
        let mut buf = [0u16; 260];
        let mut n = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(
            p,
            PROCESS_NAME_WIN32,
            windows::core::PWSTR(buf.as_mut_ptr()),
            &mut n,
        )
        .is_ok();
        let _ = CloseHandle(p);
        if ok {
            let full = String::from_utf16_lossy(&buf[..n as usize]);
            full.rsplit(['\\', '/']).next().unwrap_or("").to_lowercase()
        } else {
            String::new()
        }
    };
    (pid, name)
}

fn uia_control_type_role(ct: UIA_CONTROLTYPE_ID, name: &str) -> &'static str {
    let lower = name.to_lowercase();
    if ct == UIA_EditControlTypeId {
        if lower.contains("搜索") || lower.contains("search") || lower.contains("查找") {
            return "search";
        }
        return "edit";
    }
    if ct == UIA_DocumentControlTypeId {
        return "document";
    }
    if ct == UIA_ButtonControlTypeId || ct == UIA_SplitButtonControlTypeId {
        return "button";
    }
    if ct == UIA_HyperlinkControlTypeId {
        return "link";
    }
    if ct == UIA_TabItemControlTypeId {
        return "tab";
    }
    if ct == UIA_MenuItemControlTypeId {
        return "menuitem";
    }
    if ct == UIA_CheckBoxControlTypeId {
        return "checkbox";
    }
    if ct == UIA_ComboBoxControlTypeId {
        return "combobox";
    }
    "other"
}

/// Reads Win32 Edit control text safely with a 250ms timeout.
pub fn read_win32_edit_text(hwnd: u64) -> Option<String> {
    if hwnd == 0 {
        return None;
    }
    let h = HWND(hwnd as *mut core::ffi::c_void);
    if !unsafe { IsWindow(Some(h)) }.as_bool() {
        return None;
    }
    let style = unsafe { GetWindowLongW(h, GWL_STYLE) };
    if (style & ES_PASSWORD) != 0 {
        return None;
    }
    let mut len_out = 0usize;
    let ok = unsafe {
        SendMessageTimeoutW(
            h,
            WM_GETTEXTLENGTH,
            WPARAM(0),
            LPARAM(0),
            SMTO_ABORTIFHUNG | SMTO_BLOCK,
            250,
            Some(&mut len_out),
        )
    };
    if ok.0 == 0 {
        return None;
    }
    let cap = (len_out.min(8192) + 1) as usize;
    let mut buf = vec![0u16; cap];
    let mut copied = 0usize;
    let ok2 = unsafe {
        SendMessageTimeoutW(
            h,
            WM_GETTEXT,
            WPARAM(cap),
            LPARAM(buf.as_mut_ptr() as isize),
            SMTO_ABORTIFHUNG | SMTO_BLOCK,
            250,
            Some(&mut copied),
        )
    };
    if ok2.0 == 0 {
        return None;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(copied.min(buf.len()));
    Some(String::from_utf16_lossy(&buf[..end]))
}

/// Reads currently focused control text via Win32 Edit, UIA ValuePattern, or UIA TextPattern.
pub fn read_focused_text(hwnd: u64, control_hwnd: u64) -> Option<String> {
    if control_hwnd != 0 {
        if let Some(t) = read_win32_edit_text(control_hwnd) {
            return Some(t);
        }
    }
    // Try UIA focused element ValuePattern / TextPattern FIRST when control_hwnd == 0
    // (critical for Edge/Chrome web inputs and WinUI RichEdit controls).
    let uia_text = unsafe {
        let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
        let res = (|| -> Option<String> {
            let uia: IUIAutomation =
                CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).ok()?;
            let el = uia.GetFocusedElement().ok()?;
            if el.CurrentIsPassword().ok().map(|b| b.as_bool()).unwrap_or(false) {
                return None;
            }
            if let Ok(pat_unk) = el.GetCurrentPattern(UIA_ValuePatternId) {
                if let Ok(val) = pat_unk.cast::<IUIAutomationValuePattern>() {
                    if let Ok(s) = val.CurrentValue() {
                        return Some(s.to_string());
                    }
                }
            }
            if let Ok(pat_unk) = el.GetCurrentPattern(UIA_TextPatternId) {
                if let Ok(tp) = pat_unk.cast::<IUIAutomationTextPattern>() {
                    if let Ok(range) = tp.DocumentRange() {
                        if let Ok(s) = range.GetText(8192) {
                            return Some(s.to_string());
                        }
                    }
                }
            }
            None
        })();
        if com_ok {
            CoUninitialize();
        }
        res
    };
    if uia_text.is_some() {
        return uia_text;
    }
    // Fallback: Win32 child edit on hwnd (classic Notepad / test_notepad)
    if hwnd != 0 {
        if let Some(child) = find_first_edit_child(HWND(hwnd as *mut core::ffi::c_void)) {
            if let Some(t) = read_win32_edit_text(child.0 as u64) {
                return Some(t);
            }
        }
    }
    None
}

/// Reads focused text with a brief UIA settle window so async web/WinUI controls flush SendInput.
pub fn read_focused_text_after_type(hwnd: u64, control_hwnd: u64, expected: &str) -> (Option<String>, bool) {
    for delay_ms in [0u64, 35, 70] {
        if delay_ms > 0 {
            std::thread::sleep(Duration::from_millis(delay_ms));
        }
        if let Some(actual) = read_focused_text(hwnd, control_hwnd) {
            if actual.contains(expected) {
                return (Some(actual), true);
            }
            if delay_ms == 70 {
                return (Some(actual), false);
            }
        }
    }
    (None, false)
}

/// Sets control text via UIA ValuePattern or Win32 WM_SETTEXT for verified single-turn replacement.
pub fn set_control_text_direct(hwnd: u64, control_hwnd: u64, text: &str) -> bool {
    let target_child = if control_hwnd != 0 {
        Some(HWND(control_hwnd as *mut core::ffi::c_void))
    } else if hwnd != 0 {
        find_first_edit_child(HWND(hwnd as *mut core::ffi::c_void))
    } else {
        None
    };
    if let Some(ch) = target_child {
        let style = unsafe { GetWindowLongW(ch, GWL_STYLE) };
        if (style & ES_PASSWORD) == 0 {
            let wide: Vec<u16> = text.encode_utf16().chain(Some(0)).collect();
            let mut out = 0usize;
            let ok = unsafe {
                SendMessageTimeoutW(
                    ch,
                    WM_SETTEXT,
                    WPARAM(0),
                    LPARAM(wide.as_ptr() as isize),
                    SMTO_ABORTIFHUNG | SMTO_BLOCK,
                    300,
                    Some(&mut out),
                )
            };
            if ok.0 != 0 {
                return true;
            }
        }
    }
    unsafe {
        let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
        let ok = (|| -> bool {
            let Ok(uia) =
                CoCreateInstance::<_, IUIAutomation>(&CUIAutomation, None, CLSCTX_INPROC_SERVER)
            else {
                return false;
            };
            let Ok(el) = uia.GetFocusedElement() else {
                return false;
            };
            if el.CurrentIsPassword().ok().map(|b| b.as_bool()).unwrap_or(false) {
                return false;
            }
            let Ok(pat_unk) = el.GetCurrentPattern(UIA_ValuePatternId) else {
                return false;
            };
            let Ok(val) = pat_unk.cast::<IUIAutomationValuePattern>() else {
                return false;
            };
            val.SetValue(&windows::core::BSTR::from(text)).is_ok()
        })();
        if com_ok {
            CoUninitialize();
        }
        ok
    }
}

fn find_first_edit_child(root: HWND) -> Option<HWND> {
    unsafe extern "system" fn cb(h: HWND, lp: LPARAM) -> BOOL {
        let slot = unsafe { &mut *(lp.0 as *mut Option<HWND>) };
        if unsafe { IsWindowVisible(h) }.as_bool() {
            let cls = window_class_name(h).to_lowercase();
            if matches!(
                cls.as_str(),
                "edit" | "richedit" | "richedit20w" | "richedit50w" | "richeditd2dpt"
            ) {
                *slot = Some(h);
                return false.into();
            }
        }
        true.into()
    }
    let mut found: Option<HWND> = None;
    let _ = unsafe {
        EnumChildWindows(
            Some(root),
            Some(cb),
            LPARAM(&mut found as *mut Option<HWND> as isize),
        )
    };
    found
}

/// Ask the provider for the observation fields in one batch. Element scope
/// caches each match only, rather than copying its entire subtree again.
unsafe fn observation_request(
    uia: &IUIAutomation,
) -> windows::core::Result<IUIAutomationCacheRequest> {
    let request = uia.CreateCacheRequest()?;
    request.SetTreeScope(TreeScope_Element)?;
    request.SetAutomationElementMode(AutomationElementMode_None)?;
    for id in [
        UIA_ControlTypePropertyId,
        UIA_IsPasswordPropertyId,
        UIA_NamePropertyId,
        UIA_BoundingRectanglePropertyId,
        UIA_IsEnabledPropertyId,
        UIA_HasKeyboardFocusPropertyId,
        UIA_ClassNamePropertyId,
        UIA_NativeWindowHandlePropertyId,
    ] {
        request.AddProperty(id)?;
    }
    Ok(request)
}

const FOCUS_UNVERIFIED: &str = "focus_unverified";

/// One synchronous request on the exact top-level element. Never discover
/// descendants here or leave a background worker able to focus after a stop.
pub(crate) fn focus_top_level_once(
    target: &crate::protocol::AppActivation,
    verify: &impl Fn() -> Result<(), &'static str>,
) -> Result<(), &'static str> {
    const FAILED: &str = "focus_restore_failed";
    let hwnd = HWND(target.hwnd as *mut core::ffi::c_void);
    unsafe {
        CoInitializeEx(None, COINIT_MULTITHREADED).ok().map_err(|_| FAILED)?;
        let result = (|| {
            let uia: IUIAutomation2 = CoCreateInstance(&CUIAutomation8, None, CLSCTX_INPROC_SERVER)
                .map_err(|_| FAILED)?;
            uia.SetConnectionTimeout(300).map_err(|_| FAILED)?;
            uia.SetTransactionTimeout(320).map_err(|_| FAILED)?;
            let cache = uia.CreateCacheRequest().map_err(|_| FAILED)?;
            cache.SetTreeScope(TreeScope_Element).map_err(|_| FAILED)?;
            cache.SetAutomationElementMode(AutomationElementMode_Full).map_err(|_| FAILED)?;
            for property in [UIA_NativeWindowHandlePropertyId, UIA_ProcessIdPropertyId,
                UIA_IsEnabledPropertyId, UIA_IsPasswordPropertyId] {
                cache.AddProperty(property).map_err(|_| FAILED)?;
            }
            let root = uia.ElementFromHandleBuildCache(hwnd, &cache).map_err(|_| FAILED)?;
            if root.CachedNativeWindowHandle().map_err(|_| FAILED)? != hwnd
                || root.CachedProcessId().map_err(|_| FAILED)? as u32 != target.expected_pid {
                return Err("target_window_changed");
            }
            if !root.CachedIsEnabled().map_err(|_| FAILED)?.as_bool() { return Err("target_disabled"); }
            if root.CachedIsPassword().map_err(|_| FAILED)?.as_bool() { return Err("password_field_forbidden"); }
            verify()?;
            root.SetFocus().map_err(|_| FAILED)
        })();
        CoUninitialize();
        result
    }
}

/// Single-element hit test, independent of the capped UIA tree scan. The
/// element may be virtual in a browser; never synthesize a child window handle.
pub fn point_control(hwnd: u64, pid: u32, x: i32, y: i32) -> Result<ObservedControl, &'static str> {
    use std::sync::atomic::AtomicBool;
    static BUSY: AtomicBool = AtomicBool::new(false);
    crate::paper_capture::bounded(&BUSY, Duration::from_millis(650), move |_| unsafe {
        let root = HWND(hwnd as *mut core::ffi::c_void);
        let hit_pid = crate::paper_capture::pointer_window(hwnd, pid, x, y)?;
        let mut bounds = RECT::default();
        GetWindowRect(root, &mut bounds).map_err(|_| "foreground_window_changed")?;
        CoInitializeEx(None, COINIT_MULTITHREADED).ok().map_err(|_| "point_control_unavailable")?;
        let result = point_element(root, pid, hit_pid, bounds, POINT { x, y });
        CoUninitialize();
        let ctrl = result?;
        let mut after = RECT::default();
        if crate::paper_capture::pointer_window(hwnd, pid, x, y)? != hit_pid
            || GetWindowRect(root, &mut after).is_err() || after != bounds {
            return Err("foreground_window_changed");
        }
        Ok(ctrl)
    })
}

unsafe fn point_element(root: HWND, pid: u32, hit_pid: u32, bounds: RECT, point: POINT)
    -> Result<ObservedControl, &'static str> {
    const UNKNOWN: &str = "point_control_unavailable";
    let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(|_| UNKNOWN)?;
    let cache = observation_request(&uia).map_err(|_| UNKNOWN)?;
    cache.SetAutomationElementMode(AutomationElementMode_Full).map_err(|_| UNKNOWN)?;
    cache.AddProperty(UIA_ProcessIdPropertyId).map_err(|_| UNKNOWN)?;
    cache.AddProperty(UIA_IsOffscreenPropertyId).map_err(|_| UNKNOWN)?;
    let mut el = uia.ElementFromPointBuildCache(point, &cache).map_err(|_| UNKNOWN)?;
    // A glyph or icon can be a leaf under the actual button. Ascend only
    // through neutral wrappers, checking bounds, ownership and risk at every step.
    let mut leaf = None;
    for depth in 0..=3 {
        let ctrl = checked_point_element(&el, root, pid, hit_pid, bounds, point)?;
        if ctrl.risk_level == "confirm_required" {
            return Ok(ctrl);
        }
        if ctrl.role != "other" {
            // A surrounding document does not make an unidentified glyph clickable.
            if depth > 0 && !matches!(ctrl.role.as_str(), "button" | "menuitem" | "tab" | "link") {
                break;
            }
            return Ok(ctrl);
        }
        let is_root = ctrl.hwnd == root.0 as u64;
        if leaf.is_none() { leaf = Some(ctrl); }
        let ct = el.CachedControlType().map_err(|_| UNKNOWN)?;
        if depth == 3 || is_root || ![UIA_TextControlTypeId, UIA_ImageControlTypeId,
            UIA_GroupControlTypeId, UIA_PaneControlTypeId, UIA_CustomControlTypeId].contains(&ct) {
            break;
        }
        let Ok(parent) = uia.ControlViewWalker().and_then(|w| w.GetParentElementBuildCache(&el, &cache)) else {
            break;
        };
        el = parent;
    }
    leaf.ok_or(UNKNOWN)
}

unsafe fn checked_point_element(el: &IUIAutomationElement, root: HWND, pid: u32, hit_pid: u32,
    bounds: RECT, point: POINT) -> Result<ObservedControl, &'static str> {
    const UNKNOWN: &str = "point_control_unavailable";
    if el.CachedIsPassword().map_err(|_| UNKNOWN)?.as_bool() { return Err("password_field_forbidden"); }
    if el.CachedIsOffscreen().map_err(|_| UNKNOWN)?.as_bool() { return Err("target_not_visible"); }
    if !el.CachedIsEnabled().map_err(|_| UNKNOWN)?.as_bool() { return Err("target_disabled"); }
    let owner = el.CachedProcessId().map_err(|_| UNKNOWN)? as u32;
    let native = el.CachedNativeWindowHandle().map_err(|_| UNKNOWN)?;
    if (owner != pid && owner != hit_pid)
        || (!native.0.is_null() && native != root && GetAncestor(native, GA_ROOT) != root)
    {
        return Err("foreground_window_changed");
    }
    let name = el.CachedName().map_err(|_| UNKNOWN)?.to_string();
    let class = el.CachedClassName().map_err(|_| UNKNOWN)?.to_string();
    if is_sensitive_label(&name) || is_sensitive_label(&class) { return Err("sensitive_control_forbidden"); }
    let role = uia_control_type_role(el.CachedControlType().map_err(|_| UNKNOWN)?, &name);
    let r = el.CachedBoundingRectangle().map_err(|_| UNKNOWN)?;
    let rect = RectPx { left: r.left.max(bounds.left), top: r.top.max(bounds.top),
        right: r.right.min(bounds.right), bottom: r.bottom.min(bounds.bottom) };
    if !rect.contains(point.x, point.y) { return Err("target_changed"); }
    let risk = classify_control_risk(&name, role, false);
    Ok(ObservedControl {
        control_id: "point_1".into(), name: name.trim().chars().take(120).collect(),
        role: role.into(), class_name: class.chars().take(96).collect(),
        rect, hwnd: native.0 as u64, is_password: false, is_enabled: true,
        has_focus: el.CachedHasKeyboardFocus().is_ok_and(|v| v.as_bool()),
        is_sensitive: false, risk_level: risk.into(), value_preview_len: 0,
    })
}

/// Verify the actual foreground input queue. In particular, a window in the
/// background can retain a child that reports focus in its own UIA tree.
unsafe fn foreground_focus(h: HWND, pid: u32) -> Result<(HWND, u32), &'static str> {
    let mut gui = GUITHREADINFO {
        cbSize: size_of::<GUITHREADINFO>() as u32,
        ..Default::default()
    };
    let mut actual_pid = 0;
    let mut focus_pid = 0;
    if pid == 0 || GetForegroundWindow() != h
        || GetWindowThreadProcessId(h, Some(&mut actual_pid)) == 0 || actual_pid != pid
        || GetGUIThreadInfo(0, &mut gui).is_err() || gui.hwndActive != h
        || gui.hwndFocus.is_invalid() || !IsWindowVisible(gui.hwndFocus).as_bool()
        || (gui.hwndFocus != h && !IsChild(h, gui.hwndFocus).as_bool())
        || GetWindowThreadProcessId(gui.hwndFocus, Some(&mut focus_pid)) == 0
        || focus_pid == 0
    {
        return Err(FOCUS_UNVERIFIED);
    }
    if focus_pid != pid && window_elevated(gui.hwndFocus) {
        return Err("elevated_window_forbidden");
    }
    let cls = window_class_name(gui.hwndFocus).to_lowercase();
    if is_sensitive_label(&cls) {
        return Err("sensitive_control_forbidden");
    }
    if (cls == "edit" || cls.starts_with("richedit"))
        && GetWindowLongW(gui.hwndFocus, GWL_STYLE) & ES_PASSWORD != 0
    {
        return Err("password_field_forbidden");
    }
    Ok((gui.hwndFocus, focus_pid))
}

fn validate_focus(ctrl: &ObservedControl, window: RectPx) -> Result<(), &'static str> {
    if ctrl.is_password {
        return Err("password_field_forbidden");
    }
    if ctrl.is_sensitive || is_sensitive_label(&ctrl.name) || is_sensitive_label(&ctrl.class_name) {
        return Err("sensitive_control_forbidden");
    }
    let r = ctrl.rect;
    if !ctrl.has_focus || !ctrl.is_enabled
        || r.right.checked_sub(r.left).unwrap_or(0) < 1
        || r.bottom.checked_sub(r.top).unwrap_or(0) < 1
        || r.right.min(window.right) <= r.left.max(window.left)
        || r.bottom.min(window.bottom) <= r.top.max(window.top)
    {
        return Err(FOCUS_UNVERIFIED);
    }
    Ok(())
}

unsafe fn focused_metadata() -> Result<(IUIAutomationElement, String, String, bool), &'static str> {
    let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)
        .map_err(|_| FOCUS_UNVERIFIED)?;
    let request = observation_request(&uia).map_err(|_| FOCUS_UNVERIFIED)?;
    for id in [UIA_ProcessIdPropertyId, UIA_IsOffscreenPropertyId] {
        request.AddProperty(id).map_err(|_| FOCUS_UNVERIFIED)?;
    }
    let el = uia.GetFocusedElementBuildCache(&request).map_err(|_| FOCUS_UNVERIFIED)?;
    let is_password = el.CachedIsPassword().map(|v| v.as_bool()).unwrap_or(true);
    if is_password {
        return Err("password_field_forbidden");
    }
    let name = el.CachedName().map_err(|_| FOCUS_UNVERIFIED)?.to_string().trim().to_string();
    let class_name = el.CachedClassName().map_err(|_| FOCUS_UNVERIFIED)?.to_string();
    if is_sensitive_label(&name) || is_sensitive_label(&class_name) {
        return Err("sensitive_control_forbidden");
    }
    Ok((el, name, class_name, is_password))
}

/// A keyboard focus must pass the native and UIA password/sensitivity checks.
/// A read does not need a writable, enabled or geometrically clickable control.
pub fn check_reading_focus(h: HWND, pid: u32) -> Result<(), &'static str> {
    unsafe {
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        if GetGUIThreadInfo(0, &mut gui).is_ok() && gui.hwndActive == h
            && GetForegroundWindow() == h && gui.hwndFocus.is_invalid()
        {
            return Ok(());
        }
        let before = foreground_focus(h, pid)?;
        let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
        let result = focused_metadata().map(|_| ());
        if com_ok { CoUninitialize(); }
        result?;
        if foreground_focus(h, pid)? != before { return Err(FOCUS_UNVERIFIED); }
        Ok(())
    }
}

/// An isolated application repaint additionally needs an identifiable native
/// keyboard focus belonging to that foreground application, both times.
pub fn check_window_only_focus(h: HWND, pid: u32) -> Result<(), &'static str> {
    let before = unsafe { foreground_focus(h, pid)? };
    check_reading_focus(h, pid)?;
    if unsafe { foreground_focus(h, pid)? } != before { return Err(FOCUS_UNVERIFIED); }
    Ok(())
}

/// UIA virtual controls (e.g. browser inputs) legitimately have no HWND.
/// Keep zero in that case; never substitute the native host or a guessed edit.
unsafe fn observe_focus(
    h: HWND,
    pid: u32,
    window: RectPx,
) -> Result<ObservedControl, &'static str> {
    let before = foreground_focus(h, pid)?;
    let (el, name, class_name, is_password) = focused_metadata()?;
    let owner = el.CachedProcessId().map_err(|_| FOCUS_UNVERIFIED)? as u32;
    let native = el.CachedNativeWindowHandle().map_err(|_| FOCUS_UNVERIFIED)?;
    if (owner != pid && owner != before.1)
        || el.CachedIsOffscreen().map_err(|_| FOCUS_UNVERIFIED)?.as_bool()
        || (!native.0.is_null() && native != before.0
            && (!IsChild(native, before.0).as_bool() || (native != h && !IsChild(h, native).as_bool())))
    {
        return Err(FOCUS_UNVERIFIED);
    }
    let role = uia_control_type_role(el.CachedControlType().map_err(|_| FOCUS_UNVERIFIED)?, &name);
    let r = el.CachedBoundingRectangle().map_err(|_| FOCUS_UNVERIFIED)?;
    let risk = classify_control_risk(&name, role, is_password);
    let ctrl = ObservedControl {
        // This is a snapshot slot, not an identity. The caller must also match
        // the real hwnd, role, class, name, geometry and foreground window.
        control_id: "focus_1".into(),
        name,
        role: role.into(),
        class_name,
        rect: RectPx { left: r.left, top: r.top, right: r.right, bottom: r.bottom },
        hwnd: native.0 as u64,
        is_password,
        is_enabled: el.CachedIsEnabled().map_err(|_| FOCUS_UNVERIFIED)?.as_bool(),
        has_focus: el.CachedHasKeyboardFocus().map_err(|_| FOCUS_UNVERIFIED)?.as_bool(),
        is_sensitive: risk == "blocked",
        risk_level: risk.into(),
        value_preview_len: 0,
    };
    validate_focus(&ctrl, window)?;
    if before != foreground_focus(h, pid)? {
        return Err(FOCUS_UNVERIFIED);
    }
    Ok(ctrl)
}

/// Inspects a window via local UI Automation + Win32 child fallback.
/// A zero limit requests just the window for scrolling; one requests verified
/// keyboard focus only. Larger limits include interactive controls and page text.
pub fn observe_window(target_hwnd: u64, max_controls: usize, frame_id: u64) -> ObservationSnapshot {
    let h = if target_hwnd != 0 {
        HWND(target_hwnd as *mut core::ffi::c_void)
    } else {
        unsafe { GetForegroundWindow() }
    };
    let hwnd_val = h.0 as u64;
    let displays = list_displays();
    let mut wr = RECT::default();
    let _ = unsafe { GetWindowRect(h, &mut wr) };
    let window_rect = RectPx {
        left: wr.left,
        top: wr.top,
        right: wr.right,
        bottom: wr.bottom,
    };
    let (cx, cy) = window_rect.center();
    let display_index = display_for_point(&displays, cx, cy);
    let disp = displays[display_index];
    let (pid, app_name) = window_process_info(h);
    let window_class = window_class_name(h);
    let title = window_title_text(h);
    let elevated = window_elevated(h);
    let sensitive = is_sensitive_label(&title) || is_sensitive_label(&window_class);
    let mut blocked_reason = if elevated {
        Some("elevated_window_forbidden".into())
    } else if sensitive {
        Some("sensitive_window_forbidden".into())
    } else {
        None
    };

    let mut controls: Vec<ObservedControl> = Vec::new();
    let mut passive_summary: Vec<String> = Vec::new();
    let cap = max_controls.min(128);
    if cap == 1 && blocked_reason.is_none() {
        unsafe {
            let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
            match observe_focus(h, pid, window_rect) {
                Ok(ctrl) => controls.push(ctrl),
                Err(reason) => blocked_reason = Some(reason.into()),
            }
            if com_ok {
                CoUninitialize();
            }
        }
    }
    let inspect_controls = cap >= 2 && blocked_reason.is_none() && hwnd_val != 0;

    // 1. Collect UIA controls (works for Edge/Chrome web pages, WinUI Notepad, standard apps).
    // Prioritize interactive controls so dense pages with many static text labels never starve inputs/buttons!
    if inspect_controls {
        let deadline = Instant::now() + Duration::from_millis(420);
        unsafe {
            let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
            let _ = (|| -> windows::core::Result<()> {
                let uia: IUIAutomation =
                    CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)?;
                let root = uia.ElementFromHandle(h)?;
                let cond = uia.CreateTrueCondition()?;
                let batch = observation_request(&uia)
                    .and_then(|req| root.FindAllBuildCache(TreeScope_Descendants, &cond, &req));
                let (arr, cached) = match batch {
                    Ok(arr) => (arr, true),
                    // Older providers may not support cache requests. Keep
                    // the old bounded live enumeration and Win32 fallback.
                    Err(_) if Instant::now() < deadline => {
                        (root.FindAll(TreeScope_Descendants, &cond)?, false)
                    }
                    Err(_) => return Ok(()),
                };
                let count = arr.Length()?;
                // A slow provider can consume the budget inside FindAllBuildCache.
                // Give the already-local snapshot a small window to be decoded.
                let deadline = if cached {
                    deadline.max(Instant::now() + Duration::from_millis(20))
                } else {
                    deadline
                };
                for i in 0..count {
                    if controls.len() >= cap || Instant::now() > deadline {
                        break;
                    }
                    let Ok(el) = arr.GetElement(i) else { continue };
                    macro_rules! field {
                        ($snapshot:ident, $live:ident) => {
                            if cached {
                                el.$snapshot()
                            } else {
                                el.$live()
                            }
                        };
                    }
                    let ct = field!(CachedControlType, CurrentControlType)
                        .unwrap_or(UIA_CustomControlTypeId);
                    // Never expose a label if the password flag is unavailable.
                    let is_pw = field!(CachedIsPassword, CurrentIsPassword)
                        .map(|b| b.as_bool())
                        .unwrap_or(true);
                    let name = if is_pw {
                        String::new()
                    } else {
                        field!(CachedName, CurrentName)
                            .map(|s| s.to_string())
                            .unwrap_or_default()
                            .trim()
                            .to_string()
                    };
                    let role = uia_control_type_role(ct, &name);
                    if role == "other" {
                        if !is_pw
                            && !name.is_empty()
                            && !is_sensitive_label(&name)
                            && passive_summary.len() < 28
                        {
                            let snippet: String = name.chars().take(80).collect();
                            if !passive_summary.iter().any(|s| s == &snippet) {
                                passive_summary.push(snippet);
                            }
                        }
                        continue;
                    }
                    let Ok(br) = field!(CachedBoundingRectangle, CurrentBoundingRectangle) else {
                        continue;
                    };
                    let rect = RectPx {
                        left: br.left,
                        top: br.top,
                        right: br.right,
                        bottom: br.bottom,
                    };
                    if rect.width() < 4 || rect.height() < 4 {
                        continue;
                    }
                    let is_en = field!(CachedIsEnabled, CurrentIsEnabled)
                        .map(|b| b.as_bool())
                        .unwrap_or(false);
                    let has_focus = field!(CachedHasKeyboardFocus, CurrentHasKeyboardFocus)
                        .map(|b| b.as_bool())
                        .unwrap_or(false);
                    let cls = field!(CachedClassName, CurrentClassName)
                        .map(|s| s.to_string())
                        .unwrap_or_default();
                    let ch_hwnd = field!(CachedNativeWindowHandle, CurrentNativeWindowHandle)
                        .map(|x| x.0 as u64)
                        .unwrap_or(0);
                    let risk = classify_control_risk(&name, role, is_pw);
                    let is_sens = is_pw || risk == "blocked";
                    let cid = format!("ctrl_{}", controls.len() + 1);
                    controls.push(ObservedControl {
                        control_id: cid,
                        name: if is_sens { String::new() } else { name },
                        role: role.into(),
                        class_name: cls,
                        rect,
                        hwnd: ch_hwnd,
                        is_password: is_pw,
                        is_enabled: is_en,
                        has_focus,
                        is_sensitive: is_sens,
                        risk_level: risk.into(),
                        value_preview_len: 0,
                    });
                }
                Ok(())
            })();
            if com_ok {
                CoUninitialize();
            }
        }
    }

    // 2. Ensure Win32 Edit child is included even if UIA skipped it.
    if inspect_controls {
        if let Some(edit_h) = find_first_edit_child(h) {
            let eh_u64 = edit_h.0 as u64;
            if !controls.iter().any(|c| c.hwnd == eh_u64) {
                let mut er = RECT::default();
                let _ = unsafe { GetWindowRect(edit_h, &mut er) };
                let style = unsafe { GetWindowLongW(edit_h, GWL_STYLE) };
                let is_pw = (style & ES_PASSWORD) != 0;
                let rect = RectPx {
                    left: er.left,
                    top: er.top,
                    right: er.right,
                    bottom: er.bottom,
                };
                controls.push(ObservedControl {
                    control_id: format!("ctrl_{}", controls.len() + 1),
                    name: "文本输入区".into(),
                    role: "edit".into(),
                    class_name: window_class_name(edit_h),
                    rect,
                    hwnd: eh_u64,
                    is_password: is_pw,
                    is_enabled: true,
                    has_focus: false,
                    is_sensitive: is_pw,
                    risk_level: if is_pw { "blocked" } else { "safe" }.into(),
                    value_preview_len: read_win32_edit_text(eh_u64).map(|s| s.len()).unwrap_or(0),
                });
            }
        }
    }

    ObservationSnapshot {
        hwnd: hwnd_val,
        pid,
        app_name,
        window_class,
        window_title: if blocked_reason.is_some() { String::new() } else { title.chars().take(120).collect() },
        window_rect,
        display_index,
        dpi: disp.dpi,
        scale: disp.scale,
        frame_id,
        is_elevated: elevated,
        is_sensitive_window: sensitive,
        blocked_reason,
        page_summary: passive_summary,
        controls,
    }
}

/// Paper reading has a separate, passive snapshot. In particular, it must
/// never fall back to WM_GETTEXT, focused text, or a guessed interactive target.
pub fn observe_reading_window(
    target_hwnd: u64,
    max_controls: usize,
    frame_id: u64,
) -> ObservationSnapshot {
    let mut snap = observe_window(target_hwnd, 0, frame_id);
    if snap.blocked_reason.is_some() || max_controls == 0 {
        return snap;
    }
    let h = HWND(snap.hwnd as *mut core::ffi::c_void);
    let Some(viewport) = reading_viewport(h, &snap) else {
        snap.blocked_reason = Some("foreground_window_changed".into());
        snap.window_title.clear();
        return snap;
    };
    let controls = unsafe {
        let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
        let result = reading_elements(h, viewport, max_controls.min(128));
        if com_ok {
            CoUninitialize();
        }
        result.unwrap_or_default()
    };
    // The provider can block while the user changes tabs, resizes or switches apps.
    if reading_viewport(h, &snap) != Some(viewport) {
        snap.blocked_reason = Some("foreground_window_changed".into());
        snap.window_title.clear();
        return snap;
    }
    snap.controls = controls;
    snap
}

fn reading_viewport(h: HWND, snap: &ObservationSnapshot) -> Option<RectPx> {
    unsafe {
        if h.is_invalid() || snap.pid == 0 || GetForegroundWindow() != h
            || !IsWindowVisible(h).as_bool() || IsIconic(h).as_bool()
            || window_process_info(h) != (snap.pid, snap.app_name.clone())
            || window_elevated(h)
        {
            return None;
        }
        let title = window_title_text(h);
        if is_sensitive_label(&title) || title.chars().take(120).ne(snap.window_title.chars()) {
            return None;
        }
        let mut r = RECT::default();
        GetClientRect(h, &mut r).ok()?;
        let mut origin = POINT::default();
        if !ClientToScreen(h, &mut origin).as_bool() || r.right <= 0 || r.bottom <= 0 {
            return None;
        }
        Some(RectPx {
            left: origin.x,
            top: origin.y,
            right: origin.x.checked_add(r.right)?,
            bottom: origin.y.checked_add(r.bottom)?,
        })
    }
}

fn reading_role(ct: UIA_CONTROLTYPE_ID) -> Option<&'static str> {
    if ct == UIA_TextControlTypeId {
        Some("text")
    } else if ct == UIA_ImageControlTypeId {
        Some("image")
    } else {
        None
    }
}

fn reading_rect_visible(r: RectPx, viewport: RectPx) -> bool {
    // Do not expose a provider's full paragraph when its bounds extend
    // outside the visible client area, or place a marker on a clipped line.
    r.left >= viewport.left && r.top >= viewport.top
        && r.right <= viewport.right && r.bottom <= viewport.bottom
        && r.right.checked_sub(r.left).unwrap_or(0) >= 4
        && r.bottom.checked_sub(r.top).unwrap_or(0) >= 4
}

unsafe fn reading_elements(
    h: HWND,
    viewport: RectPx,
    cap: usize,
) -> windows::core::Result<Vec<ObservedControl>> {
    let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)?;
    let root = uia.ElementFromHandle(h)?;
    let request = uia.CreateCacheRequest()?;
    request.SetTreeScope(TreeScope_Element)?;
    request.SetAutomationElementMode(AutomationElementMode_None)?;
    for id in [
        UIA_ControlTypePropertyId,
        UIA_IsOffscreenPropertyId,
        UIA_IsPasswordPropertyId,
        UIA_BoundingRectanglePropertyId,
        UIA_NamePropertyId,
        UIA_ClassNamePropertyId,
    ] {
        request.AddProperty(id)?;
    }
    let content = uia.ContentViewCondition()?;
    let arr = root.FindAllBuildCache(TreeScope_Descendants, &content, &request)?;
    let mut out: Vec<ObservedControl> = Vec::with_capacity(cap);
    let deadline = Instant::now() + Duration::from_millis(70);
    for i in 0..arr.Length()? {
        if out.len() >= cap || Instant::now() >= deadline || GetForegroundWindow() != h {
            break;
        }
        let Ok(el) = arr.GetElement(i) else { continue };
        let Some(role) = el.CachedControlType().ok().and_then(reading_role) else { continue };
        if el.CachedIsOffscreen().map(|b| b.as_bool()).unwrap_or(true)
            || el.CachedIsPassword().map(|b| b.as_bool()).unwrap_or(true)
        {
            continue;
        }
        let Ok(br) = el.CachedBoundingRectangle() else { continue };
        let rect = RectPx { left: br.left, top: br.top, right: br.right, bottom: br.bottom };
        if !reading_rect_visible(rect, viewport) {
            continue;
        }
        let (x, y) = rect.center();
        let hit = WindowFromPoint(POINT { x, y });
        if hit != h && !IsChild(h, hit).as_bool() {
            continue;
        }
        let (Ok(name), Ok(cls)) = (el.CachedName(), el.CachedClassName()) else { continue };
        let name = name.to_string();
        let name = name.trim();
        let class_name = cls.to_string();
        if (role == "text" && name.is_empty()) || is_sensitive_label(name)
            || is_sensitive_label(&class_name)
        {
            continue;
        }
        let name: String = name.chars().take(320).collect();
        if out.iter().any(|c| c.rect == rect && c.name == name && c.role == role) {
            continue;
        }
        out.push(ObservedControl {
            control_id: format!("reading_{}", out.len() + 1),
            name,
            role: role.into(),
            class_name: class_name.chars().take(80).collect(),
            rect,
            hwnd: 0,
            is_password: false,
            is_enabled: false,
            has_focus: false,
            is_sensitive: false,
            risk_level: "unknown".into(),
            value_preview_len: 0,
        });
    }
    Ok(out)
}

/// Keep source coordinates in physical pixels. Only scale the output bitmap.
pub(crate) fn capture_size(rect: RectPx, max_dim: u32) -> Result<(i32, i32), &'static str> {
    let w = rect.right.checked_sub(rect.left).unwrap_or(0);
    let h = rect.bottom.checked_sub(rect.top).unwrap_or(0);
    if w <= 0 || h <= 0 || max_dim == 0 {
        return Err("invalid_capture_dimensions");
    }
    let limit = max_dim.min(2560) as i64;
    let longest = w.max(h) as i64;
    if longest <= limit {
        return Ok((w, h));
    }
    let scaled = |n: i32| ((n as i64 * limit + longest / 2) / longest).max(1) as i32;
    Ok((scaled(w), scaled(h)))
}

/// Both memory and desktop sources use top-down 32-bit BGRA DIBs.
pub(crate) fn encode_bitmap(w: i32, h: i32, raw: &[u8]) -> String {
    let file_size = 54u32 + raw.len() as u32;
    let mut bmp_bytes = Vec::with_capacity(file_size as usize);
    bmp_bytes.extend_from_slice(b"BM");
    bmp_bytes.extend_from_slice(&file_size.to_le_bytes());
    bmp_bytes.extend_from_slice(&0u32.to_le_bytes());
    bmp_bytes.extend_from_slice(&54u32.to_le_bytes());
    bmp_bytes.extend_from_slice(&40u32.to_le_bytes());
    bmp_bytes.extend_from_slice(&w.to_le_bytes());
    bmp_bytes.extend_from_slice(&(-h).to_le_bytes());
    bmp_bytes.extend_from_slice(&1u16.to_le_bytes());
    bmp_bytes.extend_from_slice(&32u16.to_le_bytes());
    bmp_bytes.extend_from_slice(&[0u8; 24]);
    bmp_bytes.extend_from_slice(raw);
    base64::engine::general_purpose::STANDARD.encode(&bmp_bytes)
}

/// Strictly-authorized on-demand region capture in physical pixels.
/// Overlays created with WDA_EXCLUDEFROMCAPTURE are automatically excluded by Windows.
/// Returns (width, height, dpi, base64_bmp) in memory ONLY (never saved to disk).
pub fn capture_authorized_region(
    rect: RectPx,
    authorized: bool,
    max_dim: u32,
) -> Result<(u32, u32, u32, String), &'static str> {
    if !authorized {
        return Err("capture_not_authorized");
    }
    let (w, h) = capture_size(rect, max_dim)?;
    let displays = list_displays();
    let (cx, cy) = rect.center();
    let disp = displays[display_for_point(&displays, cx, cy)];

    unsafe {
        let src = GetDC(None);
        if src.is_invalid() {
            return Err("capture_dc_failed");
        }
        let mem = CreateCompatibleDC(Some(src));
        if mem.is_invalid() {
            ReleaseDC(None, src);
            return Err("capture_dc_failed");
        }
        let head = BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w,
            biHeight: -h,
            biPlanes: 1,
            biBitCount: 32,
            ..Default::default()
        };
        let mut bits = std::ptr::null_mut();
        let bmp = CreateDIBSection(
            Some(mem),
            &BITMAPINFO {
                bmiHeader: head,
                ..Default::default()
            },
            DIB_RGB_COLORS,
            &mut bits,
            None,
            0,
        );
        let mut out: Result<(u32, u32, u32, String), &'static str> = Err("capture_blt_failed");
        if let Ok(bmp) = bmp {
            let old = SelectObject(mem, bmp.into());
            let copied = if old.is_invalid() || bits.is_null() {
                false
            } else if (w, h) == (rect.width(), rect.height()) {
                BitBlt(mem, 0, 0, w, h, Some(src), rect.left, rect.top, SRCCOPY).is_ok()
            } else {
                // The source must cover the *whole* authorized region. Cropping
                // the upper-left corner breaks normalized pointer coordinates.
                if SetStretchBltMode(mem, HALFTONE) != 0 {
                    let _ = SetBrushOrgEx(mem, 0, 0, None);
                }
                StretchBlt(
                    mem, 0, 0, w, h, Some(src), rect.left, rect.top,
                    rect.width(), rect.height(), SRCCOPY,
                )
                .as_bool()
            };
            if copied && GdiFlush().as_bool() {
                let raw = std::slice::from_raw_parts(bits as *const u8, (w * h * 4) as usize);
                let b64 = encode_bitmap(w, h, raw);
                out = Ok((w as u32, h as u32, disp.dpi, b64));
            }
            if !old.is_invalid() {
                SelectObject(mem, old);
            }
            let _ = DeleteObject(bmp.into());
        }
        let _ = DeleteDC(mem);
        ReleaseDC(None, src);
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sensitive_and_risky_controls_classified_properly() {
        assert_eq!(classify_control_risk("密码", "edit", false), "blocked");
        assert_eq!(classify_control_risk("用户名", "edit", true), "blocked");
        assert_eq!(classify_control_risk("人机验证 CAPTCHA", "button", false), "blocked");
        assert_eq!(classify_control_risk("发送邮件", "button", false), "confirm_required");
        assert_eq!(classify_control_risk("删除文件", "button", false), "confirm_required");
        assert_eq!(classify_control_risk("确认付款", "button", false), "confirm_required");
        assert_eq!(classify_control_risk("", "button", false), "unknown");
        assert_eq!(classify_control_risk("?", "button", false), "unknown");
        assert_eq!(classify_control_risk("搜索框", "search", false), "safe");
    }

    #[test]
    fn verified_other_focus_is_allowed_but_unknown_or_invalid_focus_is_not() {
        let window = RectPx { left: -100, top: 0, right: 900, bottom: 500 };
        let mut ctrl = ObservedControl {
            control_id: "focus_1".into(),
            name: "页面".into(),
            role: "other".into(),
            class_name: "WebView".into(),
            rect: window,
            hwnd: 0,
            is_password: false,
            is_enabled: true,
            has_focus: true,
            is_sensitive: false,
            risk_level: "unknown".into(),
            value_preview_len: 0,
        };
        assert_eq!(validate_focus(&ctrl, window), Ok(()));
        ctrl.is_password = true;
        assert_eq!(validate_focus(&ctrl, window), Err("password_field_forbidden"));
        ctrl.is_password = false;
        ctrl.name = "验证码".into();
        assert_eq!(validate_focus(&ctrl, window), Err("sensitive_control_forbidden"));
        ctrl.name.clear();
        ctrl.is_enabled = false;
        assert_eq!(validate_focus(&ctrl, window), Err(FOCUS_UNVERIFIED));
        ctrl.is_enabled = true;
        ctrl.has_focus = false;
        assert_eq!(validate_focus(&ctrl, window), Err(FOCUS_UNVERIFIED));
        ctrl.has_focus = true;
        ctrl.rect = RectPx { left: 900, right: 1000, ..window };
        assert_eq!(validate_focus(&ctrl, window), Err(FOCUS_UNVERIFIED));
        ctrl.rect = RectPx { left: i32::MIN, right: i32::MAX, ..window };
        assert_eq!(validate_focus(&ctrl, window), Err(FOCUS_UNVERIFIED));
    }

    #[test]
    fn reading_snapshot_only_accepts_visible_static_elements() {
        assert_eq!(reading_role(UIA_TextControlTypeId), Some("text"));
        assert_eq!(reading_role(UIA_ImageControlTypeId), Some("image"));
        assert_eq!(reading_role(UIA_EditControlTypeId), None);
        assert_eq!(reading_role(UIA_ButtonControlTypeId), None);
        assert_eq!(reading_role(UIA_DocumentControlTypeId), None);
        let viewport = RectPx { left: -1920, top: 40, right: 0, bottom: 1080 };
        let line = RectPx { left: -1700, top: 100, right: -1100, bottom: 130 };
        assert!(reading_rect_visible(line, viewport));
        assert!(!reading_rect_visible(RectPx { left: -2000, ..line }, viewport));
        assert!(!reading_rect_visible(RectPx { bottom: 1100, ..line }, viewport));
        assert!(!reading_rect_visible(RectPx { right: -1700, ..line }, viewport));
    }

    #[test]
    fn capture_scales_entire_region_in_both_orientations() {
        let landscape = RectPx { left: -1920, top: 60, right: 0, bottom: 1140 };
        let portrait = RectPx { left: 120, top: -1920, right: 1200, bottom: 0 };
        assert_eq!(capture_size(landscape, 1080), Ok((1080, 608)));
        assert_eq!(capture_size(portrait, 1080), Ok((608, 1080)));
        assert_eq!(capture_size(landscape, 1920), Ok((1920, 1080)));
        assert_eq!(capture_size(portrait, 2560), Ok((1080, 1920)));
    }

    #[test]
    fn capture_rounds_thin_regions_and_caps_allocation() {
        let strip = RectPx { left: -4000, top: 10, right: 4000, bottom: 11 };
        assert_eq!(capture_size(strip, 1080), Ok((1080, 1)));
        assert_eq!(capture_size(strip, u32::MAX), Ok((2560, 1)));
        assert_eq!(capture_size(strip, 32), Ok((32, 1)));
        assert!(capture_size(strip, 0).is_err());
        assert!(capture_size(RectPx { right: -4000, ..strip }, 1080).is_err());
        assert!(capture_size(RectPx { bottom: 9, ..strip }, 1080).is_err());
        assert!(capture_size(RectPx { left: i32::MIN, ..strip }, 1080).is_err());
    }

    #[test]
    fn unauthorized_capture_is_refused() {
        let r = capture_authorized_region(
            RectPx {
                left: 0,
                top: 0,
                right: 100,
                bottom: 100,
            },
            false,
            1080,
        );
        assert_eq!(r, Err("capture_not_authorized"));
    }
}
