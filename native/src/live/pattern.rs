//! The `test_pattern` target: a recording with no capture device, for tests through the pipe on
//! any machine. Debug builds only accept it.
//!
//! Its "access units" are not H.264: each is a few bytes that its own decoder turns into a
//! solid picture. The colour steps every second, which makes one change burst per second, and
//! each audio source holds a tone in odd seconds and silence in even ones, with an onset at the
//! start of every tone.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::JoinHandle;
use std::time::Duration;

use super::args::StartArgs;
use super::recording::{Backend, LiveMedia, Recording, RecordingInfo, RecordingParts};
use super::workers::{DecodeError, DecodeWorkers, DecoderFactory, FrameDecoder, WORKERS};
use crate::audio::{AudioEvent, AudioEventKind, AudioSource, RING_CHANNELS, RING_RATE};
use crate::clock::RecordingClock;
use crate::encoder::{EncoderKind, EncoderStatus, HOT_SECONDS};
use crate::hot::{AccessUnit, HotRing, PcmRing, PushOutcome};
use crate::jpeg::Nv12Picture;
use crate::scale::Size;
use crate::screen::{AreaKind, ScreenArea};
use crate::server::response::{ErrorCode, Failure};
use crate::timeline::Timeline;

/// Size of the pattern's pictures.
pub const PATTERN_SIZE: Size = Size::new(768, 432);
/// The screen area the pattern claims to show: a monitor of twice its size, left of the
/// primary, so tests see a negative origin and a scale of 2.
pub const PATTERN_AREA: ScreenArea = ScreenArea {
    kind: AreaKind::Monitor,
    x: -(PATTERN_SIZE.width as i32) * 2,
    y: 0,
    width: PATTERN_SIZE.width * 2,
    height: PATTERN_SIZE.height * 2,
};
/// Units from one keyframe to the next.
const GOP_UNITS: u64 = 15;
/// Bytes of the hot tier.
const RING_BYTES: usize = 16 * 1024 * 1024;
/// Bytes of each unit, so ring and in-flight byte counts move.
const UNIT_BYTES: usize = 1024;
/// How often audio is written.
const AUDIO_STEP: Duration = Duration::from_millis(50);
/// Amplitude of the tone.
const TONE_LEVEL: f64 = 8_000.0;

/// The luma, Cb and Cr of the colour shown in second `second` of the recording.
pub fn pattern_colour(second: u64) -> (u8, u8, u8) {
    const COLOURS: [(u8, u8, u8); 4] = [
        (41, 240, 110),
        (145, 54, 34),
        (82, 90, 240),
        (235, 128, 128),
    ];
    COLOURS[(second % 4) as usize]
}

/// Starts `test_pattern` recordings.
#[derive(Debug, Clone, Copy, Default)]
pub struct PatternBackend;

impl Backend for PatternBackend {
    fn start(&self, args: &StartArgs) -> Result<Recording, Failure> {
        let clock = RecordingClock::start();
        let timeline = Arc::new(Timeline::new());
        let ring = Arc::new(Mutex::new(HotRing::new(RING_BYTES)));
        let mut pcm = Vec::new();
        for &source in &args.audio_sources {
            let held = PcmRing::new(HOT_SECONDS as u32, RING_RATE, RING_CHANNELS)
                .map_err(|error| Failure::new(ErrorCode::Internal, error.to_string()))?;
            pcm.push((source, Arc::new(Mutex::new(held))));
        }
        let factory: DecoderFactory =
            Arc::new(|| Ok(Box::new(PatternDecoder::default()) as Box<_>));
        let internal = |error: std::io::Error| Failure::new(ErrorCode::Internal, error.to_string());
        let workers = DecodeWorkers::start(WORKERS, factory).map_err(internal)?;
        let stop = Arc::new(AtomicBool::new(false));
        let feed = Feed {
            clock: clock.clone(),
            timeline: Arc::clone(&timeline),
            ring: Arc::clone(&ring),
            pcm: pcm.clone(),
            fps: args.fps,
            stop: Arc::clone(&stop),
        };
        let thread = std::thread::Builder::new()
            .name("test-pattern".into())
            .spawn(move || feed.run())
            .map_err(internal)?;
        Recording::new(RecordingParts {
            info: RecordingInfo {
                target: "test pattern".into(),
                size: PATTERN_SIZE,
                source_size: Size::new(PATTERN_SIZE.width * 2, PATTERN_SIZE.height * 2),
                fps: args.fps,
                method: "test_pattern",
                audio_sources: args.audio_sources.clone(),
                screen: Some(PATTERN_AREA),
            },
            clock,
            timeline,
            ring,
            pcm,
            workers,
            media: Box::new(PatternMedia {
                stop,
                thread: Some(thread),
                fps: args.fps,
            }),
        })
    }
}

struct PatternMedia {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
    fps: u32,
}

impl LiveMedia for PatternMedia {
    fn encoder_status(&self) -> Option<EncoderStatus> {
        Some(EncoderStatus {
            kind: EncoderKind::Software,
            name: "test pattern".into(),
            fps: self.fps,
            bitrate: 0,
            fallback: None,
            refused_settings: Vec::new(),
        })
    }

