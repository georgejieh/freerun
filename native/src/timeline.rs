//! A recording's timeline: the events capture, audio, marks and agent actions put on it, the
//! change bursts its frames show, and the condition reads and watches wait on for new media.
//!
//! The capture and audio threads report to it as they run, so the events it holds cover the
//! whole recording, not only the part the hot tier still holds.
//!
//! The timeline holds the recording's end. Capture ending and a stop set it under the same lock
//! that every entry is added under, so a request sees the end and its entry is refused, or its
//! entry lies before the end; nothing reported at or after the end is kept.

use std::sync::{Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Instant;

use crate::audio::AudioEvent;
use crate::capture::{CaptureEvent, CaptureEventKind, EndReason};

mod event;
mod state;

pub use event::{
    Action, ActionEdge, AgentPause, ChangeBurst, Delivery, DeliveryMode, Event, EventKind,
    HotkeyAction, StopTrigger, UserEvent, round_score,
};
use state::push_bounded;
pub use state::{CaptureState, Entry, TimelineState};

/// Longest mark or action label, in characters.
pub const MAX_LABEL_CHARS: usize = 200;
/// Change score at or above which a frame is a change spike. On a 1080p screen a line of text
/// scores about 0.006, so a spike is more than a line of typing: a window opening, a page
/// changing, a scroll.
pub const SPIKE_SCORE: f32 = 0.02;
/// Time without a spike after which a change burst ends, in microseconds.
pub const BURST_GAP_US: u64 = 1_000_000;

/// How a wait on the timeline ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WaitEnd {
    /// The condition the caller waited for came true.
    Done,
    /// The deadline passed first.
    TimedOut,
    /// The request was stopped first.
    Stopped,
}

/// The timeline of one recording, shared by its capture and audio threads and its reads.
#[derive(Debug, Default)]
pub struct Timeline {
    state: Mutex<TimelineState>,
    changed: Condvar,
}

impl Timeline {
    /// An empty timeline.
    pub fn new() -> Self {
        Self::default()
    }

    /// The state, for reading.
    pub fn lock(&self) -> MutexGuard<'_, TimelineState> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn report(&self, update: impl FnOnce(&mut TimelineState)) {
        let mut state = self.lock();
        update(&mut state);
        state.reports += 1;
        drop(state);
        self.changed.notify_all();
    }

    /// Notes an access unit the hot tier stored, and the change burst its score starts or
    /// extends; a unit at or after the end changes no burst.
    pub fn unit_stored(&self, t_us: u64, change_score: f32) {
        self.report(|state| {
            state.newest_unit_us = Some(state.newest_unit_us.map_or(t_us, |n| n.max(t_us)));
            let is_spike = change_score.is_nan() || change_score >= SPIKE_SCORE;
            if !is_spike || !state.is_before_end(t_us) {
                return;
            }
            let score = if change_score.is_nan() {
                1.0
            } else {
                change_score
            };
            match state.bursts.back_mut() {
                Some(burst) if t_us < burst.end_us + BURST_GAP_US => {
                    burst.end_us = burst.end_us.max(t_us);
                    burst.peak_score = burst.peak_score.max(score);
                }
                _ => push_bounded(
                    &mut state.bursts,
                    ChangeBurst {
                        start_us: t_us,
                        end_us: t_us,
                        peak_score: score,
                    },
                ),
            }
        });
    }

    /// Adds a capture event. `capture_ended` ends the timeline, as `end_capture` does; any
    /// other event at or after the end is dropped.
    pub fn capture_event(&self, event: CaptureEvent) {
        if let CaptureEventKind::Ended(reason) = event.kind {
            self.end_capture(event.t_us, reason);
            return;
        }
        self.report(|state| {
            if state.is_before_end(event.t_us) {
                push_bounded(&mut state.capture, event);
            }
        });
    }

    /// Ends the timeline and adds `capture_ended` with `reason` at the end, at `t_us` or at the
    /// newest entry when that is later, unless the timeline has ended already: a stop or an
    /// earlier capture end stands, and nothing is added. Returns the end.
    pub fn end_capture(&self, t_us: u64, reason: EndReason) -> u64 {
        let mut ended_us = t_us;
        self.report(|state| {
            if let Some(end_us) = state.end(t_us) {
                push_bounded(
                    &mut state.capture,
                    CaptureEvent {
                        t_us: end_us,
                        kind: CaptureEventKind::Ended(reason),
                    },
                );
            }
            ended_us = state.ended_us.unwrap_or(t_us);
        });
        ended_us
    }

    /// Ends the timeline at `t_us`, or at the newest entry when that is later, unless it has
    /// ended already, as when the recording is stopped. Returns the end.
    pub fn end(&self, t_us: u64) -> u64 {
        let mut ended_us = t_us;
        self.report(|state| {
            state.end(t_us);
            ended_us = state.ended_us.unwrap_or(t_us);
        });
        ended_us
    }

    /// Adds the audio events in `events`, leaving it empty, and notes that the audio rings
    /// moved on even when there are none. Events at or after the end are dropped.
    pub fn audio_progress(&self, events: &mut Vec<AudioEvent>) {
        self.report(|state| {
            for event in events.drain(..) {
                if state.is_before_end(event.t_us) {
                    push_bounded(&mut state.audio, event);
                }
            }
        });
    }

    /// Adds `entry` at `t_us` for a request, unless the timeline has ended: then it returns
    /// the end and adds nothing. Actions, `cursor_taken`, agent pauses and user events are kept
    /// in time order.
    pub fn add(&self, t_us: u64, entry: Entry) -> Result<(), u64> {
        let mut added = Ok(());
        self.report(|state| match state.ended_us {
            Some(ended_us) => added = Err(ended_us),
            None => state.insert(t_us, entry),
        });
        added
    }

    /// Adds `entry` at `t_us` as the user's input reports it, which can arrive after the end:
    /// an entry from before the end is kept, and one at or after it is dropped.
    pub fn add_reported(&self, t_us: u64, entry: Entry) {
        self.report(|state| {
            if state.is_before_end(t_us) {
                state.insert(t_us, entry);
            }
        });
    }

    /// Wakes every waiter, as when a request they serve is stopped.
    pub fn notify(&self) {
        let _state = self.lock();
        self.changed.notify_all();
    }

    /// Waits until `is_done` returns true for the state, `deadline` passes or `is_stopped`
    /// returns true. `is_done` and `is_stopped` are checked under the lock after every report
    /// and at `wake_at`, a time the condition can turn true without a report, such as the end
    /// of a range on the clock. Whoever stops the request calls `notify`.
    pub fn wait(
        &self,
        deadline: Instant,
        wake_at: Option<Instant>,
        is_stopped: impl Fn() -> bool,
        mut is_done: impl FnMut(&TimelineState) -> bool,
    ) -> WaitEnd {
        let mut state = self.lock();
        loop {
            if is_stopped() {
                return WaitEnd::Stopped;
            }
            if is_done(&state) {
                return WaitEnd::Done;
            }
            let now = Instant::now();
            if now >= deadline {
                return WaitEnd::TimedOut;
            }
            let until = wake_at
                .filter(|wake_at| *wake_at > now)
                .map_or(deadline, |wake_at| wake_at.min(deadline));
            state = self
                .changed
                .wait_timeout(state, until - now)
                .unwrap_or_else(PoisonError::into_inner)
                .0;
        }
    }
}

#[cfg(test)]
mod tests;
