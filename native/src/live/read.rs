//! Reads and watches of a live recording: resolving the range, waiting for media when the range
//! ends in the future, picking frames, decoding them on the workers, cutting the clip, and
//! writing the result as one blob.
//!
//! The blob is the header, a JSON object on one line, then `\n`, then the payload: the base64
//! JPEG of every frame and the base64 WAV of the clip, back to back. The header gives each
//! one's `offset` and `length` in the payload. Base64 never holds `\n`, and the header is
//! written without one.

use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use serde_json::{Map, Value, json};

use super::args::{FrameArgs, MAX_WAIT_US, ReadArgs, ReadStart, WatchArgs};
use super::recording::Recording;
use super::workers::WorkerReport;
use crate::audio::AudioSource;
use crate::clip::wav_clip;
use crate::hot::{PcmRing, Selection};
use crate::jpeg::to_base64;
use crate::server::response::{ErrorCode, Failure};
use crate::server::stop::StopSignal;
use crate::timeline::{CaptureState, WaitEnd};
use blob::{FrameEntry, blob};

mod blob;

/// Content type of a read's blob.
pub const CONTENT_TYPE: &str = "application/x-freerun-read";
/// Longest a read waits past the end of its range for media to arrive, in microseconds.
pub const LATE_GRACE_US: u64 = 2_000_000;
/// How long a watch that ends on an event goes on after it, in microseconds, so the frames
/// show what the event started.
pub const SETTLE_US: u64 = 1_000_000;
/// How far audio may lag the clock, in microseconds: the audio thread fills silence up to
/// 100 ms behind it, every 50 ms.
const AUDIO_LATE_US: u64 = 200_000;
/// Longest range a read's clip covers, in microseconds; a longer range leaves the audio out,
/// as the plugin does, so the clip and the memory that mixes it stay bounded.
pub const MAX_CLIP_US: u64 = 240_000_000;
/// How much of the range may lack frames or audio, in microseconds, before a note says so:
/// more than the encoder's and the audio thread's usual lag.
const MISSING_MEDIA_US: u64 = 500_000;

/// An audio source and its ring.
type SourceRing = (AudioSource, Arc<Mutex<PcmRing>>);
/// The ring of each audio source a read's clip mixes.
type Sources = [SourceRing];

/// What a read or watch hands back to be streamed.
#[derive(Debug)]
pub struct ReadOutput {
    /// The blob: header line and payload.
    pub blob: Vec<u8>,
    /// The signal that stops the stream, not set.
    pub stop: StopSignal,
}

/// The stop signal of a pending read, which `cancel` sets. A cancel during a wait or a decode
/// ends that phase early; the read then goes on with what it has under a new signal, so a
/// second cancel stops the next phase.
pub struct Cancel<'a> {
    signal: StopSignal,
    renew: &'a mut dyn FnMut() -> StopSignal,
    was_cancelled: bool,
}

impl<'a> Cancel<'a> {
    /// A cancel that starts with `signal` and gets a new one from `renew`.
    pub fn new(signal: StopSignal, renew: &'a mut dyn FnMut() -> StopSignal) -> Self {
        Self {
            signal,
            renew,
            was_cancelled: false,
        }
    }

    /// Ends a phase: a set signal marks the read cancelled and is replaced.
    fn end_phase(&mut self) {
        if self.signal.is_stopped() {
            self.was_cancelled = true;
            self.signal = (self.renew)();
        }
    }
}

/// The range a read covers and what it noted on the way.
struct Covered {
    start_us: u64,
    end_us: u64,
    notes: Vec<String>,
    extra: Map<String, Value>,
}

/// Runs a `read`.
pub fn read(
    recording: &Recording,
    args: &ReadArgs,
    mut cancel: Cancel<'_>,
) -> Result<ReadOutput, Failure> {
    let now_us = recording.now_us();
    let start_us = match args.start {
        ReadStart::At(start_us) => start_us,
        ReadStart::LastMark => recording
            .timeline
            .lock()
            .last_mark()
            .map(|(t_us, _)| *t_us)
            .ok_or_else(|| out_of_range("the recording has no mark yet"))?,
        ReadStart::LastAction => recording
            .timeline
            .lock()
            .last_action_start_us()
            .ok_or_else(|| out_of_range("the recording has no `action_start` event yet"))?,
    };
    let end_us = args.end_us.unwrap_or(now_us);
    if end_us <= start_us {
        return Err(Failure::new(
            ErrorCode::BadRequest,
            format!("the range ends at {end_us} us, not after its start at {start_us} us"),
        ));
    }
    if end_us > now_us.saturating_add(MAX_WAIT_US) {
        return Err(Failure::new(
            ErrorCode::BadRequest,
            format!(
                "`end_us` lies more than {} s in the future",
                MAX_WAIT_US / 1_000_000
            ),
        ));
    }
    let sources = audio_rings(recording, &args.frames)?;
    let mut covered = Covered {
        start_us,
        end_us,
        notes: Vec::new(),
        extra: Map::new(),
    };
    if end_us > now_us {
        wait_for_media(recording, &mut covered, &sources, &mut cancel);
    }
    end_at_recording_end(recording, &mut covered)?;
    collect(recording, covered, &args.frames, &sources, cancel)
}

