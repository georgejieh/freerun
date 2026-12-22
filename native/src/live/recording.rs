//! A live recording: what it captures, its hot tier, audio rings and timeline on one clock, its
//! decode workers, and the reports `status` and `metadata` give about it.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex, PoisonError, Weak};
use std::time::{Duration, Instant};

use serde_json::{Map, Value, json};

use super::args::StartArgs;
use super::controls::UserCommand;
use super::workers::DecodeWorkers;
use crate::audio::{AudioEventKind, AudioSource};
use crate::capture::EndReason;
use crate::clock::RecordingClock;
use crate::encoder::EncoderStatus;
use crate::hot::{HotRing, PcmRing, can_pick_before};
use crate::scale::Size;
use crate::screen::{ScreenArea, ScreenTransform};
use crate::server::handshake::{random_bytes, to_hex};
use crate::server::response::{ErrorCode, Failure};
use crate::timeline::{CaptureState, Timeline, TimelineState};

/// What a recording captures, fixed when it starts.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordingInfo {
    /// The target in words, such as `monitor 0 (1920x1080)`.
    pub target: String,
    /// Size of the frames in the hot tier: the read size.
    pub size: Size,
    /// Size of the target's picture when capture started.
    pub source_size: Size,
    /// Capture rate in pictures per second.
    pub fps: u32,
    /// How capture takes pictures: `wgc`, `dxgi` or `test_pattern`.
    pub method: &'static str,
    /// The audio sources captured, each in its own ring.
    pub audio_sources: Vec<AudioSource>,
    /// The area of the screen the target covered when capture started, if known.
    pub screen: Option<ScreenArea>,
}

/// The capture, encoder and audio threads of a recording, as the platform runs them.
pub trait LiveMedia: Send {
    /// The encoder in use, once it has started.
    fn encoder_status(&self) -> Option<EncoderStatus>;
    /// Pictures capture dropped and access units the hot tier refused.
    fn dropped_frames(&self) -> u64;
    /// Where reads decode, once a decoder has started: `dxva` or `software`.
    fn decoder(&self) -> Option<&'static str> {
        None
    }
    /// The area of the screen the target covers now, for a target that moves, such as a
    /// window; `None` keeps the area from the start.
    fn screen_area(&self) -> Option<ScreenArea> {
        None
    }
    /// The user's input as the platform watches it, taken once when the recording starts;
    /// `None` when the platform does not watch it.
    fn take_commands(&mut self) -> Option<Receiver<UserCommand>> {
        None
    }
    /// The `status` fields of the indicator, hotkeys, user input and excluded apps.
    fn controls_status(&self) -> Map<String, Value> {
        Map::new()
    }
    /// Whether capture has stopped running, whatever the reason.
    fn capture_finished(&self) -> bool {
        false
    }
    /// Stops every thread and waits for them.
    fn stop(self: Box<Self>) -> Result<(), String>;
}

/// Starts recordings on this platform.
pub trait Backend: Send + Sync {
    /// Starts capturing what `args` asks for. A failure carries the protocol error code:
    /// `capture_failed`, `unsupported` or `bad_request`.
    fn start(&self, args: &StartArgs) -> Result<Recording, Failure>;
}

/// Most marks a `metadata` answer lists, the newest ones. A label of `MAX_LABEL_CHARS`
/// characters escapes to at most 6 bytes each in JSON, so 32 marks stay under 40 KiB and the
/// answer under the 64 KiB control message limit.
pub const MAX_METADATA_MARKS: usize = 32;

/// Longest time `end_with_capture` waits between checks that its recording still exists.
const CAPTURE_END_CHECK: Duration = Duration::from_secs(1);

/// The parts a backend starts a recording from.
pub struct RecordingParts {
    /// What it captures.
    pub info: RecordingInfo,
    /// Its clock, shared by capture and audio.
    pub clock: RecordingClock,
    /// Its timeline, which capture and audio report to.
    pub timeline: Arc<Timeline>,
    /// Its hot tier.
    pub ring: Arc<Mutex<HotRing>>,
    /// The ring of each audio source it captures.
    pub pcm: Vec<(AudioSource, Arc<Mutex<PcmRing>>)>,
    /// Its decode workers.
    pub workers: DecodeWorkers,
    /// Its running threads.
    pub media: Box<dyn LiveMedia>,
}

