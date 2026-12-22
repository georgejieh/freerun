//! H.264 encoding of captured frames on Windows, with Media Foundation.
//!
//! A hardware encoder of the capture device's GPU is used when one is listed and starts; it is
//! fed the NV12 textures capture made, with no copy. Otherwise the system's software encoder is
//! used at `SOFTWARE_FPS`, fed frames read back to memory. A hardware encoder that returns
//! frames out of capture order is replaced by the software encoder for the rest of the
//! recording. The encoder runs on a thread of its own, which owns every Media Foundation
//! object, and hands access units to an output callback.

mod hardware;
mod media;
mod output;
mod software;

use std::cell::Cell;
use std::sync::atomic::AtomicU64;
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::JoinHandle;

use thiserror::Error;
use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::core::HRESULT;

use super::capture::{ScaledFrame, SlotLease};
use super::com::ComApartment;
use super::gpu::Gpu;
use crate::encoder::{
    EncoderKind, EncoderStatus, FallbackReason, SOFTWARE_FPS, backstop_frames, bitrate,
};
use crate::scale::Size;
use media::Settings;
pub(in crate::platform::windows) use media::{MediaFoundation, shut_down};
use output::{OutOfOrder, OutputStage};

/// One encoded picture.
#[derive(Debug, Clone)]
pub struct EncodedUnit {
    /// Capture time on the recording clock.
    pub t_us: u64,
    /// Whether it is an IDR picture, made to decode on its own.
    pub is_keyframe: bool,
    /// Its change score, with those of frames before it that were not encoded.
    pub change_score: f32,
    /// The access unit in Annex B form.
    pub data: Vec<u8>,
    /// The performance counter, in 100 ns units, when capture took the frame.
    pub taken_hns: i64,
}

/// Where access units go, called on the encoder's thread.
pub type UnitOutput = Box<dyn FnMut(EncodedUnit) + Send>;

/// How a recording encodes.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct EncodeOptions {
    /// Use the software encoder even when a hardware one would start.
    pub force_software: bool,
}

/// Counts since the encoder started.
#[derive(Debug, Default)]
pub struct EncoderCounters {
    /// Access units handed to the output.
    pub encoded: AtomicU64,
    /// Of those, keyframes.
    pub keyframes: AtomicU64,
    /// Of those, units with a B slice. A low-latency encoder may make B slices that keep
    /// capture order; a unit out of capture order is never handed on.
    pub b_units: AtomicU64,
    /// Frames not encoded: over the software rate, or waiting while the encoder was behind.
    pub skipped: AtomicU64,
}

