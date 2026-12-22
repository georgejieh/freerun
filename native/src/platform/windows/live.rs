//! Live recordings on Windows: a `Recorder` and an `AudioCapture` on one clock and one
//! timeline, with decode workers on the system's H.264 decoder.

use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex, OnceLock};

use windows::Win32::Foundation::{HWND, RECT};
use windows::Win32::UI::WindowsAndMessaging::GetWindowTextW;

use super::audio::{AudioCapture, AudioOptions, window_process_id};
use super::capture::{CaptureOptions, CaptureTarget, monitor_area, window_area, window_image_name};
use super::controls::UserControls;
use super::decode::{DecodeMode, MediaDecoder};
use super::indicator::Place;
use super::record::{Draining, RecordOptions, Recorder};
use crate::audio::AudioSource;
use crate::clock::RecordingClock;
use crate::encoder::EncoderStatus;
use crate::hot::PcmRing;
use crate::live::args::{StartArgs, TargetSpec};
use crate::live::controls::UserCommand;
use crate::live::recording::{Backend, LiveMedia, Recording, RecordingInfo, RecordingParts};
use crate::live::workers::{DecodeWorkers, DecoderFactory, FrameDecoder, WORKERS};
use crate::scale::Size;
use crate::screen::ScreenArea;
use crate::server::response::{ErrorCode, Failure};
use crate::timeline::Timeline;
use serde_json::{Map, Value};

/// Most characters of a window title a target description shows.
const MAX_TITLE_CHARS: usize = 80;

/// Starts recordings of monitors and windows.
#[derive(Debug, Clone, Copy, Default)]
pub struct WindowsBackend;

impl Backend for WindowsBackend {
    fn start(&self, args: &StartArgs) -> Result<Recording, Failure> {
        let (target, app_pid) = capture_target(args)?;
        let capture_failed = |error: String| Failure::new(ErrorCode::CaptureFailed, error);
        let clock = RecordingClock::start();
        let timeline = Arc::new(Timeline::new());
        let excluded_apps = Arc::new(args.controls.excluded_apps.clone());
        let options = RecordOptions {
            capture: CaptureOptions {
                fps: args.fps,
                excluded_apps: Arc::clone(&excluded_apps),
                ..CaptureOptions::default()
            },
            ..RecordOptions::default()
        };
        let recorder = Recorder::start(target, options, clock.clone(), Arc::clone(&timeline))
            .map_err(|error| capture_failed(error.to_string()))?;
        let audio = if args.audio_sources.is_empty() {
            None
        } else {
            let options = AudioOptions::new(&args.audio_sources, app_pid);
            let started = AudioCapture::start(options, clock.clone(), Arc::clone(&timeline));
            Some(started.map_err(|error| capture_failed(format!("audio: {error}")))?)
        };
        let info = *recorder.capture_info();
        let decoder_mode = Arc::new(OnceLock::new());
        let factory = decoder_factory(info.read_size, Arc::clone(&decoder_mode));
        let workers = DecodeWorkers::start(WORKERS, factory)
            .map_err(|error| Failure::new(ErrorCode::Internal, error.to_string()))?;
        let pcm = pcm_rings(audio.as_ref());
        let ring = Arc::clone(recorder.ring());
        let (screen, window) = match target {
            CaptureTarget::Monitor(index) => (monitor_area(index).ok(), None),
            CaptureTarget::Window(handle) => (window_area(handle), Some(handle)),
        };
        let place = match (window, screen) {
            (Some(handle), _) => Place::Window(handle),
            (None, Some(area)) => Place::Monitor(RECT {
                left: area.x,
                top: area.y,
                right: area.x.saturating_add_unsigned(area.width),
                bottom: area.y.saturating_add_unsigned(area.height),
            }),
            (None, None) => Place::Monitor(RECT::default()),
        };
        let controls = UserControls::start(
            &args.controls,
            place,
            clock.clone(),
            Arc::clone(&timeline),
            excluded_apps,
        );
        Recording::new(RecordingParts {
            info: RecordingInfo {
                target: describe(target, info.source_size),
                size: info.read_size,
                source_size: info.source_size,
                fps: info.fps,
                method: info.method.as_str(),
                audio_sources: args.audio_sources.clone(),
                screen,
            },
            clock,
            timeline,
            ring,
            pcm,
            workers,
            media: Box::new(WindowsMedia {
                recorder,
                audio,
                decoder_mode,
                window,
                controls,
            }),
        })
    }
}

