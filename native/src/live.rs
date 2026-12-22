//! Live recording in the daemon: the one recording a daemon runs, and the reads and watches of
//! it.
//!
//! A `start` asks the platform's backend for a `Recording`: capture and encoder threads that
//! fill a hot tier, audio threads that fill one ring per source, all on one recording clock and
//! reporting to one timeline. Reads pick units from the hot tier, decode them on the
//! recording's workers and return JPEGs and a WAV clip in one blob.

pub mod args;
pub mod controls;
pub mod pattern;
pub mod read;
pub mod recording;
pub mod workers;

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, PoisonError, Weak};

use self::args::{StartArgs, TargetSpec};
use self::controls::{StopSlot, UserStop};
use self::recording::{Backend, Recording};
use crate::server::response::{ErrorCode, Failure};

/// Reads and watches that may run at once, across every client of the daemon.
pub const MAX_READS: usize = 2;

/// A held read slot, given back when dropped.
#[derive(Debug)]
pub struct ReadSlot(Arc<AtomicUsize>);

impl Drop for ReadSlot {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

/// The daemon's recording, if any, and its read slots.
pub struct Live {
    backend: Box<dyn Backend>,
    recording: Arc<Mutex<Option<Arc<Recording>>>>,
    /// The id of the recording a connection started, with that connection. Locked after
    /// `recording`.
    started_on: Mutex<Option<(String, u64)>>,
    last_user_stop: Arc<Mutex<Option<UserStop>>>,
    /// The recording stopped because the connection that started it ended, until the next
    /// start.
    owner_left: Mutex<Option<String>>,
    /// The newest recording started, so a start waits until its threads have stopped.
    newest: Mutex<Weak<Recording>>,
    reads: Arc<AtomicUsize>,
}

impl std::fmt::Debug for Live {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("Live")
            .field(
                "recording",
                &self.current().map(|recording| recording.id.clone()),
            )
            .field("reads", &self.reads.load(Ordering::Acquire))
            .finish_non_exhaustive()
    }
}

impl Default for Live {
    fn default() -> Self {
        Self::new(platform_backend())
    }
}

impl Live {
    /// Live recording through `backend`.
    pub fn new(backend: Box<dyn Backend>) -> Self {
        Self {
            backend,
            recording: Arc::new(Mutex::new(None)),
            started_on: Mutex::new(None),
            last_user_stop: Arc::new(Mutex::new(None)),
            owner_left: Mutex::new(None),
            newest: Mutex::new(Weak::new()),
            reads: Arc::new(AtomicUsize::new(0)),
        }
    }