/// Runs a `watch`: waits from now for its duration, or with `until_event` until shortly after
/// the first change burst or audio onset, then reads what it watched. `ended_by` is
/// `recording_ended` whenever the recording ended before the watch would have, and `event`
/// names the change or onset the watch saw, if any.
pub fn watch(
    recording: &Recording,
    args: &WatchArgs,
    mut cancel: Cancel<'_>,
) -> Result<ReadOutput, Failure> {
    let sources = audio_rings(recording, &args.frames)?;
    if let Some(ended_us) = recording.ended_us() {
        return Err(Failure::new(
            ErrorCode::RecordingEnded,
            format!("the recording ended at {ended_us} us; there is nothing left to watch"),
        ));
    }
    let start_us = recording.now_us();
    let mut covered = Covered {
        start_us,
        end_us: start_us + args.duration_us,
        notes: Vec::new(),
        extra: Map::new(),
    };
    let mut ended_by = "end";
    if args.until_event {
        let timeline = Arc::clone(&recording.timeline);
        cancel.signal.on_stop(move || timeline.notify());
        let mut event = None;
        let end = recording.timeline.wait(
            instant_at(recording, covered.end_us),
            None,
            || cancel.signal.is_stopped(),
            |state| {
                event = state.first_activity_from(start_us);
                event.is_some() || state.ended_us().is_some()
            },
        );
        if end == WaitEnd::Done
            && let Some(event) = event
        {
            covered.end_us = covered.end_us.min(event.t_us + SETTLE_US);
            ended_by = event.name();
            covered.extra.insert("event".into(), event.to_json());
        }
    }
    if !cancel.signal.is_stopped() {
        wait_for_media(recording, &mut covered, &sources, &mut cancel);
    } else {
        cancel.end_phase();
        covered.end_us = covered
            .end_us
            .min(recording.now_us())
            .max(covered.start_us + 1);
    }
    if cancel.was_cancelled {
        ended_by = "cancelled";
    } else if recording
        .ended_us()
        .is_some_and(|ended_us| ended_us < covered.end_us)
    {
        ended_by = "recording_ended";
    }
    covered.extra.insert("ended_by".into(), json!(ended_by));
    end_at_recording_end(recording, &mut covered)?;
    collect(recording, covered, &args.frames, &sources, cancel)
}

fn out_of_range(message: impl Into<String>) -> Failure {
    Failure::new(ErrorCode::OutOfRange, message)
}

/// Cuts the range at the recording's end, once it has ended, so no media captured after the
/// stop, or after capture ended, is read.
fn end_at_recording_end(recording: &Recording, covered: &mut Covered) -> Result<(), Failure> {
    let Some(ended_us) = recording.ended_us() else {
        return Ok(());
    };
    if covered.end_us <= ended_us {
        return Ok(());
    }
    if covered.start_us >= ended_us {
        return Err(out_of_range(format!(
            "the recording ended at {ended_us} us, before the start of the range"
        )));
    }
    covered.end_us = ended_us;
    covered.notes.push(format!(
        "the recording ended at {ended_us} us, before the end of the range"
    ));
    Ok(())
}

/// The rings a read's clip mixes: every source the recording captures, or those asked for.
fn audio_rings(recording: &Recording, frames: &FrameArgs) -> Result<Vec<SourceRing>, Failure> {
    let Some(asked) = &frames.audio_sources else {
        return Ok(recording
            .pcm
            .iter()
            .map(|(source, ring)| (*source, Arc::clone(ring)))
            .collect());
    };
    asked
        .iter()
        .map(|&source: &AudioSource| {
            let ring = recording.pcm_ring(source).cloned().ok_or_else(|| {
                Failure::new(
                    ErrorCode::BadRequest,
                    format!("the recording does not capture `{source}` audio"),
                )
            })?;
            Ok((source, ring))
        })
        .collect()
}

