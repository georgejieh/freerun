//! A recording's timeline: the events capture, audio, marks and agent actions put on it, the
//! change bursts its frames show, and the condition reads and watches wait on for new media.
//!
//! The capture and audio threads report to it as they run, so the events it holds cover the
//! whole recording, not only the part the hot tier still holds.

use std::collections::VecDeque;
use std::sync::{Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Instant;

use crate::audio::{AudioEvent, AudioEventKind};
use crate::capture::{CaptureEvent, CaptureEventKind, EndReason, PauseReason};

mod event;

pub use event::{
    Action, ActionEdge, AgentPause, ChangeBurst, Delivery, DeliveryMode, Event, EventKind,
    HotkeyAction, StopTrigger, UserEvent, round_score,
};

/// Longest mark or action label, in characters.
pub const MAX_LABEL_CHARS: usize = 200;
/// Change score at or above which a frame is a change spike. On a 1080p screen a line of text
/// scores about 0.006, so a spike is more than a line of typing: a window opening, a page
/// changing, a scroll.
pub const SPIKE_SCORE: f32 = 0.02;
/// Time without a spike after which a change burst ends, in microseconds.
pub const BURST_GAP_US: u64 = 1_000_000;
/// Most events of one kind kept; the oldest go first.
const MAX_EVENTS: usize = 100_000;

/// Whether capture is taking pictures, as its events say.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaptureState {
    /// Taking pictures.
    Running,
    /// Paused for a reason; no pictures arrive until it resumes.
    Paused(PauseReason),
    /// Ended for good.
    Ended(crate::capture::EndReason),
}

/// What the timeline holds, read under its lock.
#[derive(Debug, Default)]
pub struct TimelineState {
    capture: VecDeque<CaptureEvent>,
    audio: VecDeque<AudioEvent>,
    marks: VecDeque<(u64, String)>,
    actions: VecDeque<(u64, Action)>,
    cursor_taken: VecDeque<(u64, Option<String>)>,
    pauses: VecDeque<(u64, (AgentPause, Option<String>))>,
    user: VecDeque<(u64, UserEvent)>,
    bursts: VecDeque<ChangeBurst>,
    newest_unit_us: Option<u64>,
    /// Counts every report, so a waiter can tell that something arrived.
    reports: u64,
}

impl TimelineState {
    /// Capture time of the newest access unit stored in the hot tier.
    pub fn newest_unit_us(&self) -> Option<u64> {
        self.newest_unit_us
    }

    /// Whether capture is running, paused or ended, from its newest event.
    pub fn capture_state(&self) -> CaptureState {
        let newest = self
            .capture
            .iter()
            .rev()
            .find_map(|event| match event.kind {
                CaptureEventKind::Paused(reason) => Some(CaptureState::Paused(reason)),
                CaptureEventKind::Ended(reason) => Some(CaptureState::Ended(reason)),
                CaptureEventKind::Resumed => Some(CaptureState::Running),
                _ => None,
            });
        newest.unwrap_or(CaptureState::Running)
    }

    /// When capture ended for good, if it has.
    pub fn capture_ended_us(&self) -> Option<u64> {
        self.capture
            .iter()
            .find(|event| matches!(event.kind, CaptureEventKind::Ended(_)))
            .map(|event| event.t_us)
    }

    /// The newest mark, if any.
    pub fn last_mark(&self) -> Option<&(u64, String)> {
        self.marks.back()
    }

    /// Time of the newest `action_start`, if any.
    pub fn last_action_start_us(&self) -> Option<u64> {
        self.actions
            .iter()
            .rev()
            .find(|(_, action)| action.edge == ActionEdge::Start)
            .map(|(t_us, _)| *t_us)
    }

    /// How many `cursor_taken` events the timeline holds.
    pub fn cursor_taken_count(&self) -> usize {
        self.cursor_taken.len()
    }

    /// The marks, oldest first.
    pub fn marks(&self) -> impl ExactSizeIterator<Item = &(u64, String)> {
        self.marks.iter()
    }

    /// The capture events, oldest first.
    pub fn capture_events(&self) -> impl Iterator<Item = &CaptureEvent> {
        self.capture.iter()
    }

    /// The audio events, oldest first.
    pub fn audio_events(&self) -> impl Iterator<Item = &AudioEvent> {
        self.audio.iter()
    }

    /// Times of the audio onsets in `[start_us, end_us)`, ascending.
    pub fn onsets_in(&self, start_us: u64, end_us: u64) -> Vec<u64> {
        self.audio
            .iter()
            .filter(|event| event.kind == AudioEventKind::Onset)
            .map(|event| event.t_us)
            .filter(|t_us| (start_us..end_us).contains(t_us))
            .collect()
    }

    /// The first change burst or audio onset that starts at or after `t_us`, as an event.
    pub fn first_activity_from(&self, t_us: u64) -> Option<Event> {
        let burst = self
            .bursts
            .iter()
            .find(|burst| burst.start_us >= t_us)
            .map(|burst| Event {
                t_us: burst.start_us,
                kind: EventKind::Change(*burst),
            });
        let onset = self
            .audio
            .iter()
            .find(|event| event.t_us >= t_us && event.kind == AudioEventKind::Onset)
            .map(|event| Event {
                t_us: event.t_us,
                kind: EventKind::Audio(event.kind),
            });
        match (burst, onset) {
            (Some(burst), Some(onset)) if onset.t_us < burst.t_us => Some(onset),
            (Some(burst), _) => Some(burst),
            (None, onset) => onset,
        }
    }

