//! The audio thread: it opens the sources, reads their packets as they come, acts on device and
//! power notices and on the exit of the `app` target, and steps the engine every 50 ms.

use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::sync::mpsc::SyncSender;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{HANDLE, WAIT_OBJECT_0};
use windows::Win32::Media::Audio::{IMMDeviceEnumerator, MMDeviceEnumerator};
use windows::Win32::System::Com::{CLSCTX_ALL, CoCreateInstance};
use windows::Win32::System::Threading::{
    OpenProcess, PROCESS_SYNCHRONIZE, WaitForMultipleObjects, WaitForSingleObject,
};

use super::notify::{MIC_DEVICE_CHANGED, Notices, RESUMED, SYSTEM_DEVICE_CHANGED, Watch};
use super::stream::WasapiOpener;
use super::{AudioError, AudioOptions, Rings};
use crate::audio::{AudioEngine, AudioEvent, AudioSource, LossReason, StartError};
use crate::clock::RecordingClock;
use crate::platform::windows::com::ComApartment;
use crate::platform::windows::timer::StopSignal;

/// Time between engine steps: silence fill, reopening and onsets.
const STEP_INTERVAL: Duration = Duration::from_millis(50);

/// Runs the audio of one recording on the calling thread until `stop` is set. What it opened,
/// or why it could not start, goes to `started` once.
pub(super) fn audio_thread(
    options: &AudioOptions,
    clock: &RecordingClock,
    stop: &StopSignal,
    events: &Mutex<Vec<AudioEvent>>,
    started: &SyncSender<Result<Rings, AudioError>>,
) {
    match open(options, clock) {
        Ok(running) => {
            let rings = running
                .engine
                .audio_sources()
                .into_iter()
                .filter_map(|audio_source| {
                    let ring = running.engine.ring(audio_source)?;
                    Some((audio_source, Arc::clone(ring)))
                })
                .collect();
            let _ = started.send(Ok(rings));
            running.run(clock, stop, events);
        }
        Err(error) => {
            let _ = started.send(Err(error));
        }
    }
}

/// What the audio thread holds while it runs. Fields drop in order: the engine's streams
/// before the notices, and the apartment last.
struct Running {
    engine: AudioEngine<WasapiOpener>,
    /// The `app` target's process, until it exits.
    app_process: Option<OwnedHandle>,
    _watch: Watch,
    notices: Arc<Notices>,
    _apartment: ComApartment,
}

fn open(options: &AudioOptions, clock: &RecordingClock) -> Result<Running, AudioError> {
    let apartment = ComApartment::multithreaded()?;
    // SAFETY: creates the device enumerator from a thread in the multithreaded apartment.
    let enumerator: IMMDeviceEnumerator =
        unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }?;
    let app_pid = options
        .audio_sources
        .contains(&AudioSource::App)
        .then_some(options.app_pid)
        .flatten();
    let app_process = app_pid.map(open_process).transpose()?;
    let notices = Notices::new()?;
    let watch = Watch::register(&enumerator, &notices)?;
    let opener = WasapiOpener::new(enumerator, app_pid, clock.clone());
    let engine = AudioEngine::start(
        opener,
        &options.audio_sources,
        options.ring_seconds,
        clock.now_us(),
    )
    .map_err(|error| match error {
        StartError::Ring(error) => AudioError::Ring(error),
        StartError::Open {
            audio_source,
            error,
        } => AudioError::Open {
            audio_source,
            error: Box::new(error),
        },
    })?;
    Ok(Running {
        engine,
        app_process,
        _watch: watch,
        notices,
        _apartment: apartment,
    })
}

/// A handle that is set when process `pid` exits. A process that has exited already is refused.
fn open_process(pid: u32) -> Result<OwnedHandle, AudioError> {
    let no_process = |reason: String| AudioError::NoProcess { pid, reason };
    // SAFETY: asks only for the right to wait on the process; the handle is owned below.
    let handle = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, false, pid) }
        .map_err(|error| no_process(error.message()))?;
    // SAFETY: the handle was just opened and nothing else owns it.
    let handle = unsafe { OwnedHandle::from_raw_handle(handle.0) };
    if is_set(raw(&handle)) {
        return Err(no_process("it has exited".into()));
    }
    Ok(handle)
}

fn raw(handle: &OwnedHandle) -> HANDLE {
    HANDLE(handle.as_raw_handle())
}

/// Whether a waitable handle is set now.
fn is_set(handle: HANDLE) -> bool {
    // SAFETY: a zero timeout only tests the handle, which the caller keeps open.
    unsafe { WaitForSingleObject(handle, 0) == WAIT_OBJECT_0 }
}

impl Running {
    fn run(mut self, clock: &RecordingClock, stop: &StopSignal, events: &Mutex<Vec<AudioEvent>>) {
        let audio_sources = self.engine.audio_sources();
        let mut pending: Vec<AudioEvent> = Vec::new();
        let mut next_step = Instant::now();
        loop {
            let mut handles = vec![stop.handle(), self.notices.wake()];
            handles.extend(self.app_process.as_ref().map(raw));
            handles.extend(
                audio_sources
                    .iter()
                    .filter_map(|&audio_source| self.engine.stream(audio_source))
                    .map(super::WasapiStream::event),
            );
            let timeout = next_step.saturating_duration_since(Instant::now());
            let timeout_ms = u32::try_from(timeout.as_millis()).unwrap_or(u32::MAX);
            // SAFETY: every handle is owned by `self`, `stop` or a stream, all live for the
            // whole wait.
            let _ = unsafe { WaitForMultipleObjects(&handles, false, timeout_ms) };
            if stop.is_stopped() {
                break;
            }
            let now_us = clock.now_us();
            for &audio_source in &audio_sources {
                self.engine.read(audio_source, now_us, &mut pending);
            }
            self.act_on_notices(now_us, &audio_sources, &mut pending);
            if self
                .app_process
                .as_ref()
                .is_some_and(|process| is_set(raw(process)))
            {
                self.app_process = None;
                self.engine.end(AudioSource::App, now_us, &mut pending);
            }
            if Instant::now() >= next_step {
                self.engine.tick(clock.now_us(), &mut pending);
                next_step = Instant::now() + STEP_INTERVAL;
            }
            if !pending.is_empty()
                && let Ok(mut events) = events.lock()
            {
                events.append(&mut pending);
            }
        }
    }

    fn act_on_notices(
        &mut self,
        now_us: u64,
        audio_sources: &[AudioSource],
        pending: &mut Vec<AudioEvent>,
    ) {
        let notices = self.notices.take();
        if notices & RESUMED != 0 {
            for &audio_source in audio_sources {
                self.engine
                    .lose(audio_source, LossReason::Resumed, now_us, pending);
            }
            return;
        }
        if notices & SYSTEM_DEVICE_CHANGED != 0 {
            self.engine.lose(
                AudioSource::System,
                LossReason::DeviceChanged,
                now_us,
                pending,
            );
        }
        if notices & MIC_DEVICE_CHANGED != 0 {
            self.engine
                .lose(AudioSource::Mic, LossReason::DeviceChanged, now_us, pending);
        }
    }
}
