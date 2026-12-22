//! The arguments of the recording ops, parsed from a request's fields at the edge.

use serde_json::{Map, Value};

use super::controls::{Controls, parse_controls};
use crate::audio::AudioSource;
use crate::server::response::{ErrorCode, Failure};
use crate::timeline::{ActionEdge, AgentPause, Delivery, DeliveryMode, MAX_LABEL_CHARS};

/// Highest read or watch frame rate.
pub const MAX_FPS: f64 = 60.0;
/// Most frames one read returns.
pub const MAX_FRAMES: usize = 50;
/// Capture rate of a `start` that names none, as the platform's capture defaults to.
pub const DEFAULT_FPS: u32 = 30;
/// Highest capture rate `start` takes.
pub const MAX_CAPTURE_FPS: u32 = 60;
/// Shortest watch, in microseconds.
pub const MIN_WATCH_US: u64 = 500_000;
/// Longest watch, and the furthest a read's end may lie in the future, in microseconds.
pub const MAX_WAIT_US: u64 = 30_000_000;
/// Longest owner of a recording, in bytes.
pub const MAX_OWNER_BYTES: usize = 256;

/// What a recording captures.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TargetSpec {
    /// The primary monitor (`screen`).
    Screen,
    /// A monitor by index, 0 being the primary (`monitor:<n>`).
    Monitor(usize),
    /// A window by its handle's value (`window:<handle>`, decimal or `0x` hex).
    Window(isize),
    /// A generated picture and silence, for tests through the pipe (`test_pattern`). Debug
    /// builds only.
    TestPattern,
}

/// A `start` request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StartArgs {
    /// What to capture.
    pub target: TargetSpec,
    /// The approved audio sources; empty records no audio.
    pub audio_sources: Vec<AudioSource>,
    /// Capture rate in pictures per second.
    pub fps: u32,
    /// Hotkeys, the double Esc stop and excluded apps.
    pub controls: Controls,
    /// Who starts the recording, such as the conversation of the client; `None` for nobody in
    /// particular.
    pub owner: Option<String>,
}

/// Where a read's range starts.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReadStart {
    /// At this time on the recording clock.
    At(u64),
    /// At the newest mark (`since: "last_mark"`).
    LastMark,
    /// At the newest `action_start` event (`since: "last_action"`).
    LastAction,
}

/// What a read or a watch returns besides its range.
#[derive(Debug, Clone, PartialEq)]
pub struct FrameArgs {
    /// Frames per second to pick.
    pub fps: f64,
    /// Most frames to return; the rate is lowered to fit.
    pub max_frames: usize,
    /// The sources mixed into the clip, or `None` for every source the recording captures.
    pub audio_sources: Option<Vec<AudioSource>>,
    /// Whether picks that show no change since the previous frame are left out.
    pub skip_unchanged: bool,
}

/// A `read` request.
#[derive(Debug, Clone, PartialEq)]
pub struct ReadArgs {
    /// Where the range starts.
    pub start: ReadStart,
    /// Where it ends, or `None` for the time the request arrives.
    pub end_us: Option<u64>,
    /// What to return.
    pub frames: FrameArgs,
}

/// A `watch` request.
#[derive(Debug, Clone, PartialEq)]
pub struct WatchArgs {
    /// How long to watch from the time the request arrives, in microseconds.
    pub duration_us: u64,
    /// Whether the watch also ends shortly after the first change burst or audio onset.
    pub until_event: bool,
    /// What to return.
    pub frames: FrameArgs,
}

/// What a `mark` or `event` request puts on the timeline.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventEntry {
    /// A mark (`mark`).
    Mark,
    /// An action edge, with its delivery when the request names one (`event`).
    Action(ActionEdge, Option<Delivery>),
    /// A `cursor_taken` event (`event`).
    CursorTaken,
    /// An agent action that waited for the user (`event` with `agent_paused`).
    AgentPaused(AgentPause),
}

/// When a `mark` or `event` happened.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventTime {
    /// When the request arrives.
    Now,
    /// At this time on the recording clock (`t_us`).
    At(u64),
    /// This many microseconds before the request arrives (`ago_us`).
    Ago(u64),
}

/// A `mark` or `event` request: what to put on the timeline.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EventArgs {
    /// The entry to add.
    pub entry: EventEntry,
    /// When it happened.
    pub time: EventTime,
    /// The label, at most `MAX_LABEL_CHARS` characters.
    pub label: Option<String>,
}

