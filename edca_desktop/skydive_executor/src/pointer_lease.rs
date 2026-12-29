//! Pointer lease and instant user-takeover revocation.
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT)
//! and extended for EDCA's rule:
//! - Explicit cursor move keeps the system pointer at the target position.
//! - Delegated clicks may borrow and return the pointer.
//! - Any user mouse/keyboard takeover immediately revokes control and forbids auto-resume.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub type Point = (i32, i32);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Hold {
    Free,
    Borrowed(Instant),
    Parked,
}

struct State {
    hold: Hold,
    home: Point,
    moved: Option<Instant>,
    revoked: bool,
    /// User movement during an explicit move/click/scroll still overrides the executor.
    /// Watching does not borrow the pointer or force a return to its old position.
    watched_delta: Option<Point>,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Verdict {
    pub hide: bool,
    pub warp: Option<Point>,
    pub revoked_control: bool,
}

pub struct Lease(Mutex<State>, AtomicBool);

impl Default for Lease {
    fn default() -> Self {
        Self(
            Mutex::new(State {
                hold: Hold::Free,
                home: (0, 0),
                moved: None,
                revoked: false,
                watched_delta: None,
            }),
            AtomicBool::new(false),
        )
    }
}

impl Lease {
    pub fn in_use(&self, gap: Duration) -> bool {
        self.0
            .lock()
            .unwrap()
            .moved
            .is_some_and(|t| t.elapsed() < gap)
    }

    pub fn is_revoked(&self) -> bool {
        self.0.lock().unwrap().revoked
    }

    /// Clear revocation ONLY on an explicit new user turn (never automatically!).
    pub fn reset_for_new_turn(&self) {
        let mut s = self.0.lock().unwrap();
        s.revoked = false;
        s.hold = Hold::Free;
        s.watched_delta = None;
    }

    pub fn watch_motion(&self) -> MotionGuard<'_> {
        self.0.lock().unwrap().watched_delta = Some((0, 0));
        MotionGuard(self)
    }

    pub fn revoke(&self) {
        let mut s = self.0.lock().unwrap();
        s.revoked = true;
        s.hold = Hold::Free;
        self.1.store(false, Ordering::SeqCst);
    }

    pub fn begin(&self, cursor: impl FnOnce() -> Point, longest: Duration) {
        let mut s = self.0.lock().unwrap();
        if s.hold != Hold::Parked {
            s.home = cursor();
        }
        s.hold = Hold::Borrowed(Instant::now() + longest);
    }

    pub fn hold_keys(&self, down: bool) {
        self.1.store(down, Ordering::SeqCst);
    }

    pub fn keys_held(&self) -> bool {
        self.1.load(Ordering::SeqCst)
    }

    pub fn park(&self) {
        let mut s = self.0.lock().unwrap();
        if s.hold != Hold::Free {
            s.hold = Hold::Parked;
        }
    }

    pub fn home(&self) -> Option<Point> {
        let s = self.0.lock().unwrap();
        (s.hold != Hold::Free).then_some(s.home)
    }

    pub fn end(&self) -> Option<Point> {
        let mut s = self.0.lock().unwrap();
        let home = (s.hold != Hold::Free).then_some(s.home);
        s.hold = Hold::Free;
        home
    }

    /// Called by the mouse hook for real physical mouse motion.
    pub fn on_move(&self, d: Point, now: Instant) -> Verdict {
        let mut s = self.0.lock().unwrap();
        s.moved = Some(now);
        if let Some(delta) = &mut s.watched_delta {
            delta.0 = delta.0.saturating_add(d.0);
            delta.1 = delta.1.saturating_add(d.1);
            if delta.0.unsigned_abs().saturating_add(delta.1.unsigned_abs()) >= 12 {
                s.watched_delta = None;
                s.hold = Hold::Free;
                s.revoked = true;
                return Verdict { revoked_control: true, ..Default::default() };
            }
        }
        if s.hold == Hold::Free {
            return Verdict::default();
        }
        s.home = (s.home.0 + d.0, s.home.1 + d.1);
        if matches!(s.hold, Hold::Borrowed(until) if now < until) {
            // Large physical movement while borrowed revokes control immediately.
            if d.0.abs() + d.1.abs() >= 12 {
                s.hold = Hold::Free;
                s.revoked = true;
                return Verdict {
                    hide: false,
                    warp: None,
                    revoked_control: true,
                };
            }
            return Verdict {
                hide: true,
                warp: None,
                revoked_control: false,
            };
        }
        s.hold = Hold::Free;
        Verdict {
            hide: true,
            warp: Some(s.home),
            revoked_control: false,
        }
    }

    pub fn on_press(&self, now: Instant) -> Verdict {
        let mut s = self.0.lock().unwrap();
        s.revoked = true;
        match s.hold {
            Hold::Free => Verdict {
                hide: false,
                warp: None,
                revoked_control: true,
            },
            Hold::Borrowed(until) if now < until => {
                s.hold = Hold::Free;
                Verdict {
                    hide: false,
                    warp: None,
                    revoked_control: true,
                }
            }
            _ => {
                s.hold = Hold::Free;
                Verdict {
                    hide: false,
                    warp: Some(s.home),
                    revoked_control: true,
                }
            }
        }
    }
}

pub struct MotionGuard<'a>(&'a Lease);

impl Drop for MotionGuard<'_> {
    fn drop(&mut self) {
        self.0.0.lock().unwrap().watched_delta = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LONG: Duration = Duration::from_secs(5);

    #[test]
    fn gradual_manual_drag_aborts_motion_only_while_active() {
        let lease = Lease::default();
        let now = Instant::now();
        assert_eq!(lease.on_move((99, 99), now), Verdict::default());
        {
            let _motion = lease.watch_motion();
            assert_eq!(lease.on_move((6, 0), now), Verdict::default());
            assert!(lease.on_move((6, 0), now).revoked_control);
            assert!(lease.is_revoked());
        }
        lease.reset_for_new_turn();
        assert_eq!(lease.on_move((99, 99), now), Verdict::default());
    }

    #[test]
    fn small_drift_during_loan_returns_home_and_big_takeover_revokes() {
        let (l, now) = (Lease::default(), Instant::now());
        l.begin(|| (100, 200), LONG);
        assert_eq!(
            l.on_move((3, -2), now),
            Verdict {
                hide: true,
                warp: None,
                revoked_control: false
            }
        );
        assert_eq!(l.end(), Some((103, 198)));
        assert!(!l.is_revoked());

        l.begin(|| (100, 200), LONG);
        let v = l.on_move((20, 5), now);
        assert!(v.revoked_control);
        assert!(l.is_revoked());
        assert_eq!(l.home(), None);

        l.reset_for_new_turn();
        assert!(!l.is_revoked());
    }

    #[test]
    fn user_press_immediately_revokes_lease() {
        let (l, now) = (Lease::default(), Instant::now());
        l.begin(|| (10, 10), LONG);
        let v = l.on_press(now);
        assert!(v.revoked_control);
        assert!(l.is_revoked());
    }
}
