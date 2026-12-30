//! Per-executor defaults; streaming packets carry content, never style state.
use crate::protocol::OverlayPosition;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub const FG_MAIN: u32 = 0x00FC_F5EF;
pub const BG_CARD: u32 = 0x0021_1610;
pub const BG_FIELD: u32 = 0x002C_1E16;

#[derive(Default, Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum StyleTarget {
    #[default]
    Card,
    InputBar,
    Both,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct StyleRequest {
    pub target: StyleTarget,
    pub card_id: Option<String>,
    pub font_size: Option<u8>,
    pub text_color: Option<String>,
    pub bold: Option<bool>,
    pub reset: bool,
    pub direction: Option<String>,
    pub pixels: i32,
    pub position: Option<OverlayPosition>,
}

impl StyleRequest {
    pub fn moves(&self) -> bool { self.position.is_some() || self.direction.is_some() }
    pub fn card(&self) -> bool { self.target != StyleTarget::InputBar }
    pub fn bar(&self) -> bool { self.target != StyleTarget::Card }

    pub fn updated(&self, mut styles: DockStyles) -> Result<DockStyles, &'static str> {
        if self.position.is_some() && self.direction.is_some()
            || self.moves() && self.target == StyleTarget::Both
            || self.card_id.as_ref().is_some_and(|id| !self.card() || id.trim().is_empty())
            || !(0..=2000).contains(&self.pixels)
            || self.direction.as_deref().is_some_and(|d| !matches!(d,
                "left" | "right" | "up" | "down" | "top_left" | "top_right" |
                "bottom_left" | "bottom_right" | "center" | "top" | "bottom" | "center_left" | "center_right"))
        {
            return Err("invalid_overlay_position");
        }
        if self.font_size.is_some_and(|v| !(12..=36).contains(&v)) {
            return Err("invalid_font_size");
        }
        let color = self.text_color.as_deref().map(parse_color).transpose()?;
        let update = |style: &mut TextStyle, defaults: TextStyle| {
            if self.reset { *style = defaults; }
            if let Some(v) = self.font_size { style.size = v; }
            if let Some(v) = self.bold { style.bold = v; }
            if let Some(v) = color {
                style.color = v;
                style.background = readable_background(v, defaults.background);
            }
        };
        if self.card() { update(&mut styles.card, TextStyle::CARD); }
        if self.bar() { update(&mut styles.bar, TextStyle::BAR); }
        Ok(styles)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TextStyle {
    pub size: u8,
    pub bold: bool,
    pub color: u32,
    pub background: u32,
}

impl TextStyle {
    pub const CARD: TextStyle = TextStyle { size: 16, bold: false, color: FG_MAIN, background: BG_CARD };
    pub const BAR: TextStyle = TextStyle { size: 18, bold: false, color: FG_MAIN, background: BG_FIELD };
    pub fn info(self) -> Value {
        json!({"font_size":self.size, "bold":self.bold, "text_color":hex(self.color),
               "background_color":hex(self.background)})
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DockStyles {
    pub card: TextStyle,
    pub bar: TextStyle,
}

impl Default for DockStyles {
    fn default() -> Self { Self { card: TextStyle::CARD, bar: TextStyle::BAR } }
}

// Win32 COLORREF uses low byte red. Do not treat RGB text as COLORREF.
fn parse_color(value: &str) -> Result<u32, &'static str> {
    let hex = value.strip_prefix('#').filter(|s| s.len() == 6 && s.bytes().all(|b| b.is_ascii_hexdigit()))
        .ok_or("invalid_text_color")?;
    let rgb = u32::from_str_radix(hex, 16).map_err(|_| "invalid_text_color")?;
    Ok(rgb.swap_bytes() >> 8)
}

fn hex(bgr: u32) -> String { format!("#{:06X}", bgr.swap_bytes() >> 8) }

fn luminance(c: u32) -> f64 {
    let linear = |v: u32| {
        let x = (v & 255) as f64 / 255.;
        if x <= 0.04045 { x / 12.92 } else { ((x + 0.055) / 1.055).powf(2.4) }
    };
    0.2126 * linear(c) + 0.7152 * linear(c >> 8) + 0.0722 * linear(c >> 16)
}

pub fn contrast(a: u32, b: u32) -> f64 {
    let (a, b) = (luminance(a), luminance(b));
    (a.max(b) + 0.05) / (a.min(b) + 0.05)
}

fn readable_background(fg: u32, normal: u32) -> u32 {
    // Preserve the exact requested ink; choose light paper, white or black as needed.
    [normal, 0x00FC_F8F5, 0x00FF_FFFF, 0].into_iter()
        .find(|&bg| contrast(fg, bg) >= 4.5).unwrap_or(normal)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rgb_is_preserved_even_for_dark_ink_and_ambiguous_midtones() {
        assert_eq!(parse_color("#f0650b"), Ok(0x000B_65F0));
        for color in [0, 0x0057150b, 0x00767773, 0x00FF0000, 0x000000FF, 0x00FFFFFF]
            .into_iter().chain((0..=255).map(|i| i * 0x010101)) {
            let patch = StyleRequest { target:StyleTarget::Both, text_color:Some(hex(color)), ..Default::default() };
            let styles = patch.updated(DockStyles::default()).unwrap();
            for style in [styles.card, styles.bar] {
                assert_eq!(style.color, color);
                assert!(contrast(style.color, style.background) >= 4.5);
            }
        }
        for bad in ["#FFF", "notcolor", "#00000000", "112233", "#-0Fa00", "#红绿"] {
            assert!(parse_color(bad).is_err());
        }
    }
}
