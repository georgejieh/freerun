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

/// What one timeline event says.
#[derive(Debug, Clone, PartialEq)]
pub enum EventKind {
    /// Capture paused, resumed, ended, resized or counted excluded windows.
    Capture(CaptureEventKind),
    /// An audio onset, or a source lost, reopened, discontinuous or ended.
    Audio(AudioEventKind),
    /// A labelled point set by the user or the model (`mark`).
    Mark(String),
    /// An agent action started or ended, with an optional label.
    Action(ActionEdge, Option<String>),
    /// A burst of change spikes (`change`), at the time of its first spike.
    Change(ChangeBurst),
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
            EventKind::Action(edge, _) => edge.name(),
            EventKind::Change(_) => "change",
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
            EventKind::Action(_, label) => {
                if let Some(label) = label {
                    fields.insert("label".into(), json!(label));
                }
            }
            EventKind::Change(burst) => {
                fields.insert("end_us".into(), json!(burst.end_us));
                fields.insert("peak_score".into(), json!(round_score(burst.peak_score)));
            }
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
        CaptureEventKind::ExcludedWindows(count) => {
            fields.insert("windows".into(), json!(count));
        }
        CaptureEventKind::Resumed => {}
    }
}

/// A score rounded to four places, for the wire.
pub fn round_score(score: f32) -> f64 {
    (f64::from(score) * 10_000.0).round() / 10_000.0
}