/// The `Instant` at which the recording clock reads `t_us`.
fn instant_at(recording: &Recording, t_us: u64) -> Instant {
    let now_us = recording.clock.now_us();
    Instant::now() + Duration::from_micros(t_us.saturating_sub(now_us))
}

/// Waits until the media of the range's end has arrived: a frame at or after the end, or the
/// end passing while capture is paused or ended; and audio up to the end in every ring, or the
/// end passing by `AUDIO_LATE_US`. The wait ends when the recording ends, at the latest
/// `LATE_GRACE_US` after the end, or on a cancel, which cuts the range at the time of the
/// cancel.
fn wait_for_media(
    recording: &Recording,
    covered: &mut Covered,
    sources: &Sources,
    cancel: &mut Cancel<'_>,
) {
    let end_us = covered.end_us;
    let timeline = Arc::clone(&recording.timeline);
    cancel.signal.on_stop(move || timeline.notify());
    // Without a report, the condition turns true when the clock passes the end, or the end
    // and the audio's lateness when there is audio to wait for.
    let wake_us = if sources.is_empty() {
        end_us
    } else {
        end_us + AUDIO_LATE_US
    };
    let outcome = recording.timeline.wait(
        instant_at(recording, end_us + LATE_GRACE_US),
        Some(instant_at(recording, wake_us)),
        || cancel.signal.is_stopped(),
        |state| {
            let now_us = recording.clock.now_us();
            let is_past_end = now_us >= end_us;
            if state.ended_us().is_some() {
                return true;
            }
            let has_video = state.newest_unit_us().is_some_and(|t_us| t_us >= end_us)
                || (is_past_end && state.capture_state() != CaptureState::Running);
            let has_audio = now_us >= end_us + AUDIO_LATE_US
                || sources.iter().all(|(_, ring)| {
                    let ring = ring.lock().unwrap_or_else(PoisonError::into_inner);
                    ring.span()
                        .is_some_and(|(_, held_end_us)| held_end_us >= end_us)
                });
            has_video && has_audio
        },
    );
    match outcome {
        WaitEnd::Done => {}
        WaitEnd::TimedOut => covered.notes.push(format!(
            "media up to the end of the range had not all arrived {} s after it; this read \
             has what had",
            LATE_GRACE_US / 1_000_000
        )),
        WaitEnd::Stopped => {
            covered.end_us = end_us.min(recording.now_us()).max(covered.start_us + 1);
            cancel.end_phase();
        }
    }
}

/// Picks, decodes and encodes the frames of the covered range, cuts its clip, and writes the
/// blob.
fn collect(
    recording: &Recording,
    mut covered: Covered,
    frames: &FrameArgs,
    sources: &Sources,
    mut cancel: Cancel<'_>,
) -> Result<ReadOutput, Failure> {
    if let Some((first_us, _)) = recording.video_span() {
        if covered.end_us <= first_us {
            if !has_audio(sources, &covered) {
                return Err(out_of_range(format!(
                    "the range ends at {} us, before the replay buffer, which starts at \
                     {first_us} us",
                    covered.end_us
                )));
            }
            covered.notes.push(format!(
                "no frame: the replay buffer starts at {first_us} us, after the end of the range"
            ));
        } else if covered.start_us < first_us {
            covered.notes.push(format!(
                "the replay buffer starts at {first_us} us, after the start of the range"
            ));
            covered.start_us = first_us;
        }
    }
    let duration_s = (covered.end_us - covered.start_us) as f64 / 1_000_000.0;
    let mut fps = frames.fps;
    let cap_fps = frames.max_frames as f64 / duration_s;
    if cap_fps < fps {
        fps = cap_fps;
        covered.notes.push(format!(
            "the cap of {} frames lowered the rate to {fps:.3} fps",
            frames.max_frames
        ));
    }
    let mut selection = recording
        .ring
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .select(covered.start_us, covered.end_us, fps, frames.skip_unchanged)
        .map_err(|error| Failure::new(ErrorCode::BadRequest, error.to_string()))?;
    selection.plans.truncate(frames.max_frames);
    let (entries, failures) = decode(recording, &mut selection, &mut cancel);
    if let Some((count, first)) = failures {
        covered.notes.push(format!(
            "{count} frames could not be decoded and are left out; the first failed with: {first}"
        ));
    }
    note_missing_frames(recording, &mut covered);
    let has_clip = !sources.is_empty() && covered.end_us - covered.start_us <= MAX_CLIP_US;
    if !sources.is_empty() && !has_clip {
        covered.notes.push(format!(
            "audio left out: the range is longer than {} s",
            MAX_CLIP_US / 1_000_000
        ));
    }
    let wav = has_clip.then(|| {
        note_missing_audio(sources, &mut covered);
        let rings: Vec<&Mutex<PcmRing>> = sources.iter().map(|(_, ring)| ring.as_ref()).collect();
        to_base64(&wav_clip(&rings, covered.start_us, covered.end_us))
    });
    cancel.end_phase();
    Ok(ReadOutput {
        blob: blob(recording, covered, fps, &selection, &entries, wav, &cancel),
        stop: cancel.signal,
    })
}