/// One running or stopped recording. Reads hold it shared, so stopping it leaves their data in
/// place until they finish.
pub struct Recording {
    /// Random id, 16 hex digits.
    pub id: String,
    /// Identifies the hot tier to the decode workers.
    pub stream: u64,
    /// What it captures.
    pub info: RecordingInfo,
    /// When it started, in milliseconds since the Unix epoch.
    pub started_unix_ms: u64,
    /// Its clock.
    pub clock: RecordingClock,
    /// Its timeline.
    pub timeline: Arc<Timeline>,
    /// Its hot tier.
    pub ring: Arc<Mutex<HotRing>>,
    /// The ring of each audio source, in the order they opened.
    pub pcm: Vec<(AudioSource, Arc<Mutex<PcmRing>>)>,
    /// Its decode workers.
    pub workers: DecodeWorkers,
    /// Who started it, as the `start` request named them; only they may stop it by owner.
    pub owner: Option<String>,
    media: Mutex<Option<Box<dyn LiveMedia>>>,
    /// The result of stopping the recording's threads, once they have stopped. Held while they
    /// stop, so every stop returns only once they have, with the result of the first.
    stopped: Mutex<Option<Result<(), String>>>,
    /// Set once its threads have stopped.
    has_stopped: AtomicBool,
}

impl std::fmt::Debug for Recording {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("Recording")
            .field("id", &self.id)
            .field("info", &self.info)
            .finish_non_exhaustive()
    }
}