    fn dropped_frames(&self) -> u64 {
        0
    }

    fn stop(mut self: Box<Self>) -> Result<(), String> {
        self.stop.store(true, Ordering::Release);
        match self.thread.take().map(JoinHandle::join) {
            Some(Err(_)) => Err("the test pattern thread panicked".into()),
            _ => Ok(()),
        }
    }
}

struct Feed {
    clock: RecordingClock,
    timeline: Arc<Timeline>,
    ring: Arc<Mutex<HotRing>>,
    pcm: Vec<(AudioSource, Arc<Mutex<PcmRing>>)>,
    fps: u32,
    stop: Arc<AtomicBool>,
}

impl Feed {
    fn run(self) {
        let frame_us = 1_000_000 / u64::from(self.fps.max(1));
        let mut next_unit_us = 0u64;
        let mut index = 0u64;
        let mut audio_end_us = 0u64;
        let mut audio_events = Vec::new();
        while !self.stop.load(Ordering::Acquire) {
            let now_us = self.clock.now_us();
            while next_unit_us <= now_us {
                self.push_unit(index, next_unit_us);
                index += 1;
                next_unit_us += frame_us;
            }
            if !self.pcm.is_empty() && now_us >= audio_end_us + 50_000 {
                self.push_audio(audio_end_us, now_us, &mut audio_events);
                audio_end_us = now_us;
                self.timeline.audio_progress(&mut audio_events);
            }
            let wait_us = next_unit_us
                .saturating_sub(self.clock.now_us())
                .min(AUDIO_STEP.as_micros() as u64);
            std::thread::sleep(Duration::from_micros(wait_us.max(1_000)));
        }
    }

    fn push_unit(&self, index: u64, t_us: u64) {
        let second = t_us / 1_000_000;
        let frame_us = 1_000_000 / u64::from(self.fps.max(1));
        let is_new_colour = t_us
            .checked_sub(frame_us)
            .is_some_and(|previous_us| previous_us / 1_000_000 != second);
        let (y, cb, cr) = pattern_colour(second);
        let is_keyframe = index.is_multiple_of(GOP_UNITS);
        let mut data = vec![0u8; UNIT_BYTES];
        data[..4].copy_from_slice(&[u8::from(is_keyframe), y, cb, cr]);
        let change_score = if is_new_colour { 0.5 } else { 0.0 };
        let unit = AccessUnit {
            t_us,
            is_keyframe,
            change_score,
            data,
        };
        let stored = self
            .ring
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .push(unit);
        if stored == Ok(PushOutcome::Stored) {
            self.timeline.unit_stored(t_us, change_score);
        }
    }

    fn push_audio(&self, from_us: u64, to_us: u64, events: &mut Vec<AudioEvent>) {
        let from_frame = crate::audio::ring_frame_at(from_us);
        let to_frame = crate::audio::ring_frame_at(to_us);
        let mut samples = Vec::with_capacity((to_frame - from_frame) as usize * 2);
        for frame in from_frame..to_frame {
            let second = frame / u64::from(RING_RATE);
            let is_tone = second % 2 == 1;
            if is_tone && frame % u64::from(RING_RATE) == 0 {
                events.push(AudioEvent {
                    t_us: crate::audio::ring_us_at(frame),
                    kind: AudioEventKind::Onset,
                });
            }
            let value = if is_tone {
                let phase = frame as f64 * 440.0 / f64::from(RING_RATE);
                (TONE_LEVEL * (phase * std::f64::consts::TAU).sin()) as i16
            } else {
                0
            };
            samples.extend([value, value]);
        }
        let start_us = crate::audio::ring_us_at(from_frame);
        for (_, ring) in &self.pcm {
            // A push only fails for a partial frame, which whole frames never are.
            let _ = ring
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push(start_us, &samples);
        }
    }
}

/// Decodes the pattern's units: checks that every run starts on a keyframe and paints the
/// unit's colour.
#[derive(Debug, Default)]
pub struct PatternDecoder {
    is_started: bool,
}

impl FrameDecoder for PatternDecoder {
    fn reset(&mut self) -> Result<(), DecodeError> {
        self.is_started = false;
        Ok(())
    }

    fn decode(
        &mut self,
        unit: &[u8],
        seq: u64,
        picture: Option<&mut Nv12Picture>,
    ) -> Result<(), DecodeError> {
        let [is_keyframe, y, cb, cr] = unit
            .get(..4)
            .and_then(|head| <[u8; 4]>::try_from(head).ok())
            .ok_or_else(|| DecodeError(format!("unit {seq} is too short")))?;
        if is_keyframe == 0 && !self.is_started {
            return Err(DecodeError(format!("unit {seq} came before its keyframe")));
        }
        self.is_started = true;
        if let Some(picture) = picture {
            *picture = Nv12Picture::solid(PATTERN_SIZE.width, PATTERN_SIZE.height, y, cb, cr);
        }
        Ok(())
    }
}
