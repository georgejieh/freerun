//! The events of a timeline and how they appear on the wire.

use serde_json::{Map, Value, json};

use crate::audio::AudioEventKind;
use crate::capture::CaptureEventKind;

/// An agent action's edge on the timeline.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionEdge {
    /// The action started (`action_start`).
    Start,
    /// The action ended (`action_end`).
    End,
}

impl ActionEdge {
    /// The edge's kind on the timeline.
    pub fn name(self) -> &'static str {
        match self {
            Self::Start => "action_start",
            Self::End => "action_end",
        }
    }

    /// The edge with this kind name, if any.
    pub fn parse(name: &str) -> Option<Self> {
        [Self::Start, Self::End]
            .into_iter()
            .find(|edge| edge.name() == name)
    }
}

/// How computer_use delivered an action's input.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeliveryMode {
    /// To the target window without moving the user's pointer or focus (`background`).
    Background,
    /// Through the user's own pointer and keyboard focus (`foreground`).
    Foreground,
}

impl DeliveryMode {
    /// The mode's name on the wire.
    pub fn name(self) -> &'static str {
        match self {
            Self::Background => "background",
            Self::Foreground => "foreground",
        }
    }

    /// The mode with this name, if any.
    pub fn parse(name: &str) -> Option<Self> {
        [Self::Background, Self::Foreground]
            .into_iter()
            .find(|mode| mode.name() == name)
    }
}

/// An action's delivery: its mode, and whether the target window was brought to the front.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Delivery {
    /// How the input reached the target.
    pub mode: DeliveryMode,
    /// Whether the target window was raised before the input, which only a foreground
    /// delivery does.
    pub bring_to_front: bool,
}

/// An agent action's edge with its label and delivery.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Action {
    /// Whether the action started or ended.
    pub edge: ActionEdge,
    /// What the action was, in a few words.
    pub label: Option<String>,
    /// How its input was delivered, when the plugin knows.
    pub delivery: Option<Delivery>,
}

/// An agent action that waited for the user to stop using the keyboard and mouse before it
/// took their pointer and focus.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AgentPause {
    /// How long the action waited, in microseconds.
    pub duration_us: u64,
    /// Whether the action gave up because the user was still active.
    pub gave_up: bool,
}

/// Frames that changed one after another, each a spike less than `BURST_GAP_US` after the last.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ChangeBurst {
    /// Capture time of the first spike.
    pub start_us: u64,
    /// Capture time of the last spike so far.
    pub end_us: u64,
    /// Highest change score in the burst.
    pub peak_score: f32,
}

/// What started a user's stop.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StopTrigger {
    /// The stop hotkey (`hotkey`).
    Hotkey,
    /// Two Esc presses close together (`double_esc`).
    DoubleEscape,
}

impl StopTrigger {
    /// The trigger's name on the wire.
    pub fn name(self) -> &'static str {
        match self {
            Self::Hotkey => "hotkey",
            Self::DoubleEscape => "double_esc",
        }
    }
}

/// What a hotkey does.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HotkeyAction {
    /// Puts a mark labelled `hotkey` on the timeline (`mark`).
    Mark,
    /// Stops the recording (`stop`).
    Stop,
}

impl HotkeyAction {
    /// The action's name on the wire.
    pub fn name(self) -> &'static str {
        match self {
            Self::Mark => "mark",
            Self::Stop => "stop",
        }
    }
}

/// What the daemon saw of the person at the computer. Which keys were pressed and where the
/// pointer went are never kept.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UserEvent {
    /// Real keyboard or mouse input started after at least a second without any
    /// (`user_active`). Input that software injected does not count.
    Active,
    /// The user stopped the recording (`user_stop`).
    Stop(StopTrigger),
    /// A hotkey could not be registered, as when another program holds it (`hotkey_failed`).
    HotkeyFailed {
        /// What the hotkey would have done.
        action: HotkeyAction,
        /// The hotkey, as `ctrl+alt+m`.
        keys: String,
    },
}

impl UserEvent {
    /// The event's kind on the wire.
    pub fn name(&self) -> &'static str {
        match self {
            Self::Active => "user_active",
            Self::Stop(_) => "user_stop",
            Self::HotkeyFailed { .. } => "hotkey_failed",
        }
    }
}