fn bad(message: impl Into<String>) -> Failure {
    Failure::new(ErrorCode::BadRequest, message)
}

fn optional_u64(fields: &Map<String, Value>, name: &str) -> Result<Option<u64>, Failure> {
    match fields.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(value) => value
            .as_u64()
            .map(Some)
            .ok_or_else(|| bad(format!("`{name}` must be a whole number of microseconds"))),
    }
}

fn optional_bool(fields: &Map<String, Value>, name: &str) -> Result<Option<bool>, Failure> {
    match fields.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Bool(value)) => Ok(Some(*value)),
        Some(_) => Err(bad(format!("`{name}` must be true or false"))),
    }
}

fn audio_sources(value: &Value) -> Result<Vec<AudioSource>, Failure> {
    let names = value
        .as_array()
        .ok_or_else(|| bad("`audio_sources` must be a list of `app`, `system` and `mic`"))?;
    let mut sources = Vec::new();
    for name in names {
        let source = name
            .as_str()
            .and_then(AudioSource::parse)
            .ok_or_else(|| bad(format!("unknown audio source {name}")))?;
        if !sources.contains(&source) {
            sources.push(source);
        }
    }
    Ok(sources)
}

/// The `owner` of a `start` or `stop`: text of 1 to `MAX_OWNER_BYTES` bytes, or `None` when
/// it is left out. A null is refused, so a stop that lost its owner never stops any owner's
/// recording.
pub fn parse_owner(fields: &Map<String, Value>) -> Result<Option<String>, Failure> {
    match fields.get("owner") {
        None => Ok(None),
        Some(Value::String(owner)) if !owner.is_empty() && owner.len() <= MAX_OWNER_BYTES => {
            Ok(Some(owner.clone()))
        }
        Some(_) => Err(bad(format!(
            "`owner` must be text of 1 to {MAX_OWNER_BYTES} bytes"
        ))),
    }
}

/// The `recording_id` of a `stop`: non-empty text, or `None` when it is left out. A null is
/// refused, so a stop that lost its recording id never stops another recording.
pub fn parse_recording_id(fields: &Map<String, Value>) -> Result<Option<String>, Failure> {
    match fields.get("recording_id") {
        None => Ok(None),
        Some(Value::String(id)) if !id.is_empty() => Ok(Some(id.clone())),
        Some(_) => Err(bad("`recording_id` must be non-empty text")),
    }
}

fn label(fields: &Map<String, Value>) -> Result<Option<String>, Failure> {
    match fields.get("label") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(label)) if label.chars().count() <= MAX_LABEL_CHARS => {
            Ok(Some(label.clone()))
        }
        Some(_) => Err(bad(format!(
            "`label` must be text of at most {MAX_LABEL_CHARS} characters"
        ))),
    }
}

/// Parses `target` text.
pub fn parse_target(text: &str) -> Result<TargetSpec, Failure> {
    let invalid = || {
        bad(format!(
            "unknown target `{text}`: use `screen`, `monitor:<n>` or `window:<handle>`"
        ))
    };
    match text.split_once(':') {
        None if text == "screen" => Ok(TargetSpec::Screen),
        None if text == "test_pattern" && cfg!(debug_assertions) => Ok(TargetSpec::TestPattern),
        Some(("monitor", index)) => index
            .parse()
            .map(TargetSpec::Monitor)
            .map_err(|_| invalid()),
        Some(("window", handle)) => {
            let parsed = match handle.strip_prefix("0x") {
                Some(hex) => isize::from_str_radix(hex, 16),
                None => handle.parse(),
            };
            parsed
                .ok()
                .filter(|handle| *handle != 0)
                .map(TargetSpec::Window)
                .ok_or_else(invalid)
        }
        _ => Err(invalid()),
    }
}