/// What made encoding fail.
#[derive(Debug, Error)]
pub enum EncoderError {
    /// A Windows call failed.
    #[error("windows: {0}")]
    Windows(#[from] windows::core::Error),
    /// The thread could not be made.
    #[error("system: {0}")]
    Io(#[from] std::io::Error),
    /// The encoder's thread ended without a result.
    #[error("the encoder thread stopped unexpectedly")]
    ThreadLost,
}

/// Why an encoder stopped before it was asked to.
#[derive(Debug, Error)]
pub(super) enum RunError {
    /// A Windows call failed.
    #[error(transparent)]
    Windows(#[from] windows::core::Error),
    /// The encoder returned frames out of capture order.
    #[error("the encoder returned frames out of capture order")]
    Reordered,
    /// The hardware encoder's events ended while it was still encoding.
    #[error("the hardware encoder stopped sending events")]
    EventsEnded,
}

/// What the encoder's thread does once the hardware encoder has stopped.
#[derive(Debug, PartialEq, Eq)]
enum AfterHardware {
    /// Encoding is over.
    Done,
    /// The software encoder takes over the recording.
    Fallback,
    /// Encoding failed for this reason, and the recording ends.
    Fail(String),
}

impl AfterHardware {
    /// What follows a hardware encoder that stopped with `result`, `is_stopping` telling
    /// whether it had been asked to stop. A replacement encoder is never started while
    /// stopping: its loop would wait for a stop message that was already taken.
    fn of(result: Result<(), RunError>, is_stopping: bool) -> Self {
        match result {
            Ok(()) => Self::Done,
            Err(RunError::Reordered) if is_stopping => Self::Done,
            Err(RunError::Reordered) => Self::Fallback,
            Err(error) => Self::Fail(error.to_string()),
        }
    }
}

impl From<OutOfOrder> for RunError {
    fn from(_: OutOfOrder) -> Self {
        Self::Reordered
    }
}

/// A frame on its way to the encoder's thread.
pub(super) struct FrameInput {
    texture: ID3D11Texture2D,
    lease: SlotLease,
    t_us: u64,
    taken_hns: i64,
    change_score: f32,
    is_restart: bool,
}

enum Message {
    Frame(FrameInput),
    /// A hardware encoder's event: its type and status.
    Event(u32, HRESULT),
    /// The hardware encoder's events have ended.
    EventsEnded,
    Stop,
}

/// A running encoder. Dropping it stops the encoder's thread.
pub struct Encoder {
    sender: Sender<Message>,
    status: Arc<Mutex<EncoderStatus>>,
    counters: Arc<EncoderCounters>,
    failure: Arc<Mutex<Option<String>>>,
    thread: Option<JoinHandle<()>>,
}

impl Encoder {
    /// Starts an encoder for frames of `size` captured at `capture_fps` on `gpu`, handing access
    /// units to `output`. Returns once the encoder runs or has failed to start.
    pub fn start(
        gpu: &Gpu,
        size: Size,
        capture_fps: u32,
        options: EncodeOptions,
        output: UnitOutput,
    ) -> Result<Self, EncoderError> {
        let (sender, receiver) = mpsc::channel();
        let (started_sender, started) = mpsc::sync_channel(1);
        let counters = Arc::new(EncoderCounters::default());
        let failure = Arc::new(Mutex::new(None));
        let thread = std::thread::Builder::new()
            .name("freerund-encoder".into())
            .spawn({
                let gpu = gpu.clone();
                let events = sender.clone();
                let counters = Arc::clone(&counters);
                let failure = Arc::clone(&failure);
                move || {
                    let worker = Worker {
                        gpu,
                        size,
                        capture_fps,
                        receiver,
                        events,
                        counters,
                        failure,
                        is_stopping: Cell::new(false),
                    };
                    worker.run(options, output, &started_sender);
                }
            })?;
        match started.recv() {
            Ok(Ok(status)) => Ok(Self {
                sender,
                status,
                counters,
                failure,
                thread: Some(thread),
            }),
            Ok(Err(error)) => {
                let _ = thread.join();
                Err(error)
            }
            Err(_) => {
                let _ = thread.join();
                Err(EncoderError::ThreadLost)
            }
        }
    }

    /// The encoder in use. It changes once, to software, when a hardware encoder returns frames
    /// out of capture order.
    pub fn status(&self) -> EncoderStatus {
        self.status
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    /// A handle to the encoder status that outlives the encoder.
    pub fn status_handle(&self) -> Arc<Mutex<EncoderStatus>> {
        Arc::clone(&self.status)
    }

    /// Counts so far.
    pub fn counters(&self) -> &EncoderCounters {
        &self.counters
    }

    /// A handle to the counts that outlives the encoder.
    pub fn counters_handle(&self) -> Arc<EncoderCounters> {
        Arc::clone(&self.counters)
    }

    /// Why the encoder stopped working, once it has.
    pub fn failure(&self) -> Option<String> {
        self.failure.lock().ok().and_then(|failure| failure.clone())
    }

    /// Sends a captured frame to the encoder. The frame's slot stays held until the encoder is
    /// done with it.
    pub fn encode(&self, frame: ScaledFrame<'_>) {
        let input = FrameInput {
            texture: frame.texture.clone(),
            lease: frame.lease,
            t_us: frame.t_us,
            taken_hns: frame.taken_hns,
            change_score: frame.change_score,
            is_restart: frame.is_restart,
        };
        self.deliver(Message::Frame(input));
    }

    /// Sends `message` to the encoder's thread. A thread that is gone takes no more frames, so
    /// the encoder counts as failed, and the recording ends.
    fn deliver(&self, message: Message) {
        if self.sender.send(message).is_err()
            && let Ok(mut failure) = self.failure.lock()
        {
            failure.get_or_insert_with(|| "the encoder thread stopped unexpectedly".into());
        }
    }

    /// Stops the encoder after the frames it holds are encoded, or a short wait.
    pub fn stop(mut self) {
        self.finish();
    }

    fn finish(&mut self) {
        let _ = self.sender.send(Message::Stop);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

impl Drop for Encoder {
    fn drop(&mut self) {
        self.finish();
    }
}

/// What the encoder's thread works with.
struct Worker {
    gpu: Gpu,
    size: Size,
    capture_fps: u32,
    receiver: mpsc::Receiver<Message>,
    /// Where a hardware encoder's event thread sends events.
    events: Sender<Message>,
    counters: Arc<EncoderCounters>,
    failure: Arc<Mutex<Option<String>>>,
    /// Whether the encoder's thread has taken the stop message.
    is_stopping: Cell<bool>,
}

type Started = mpsc::SyncSender<Result<Arc<Mutex<EncoderStatus>>, EncoderError>>;

impl Worker {
    fn run(self, options: EncodeOptions, output: UnitOutput, started: &Started) {
        let runtime = ComApartment::multithreaded()
            .and_then(|apartment| Ok((apartment, MediaFoundation::start()?)));
        let _runtime = match runtime {
            Ok(runtime) => runtime,
            Err(error) => {
                let _ = started.send(Err(error.into()));
                return;
            }
        };
        let fallback = if options.force_software {
            FallbackReason::Forced
        } else {
            let settings = self.settings(self.capture_fps);
            match hardware::open_first(&self.gpu, &settings) {
                Ok(encoder) => {
                    let status = Arc::new(Mutex::new(EncoderStatus {
                        kind: EncoderKind::Hardware,
                        name: encoder.name.clone(),
                        fps: settings.fps,
                        bitrate: settings.bitrate,
                        fallback: None,
                        refused_settings: names(&encoder.refused),
                    }));
                    let _ = started.send(Ok(Arc::clone(&status)));
                    let mut stage = OutputStage::new(settings.fps, output, self.counters.clone());
                    let result = hardware::run(encoder, &self, &mut stage);
                    match AfterHardware::of(result, self.is_stopping.get()) {
                        AfterHardware::Done => {}
                        AfterHardware::Fallback => self.run_software(
                            FallbackReason::ReorderedOutput,
                            stage.into_output(),
                            |opened| match opened {
                                Ok(software) => {
                                    *status.lock().unwrap_or_else(PoisonError::into_inner) =
                                        software;
                                }
                                Err(error) => self.fail(error.to_string()),
                            },
                        ),
                        AfterHardware::Fail(reason) => self.fail(reason),
                    }
                    return;
                }
                Err(reason) => reason,
            }
        };
        self.run_software(fallback, output, |opened| {
            let _ = started.send(opened.map(|status| Arc::new(Mutex::new(status))));
        });
    }

    /// Starts the software encoder, used for `fallback`, hands its status or why it did not
    /// start to `publish`, and encodes with it until stopped or failed.
    fn run_software(
        &self,
        fallback: FallbackReason,
        output: UnitOutput,
        publish: impl FnOnce(Result<EncoderStatus, EncoderError>),
    ) {
        let settings = self.settings(SOFTWARE_FPS.min(self.capture_fps));
        match software::open(&self.gpu, &settings) {
            Ok(encoder) => {
                publish(Ok(EncoderStatus {
                    kind: EncoderKind::Software,
                    name: software::NAME.into(),
                    fps: settings.fps,
                    bitrate: settings.bitrate,
                    fallback: Some(fallback),
                    refused_settings: names(&encoder.refused),
                }));
                let mut stage = OutputStage::new(settings.fps, output, self.counters.clone());
                let result = software::run(encoder, self, &mut stage);
                self.fail_on(result);
            }
            Err(error) => publish(Err(error.into())),
        }
    }

    fn settings(&self, fps: u32) -> Settings {
        Settings {
            size: self.size,
            fps,
            bitrate: bitrate(self.size.width, self.size.height, fps),
            backstop_frames: backstop_frames(fps),
        }
    }

    /// Records a failure that ended encoding, so the recording can end with it.
    fn fail_on(&self, result: Result<(), RunError>) {
        if let Err(error) = result {
            self.fail(error.to_string());
        }
    }

    fn fail(&self, reason: String) {
        if let Ok(mut failure) = self.failure.lock() {
            *failure = Some(reason);
        }
    }
}

fn names(refused: &[&'static str]) -> Vec<String> {
    refused.iter().map(|name| (*name).to_string()).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reordered_output_falls_back_to_software_unless_the_encoder_is_stopping() {
        assert_eq!(
            AfterHardware::of(Err(RunError::Reordered), false),
            AfterHardware::Fallback
        );
        assert_eq!(
            AfterHardware::of(Err(RunError::Reordered), true),
            AfterHardware::Done
        );
        assert_eq!(AfterHardware::of(Ok(()), false), AfterHardware::Done);
        assert_eq!(AfterHardware::of(Ok(()), true), AfterHardware::Done);
    }

    #[test]
    fn events_that_end_while_encoding_fail_the_recording() {
        assert_eq!(
            AfterHardware::of(Err(RunError::EventsEnded), false),
            AfterHardware::Fail("the hardware encoder stopped sending events".into())
        );
    }

    #[test]
    fn a_frame_for_an_encoder_whose_thread_is_gone_fails_the_encoder() {
        let (sender, receiver) = mpsc::channel();
        drop(receiver);
        let encoder = Encoder {
            sender,
            status: Arc::new(Mutex::new(EncoderStatus {
                kind: EncoderKind::Software,
                name: software::NAME.into(),
                fps: SOFTWARE_FPS,
                bitrate: 0,
                fallback: None,
                refused_settings: Vec::new(),
            })),
            counters: Arc::new(EncoderCounters::default()),
            failure: Arc::new(Mutex::new(None)),
            thread: None,
        };
        assert_eq!(encoder.failure(), None);
        encoder.deliver(Message::EventsEnded);
        assert_eq!(
            encoder.failure().as_deref(),
            Some("the encoder thread stopped unexpectedly")
        );
    }
}
