//! What a recording's timeline holds, read and changed under its lock.

use std::collections::VecDeque;

use super::event::{Action, ActionEdge, AgentPause, ChangeBurst, Event, EventKind, UserEvent};
use crate::audio::{AudioEvent, AudioEventKind};
use crate::capture::{CaptureEvent, CaptureEventKind, PauseReason};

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
    pub(super) capture: VecDeque<CaptureEvent>,
    pub(super) audio: VecDeque<AudioEvent>,
    pub(super) marks: VecDeque<(u64, String)>,
    pub(super) actions: VecDeque<(u64, Action)>,
    pub(super) cursor_taken: VecDeque<(u64, Option<String>)>,
    pub(super) pauses: VecDeque<(u64, (AgentPause, Option<String>))>,
    pub(super) user: VecDeque<(u64, UserEvent)>,
    pub(super) bursts: VecDeque<ChangeBurst>,
    pub(super) newest_unit_us: Option<u64>,
    /// When the recording ended, once it has; the first end stands.
    pub(super) ended_us: Option<u64>,
    /// Counts every report, so a waiter can tell that something arrived.
    pub(super) reports: u64,
}

/// An entry a request or the user's input adds to the timeline at a time of its choosing.
#[derive(Debug, Clone)]
pub enum Entry {
    /// A mark with its label.
    Mark(String),
    /// An agent action edge.
    Action(Action),
    /// A `cursor_taken` event with its label.
    CursorTaken(Option<String>),
    /// An `agent_paused` event, at the time the wait started, with its label.
    AgentPaused(AgentPause, Option<String>),
    /// What the user did.
    User(UserEvent),
}

impl TimelineState {
    /// Capture time of the newest access unit stored in the hot tier.
    pub fn newest_unit_us(&self) -> Option<u64> {
        self.newest_unit_us
    }

    /// When the recording ended, once it has: when it was stopped, or when capture ended by
    /// itself.
    pub fn ended_us(&self) -> Option<u64> {
        self.ended_us
    }

    /// Whether an entry at `t_us` lies before the end, or the timeline has not ended.
    pub(super) fn is_before_end(&self, t_us: u64) -> bool {
        self.ended_us.is_none_or(|ended_us| t_us < ended_us)
    }

    /// The time of the newest entry or event, other than change bursts.
    fn newest_entry_us(&self) -> Option<u64> {
        let times = [
            self.capture.iter().map(|event| event.t_us).max(),
            self.audio.iter().map(|event| event.t_us).max(),
            self.marks.iter().map(|(t_us, _)| *t_us).max(),
            self.actions.back().map(|(t_us, _)| *t_us),
            self.cursor_taken.back().map(|(t_us, _)| *t_us),
            self.pauses.back().map(|(t_us, _)| *t_us),
            self.user.back().map(|(t_us, _)| *t_us),
        ];
        times.into_iter().flatten().max()
    }

    /// Ends the timeline at `t_us`, or at its newest entry when that is later, so no entry it
    /// holds lies after its end, unless it has ended already. Returns the end when it ended
    /// now.
    pub(super) fn end(&mut self, t_us: u64) -> Option<u64> {
        if self.ended_us.is_some() {
            return None;
        }
        let ended_us = self
            .newest_entry_us()
            .map_or(t_us, |newest| newest.max(t_us));
        self.ended_us = Some(ended_us);
        Some(ended_us)
    }

    pub(super) fn insert(&mut self, t_us: u64, entry: Entry) {
        match entry {
            Entry::Mark(label) => push_bounded(&mut self.marks, (t_us, label)),
            Entry::Action(action) => insert_in_order(&mut self.actions, t_us, action),
            Entry::CursorTaken(label) => insert_in_order(&mut self.cursor_taken, t_us, label),
            Entry::AgentPaused(pause, label) => {
                insert_in_order(&mut self.pauses, t_us, (pause, label));
            }
            Entry::User(event) => insert_in_order(&mut self.user, t_us, event),
        }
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

/// Appends `item`, dropping the oldest item when the list is full.
pub(super) fn push_bounded<T>(list: &mut VecDeque<T>, item: T) {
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