/// What `args` captures, and the process `app` audio follows when it asks for that source.
fn capture_target(args: &StartArgs) -> Result<(CaptureTarget, Option<u32>), Failure> {
    let target = match args.target {
        TargetSpec::Screen => CaptureTarget::Monitor(0),
        TargetSpec::Monitor(index) => CaptureTarget::Monitor(index),
        TargetSpec::Window(handle) => {
            if let Some(name) = window_image_name(handle)
                .filter(|name| args.controls.excluded_apps.contains_image(name))
            {
                return Err(Failure::new(
                    ErrorCode::BadRequest,
                    format!(
                        "window {handle:#x} belongs to {name}, which `excluded_apps` leaves out                          of recordings; record another window or the screen"
                    ),
                ));
            }
            CaptureTarget::Window(handle)
        }
        TargetSpec::TestPattern => {
            return Err(Failure::new(
                ErrorCode::BadRequest,
                "the test pattern is not a Windows target",
            ));
        }
    };
    let app_pid = match (args.audio_sources.contains(&AudioSource::App), target) {
        (false, _) => None,
        (true, CaptureTarget::Window(handle)) => Some(
            window_process_id(handle)
                .map_err(|error| Failure::new(ErrorCode::CaptureFailed, error.to_string()))?,
        ),
        (true, CaptureTarget::Monitor(_)) => {
            return Err(Failure::new(
                ErrorCode::BadRequest,
                "`app` audio follows a window's process; start with a `window:<handle>` \
                 target, or use `system` audio",
            ));
        }
    };
    Ok((target, app_pid))
}

/// The ring of each source `audio` captures.
fn pcm_rings(audio: Option<&AudioCapture>) -> Vec<(AudioSource, Arc<Mutex<PcmRing>>)> {
    let Some(audio) = audio else {
        return Vec::new();
    };
    audio
        .audio_sources()
        .into_iter()
        .filter_map(|source| Some((source, Arc::clone(audio.ring(source)?))))
        .collect()
}

/// Makes each worker's decoder on the GPU, or in software when the GPU decoder does not start,
/// and notes which the first one got.
fn decoder_factory(size: Size, mode: Arc<OnceLock<DecodeMode>>) -> DecoderFactory {
    Arc::new(move || {
        let decoder = MediaDecoder::new(size, DecodeMode::Hardware)?;
        let _ = mode.set(decoder.mode());
        Ok(Box::new(decoder) as Box<dyn FrameDecoder>)
    })
}

/// The target in words, with the window's title when it has one.
fn describe(target: CaptureTarget, size: Size) -> String {
    let dimensions = format!("{}x{}", size.width, size.height);
    match target {
        CaptureTarget::Monitor(index) => format!("monitor {index} ({dimensions})"),
        CaptureTarget::Window(handle) => {
            let mut title = [0u16; 512];
            // SAFETY: the buffer is a valid local; an invalid window gives a length of 0.
            let length = unsafe { GetWindowTextW(HWND(handle as *mut _), &mut title) };
            let title = String::from_utf16_lossy(&title[..length.max(0) as usize]);
            let title: String = title.chars().take(MAX_TITLE_CHARS).collect();
            if title.is_empty() {
                format!("window {handle:#x} ({dimensions})")
            } else {
                format!("window {handle:#x} \"{title}\" ({dimensions})")
            }
        }
    }
}

struct WindowsMedia {
    recorder: Recorder,
    audio: Option<AudioCapture>,
    decoder_mode: Arc<OnceLock<DecodeMode>>,
    /// The captured window's handle, whose frame is looked up on each report since it moves.
    window: Option<isize>,
    controls: UserControls,
}

impl LiveMedia for WindowsMedia {
    fn encoder_status(&self) -> Option<EncoderStatus> {
        self.recorder.encoder_status()
    }

    fn dropped_frames(&self) -> u64 {
        let dropped = self
            .recorder
            .capture_counters()
            .dropped
            .load(std::sync::atomic::Ordering::Relaxed);
        dropped + self.recorder.ring_refusals()
    }

    fn decoder(&self) -> Option<&'static str> {
        self.decoder_mode.get().map(|mode| mode.as_str())
    }

    fn screen_area(&self) -> Option<ScreenArea> {
        self.window.and_then(window_area)
    }

    fn take_commands(&mut self) -> Option<Receiver<UserCommand>> {
        self.controls.take_commands()
    }

    fn controls_status(&self) -> Map<String, Value> {
        self.controls.status(self.recorder.capture_counters())
    }

    fn capture_finished(&self) -> bool {
        self.recorder.is_finished()
    }

    /// Tells capture and audio to stop before waiting for either, so neither runs on while the
    /// other stops. The indicator hides once both have stopped, since nothing more is taken in,
    /// and the encoder then finishes the frames it holds.
    fn stop(self: Box<Self>) -> Result<(), String> {
        let WindowsMedia {
            recorder,
            audio,
            controls,
            ..
        } = *self;
        recorder.signal_stop();
        if let Some(audio) = &audio {
            audio.signal_stop();
        }
        let draining = recorder.stop_capture().map_err(|error| error.to_string());
        if let Some(audio) = audio {
            audio.stop();
        }
        controls.stop();
        draining.map(Draining::finish)
    }
}