    /// Every event in `[start_us, end_us)`, in time order; events at the same time keep the
    /// order capture, audio, marks, actions, `cursor_taken`, agent pauses, changes, user
    /// events.
    pub fn events_in(&self, start_us: u64, end_us: u64) -> Vec<Event> {
        let range = start_us..end_us;
        let mut events: Vec<Event> = Vec::new();
        events.extend(
            self.capture
                .iter()
                .filter(|event| range.contains(&event.t_us))
                .map(|event| Event {
                    t_us: event.t_us,
                    kind: EventKind::Capture(event.kind),
                }),
        );
        events.extend(
            self.audio
                .iter()
                .filter(|event| range.contains(&event.t_us))
                .map(|event| Event {
                    t_us: event.t_us,
                    kind: EventKind::Audio(event.kind),
                }),
        );
        events.extend(
            self.marks
                .iter()
                .filter(|(t_us, _)| range.contains(t_us))
                .map(|(t_us, label)| Event {
                    t_us: *t_us,
                    kind: EventKind::Mark(label.clone()),
                }),
        );
        events.extend(
            self.actions
                .iter()
                .filter(|(t_us, _)| range.contains(t_us))
                .map(|(t_us, action)| Event {
                    t_us: *t_us,
                    kind: EventKind::Action(action.clone()),
                }),
        );
        events.extend(
            self.cursor_taken
                .iter()
                .filter(|(t_us, _)| range.contains(t_us))
                .map(|(t_us, label)| Event {
                    t_us: *t_us,
                    kind: EventKind::CursorTaken(label.clone()),
                }),
        );
        events.extend(
            self.pauses
                .iter()
                .filter(|(t_us, _)| range.contains(t_us))
                .map(|(t_us, (pause, label))| Event {
                    t_us: *t_us,
                    kind: EventKind::AgentPaused(*pause, label.clone()),
                }),
        );
        events.extend(
            self.bursts
                .iter()
                .filter(|burst| range.contains(&burst.start_us))
                .map(|burst| Event {
                    t_us: burst.start_us,
                    kind: EventKind::Change(*burst),
                }),
        );
        events.extend(
            self.user
                .iter()
                .filter(|(t_us, _)| range.contains(t_us))
                .map(|(t_us, event)| Event {
                    t_us: *t_us,
                    kind: EventKind::User(event.clone()),
                }),
        );
        events.sort_by_key(|event| event.t_us);
        events
    }

    /// Counts reports; a change means something arrived since it was last read.
    pub fn reports(&self) -> u64 {
        self.reports
    }
}

fn push_bounded<T>(list: &mut VecDeque<T>, item: T) {
    if list.len() >= MAX_EVENTS {
        list.pop_front();
    }
    list.push_back(item);
}

/// Inserts `item` at `t_us` after every entry at or before that time, dropping the oldest
/// entry when the list is full.
fn insert_in_order<T>(list: &mut VecDeque<(u64, T)>, t_us: u64, item: T) {
    let position = list.partition_point(|(held, _)| *held <= t_us);
    if list.len() >= MAX_EVENTS {
        list.pop_front();
    }
    let position = position.min(list.len());
    list.insert(position, (t_us, item));
}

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
    /// extends.
    pub fn unit_stored(&self, t_us: u64, change_score: f32) {
        self.report(|state| {
            state.newest_unit_us = Some(state.newest_unit_us.map_or(t_us, |n| n.max(t_us)));
            let is_spike = change_score.is_nan() || change_score >= SPIKE_SCORE;
            if !is_spike {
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

    /// Adds a capture event.
    pub fn capture_event(&self, event: CaptureEvent) {
        self.report(|state| push_bounded(&mut state.capture, event));
    }

    /// Adds `capture_ended` with `reason` at `t_us` unless capture has ended already. Returns
    /// when capture ended.
    pub fn end_capture(&self, t_us: u64, reason: EndReason) -> u64 {
        let mut ended_us = t_us;
        self.report(|state| match state.capture_ended_us() {
            Some(earlier) => ended_us = earlier,
            None => push_bounded(
                &mut state.capture,
                CaptureEvent {
                    t_us,
                    kind: CaptureEventKind::Ended(reason),
                },
            ),
        });
        ended_us
    }

    /// Adds the audio events in `events`, leaving it empty, and notes that the audio rings
    /// moved on even when there are none.
    pub fn audio_progress(&self, events: &mut Vec<AudioEvent>) {
        self.report(|state| {
            for event in events.drain(..) {
                push_bounded(&mut state.audio, event);
            }
        });
    }

    /// Adds a mark with `label` at `t_us`.
    pub fn mark(&self, t_us: u64, label: String) {
        self.report(|state| push_bounded(&mut state.marks, (t_us, label)));
    }

    /// Adds an action edge at `t_us`, kept in time order.
    pub fn action(&self, t_us: u64, action: Action) {
        self.report(|state| insert_in_order(&mut state.actions, t_us, action));
    }

    /// Adds a `cursor_taken` event at `t_us`, kept in time order.
    pub fn cursor_taken(&self, t_us: u64, label: Option<String>) {
        self.report(|state| insert_in_order(&mut state.cursor_taken, t_us, label));
    }

    /// Adds an `agent_paused` event at `t_us`, the time the wait started, kept in time order.
    pub fn agent_paused(&self, t_us: u64, pause: AgentPause, label: Option<String>) {
        self.report(|state| insert_in_order(&mut state.pauses, t_us, (pause, label)));
    }

    /// Adds a user event at `t_us`, kept in time order.
    pub fn user(&self, t_us: u64, event: UserEvent) {
        self.report(|state| insert_in_order(&mut state.user, t_us, event));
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