impl Recording {
    /// A recording made of `parts`, with a fresh random id.
    pub fn new(parts: RecordingParts) -> Result<Self, Failure> {
        let id_bytes: [u8; 8] = random_bytes().map_err(|error| {
            Failure::new(
                ErrorCode::Internal,
                format!("no random recording id: {error}"),
            )
        })?;
        let started_unix_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|since| since.as_millis() as u64)
            .unwrap_or(0)
            .saturating_sub(parts.clock.now_us() / 1_000);
        Ok(Self {
            id: to_hex(&id_bytes),
            stream: u64::from_le_bytes(id_bytes),
            info: parts.info,
            started_unix_ms,
            clock: parts.clock,
            timeline: parts.timeline,
            ring: parts.ring,
            pcm: parts.pcm,
            workers: parts.workers,
            owner: None,
            media: Mutex::new(Some(parts.media)),
            stopped: Mutex::new(None),
            has_stopped: AtomicBool::new(false),
        })
    }

    /// The recording, owned by `owner`.
    pub fn owned_by(self, owner: Option<String>) -> Self {
        Self { owner, ..self }
    }

    /// Whether a request naming `owner` may act as the recording's owner: it names the owner
    /// the recording started with.
    pub fn is_owned_by(&self, owner: &str) -> bool {
        self.owner.as_deref() == Some(owner)
    }

    /// Whether capture stopped running while the recording had not been stopped.
    fn capture_finished(&self) -> bool {
        self.media
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .as_ref()
            .is_some_and(|media| media.capture_finished())
    }

    /// Whether `stop` has not yet run.
    pub fn is_running(&self) -> bool {
        self.media
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .is_some()
    }

    /// The user's input as the platform watches it, once.
    pub fn take_commands(&self) -> Option<Receiver<UserCommand>> {
        self.media
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .as_mut()
            .and_then(|media| media.take_commands())
    }

    /// The time on the recording's clock now, or the time it ended once it has. Not to be
    /// called while holding the timeline's lock.
    pub fn now_us(&self) -> u64 {
        self.ended_us().unwrap_or_else(|| self.clock.now_us())
    }

    /// When the recording ended, once it has, as its timeline holds it. Not to be called while
    /// holding the timeline's lock.
    pub fn ended_us(&self) -> Option<u64> {
        self.timeline.lock().ended_us()
    }

    /// Ends the recording now, unless it ended before, then stops capture, audio and the
    /// controls. The end is set first, so capture that stops during the stop is never taken
    /// for capture that failed. The hot tier, audio and timeline stay readable up to the end.
    pub fn stop(&self) -> Result<(), String> {
        // The first end stands; a stop after capture ended keeps the time capture ended.
        self.timeline.end(self.clock.now_us());
        self.stop_threads()
    }

    /// Whether its threads have stopped: capture, audio, the encoder and the controls.
    pub fn has_stopped(&self) -> bool {
        self.has_stopped.load(Ordering::Acquire)
    }

    /// Stops capture, audio and the controls. Returns once they have, also when another end
    /// is stopping them, and every caller gets the result of the first stop, so a failure to
    /// stop is never lost to the caller that came second.
    fn stop_threads(&self) -> Result<(), String> {
        let mut stopped = self.stopped.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(result) = stopped.as_ref() {
            return result.clone();
        }
        let media = self
            .media
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        let result = media.map_or(Ok(()), LiveMedia::stop);
        *stopped = Some(result.clone());
        self.has_stopped.store(true, Ordering::Release);
        result
    }

    /// The ring of `audio_source`, if the recording captures it.
    pub fn pcm_ring(&self, audio_source: AudioSource) -> Option<&Arc<Mutex<PcmRing>>> {
        self.pcm
            .iter()
            .find(|(held, _)| *held == audio_source)
            .map(|(_, ring)| ring)
    }

    /// The oldest and newest capture times the hot tier holds.
    pub fn video_span(&self) -> Option<(u64, u64)> {
        self.ring
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .span()
    }

    /// How frame pixels map to the screen, and the time on the recording's clock the mapping
    /// holds for: the area the target covers when it is called, for a window, which is looked
    /// up again; or the area at the start, at time 0, when that is all that is known. It is not
    /// a record per frame: when the window moved or resized during the range a read covers,
    /// earlier frames may not match.
    pub fn screen_transform(&self) -> Option<(ScreenTransform, u64)> {
        let now = self
            .media
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .as_ref()
            .and_then(|media| media.screen_area());
        let (area, at_us) = match now {
            Some(area) => (area, self.now_us()),
            None => (self.info.screen?, 0),
        };
        Some((ScreenTransform::new(area, self.info.size), at_us))
    }

    /// The transform as the wire shows it, with `at_us`, the time it holds for, or null.
    pub fn screen_json(&self) -> Value {
        self.screen_transform()
            .map_or(Value::Null, |(transform, at_us)| {
                let mut json = transform.to_json();
                if let Value::Object(fields) = &mut json {
                    fields.insert("at_us".into(), json!(at_us));
                }
                json
            })
    }

    /// The `status` fields of a recording.
    pub fn status(&self) -> Map<String, Value> {
        let media = self.media.lock().unwrap_or_else(PoisonError::into_inner);
        let encoder = media.as_ref().and_then(|media| media.encoder_status());
        let dropped = media.as_ref().map_or(0, |media| media.dropped_frames());
        let decoder = media.as_ref().and_then(|media| media.decoder());
        let controls = media
            .as_ref()
            .map(|media| media.controls_status())
            .unwrap_or_default();
        drop(media);
        // The span and the ring's counters are read in one hold of its lock, before the
        // duration.
        let (span, ring_bytes, in_flight_bytes) = {
            let ring = self.ring.lock().unwrap_or_else(PoisonError::into_inner);
            (ring.span(), ring.ring_bytes(), ring.in_flight_bytes())
        };
        let (state, cursor_taken, ended_us, duration_us, audio_sources) = {
            let timeline = self.timeline.lock();
            (
                timeline.capture_state(),
                timeline.cursor_taken_count(),
                timeline.ended_us(),
                duration_of(&timeline, &self.clock),
                self.audio_states(&timeline),
            )
        };
        // A stop ends the timeline before it stops the threads, so an ended timeline whose
        // capture did not end was stopped.
        let (state_name, reason) = match state {
            CaptureState::Ended(reason) => ("ended", Some(reason.as_str())),
            _ if ended_us.is_some() => ("stopped", None),
            CaptureState::Running => ("running", None),
            CaptureState::Paused(reason) => ("paused", Some(reason.as_str())),
        };
        let mut fields = self.identity();
        fields.extend(object(json!({
            "recording": true,
            "state": state_name,
            "reason": reason,
            "duration_us": duration_us,
            "span": span_json(span, duration_us),
            "encoder": encoder.as_ref().map(encoder_json),
            "decoder": decoder,
            "audio_sources": audio_sources,
            "dropped_frames": dropped,
            "cursor_taken": cursor_taken,
            "owner": self.owner,
            "ring_bytes": ring_bytes,
            "in_flight_bytes": in_flight_bytes,
        })));
        fields.extend(controls);
        fields
    }

    /// The `metadata` fields of a recording: `marks` lists the newest `MAX_METADATA_MARKS`
    /// marks, oldest first, and `mark_count` counts every mark.
    pub fn metadata(&self) -> Map<String, Value> {
        let span = self.video_span();
        let (marks, mark_count, duration_us) = {
            let timeline = self.timeline.lock();
            let mark_count = timeline.marks().len();
            let marks: Vec<Value> = timeline
                .marks()
                .skip(mark_count.saturating_sub(MAX_METADATA_MARKS))
                .map(|(t_us, label)| json!({"t_us": t_us, "label": label}))
                .collect();
            (marks, mark_count, duration_of(&timeline, &self.clock))
        };
        let mut fields = self.identity();
        fields.extend(object(json!({
            "started_unix_ms": self.started_unix_ms,
            "duration_us": duration_us,
            "span": span_json(span, duration_us),
            "source_size": size_json(self.info.source_size),
            "has_audio": !self.pcm.is_empty(),
            "marks": marks,
            "mark_count": mark_count,
            "screen": self.screen_json(),
        })));
        fields
    }

    /// The fields `start`, `status` and `metadata` share.
    pub fn identity(&self) -> Map<String, Value> {
        let sources: Vec<&str> = self
            .info
            .audio_sources
            .iter()
            .map(|source| source.as_str())
            .collect();
        object(json!({
            "recording_id": self.id,
            "target": self.info.target,
            "size": size_json(self.info.size),
            "fps": self.info.fps,
            "method": self.info.method,
            "audio_sources": sources,
        }))
    }

    /// Each audio source and whether it is `live`, `lost` or `ended`, from its newest event on
    /// `timeline`. Once the recording has ended, no source is live.
    fn audio_states(&self, timeline: &TimelineState) -> Vec<Value> {
        let has_ended = timeline.ended_us().is_some();
        self.info
            .audio_sources
            .iter()
            .map(|&source| {
                let state = timeline
                    .audio_events()
                    .filter(|event| event.kind.audio_source() == Some(source))
                    .filter_map(|event| match event.kind {
                        AudioEventKind::Lost(..) => Some("lost"),
                        AudioEventKind::Reopened(_) => Some("live"),
                        AudioEventKind::Ended(_) => Some("ended"),
                        _ => None,
                    })
                    .last()
                    .unwrap_or("live");
                let state = if has_ended && state == "live" {
                    "ended"
                } else {
                    state
                };
                json!({"source": source.as_str(), "state": state})
            })
            .collect()
    }
}

