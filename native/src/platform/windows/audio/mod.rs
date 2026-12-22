//! Audio capture on Windows: the sound of one process tree (`app`), of the default output device
//! (`system`) and of the default input device (`mic`), each into its own PCM ring on the
//! recording clock.
//!
//! One thread reads every source. It waits on the streams' packet events, the stop signal, the
//! notices of `notify` and the `app` target's process, and every 50 ms fills silence and finds
//! onsets through `crate::audio::AudioEngine`. Packets are stamped from the performance counter
//! position WASAPI gives each one, the same clock video frames are stamped from.

mod activate;
mod notify;
mod stream;
mod thread;

use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;

use thiserror::Error;
use windows::Win32::Foundation::HWND;
use windows::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId;

use super::timer::StopSignal;
use crate::audio::{AudioEvent, AudioSource};
use crate::clock::RecordingClock;
use crate::encoder::HOT_SECONDS;
use crate::hot::{PcmError, PcmRing};
use crate::timeline::Timeline;

pub use stream::WasapiStream;

/// What a recording's audio captures.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AudioOptions {
    /// The approved sources. Only these are opened.
    pub audio_sources: Vec<AudioSource>,
    /// The process whose tree `app` captures. Needed when `audio_sources` holds `app`.
    pub app_pid: Option<u32>,
    /// Seconds each source's ring holds.
    pub ring_seconds: u32,
}

impl AudioOptions {
    /// Options for `audio_sources` with `app` capturing process `app_pid`, and rings as long as
    /// the hot tier.
    pub fn new(audio_sources: &[AudioSource], app_pid: Option<u32>) -> Self {
        Self {
            audio_sources: audio_sources.to_vec(),
            app_pid,
            ring_seconds: HOT_SECONDS as u32,
        }
    }
}

/// What audio capture failed at.
#[derive(Debug, Error)]
pub enum AudioError {
    /// A Windows call failed.
    #[error("windows: {0}")]
    Windows(#[from] windows::core::Error),
    /// A thread or event could not be made.
    #[error("system: {0}")]
    Io(#[from] std::io::Error),
    /// No audio source was asked for.
    #[error("no audio source was asked for")]
    NoSources,
    /// `app` was asked for without a target process.
    #[error("`app` audio needs a target process")]
    NoAppTarget,
    /// The target process could not be opened, or has exited.
    #[error("process {pid} cannot be watched: {reason}")]
    NoProcess {
        /// The target process.
        pid: u32,
        /// Why.
        reason: String,
    },
    /// A window has no process this capture can find.
    #[error("no process owns window {0:#x}")]
    NoWindowProcess(isize),
    /// Process loopback of the target failed. `app` never falls back to `system`.
    #[error(
        "process loopback of process {pid} failed at {step} with HRESULT {code:#010x}: {message}"
    )]
    ProcessLoopback {
        /// The target process.
        pid: u32,
        /// The call that failed.
        step: &'static str,
        /// The HRESULT, as Windows writes it.
        code: u32,
        /// Windows' text for the HRESULT.
        message: String,
    },
    /// Windows did not finish activating process loopback in time.
    #[error("process loopback of process {pid} did not finish activating")]
    ActivationTimeout {
        /// The target process.
        pid: u32,
    },
    /// A device stream failed to open.
    #[error("{audio_source} audio failed at {step} with HRESULT {code:#010x}: {message}")]
    Device {
        /// The source.
        audio_source: AudioSource,
        /// The call that failed.
        step: &'static str,
        /// The HRESULT, as Windows writes it.
        code: u32,
        /// Windows' text for the HRESULT.
        message: String,
    },
    /// The device's format is not one capture reads.
    #[error("unsupported audio format: {0}")]
    UnsupportedFormat(String),
    /// A source could not start.
    #[error("{audio_source} audio could not start: {error}")]
    Open {
        /// The source.
        audio_source: AudioSource,
        /// Why.
        error: Box<AudioError>,
    },
    /// A ring could not be made.
    #[error("audio ring: {0}")]
    Ring(#[from] PcmError),
    /// The audio thread ended without a result.
    #[error("the audio thread stopped unexpectedly")]
    ThreadLost,
}

/// The rings of the sources a capture opened, in the order it opened them.
type Rings = Vec<(AudioSource, Arc<Mutex<PcmRing>>)>;

/// Running audio capture. Dropping it stops the audio thread.
pub struct AudioCapture {
    rings: Rings,
    timeline: Arc<Timeline>,
    stop: Arc<StopSignal>,
    thread: Option<JoinHandle<()>>,
}

impl AudioCapture {
    /// Opens every source of `options` and starts reading them on a new thread, stamping audio
    /// with `clock` and reporting events and progress to `timeline`. Returns once all are open;
    /// a source that does not open fails the start, and no other source is opened in its place.
    pub fn start(
        options: AudioOptions,
        clock: RecordingClock,
        timeline: Arc<Timeline>,
    ) -> Result<Self, AudioError> {
        if options.audio_sources.is_empty() {
            return Err(AudioError::NoSources);
        }
        if options.audio_sources.contains(&AudioSource::App) && options.app_pid.is_none() {
            return Err(AudioError::NoAppTarget);
        }
        let stop = Arc::new(StopSignal::new()?);
        let (started_sender, started) = mpsc::sync_channel(1);
        let thread = std::thread::Builder::new()
            .name("freerund-audio".into())
            .spawn({
                let stop = Arc::clone(&stop);
                let timeline = Arc::clone(&timeline);
                move || thread::audio_thread(&options, &clock, &stop, &timeline, &started_sender)
            })?;
        match started.recv() {
            Ok(Ok(rings)) => Ok(Self {
                rings,
                timeline,
                stop,
                thread: Some(thread),
            }),
            Ok(Err(error)) => {
                let _ = thread.join();
                Err(error)
            }
            Err(_) => {
                let _ = thread.join();
                Err(AudioError::ThreadLost)
            }
        }
    }

