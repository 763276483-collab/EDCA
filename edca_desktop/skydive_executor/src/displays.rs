//! Multi-monitor geometry (physical pixels, negative coordinates) and per-monitor DPI.
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).
use serde::{Deserialize, Serialize};
use std::mem::size_of;
use windows::core::BOOL;
use windows::Win32::Foundation::{HWND, LPARAM, RECT};
use windows::Win32::Graphics::Gdi::{
    EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO,
};
use windows::Win32::UI::HiDpi::{
    GetDpiForMonitor, SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    MDT_EFFECTIVE_DPI,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetClassNameW, GetForegroundWindow, GetWindowRect, IsIconic, MONITORINFOF_PRIMARY,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RectPx {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl RectPx {
    pub fn width(self) -> i32 {
        (self.right - self.left).max(0)
    }

    pub fn height(self) -> i32 {
        (self.bottom - self.top).max(0)
    }

    pub fn center(self) -> (i32, i32) {
        (self.left + self.width() / 2, self.top + self.height() / 2)
    }

    pub fn contains(self, x: i32, y: i32) -> bool {
        x >= self.left && x < self.right && y >= self.top && y < self.bottom
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Display {
    pub x: i32,
    pub y: i32,
    pub w: u32,
    pub h: u32,
    pub work: RectPx,
    pub dpi: u32,
    /// Windows scaling in percent (100, 125, 150, 200...).
    pub scale: u32,
    pub primary: bool,
}

impl Display {
    pub fn bounds(&self) -> RectPx {
        RectPx {
            left: self.x,
            top: self.y,
            right: self.x + self.w as i32,
            bottom: self.y + self.h as i32,
        }
    }

    pub fn scale_factor(&self) -> f32 {
        (self.scale as f32 / 100.0).max(0.5)
    }

    pub fn overlap(&self, r: RectPx) -> i64 {
        let w = (r.right.min(self.x + self.w as i32) - r.left.max(self.x)).max(0) as i64;
        let h = (r.bottom.min(self.y + self.h as i32) - r.top.max(self.y)).max(0) as i64;
        w * h
    }
}

pub fn enable_per_monitor_dpi() {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

pub fn sorted(mut v: Vec<Display>) -> Vec<Display> {
    v.sort_by_key(|d| (!d.primary, d.x, d.y));
    v
}

unsafe extern "system" fn each(m: HMONITOR, _: HDC, _: *mut RECT, out: LPARAM) -> BOOL {
    let out = unsafe { &mut *(out.0 as *mut Vec<Display>) };
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    if unsafe { GetMonitorInfoW(m, &mut info) }.as_bool() {
        let r = info.rcMonitor;
        let wa = info.rcWork;
        let (mut dx, mut dy) = (96u32, 96u32);
        let _ = unsafe { GetDpiForMonitor(m, MDT_EFFECTIVE_DPI, &mut dx, &mut dy) };
        let dpi = if dx == 0 { 96 } else { dx };
        out.push(Display {
            x: r.left,
            y: r.top,
            w: (r.right - r.left).max(1) as u32,
            h: (r.bottom - r.top).max(1) as u32,
            work: RectPx {
                left: wa.left,
                top: wa.top,
                right: wa.right,
                bottom: wa.bottom,
            },
            dpi,
            scale: (dpi * 100 / 96).max(50),
            primary: info.dwFlags & MONITORINFOF_PRIMARY != 0,
        });
    }
    true.into()
}

pub fn list() -> Vec<Display> {
    let mut v: Vec<Display> = vec![];
    let _ = unsafe {
        EnumDisplayMonitors(
            None,
            None,
            Some(each),
            LPARAM(&mut v as *mut Vec<Display> as isize),
        )
    };
    if v.is_empty() {
        v.push(Display {
            x: 0,
            y: 0,
            w: 1920,
            h: 1080,
            work: RectPx {
                left: 0,
                top: 0,
                right: 1920,
                bottom: 1040,
            },
            dpi: 96,
            scale: 100,
            primary: true,
        });
    }
    sorted(v)
}

fn spans_all(class: &str) -> bool {
    matches!(
        class,
        "Progman" | "WorkerW" | "Shell_TrayWnd" | "Shell_SecondaryTrayWnd"
    )
}

pub fn holding(displays: &[Display], r: RectPx) -> Option<usize> {
    let (i, d) = displays.iter().enumerate().max_by_key(|(_, d)| d.overlap(r))?;
    (d.overlap(r) > 0).then_some(i)
}

pub fn display_for_point(displays: &[Display], x: i32, y: i32) -> usize {
    displays
        .iter()
        .position(|d| d.bounds().contains(x, y))
        .unwrap_or(0)
}

pub fn front_window_and_display(displays: &[Display]) -> (u64, Option<usize>) {
    unsafe {
        let h = GetForegroundWindow();
        if h == HWND::default() || IsIconic(h).as_bool() {
            return (h.0 as u64, None);
        }
        let mut name = [0u16; 64];
        let n = GetClassNameW(h, &mut name) as usize;
        if spans_all(&String::from_utf16_lossy(&name[..n])) {
            return (h.0 as u64, None);
        }
        let mut r = RECT::default();
        if GetWindowRect(h, &mut r).is_err() {
            return (h.0 as u64, None);
        }
        let rect = RectPx {
            left: r.left,
            top: r.top,
            right: r.right,
            bottom: r.bottom,
        };
        (h.0 as u64, holding(displays, rect))
    }
}

pub fn layout_signature(displays: &[Display]) -> String {
    displays
        .iter()
        .map(|d| format!("{},{},{},{},{}", d.x, d.y, d.w, d.h, d.scale))
        .collect::<Vec<_>>()
        .join("|")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk(x: i32, y: i32, w: u32, h: u32, scale: u32, primary: bool) -> Display {
        Display {
            x,
            y,
            w,
            h,
            work: RectPx {
                left: x,
                top: y,
                right: x + w as i32,
                bottom: y + h as i32 - 40,
            },
            dpi: scale * 96 / 100,
            scale,
            primary,
        }
    }

    #[test]
    fn mixed_dpi_and_negative_coordinates_sort_and_hold_correctly() {
        let all = sorted(vec![
            mk(-1920, -200, 1920, 1080, 100, false),
            mk(0, 0, 2560, 1440, 150, true),
        ]);
        assert!(all[0].primary);
        assert_eq!(all[0].scale, 150);
        assert_eq!(all[1].x, -1920);
        assert_eq!(all[1].scale, 100);
        assert_eq!(
            holding(
                &all,
                RectPx {
                    left: -800,
                    top: 100,
                    right: -200,
                    bottom: 600
                }
            ),
            Some(1)
        );
        assert_eq!(display_for_point(&all, -500, 100), 1);
        assert_eq!(display_for_point(&all, 500, 500), 0);
    }

    #[test]
    fn real_displays_can_be_enumerated() {
        let all = list();
        assert!(!all.is_empty());
        assert!(all[0].primary);
    }
}
