//! Modifier-chord push-to-talk state machine (e.g., "ctrl+alt").
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).
use crate::input_hook::{GuardEv, REPEATS};
use crate::keys::{modifier, RIGHT_ALT};
use std::time::Instant;

pub const NOTHING: u16 = 0xE8;

#[derive(Debug, Default, PartialEq)]
pub struct Step {
    pub evs: Vec<GuardEv>,
    pub hide: bool,
    pub tell: Vec<(u16, bool)>,
}

pub struct Chord {
    want: u8,
    seen: Vec<u16>,
    own: Vec<u16>,
    talking: bool,
    spoilt: bool,
    altgr: bool,
    last: Option<Instant>,
}

fn bits(keys: &[u16]) -> u8 {
    keys.iter().fold(0, |m, &k| m | modifier(k))
}

impl Chord {
    pub fn new(want: u8) -> Self {
        Self {
            want,
            seen: vec![],
            own: vec![],
            talking: false,
            spoilt: false,
            altgr: false,
            last: None,
        }
    }

    pub fn known(&self) -> u8 {
        bits(&self.seen)
    }

    pub fn captured(&self) -> u8 {
        bits(&self.own)
    }

    pub fn cancel(&mut self) -> bool {
        self.spoilt |= !self.own.is_empty();
        std::mem::take(&mut self.talking)
    }

    fn gone(&mut self, now: Instant) -> Vec<GuardEv> {
        if self.own.is_empty() || self.last.is_some_and(|t| now - t < REPEATS) {
            return vec![];
        }
        self.own.clear();
        self.spoilt = false;
        std::mem::take(&mut self.talking)
            .then_some(GuardEv::Talk(false))
            .into_iter()
            .collect()
    }

    pub fn clicked(&mut self, now: Instant) -> Vec<GuardEv> {
        self.spoilt |= !self.seen.is_empty();
        self.gone(now)
    }

    pub fn modifier(&mut self, vk: u16, scan: u32, down: bool, held: u8, now: Instant) -> Step {
        if vk == 0xA2 && scan == 0x21D {
            self.altgr = down;
            return Step::default();
        }
        if vk == RIGHT_ALT && self.altgr {
            return Step::default();
        }
        self.seen.retain(|&k| k == vk || held & modifier(k) != 0);
        if !down {
            return self.up(vk);
        }
        let mut evs = self.gone(now);
        if self.own.contains(&vk) {
            self.last = Some(now);
            return Step {
                evs,
                hide: true,
                tell: vec![],
            };
        }
        if self.seen.contains(&vk) {
            return Step {
                evs,
                ..Step::default()
            };
        }
        if !self.talking
            && !self.spoilt
            && bits(&self.seen) | bits(&self.own) | modifier(vk) == self.want
        {
            let mut tell = vec![];
            if self.seen.iter().any(|&k| modifier(k) != 1) {
                tell.extend([(NOTHING, true), (NOTHING, false)]);
            }
            tell.extend(self.seen.iter().rev().map(|&k| (k, false)));
            self.own.append(&mut self.seen);
            self.own.push(vk);
            (self.talking, self.last) = (true, Some(now));
            evs.push(GuardEv::Talk(true));
            return Step {
                evs,
                hide: true,
                tell,
            };
        }
        if self.own.is_empty() {
            self.seen.push(vk);
            return Step {
                evs,
                ..Step::default()
            };
        }
        let s = self.hand_back(vk);
        self.seen.push(vk);
        s
    }

    fn up(&mut self, vk: u16) -> Step {
        let ours = self.own.contains(&vk);
        self.own.retain(|&k| k != vk);
        self.seen.retain(|&k| k != vk);
        if self.own.is_empty() && self.seen.is_empty() {
            self.spoilt = false;
        }
        let ends = ours && std::mem::take(&mut self.talking);
        Step {
            evs: ends.then_some(GuardEv::Talk(false)).into_iter().collect(),
            hide: ours,
            tell: vec![],
        }
    }

    pub fn other(&mut self, vk: u16, now: Instant) -> Step {
        let evs = self.clicked(now);
        if self.own.is_empty() {
            Step {
                evs,
                ..Step::default()
            }
        } else {
            self.hand_back(vk)
        }
    }

    fn hand_back(&mut self, vk: u16) -> Step {
        let evs = std::mem::take(&mut self.talking)
            .then_some(GuardEv::NoTalk)
            .into_iter()
            .collect();
        self.seen.append(&mut self.own);
        self.spoilt = true;
        let tell = self.seen.iter().chain([&vk]).map(|&k| (k, true)).collect();
        Step {
            evs,
            hide: true,
            tell,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    const CTRL: u16 = 0xA2;
    const ALT: u16 = 0xA4;
    const A: u16 = 0x41;

    #[test]
    fn chord_starts_talk_and_hands_back_shortcuts() {
        let mut c = Chord::new(3);
        let t = Instant::now();
        let s1 = c.modifier(CTRL, 0, true, 0, t);
        assert!(s1.evs.is_empty());
        let s2 = c.modifier(ALT, 0, true, 1, t + Duration::from_millis(20));
        assert_eq!(s2.evs, vec![GuardEv::Talk(true)]);
        let s3 = c.other(A, t + Duration::from_millis(40));
        assert_eq!(s3.evs, vec![GuardEv::NoTalk]);
        assert!(s3.hide);
    }
}