    /// The sources being captured, in the order they were opened.
    pub fn audio_sources(&self) -> Vec<AudioSource> {
        self.rings
            .iter()
            .map(|(audio_source, _)| *audio_source)
            .collect()
    }

    /// The ring of `audio_source`, if it is captured.
    pub fn ring(&self, audio_source: AudioSource) -> Option<&Arc<Mutex<PcmRing>>> {
        self.rings
            .iter()
            .find(|(held, _)| *held == audio_source)
            .map(|(_, ring)| ring)
    }

    /// The audio events so far, as the timeline keeps them.
    pub fn events(&self) -> Vec<AudioEvent> {
        self.timeline.lock().audio_events().copied().collect()
    }

    /// Whether the audio thread has ended by itself.
    pub fn is_finished(&self) -> bool {
        self.thread.as_ref().is_none_or(JoinHandle::is_finished)
    }

    /// Asks the audio thread to stop reading, without waiting for it.
    pub fn signal_stop(&self) {
        self.stop.stop();
    }

    /// Stops the audio thread and waits for it.
    pub fn stop(mut self) {
        self.stop.stop();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

impl Drop for AudioCapture {
    fn drop(&mut self) {
        self.stop.stop();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

/// The process that owns `window`, by the window handle's value: the target `app` audio takes
/// when a recording captures a window.
pub fn window_process_id(window: isize) -> Result<u32, AudioError> {
    let mut pid = 0u32;
    // SAFETY: the out pointer is a valid local; an invalid window gives a thread id of 0.
    let thread_id = unsafe { GetWindowThreadProcessId(HWND(window as *mut _), Some(&raw mut pid)) };
    if thread_id == 0 || pid == 0 {
        return Err(AudioError::NoWindowProcess(window));
    }
    Ok(pid)
}