/// Parses a `start` request. An absent `target` is the screen; a null one is refused, so a
/// value lost on the way never widens capture to the whole screen.
pub fn parse_start(fields: &Map<String, Value>) -> Result<StartArgs, Failure> {
    let target = match fields.get("target") {
        None => TargetSpec::Screen,
        Some(Value::String(text)) => parse_target(text)?,
        Some(_) => return Err(bad("`target` must be text; leave it out for the screen")),
    };
    let audio_sources = match fields.get("audio_sources") {
        None | Some(Value::Null) => Vec::new(),
        Some(value) => audio_sources(value)?,
    };
    let fps = match fields.get("fps") {
        None | Some(Value::Null) => DEFAULT_FPS,
        Some(value) => value
            .as_u64()
            .and_then(|fps| u32::try_from(fps).ok())
            .filter(|fps| (1..=MAX_CAPTURE_FPS).contains(fps))
            .ok_or_else(|| bad(format!("`fps` must be from 1 to {MAX_CAPTURE_FPS}")))?,
    };
    Ok(StartArgs {
        target,
        audio_sources,
        fps,
        controls: parse_controls(fields)?,
        owner: parse_owner(fields)?,
    })
}

/// Parses what a read or watch returns. A crop or another size needs the full-resolution
/// tier, which this daemon does not keep, so it is `unsupported`.
pub fn parse_frame_args(
    fields: &Map<String, Value>,
    stored_long_edge: u32,
) -> Result<FrameArgs, Failure> {
    if fields.get("crop").is_some_and(|crop| !crop.is_null()) {
        return Err(Failure::new(
            ErrorCode::Unsupported,
            "a crop needs the full-resolution tier, which this build does not keep; read the \
             whole frame",
        ));
    }
    if let Some(size) = fields.get("size").filter(|size| !size.is_null())
        && size.as_u64() != Some(u64::from(stored_long_edge))
    {
        return Err(Failure::new(
            ErrorCode::Unsupported,
            format!(
                "frames are kept at {stored_long_edge} px; another size needs the \
                 full-resolution tier, which this build does not keep"
            ),
        ));
    }
    let fps = fields
        .get("fps")
        .and_then(Value::as_f64)
        .filter(|fps| fps.is_finite() && *fps > 0.0 && *fps <= MAX_FPS)
        .ok_or_else(|| {
            bad(format!(
                "`fps` must be a number above 0 and at most {MAX_FPS}"
            ))
        })?;
    let max_frames = match fields.get("max_frames") {
        None | Some(Value::Null) => MAX_FRAMES,
        Some(value) => value
            .as_u64()
            .and_then(|count| usize::try_from(count).ok())
            .filter(|count| (1..=MAX_FRAMES).contains(count))
            .ok_or_else(|| bad(format!("`max_frames` must be from 1 to {MAX_FRAMES}")))?,
    };
    let audio_sources = match fields.get("audio_sources") {
        None | Some(Value::Null) => None,
        Some(value) => Some(audio_sources(value)?),
    };
    Ok(FrameArgs {
        fps,
        max_frames,
        audio_sources,
        skip_unchanged: optional_bool(fields, "skip_unchanged")?.unwrap_or(false),
    })
}

/// Parses a `read` request.
pub fn parse_read(fields: &Map<String, Value>, stored_long_edge: u32) -> Result<ReadArgs, Failure> {
    let start_us = optional_u64(fields, "start_us")?;
    let start = match (
        fields.get("since").filter(|since| !since.is_null()),
        start_us,
    ) {
        (None, Some(start_us)) => ReadStart::At(start_us),
        (None, None) => return Err(bad("`read` needs `start_us` or `since`")),
        (Some(_), Some(_)) => return Err(bad("`read` takes `start_us` or `since`, not both")),
        (Some(since), None) => match since.as_str() {
            Some("last_mark") => ReadStart::LastMark,
            Some("last_action") => ReadStart::LastAction,
            _ => return Err(bad("`since` must be `last_mark` or `last_action`")),
        },
    };
    let end_us = optional_u64(fields, "end_us")?;
    if let (ReadStart::At(start_us), Some(end_us)) = (start, end_us)
        && end_us <= start_us
    {
        return Err(bad("`end_us` must be after `start_us`"));
    }
    Ok(ReadArgs {
        start,
        end_us,
        frames: parse_frame_args(fields, stored_long_edge)?,
    })
}

/// Parses a `watch` request.
pub fn parse_watch(
    fields: &Map<String, Value>,
    stored_long_edge: u32,
) -> Result<WatchArgs, Failure> {
    let seconds = fields
        .get("seconds")
        .and_then(Value::as_f64)
        .map(|seconds| (seconds * 1_000_000.0).round())
        .filter(|duration_us| (MIN_WATCH_US as f64..=MAX_WAIT_US as f64).contains(duration_us))
        .ok_or_else(|| {
            bad(format!(
                "`watch` needs `seconds` from {} to {}",
                MIN_WATCH_US as f64 / 1e6,
                MAX_WAIT_US as f64 / 1e6
            ))
        })?;
    Ok(WatchArgs {
        duration_us: seconds as u64,
        until_event: optional_bool(fields, "until_event")?.unwrap_or(false),
        frames: parse_frame_args(fields, stored_long_edge)?,
    })
}