/// Whether the clip of the covered range holds audio from any of `sources`: a range that is not
/// too long for a clip, and a ring that holds audio within it.
fn has_audio(sources: &Sources, covered: &Covered) -> bool {
    covered.end_us - covered.start_us <= MAX_CLIP_US
        && sources.iter().any(|(_, ring)| {
            ring.lock()
                .unwrap_or_else(PoisonError::into_inner)
                .span()
                .is_some_and(|(start_us, end_us)| {
                    start_us < covered.end_us && covered.start_us < end_us
                })
        })
}

/// Notes when no frame was stored for the end of the range, as before the first frame of a
/// recording or while capture is paused.
fn note_missing_frames(recording: &Recording, covered: &mut Covered) {
    let note = match recording.timeline.lock().newest_unit_us() {
        None => "no frame has been stored yet".to_string(),
        Some(newest_us) if newest_us + MISSING_MEDIA_US < covered.end_us => {
            format!("the newest frame is from {newest_us} us; no frame was stored after it")
        }
        Some(_) => return,
    };
    covered.notes.push(note);
}

/// Notes each source whose ring holds no audio for part of the range: audio that was not yet
/// recorded or has been dropped from the ring. The clip is silent there.
fn note_missing_audio(sources: &Sources, covered: &mut Covered) {
    for (source, ring) in sources {
        let span = ring.lock().unwrap_or_else(PoisonError::into_inner).span();
        let Some((held_start_us, held_end_us)) = span else {
            covered.notes.push(format!(
                "the clip has no `{source}` audio; none has been stored yet"
            ));
            continue;
        };
        if held_start_us > covered.start_us + MISSING_MEDIA_US {
            covered.notes.push(format!(
                "the clip has no `{source}` audio before {held_start_us} us; it is silent there"
            ));
        }
        if held_end_us + MISSING_MEDIA_US < covered.end_us {
            covered.notes.push(format!(
                "the clip has no `{source}` audio after {held_end_us} us; it is silent there"
            ));
        }
    }
}

/// Decodes the selection's plans on the workers. Returns the frames that were encoded, in time
/// order, and the count and first error of those that failed.
fn decode(
    recording: &Recording,
    selection: &mut Selection,
    cancel: &mut Cancel<'_>,
) -> (Vec<FrameEntry>, Option<(usize, String)>) {
    let picks: Vec<(u64, f64, bool)> = selection
        .plans
        .iter()
        .map(|plan| (plan.t_us, plan.change_score, plan.seq == plan.keyframe_seq))
        .collect();
    let plans = std::mem::take(&mut selection.plans);
    let mut encoded: Vec<Option<String>> = vec![None; picks.len()];
    let mut failures: Option<(usize, String)> = None;
    if !plans.is_empty() {
        let (reports, chunks) = recording
            .workers
            .decode(recording.stream, plans, &cancel.signal);
        let mut done = 0;
        while done < chunks {
            match reports.recv() {
                Ok(WorkerReport::Frame { index, jpeg_base64 }) => {
                    if let Some(slot) = encoded.get_mut(index) {
                        *slot = Some(jpeg_base64);
                    }
                }
                Ok(WorkerReport::Failed { error, .. }) => {
                    let (count, _) = failures.get_or_insert((0, error));
                    *count += 1;
                }
                Ok(WorkerReport::ChunkDone) => done += 1,
                Err(_) => break,
            }
        }
    }
    cancel.end_phase();
    let entries = picks
        .into_iter()
        .zip(encoded)
        .filter_map(|((t_us, change_score, is_keyframe), jpeg)| {
            jpeg.map(|jpeg_base64| FrameEntry {
                t_us,
                change_score,
                is_keyframe,
                jpeg_base64,
            })
        })
        .collect();
    (entries, failures)
}