/// Waits until the recording ends, then stops its threads, so audio and the controls stop with
/// capture when capture ends by itself, as when its window closes or its encoder fails. A
/// capture thread that finishes without reporting an end ends the recording with
/// `capture_failed`. Returns once the threads have stopped or the recording is gone.
pub fn end_with_capture(recording: Weak<Recording>) {
    loop {
        let Some(held) = recording.upgrade() else {
            return;
        };
        let timeline = Arc::clone(&held.timeline);
        drop(held);
        let mut has_ended = false;
        timeline.wait(
            Instant::now() + CAPTURE_END_CHECK,
            None,
            || recording.strong_count() == 0,
            |state| {
                has_ended = state.ended_us().is_some();
                has_ended
            },
        );
        let Some(held) = recording.upgrade() else {
            return;
        };
        // Capture reports its end before its thread finishes, so a thread that finished without
        // a report stopped unexpectedly. A stop ends the timeline before it stops capture, and
        // `end_capture` adds nothing to an ended timeline, so a stop is never taken for one.
        if !has_ended && held.capture_finished() {
            held.timeline
                .end_capture(held.clock.now_us(), EndReason::CaptureFailed);
            has_ended = true;
        }
        if has_ended {
            // A failure to stop leaves the recording ended all the same, and a stop that waits
            // for this one returns it.
            let _ = held.stop_threads();
            return;
        }
    }
}

/// The recording's duration: when it ended, once it has, else the time on its clock now. Read
/// under the timeline's lock, so the end cannot be set between the two.
fn duration_of(timeline: &TimelineState, clock: &RecordingClock) -> u64 {
    timeline.ended_us().unwrap_or_else(|| clock.now_us())
}

/// The span of the hot tier as `{"start_us", "end_us"}`, cut at `duration_us`, or null while a
/// read that ends at `duration_us` could pick no unit of it, so a read of the span always has a
/// unit to start from. The span is read before the duration, so a unit stored meanwhile never
/// lies past it, and the cut drops a unit capture stored after the recording ended.
fn span_json(span: Option<(u64, u64)>, duration_us: u64) -> Value {
    span.filter(|&(start_us, _)| can_pick_before(start_us, duration_us))
        .map_or(
            Value::Null,
            |(start_us, end_us)| json!({"start_us": start_us, "end_us": end_us.min(duration_us)}),
        )
}

/// A size as `{"width", "height"}`.
pub fn size_json(size: Size) -> Value {
    json!({"width": size.width, "height": size.height})
}

/// An encoder status as the wire shows it.
pub fn encoder_json(status: &EncoderStatus) -> Value {
    json!({
        "kind": status.kind.as_str(),
        "name": status.name,
        "fps": status.fps,
        "bitrate": status.bitrate,
        "fallback": status.fallback.as_ref().map(|reason| reason.as_str()),
        "refused_settings": status.refused_settings,
    })
}

/// The fields of a JSON object.
pub fn object(value: Value) -> Map<String, Value> {
    match value {
        Value::Object(fields) => fields,
        _ => Map::new(),
    }
}
