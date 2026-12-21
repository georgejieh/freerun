//! Whether the user is at the keyboard and mouse while a recording runs: which input counts as
//! the user's, when a burst of input starts, and when two Esc presses ask to stop.
//!
//! The rules live here, apart from the hooks that feed them, so they are tested on a clock the
//! tests set. Input that software injected, such as an agent's foreground `computer_use`
//! actions sent with `SendInput`, does not count. Nothing here keeps which key was pressed or
//! where the pointer was.

/// Time without real input after which the next input starts a new burst, in microseconds.
pub const IDLE_GAP_US: u64 = 1_000_000;
/// Longest time between two Esc presses that ask to stop, in microseconds.
pub const DOUBLE_ESCAPE_US: u64 = 400_000;
/// The Esc key's virtual-key code.
pub const VK_ESCAPE: u32 = 0x1B;

/// `KBDLLHOOKSTRUCT.flags`: the key event was injected.
pub const LLKHF_INJECTED: u32 = 0x10;
/// `KBDLLHOOKSTRUCT.flags`: the key event was injected by a process at a lower integrity level.
pub const LLKHF_LOWER_IL_INJECTED: u32 = 0x02;
/// `KBDLLHOOKSTRUCT.flags`: the key went up.
pub const LLKHF_UP: u32 = 0x80;
/// `MSLLHOOKSTRUCT.flags`: the mouse event was injected.
pub const LLMHF_INJECTED: u32 = 0x01;
/// `MSLLHOOKSTRUCT.flags`: the mouse event was injected by a process at a lower integrity level.
pub const LLMHF_LOWER_IL_INJECTED: u32 = 0x02;

/// Whether a low-level keyboard event with `flags` was injected by software.
pub fn is_injected_key(flags: u32) -> bool {
    flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED) != 0
}

/// Whether a low-level mouse event with `flags` was injected by software.
pub fn is_injected_mouse(flags: u32) -> bool {
    flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED) != 0
}

/// When the user's input was last seen, and whether new input starts a burst.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct ActivityTracker {
    last_input_us: Option<u64>,
}

impl ActivityTracker {
    /// A tracker that has seen no input, so the first input starts a burst.
    pub fn new() -> Self {
        Self::default()
    }

    /// Notes real input at `t_us` and returns whether it starts a burst: the first input, or
    /// input after at least `IDLE_GAP_US` without any.
    pub fn input(&mut self, t_us: u64) -> bool {
        let starts_burst = self
            .last_input_us
            .is_none_or(|last_us| t_us.saturating_sub(last_us) >= IDLE_GAP_US);
        self.last_input_us = Some(self.last_input_us.map_or(t_us, |last_us| last_us.max(t_us)));
        starts_burst
    }

    /// Time of the newest real input, if any came.
    pub fn last_input_us(&self) -> Option<u64> {
        self.last_input_us
    }
}

/// Time since the user's last real input at `now_us`, or since the recording started when none
/// came, in microseconds.
pub fn idle_us(last_input_us: Option<u64>, now_us: u64) -> u64 {
    now_us.saturating_sub(last_input_us.unwrap_or(0))
}

/// Watches key presses for two Esc presses less than `DOUBLE_ESCAPE_US` apart.
///
/// A press counts when the key was up before it, so holding Esc down, which repeats the key,
/// never asks to stop. Another key pressed between the two starts the count again.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct EscapeTracker {
    last_press_us: Option<u64>,
    is_down: bool,
}

impl EscapeTracker {
    /// A tracker that has seen no press.
    pub fn new() -> Self {
        Self::default()
    }