    /// The recording in the slot: a running one, or one whose capture ended by itself and
    /// that nobody has stopped yet.
    pub fn current(&self) -> Option<Arc<Recording>> {
        self.recording
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    /// The running recording, or `not_recording`.
    pub fn require(&self) -> Result<Arc<Recording>, Failure> {
        self.current().ok_or_else(|| {
            Failure::new(
                ErrorCode::NotRecording,
                "no recording is running; `start` one",
            )
        })
    }

    /// The recording a user stopped last, with a hotkey or two Esc presses, until the next
    /// start.
    pub fn last_user_stop(&self) -> Option<UserStop> {
        self.last_user_stop
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    /// The id of the recording stopped because the connection that started it ended, until the
    /// next start.
    pub fn owner_left(&self) -> Option<String> {
        self.owner_left
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    /// Starts a recording owned by `args.owner`. While one runs it answers `not_owner` when the
    /// start names an owner other than the running recording's, and `busy` otherwise; it also
    /// answers `busy` while the last recording is still stopping, so the threads, hotkeys and
    /// indicator of two recordings never overlap. The lock is held while it starts, so two
    /// starts never race. When the platform watches the user's
    /// input, a controls thread turns it into marks, events and stops.
    pub fn start(&self, args: &StartArgs) -> Result<Arc<Recording>, Failure> {
        self.start_on(args, None)
    }

    /// `start` from client connection `connection`, when given: the recording then stops when
    /// that connection ends, through `end_connection`.
    pub fn start_on(
        &self,
        args: &StartArgs,
        connection: Option<u64>,
    ) -> Result<Arc<Recording>, Failure> {
        let mut held = self
            .recording
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if let Some(recording) = held.as_ref() {
            if let Some(owner) = &args.owner
                && !recording.is_owned_by(owner)
            {
                return Err(Failure::new(
                    ErrorCode::NotOwner,
                    format!("recording {} was started by another owner", recording.id),
                ));
            }
            let message = if recording.is_running() {
                format!(
                    "recording {} is running; one daemon runs one recording",
                    recording.id
                )
            } else {
                format!(
                    "recording {} has ended and is still held for reads; `stop` it first",
                    recording.id
                )
            };
            return Err(Failure::new(ErrorCode::Busy, message));
        }
        let mut newest = self.newest.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(stopping) = newest.upgrade().filter(|last| !last.has_stopped()) {
            return Err(Failure::new(
                ErrorCode::Busy,
                format!(
                    "recording {} is still stopping; try again in a moment",
                    stopping.id
                ),
            ));
        }
        let started = match args.target {
            TargetSpec::TestPattern => pattern::PatternBackend.start(args)?,
            _ => self.backend.start(args)?,
        };
        let recording = Arc::new(started.owned_by(args.owner.clone()));
        *newest = Arc::downgrade(&recording);
        drop(newest);
        *held = Some(Arc::clone(&recording));
        *self
            .started_on
            .lock()
            .unwrap_or_else(PoisonError::into_inner) =
            connection.map(|connection| (recording.id.clone(), connection));
        *self
            .last_user_stop
            .lock()
            .unwrap_or_else(PoisonError::into_inner) = None;
        *self
            .owner_left
            .lock()
            .unwrap_or_else(PoisonError::into_inner) = None;
        let weak = Arc::downgrade(&recording);
        let spawned = std::thread::Builder::new()
            .name("freerund-capture-end".into())
            .spawn(move || recording::end_with_capture(weak))
            .map(drop)
            .map_err(|error| format!("the capture end thread did not start: {error}"));
        let spawned = spawned.and_then(|()| {
            let Some(commands) = recording.take_commands() else {
                return Ok(());
            };
            let slot = StopSlot {
                recording: Arc::clone(&self.recording),
                last_user_stop: Arc::clone(&self.last_user_stop),
            };
            let weak = Arc::downgrade(&recording);
            std::thread::Builder::new()
                .name("freerund-controls".into())
                .spawn(move || controls::run(commands, weak, slot))
                .map(drop)
                .map_err(|error| format!("the controls thread did not start: {error}"))
        });
        if let Err(error) = spawned {
            *held = None;
            drop(held);
            let _ = recording.stop();
            return Err(Failure::new(ErrorCode::Internal, error));
        }
        Ok(recording)
    }

    /// Stops the running recording, or one whose capture ended, and forgets it. Reads that
    /// hold it finish with what it holds. With an `owner`, only a recording that owner started
    /// is stopped; any other answers `not_owner` and keeps running.
    pub fn stop(&self, owner: Option<&str>) -> Result<Arc<Recording>, Failure> {
        self.stop_named(owner, None)
    }

    /// `stop`, and with a `recording_id`, only that recording: any other answers
    /// `recording_changed` and keeps running, even one of the same owner, so a client that
    /// stops a recording it started never stops a later one.
    pub fn stop_named(
        &self,
        owner: Option<&str>,
        recording_id: Option<&str>,
    ) -> Result<Arc<Recording>, Failure> {
        let mut held = self
            .recording
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let running = held
            .as_ref()
            .ok_or_else(|| Failure::new(ErrorCode::NotRecording, "no recording is running"))?;
        if let Some(recording_id) = recording_id
            && running.id != recording_id
        {
            return Err(Failure::new(
                ErrorCode::RecordingChanged,
                format!(
                    "recording {recording_id} has ended; recording {} runs now",
                    running.id
                ),
            ));
        }
        if let Some(owner) = owner
            && !running.is_owned_by(owner)
        {
            return Err(Failure::new(
                ErrorCode::NotOwner,
                format!("recording {} was started by another owner", running.id),
            ));
        }
        let recording = held
            .take()
            .ok_or_else(|| Failure::new(ErrorCode::NotRecording, "no recording is running"))?;
        drop(held);
        recording
            .stop()
            .map_err(|error| Failure::new(ErrorCode::Internal, error))?;
        Ok(recording)
    }

    /// Stops the running recording when client connection `connection` started it, since the
    /// client that owns it has gone: it released freerund, crashed or closed its pipe. Returns
    /// the recording it stopped, which `status` names as `owner_left` until the next start.
    /// Other clients' recordings and requests go on.
    pub fn end_connection(&self, connection: u64) -> Option<Arc<Recording>> {
        let mut held = self
            .recording
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let started_on = self
            .started_on
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone();
        let running = held.as_ref()?;
        if started_on.as_ref() != Some(&(running.id.clone(), connection)) {
            return None;
        }
        let recording = held.take()?;
        *self
            .owner_left
            .lock()
            .unwrap_or_else(PoisonError::into_inner) = Some(recording.id.clone());
        drop(held);
        // The client that would hear about a failed stop has gone; the recording is forgotten
        // all the same.
        let _ = recording.stop();
        Some(recording)
    }

    /// Takes a read slot, or answers `busy` when `MAX_READS` are taken.
    pub fn read_slot(&self) -> Result<ReadSlot, Failure> {
        let taken = self.reads.fetch_add(1, Ordering::AcqRel);
        let slot = ReadSlot(Arc::clone(&self.reads));
        if taken >= MAX_READS {
            drop(slot);
            return Err(Failure::new(
                ErrorCode::Busy,
                format!("{MAX_READS} reads are running; try again when one ends"),
            ));
        }
        Ok(slot)
    }

    /// Reads and watches running.
    pub fn reads_running(&self) -> usize {
        self.reads.load(Ordering::Acquire)
    }
}

impl Drop for Live {
    fn drop(&mut self) {
        let recording = self
            .recording
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        if let Some(recording) = recording {
            // The daemon is exiting; there is nobody to report a failed stop to.
            let _ = recording.stop();
        }
    }
}

/// The backend of this platform.
#[cfg(windows)]
pub fn platform_backend() -> Box<dyn Backend> {
    Box::new(crate::platform::windows::live::WindowsBackend)
}

/// The backend of this platform, which cannot record.
#[cfg(not(windows))]
pub fn platform_backend() -> Box<dyn Backend> {
    Box::new(Unsupported)
}

/// A backend that cannot record.
#[derive(Debug, Clone, Copy, Default)]
pub struct Unsupported;

impl Backend for Unsupported {
    fn start(&self, _args: &StartArgs) -> Result<Recording, Failure> {
        Err(Failure::new(
            ErrorCode::Unsupported,
            "freerund records on Windows only so far",
        ))
    }
}

#[cfg(test)]
mod tests;
