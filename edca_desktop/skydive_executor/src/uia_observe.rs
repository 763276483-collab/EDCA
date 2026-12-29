//! Local UI Automation observation, sensitive/password/CAPTCHA guard, focus text readback,
//! and strictly-authorized on-demand cropped screen capture.
use crate::displays::{display_for_point, list as list_displays, RectPx};
use crate::input::window_elevated;
use base64::Engine as _;
use serde::{Deserialize, Serialize};
use std::mem::size_of;
use std::time::{Duration, Instant};
use windows::core::{Interface, BOOL};
use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM, RECT, WPARAM};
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

/// Inspects a window via local UI Automation + Win32 child fallback.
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
    let blocked_reason = if elevated {
        Some("elevated_window_forbidden".into())
    } else if sensitive {
        Some("sensitive_window_forbidden".into())
    } else {
        None
    };

    let mut controls: Vec<ObservedControl> = Vec::new();
    let mut passive_summary: Vec<String> = Vec::new();
    let cap = max_controls.clamp(1, 128);

    // 1. Collect UIA controls (works for Edge/Chrome web pages, WinUI Notepad, standard apps).
    // Prioritize interactive controls so dense pages with many static text labels never starve inputs/buttons!
    if blocked_reason.is_none() && hwnd_val != 0 {
        let deadline = Instant::now() + Duration::from_millis(420);
        unsafe {
            let com_ok = CoInitializeEx(None, COINIT_MULTITHREADED).is_ok();
            let _ = (|| -> windows::core::Result<()> {
                let uia: IUIAutomation =
                    CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)?;
                let root = uia.ElementFromHandle(h)?;
                let cond = uia.CreateTrueCondition()?;
                let arr = root.FindAll(TreeScope_Descendants, &cond)?;
                let count = arr.Length()?;
                for i in 0..count {
                    if controls.len() >= cap || Instant::now() > deadline {
                        break;
                    }
                    let Ok(el) = arr.GetElement(i) else { continue };
                    let ct = el.CurrentControlType().unwrap_or(UIA_CustomControlTypeId);
                    let name = el
                        .CurrentName()
                        .map(|s| s.to_string())
                        .unwrap_or_default()
                        .trim()
                        .to_string();
                    let role = uia_control_type_role(ct, &name);
                    let is_pw = el
                        .CurrentIsPassword()
                        .map(|b| b.as_bool())
                        .unwrap_or(false);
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
                    let Ok(br) = el.CurrentBoundingRectangle() else {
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
                    let is_en = el
                        .CurrentIsEnabled()
                        .map(|b| b.as_bool())
                        .unwrap_or(true);
                    let has_focus = el
                        .CurrentHasKeyboardFocus()
                        .map(|b| b.as_bool())
                        .unwrap_or(false);
                    let cls = el
                        .CurrentClassName()
                        .map(|s| s.to_string())
                        .unwrap_or_default();
                    let ch_hwnd = el
                        .CurrentNativeWindowHandle()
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
    if blocked_reason.is_none() && hwnd_val != 0 {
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
        window_title: if sensitive || elevated { String::new() } else { title.chars().take(120).collect() },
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

/// Strictly-authorized on-demand cropped region capture in physical pixels.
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
    let w = rect.width().clamp(1, max_dim.clamp(64, 2560) as i32);
    let h = rect.height().clamp(1, max_dim.clamp(64, 2560) as i32);
    let displays = list_displays();
    let (cx, cy) = rect.center();
    let disp = displays[display_for_point(&displays, cx, cy)];

    unsafe {
        let src = GetDC(None);
        if src.is_invalid() {
            return Err("capture_dc_failed");
        }
        let mem = CreateCompatibleDC(Some(src));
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
            if BitBlt(mem, 0, 0, w, h, Some(src), rect.left, rect.top, SRCCOPY).is_ok() {
                let raw = std::slice::from_raw_parts(bits as *const u8, (w * h * 4) as usize);
                // Pack minimal 32-bit BMP header + BGRA payload in RAM (zero external image crates).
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
                let b64 = base64::engine::general_purpose::STANDARD.encode(&bmp_bytes);
                out = Ok((w as u32, h as u32, disp.dpi, b64));
            }
            SelectObject(mem, old);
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
