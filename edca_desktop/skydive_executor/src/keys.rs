//! Key names <-> virtual-key codes, and combinations such as "ctrl+alt+esc" or "f8".
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).
use anyhow::{bail, Result};

pub const SHIFT: u16 = 0x10;
pub const CTRL: u16 = 0x11;
pub const ALT: u16 = 0x12;
pub const WIN: u16 = 0x5B;
pub const ESC: u16 = 0x1B;
pub const ENTER: u16 = 0x0D;
pub const TAB: u16 = 0x09;
pub const F8: u16 = 0x77;

pub const RIGHT_CTRL: u16 = 0xA3;
pub const RIGHT_ALT: u16 = 0xA5;
pub const MOUSE4: u16 = 0x05;
pub const MOUSE5: u16 = 0x06;

pub fn vk(name: &str) -> Option<u16> {
    Some(match name {
        "ctrl" | "control" => CTRL,
        "alt" | "option" => ALT,
        "shift" => SHIFT,
        "win" | "windows" | "super" | "meta" | "cmd" => WIN,
        "enter" | "return" => ENTER,
        "esc" | "escape" => ESC,
        "tab" => TAB,
        "space" | "spacebar" => 0x20,
        "backspace" => 0x08,
        "delete" | "del" => 0x2E,
        "insert" | "ins" => 0x2D,
        "home" => 0x24,
        "end" => 0x23,
        "pageup" | "page_up" | "pgup" => 0x21,
        "pagedown" | "page_down" | "pgdn" => 0x22,
        "left" | "arrowleft" => 0x25,
        "up" | "arrowup" => 0x26,
        "right" | "arrowright" => 0x27,
        "down" | "arrowdown" => 0x28,
        "printscreen" | "prtsc" => 0x2C,
        "apps" | "menu" | "contextmenu" => 0x5D,
        "pause" | "break" => 0x13,
        "scrolllock" | "scroll_lock" => 0x91,
        "plus" | "=" => 0xBB,
        "minus" | "-" => 0xBD,
        "," => 0xBC,
        "." => 0xBE,
        "/" => 0xBF,
        ";" => 0xBA,
        "`" => 0xC0,
        "[" => 0xDB,
        "\\" => 0xDC,
        "]" => 0xDD,
        "'" => 0xDE,
        _ => {
            let b = name.as_bytes();
            match b {
                [c] if c.is_ascii_alphanumeric() => c.to_ascii_uppercase() as u16,
                [b'f', rest @ ..] => match std::str::from_utf8(rest).ok()?.parse::<u16>().ok()? {
                    n @ 1..=24 => 0x70 + n - 1,
                    _ => return None,
                },
                _ => return None,
            }
        }
    })
}

/// Keys that can safely serve as single-key push-to-talk triggers (e.g., F8, F9, Right Ctrl).
pub fn spare(vk: u16) -> bool {
    matches!(
        vk,
        0x70..=0x87
            | 0x21..=0x24
            | 0x2C..=0x2D
            | 0x5D
            | 0x13
            | 0x91
            | RIGHT_CTRL
            | RIGHT_ALT
            | MOUSE4
            | MOUSE5
    )
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Hold {
    Key(u16),
    Mods(u8),
}

pub fn to_hold(name: &str) -> Option<Hold> {
    if name.contains('+') {
        let all = name
            .split('+')
            .map(|k| vk(&k.trim().to_lowercase()).map(modifier).filter(|&m| m != 0))
            .try_fold(0u8, |all, m| Some(all | m?))?;
        return (all.count_ones() > 1).then_some(Hold::Mods(all));
    }
    let norm = name.trim().to_lowercase().replace([' ', '-'], "_");
    let k = match norm.as_str() {
        "right_ctrl" | "rctrl" | "right_control" => RIGHT_CTRL,
        "right_alt" | "ralt" | "altgr" => RIGHT_ALT,
        "mouse4" | "mouse_4" => MOUSE4,
        "mouse5" | "mouse_5" => MOUSE5,
        n => vk(n)?,
    };
    spare(k).then_some(Hold::Key(k))
}

pub fn modifier(vk: u16) -> u8 {
    match vk {
        0x11 | 0xA2 | 0xA3 => 1,
        0x12 | 0xA4 | 0xA5 => 2,
        0x10 | 0xA0 | 0xA1 => 4,
        0x5B | 0x5C => 8,
        _ => 0,
    }
}

pub fn extended(vk: u16) -> bool {
    matches!(
        vk,
        0x21..=0x28 | 0x2C..=0x2E | 0x5B..=0x5D | RIGHT_CTRL | RIGHT_ALT
    )
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Combo {
    pub mods: u8,
    pub keys: Vec<u16>,
}

impl Combo {
    pub fn parse(s: &str) -> Result<Self> {
        let s = s.trim().to_lowercase();
        let s = if s == "+" {
            "plus".into()
        } else if let Some(p) = s.strip_suffix("++") {
            format!("{p}+plus")
        } else {
            s
        };
        let mut keys = vec![];
        for part in s.split('+').map(str::trim).filter(|p| !p.is_empty()) {
            match vk(part) {
                Some(k) if !keys.contains(&k) => keys.push(k),
                Some(_) => {}
                None => bail!("unknown key {part:?}"),
            }
        }
        if keys.is_empty() {
            bail!("empty key combo");
        }
        let mods = keys.iter().fold(0, |m, &k| m | modifier(k));
        Ok(Self { mods, keys })
    }

    pub fn main(&self) -> Option<u16> {
        let non_mods: Vec<u16> = self
            .keys
            .iter()
            .copied()
            .filter(|&k| modifier(k) == 0)
            .collect();
        (non_mods.len() == 1).then(|| non_mods[0])
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_f8_and_emergency_stop_parse() {
        assert_eq!(to_hold("F8"), Some(Hold::Key(F8)));
        assert_eq!(to_hold("f9"), Some(Hold::Key(0x78)));
        assert_eq!(to_hold("right_ctrl"), Some(Hold::Key(RIGHT_CTRL)));
        assert_eq!(to_hold("ctrl+alt"), Some(Hold::Mods(3)));
        assert_eq!(to_hold("a"), None);

        let stop = Combo::parse("Ctrl+Alt+Esc").unwrap();
        assert_eq!(stop.mods, 3);
        assert_eq!(stop.main(), Some(ESC));
    }
}