    /// Notes a key going down (`is_up` false) or up at `t_us`, and returns whether it is the
    /// second of two Esc presses close enough to stop.
    pub fn key(&mut self, virtual_key: u32, is_up: bool, t_us: u64) -> bool {
        if virtual_key != VK_ESCAPE {
            if !is_up {
                self.last_press_us = None;
            }
            return false;
        }
        if is_up {
            self.is_down = false;
            return false;
        }
        if std::mem::replace(&mut self.is_down, true) {
            return false;
        }
        match self.last_press_us {
            Some(last_us) if t_us.saturating_sub(last_us) < DOUBLE_ESCAPE_US => {
                self.last_press_us = None;
                true
            }
            _ => {
                self.last_press_us = Some(t_us);
                false
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn injected_input_is_told_apart_by_its_flags() {
        assert!(!is_injected_key(0));
        assert!(!is_injected_key(LLKHF_UP));
        assert!(is_injected_key(LLKHF_INJECTED));
        assert!(is_injected_key(
            LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED | LLKHF_UP
        ));
        assert!(!is_injected_mouse(0));
        assert!(is_injected_mouse(LLMHF_INJECTED));
        assert!(is_injected_mouse(LLMHF_LOWER_IL_INJECTED));
    }

    #[test]
    fn the_first_input_starts_a_burst_and_close_input_extends_it() {
        let mut tracker = ActivityTracker::new();
        assert!(tracker.input(5_000_000));
        assert!(!tracker.input(5_100_000));
        assert!(!tracker.input(5_900_000));
        assert!(!tracker.input(6_850_000));
        assert_eq!(tracker.last_input_us(), Some(6_850_000));
    }

    #[test]
    fn input_after_a_second_of_idle_starts_a_new_burst() {
        let mut tracker = ActivityTracker::new();
        assert!(tracker.input(0));
        assert!(!tracker.input(999_999));
        assert!(tracker.input(1_999_999));
        assert!(tracker.input(10_000_000));
    }

    #[test]
    fn input_stamped_before_the_newest_keeps_the_newest() {
        let mut tracker = ActivityTracker::new();
        tracker.input(2_000_000);
        assert!(!tracker.input(1_500_000));
        assert_eq!(tracker.last_input_us(), Some(2_000_000));
    }

    #[test]
    fn idle_time_counts_from_the_last_input_or_the_start() {
        assert_eq!(idle_us(Some(4_000_000), 7_500_000), 3_500_000);
        assert_eq!(idle_us(None, 7_500_000), 7_500_000);
        assert_eq!(idle_us(Some(8_000_000), 7_500_000), 0);
    }

    #[test]
    fn two_esc_presses_within_the_window_ask_to_stop_once() {
        let mut tracker = EscapeTracker::new();
        assert!(!tracker.key(VK_ESCAPE, false, 1_000_000));
        assert!(!tracker.key(VK_ESCAPE, true, 1_050_000));
        assert!(tracker.key(VK_ESCAPE, false, 1_399_999));
        assert!(!tracker.key(VK_ESCAPE, true, 1_450_000));
        assert!(!tracker.key(VK_ESCAPE, false, 1_500_000));
    }

    #[test]
    fn presses_further_apart_than_the_window_do_not_stop() {
        let mut tracker = EscapeTracker::new();
        tracker.key(VK_ESCAPE, false, 0);
        tracker.key(VK_ESCAPE, true, 50_000);
        assert!(!tracker.key(VK_ESCAPE, false, DOUBLE_ESCAPE_US));
    }

    #[test]
    fn a_held_esc_repeats_without_stopping() {
        let mut tracker = EscapeTracker::new();
        for t_us in (0..2_000_000).step_by(33_000) {
            assert!(!tracker.key(VK_ESCAPE, false, t_us));
        }
    }

    #[test]
    fn another_key_between_the_presses_starts_the_count_again() {
        let mut tracker = EscapeTracker::new();
        tracker.key(VK_ESCAPE, false, 0);
        tracker.key(VK_ESCAPE, true, 20_000);
        tracker.key(0x41, false, 100_000);
        tracker.key(0x41, true, 120_000);
        assert!(!tracker.key(VK_ESCAPE, false, 200_000));
    }
}