/// What one timeline event says.
#[derive(Debug, Clone, PartialEq)]
pub enum EventKind {
    /// Capture paused, resumed, ended, resized or counted excluded windows.
    Capture(CaptureEventKind),
    /// An audio onset, or a source lost, reopened, discontinuous or ended.
    Audio(AudioEventKind),
    /// A labelled point set by the user or the model (`mark`).
    Mark(String),
    /// An agent action started or ended, with an optional label and delivery.
    Action(Action),
    /// An action delivered in the foreground took the user's pointer and focus
    /// (`cursor_taken`), with an optional label.
    CursorTaken(Option<String>),
    /// An agent action waited for the user (`agent_paused`), with an optional label, from the
    /// event's time.
    AgentPaused(AgentPause, Option<String>),
    /// A burst of change spikes (`change`), at the time of its first spike.
    Change(ChangeBurst),
    /// Something the person at the computer did, or a hotkey that failed.
    User(UserEvent),
}

/// One event on a recording's timeline.
#[derive(Debug, Clone, PartialEq)]
pub struct Event {
    /// When it happened, on the recording clock.
    pub t_us: u64,
    /// What happened.
    pub kind: EventKind,
}

impl Event {
    /// The event's kind on the wire.
    pub fn name(&self) -> &'static str {
        match &self.kind {
            EventKind::Capture(kind) => kind.name(),
            EventKind::Audio(kind) => kind.name(),
            EventKind::Mark(_) => "mark",
            EventKind::Action(action) => action.edge.name(),
            EventKind::CursorTaken(_) => "cursor_taken",
            EventKind::AgentPaused(..) => "agent_paused",
            EventKind::Change(_) => "change",
            EventKind::User(event) => event.name(),
        }
    }

    /// The event as a JSON object: `t_us`, `kind` and the fields of that kind.
    pub fn to_json(&self) -> Value {
        let mut fields = Map::new();
        fields.insert("t_us".into(), json!(self.t_us));
        fields.insert("kind".into(), json!(self.name()));
        match &self.kind {
            EventKind::Capture(kind) => capture_fields(*kind, &mut fields),
            EventKind::Audio(kind) => {
                if let Some(audio_source) = kind.audio_source() {
                    fields.insert("source".into(), json!(audio_source.as_str()));
                }
                if let AudioEventKind::Lost(_, reason) = kind {
                    fields.insert("reason".into(), json!(reason.as_str()));
                }
            }
            EventKind::Mark(label) => {
                fields.insert("label".into(), json!(label));
            }
            EventKind::Action(action) => {
                if let Some(label) = &action.label {
                    fields.insert("label".into(), json!(label));
                }
                if let Some(delivery) = action.delivery {
                    fields.insert("delivery".into(), json!(delivery.mode.name()));
                    fields.insert("bring_to_front".into(), json!(delivery.bring_to_front));
                }
            }
            EventKind::CursorTaken(label) => {
                if let Some(label) = label {
                    fields.insert("label".into(), json!(label));
                }
            }
            EventKind::AgentPaused(pause, label) => {
                fields.insert("duration_us".into(), json!(pause.duration_us));
                fields.insert("gave_up".into(), json!(pause.gave_up));
                if let Some(label) = label {
                    fields.insert("label".into(), json!(label));
                }
            }
            EventKind::Change(burst) => {
                fields.insert("end_us".into(), json!(burst.end_us));
                fields.insert("peak_score".into(), json!(round_score(burst.peak_score)));
            }
            EventKind::User(event) => user_fields(event, &mut fields),
        }
        Value::Object(fields)
    }
}

fn capture_fields(kind: CaptureEventKind, fields: &mut Map<String, Value>) {
    match kind {
        CaptureEventKind::Paused(reason) => {
            fields.insert("reason".into(), json!(reason.as_str()));
        }
        CaptureEventKind::Ended(reason) => {
            fields.insert("reason".into(), json!(reason.as_str()));
        }
        CaptureEventKind::Resized(size) => {
            fields.insert("width".into(), json!(size.width));
            fields.insert("height".into(), json!(size.height));
        }
        CaptureEventKind::ExcludedWindows(count) | CaptureEventKind::BlackedOut(count) => {
            fields.insert("windows".into(), json!(count));
        }
        CaptureEventKind::Resumed => {}
    }
}

fn user_fields(event: &UserEvent, fields: &mut Map<String, Value>) {
    match event {
        UserEvent::Active => {}
        UserEvent::Stop(trigger) => {
            fields.insert("trigger".into(), json!(trigger.name()));
        }
        UserEvent::HotkeyFailed { action, keys } => {
            fields.insert("action".into(), json!(action.name()));
            fields.insert("keys".into(), json!(keys));
        }
    }
}

/// A score rounded to four places, for the wire.
pub fn round_score(score: f32) -> f64 {
    (f64::from(score) * 10_000.0).round() / 10_000.0
}