/// Parses a `mark` request.
pub fn parse_mark(fields: &Map<String, Value>) -> Result<EventArgs, Failure> {
    Ok(EventArgs {
        entry: EventEntry::Mark,
        time: event_time(fields)?,
        label: label(fields)?,
    })
}

/// Parses an `event` request: `kind` `action_start` or `action_end`, with an optional
/// `delivery` and `bring_to_front`; `cursor_taken`; or `agent_paused` with `duration_us` and
/// an optional `gave_up`.
pub fn parse_event(fields: &Map<String, Value>) -> Result<EventArgs, Failure> {
    let kind = fields.get("kind").and_then(Value::as_str).unwrap_or("");
    let entry = match ActionEdge::parse(kind) {
        Some(edge) => EventEntry::Action(edge, delivery(fields)?),
        None if kind == "cursor_taken" || kind == "agent_paused" => {
            if fields.contains_key("delivery") || fields.contains_key("bring_to_front") {
                return Err(bad(format!(
                    "`{kind}` takes no `delivery` or `bring_to_front`"
                )));
            }
            if kind == "cursor_taken" {
                EventEntry::CursorTaken
            } else {
                EventEntry::AgentPaused(agent_pause(fields)?)
            }
        }
        None => {
            return Err(bad(
                "`event` needs `kind`: `action_start`, `action_end`, `cursor_taken` or \
                 `agent_paused`",
            ));
        }
    };
    Ok(EventArgs {
        entry,
        time: event_time(fields)?,
        label: label(fields)?,
    })
}

/// The time of a `mark` or `event`: `t_us`, `ago_us`, or now when it names neither.
fn event_time(fields: &Map<String, Value>) -> Result<EventTime, Failure> {
    match (
        optional_u64(fields, "t_us")?,
        optional_u64(fields, "ago_us")?,
    ) {
        (None, None) => Ok(EventTime::Now),
        (Some(t_us), None) => Ok(EventTime::At(t_us)),
        (None, Some(ago_us)) => Ok(EventTime::Ago(ago_us)),
        (Some(_), Some(_)) => Err(bad("pass `t_us` or `ago_us`, not both")),
    }
}

/// How long an agent action waited for the user, and whether it gave up.
fn agent_pause(fields: &Map<String, Value>) -> Result<AgentPause, Failure> {
    let duration_us = optional_u64(fields, "duration_us")?
        .ok_or_else(|| bad("`agent_paused` needs `duration_us`"))?;
    Ok(AgentPause {
        duration_us,
        gave_up: optional_bool(fields, "gave_up")?.unwrap_or(false),
    })
}

/// An action's `delivery` and `bring_to_front`, or `None` when it names no delivery.
fn delivery(fields: &Map<String, Value>) -> Result<Option<Delivery>, Failure> {
    let bring_to_front = optional_bool(fields, "bring_to_front")?;
    let mode = match fields.get("delivery") {
        None | Some(Value::Null) => {
            return match bring_to_front {
                None => Ok(None),
                Some(_) => Err(bad("`bring_to_front` needs a `delivery`")),
            };
        }
        Some(value) => value
            .as_str()
            .and_then(DeliveryMode::parse)
            .ok_or_else(|| bad("`delivery` must be `background` or `foreground`"))?,
    };
    let bring_to_front = bring_to_front.unwrap_or(false);
    if bring_to_front && mode != DeliveryMode::Foreground {
        return Err(bad("`bring_to_front` needs the `foreground` delivery"));
    }
    Ok(Some(Delivery {
        mode,
        bring_to_front,
    }))
}

/// Parses an `events` request: its range, from 0 and to the end of time by default.
pub fn parse_events(fields: &Map<String, Value>) -> Result<(u64, u64), Failure> {
    let start_us = optional_u64(fields, "start_us")?.unwrap_or(0);
    let end_us = optional_u64(fields, "end_us")?.unwrap_or(u64::MAX);
    if end_us <= start_us {
        return Err(bad("`end_us` must be after `start_us`"));
    }
    Ok((start_us, end_us))
}

#[cfg(test)]
mod tests;
