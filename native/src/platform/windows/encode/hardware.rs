//! The hardware encoder: an asynchronous Media Foundation transform on the capture device's GPU,
//! fed capture's NV12 textures. It asks for input and reports output through events, which a
//! thread of its own waits for and forwards to the encoder's thread.

use std::collections::VecDeque;
use std::sync::mpsc::{RecvTimeoutError, Sender};
use std::time::{Duration, Instant};

use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::Win32::Media::MediaFoundation::{
    ICodecAPI, IMF2DBuffer, IMFDXGIDeviceManager, IMFMediaEventGenerator, IMFSample, IMFTransform,
    MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS, METransformDrainComplete, METransformHaveOutput,
    METransformNeedInput, MF_E_NOTACCEPTING, MF_E_UNSUPPORTED_D3D_TYPE, MF_LOW_LATENCY,
    MF_TRANSFORM_ASYNC_UNLOCK, MFCreateDXGIDeviceManager, MFCreateDXGISurfaceBuffer,
    MFCreateSample, MFT_MESSAGE_COMMAND_DRAIN, MFT_MESSAGE_COMMAND_FLUSH,
    MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, MFT_MESSAGE_NOTIFY_END_OF_STREAM,
    MFT_MESSAGE_NOTIFY_END_STREAMING, MFT_MESSAGE_NOTIFY_START_OF_STREAM,
    MFT_MESSAGE_SET_D3D_MANAGER,
};
use windows::core::{Interface, Result};

use super::media::{self, EncoderEntry, Settings};
use super::output::OutputStage;
use super::{FrameInput, Message, Worker};
use crate::encoder::FallbackReason;
use crate::platform::windows::com::ComApartment;
use crate::platform::windows::gpu::Gpu;

/// Frames that may wait for the encoder to ask for input; older ones are dropped, so a slow
/// encoder never holds capture's slots for long.
const MAX_WAITING: usize = 3;
/// Longest wait for the encoder to return the frames it holds when stopping.
const DRAIN_WAIT: Duration = Duration::from_secs(1);

/// A started hardware encoder.
pub(super) struct HardwareEncoder {
    pub(super) name: String,
    /// Codec settings the encoder refused.
    pub(super) refused: Vec<&'static str>,
    transform: IMFTransform,
    events: IMFMediaEventGenerator,
    codec: Option<ICodecAPI>,
    /// Keeps the device manager the encoder uses alive.
    _manager: IMFDXGIDeviceManager,
    provides_samples: bool,
    buffer_bytes: u32,
    frame_hns: i64,
}

/// Starts the first hardware encoder of `gpu`'s adapter that accepts `settings`, or says why
/// none did.
pub(super) fn open_first(
    gpu: &Gpu,
    settings: &Settings,
) -> std::result::Result<HardwareEncoder, FallbackReason> {
    let entries = media::hardware_encoders(gpu.adapter_luid().ok());
    let mut refusal = None;
    for entry in entries {
        match open(&entry, gpu, settings) {
            Ok(encoder) => return Ok(encoder),
            Err(error) => refusal = Some(error.code()),
        }
    }
    Err(match refusal {
        None => FallbackReason::NoHardwareEncoder,
        // NVIDIA's encoder refuses the output type with this code when every session it allows
        // is in use.
        Some(code) if code == MF_E_UNSUPPORTED_D3D_TYPE => FallbackReason::SessionLimit,
        Some(code) => FallbackReason::HardwareRefused(code.0),
    })
}

fn open(entry: &EncoderEntry, gpu: &Gpu, settings: &Settings) -> Result<HardwareEncoder> {
    // SAFETY: activating a listed encoder has no precondition.
    let transform: IMFTransform = unsafe { entry.activate.ActivateObject() }?;
    match start(&transform, gpu, settings) {
        Ok(configured) => Ok(HardwareEncoder {
            name: entry.name.clone(),
            refused: configured.refused,
            transform,
            events: configured.events,
            codec: configured.codec,
            _manager: configured.manager,
            provides_samples: configured.provides_samples,
            buffer_bytes: configured.buffer_bytes,
            frame_hns: 10_000_000 / i64::from(settings.fps.max(1)),
        }),
        Err(error) => {
            media::shut_down(&transform);
            // SAFETY: the activation object is live; shutting it down releases the encoder.
            let _ = unsafe { entry.activate.ShutdownObject() };
            Err(error)
        }
    }
}

/// What starting the transform set up.
struct Configured {
    events: IMFMediaEventGenerator,
    codec: Option<ICodecAPI>,
    manager: IMFDXGIDeviceManager,
    provides_samples: bool,
    buffer_bytes: u32,
    refused: Vec<&'static str>,
}

fn start(transform: &IMFTransform, gpu: &Gpu, settings: &Settings) -> Result<Configured> {
    // SAFETY: every call configures the live transform on this thread; the device manager is
    // kept with the encoder for as long as the transform may use it.
    unsafe {
        let attributes = transform.GetAttributes()?;
        attributes.SetUINT32(&MF_TRANSFORM_ASYNC_UNLOCK, 1)?;
        let _ = attributes.SetUINT32(&MF_LOW_LATENCY, 1);
        let mut token = 0u32;
        let mut manager = None;
        MFCreateDXGIDeviceManager(&mut token, &mut manager)?;
        let manager: IMFDXGIDeviceManager = manager
            .ok_or_else(|| windows::core::Error::from(windows::Win32::Foundation::E_POINTER))?;
        manager.ResetDevice(gpu.device(), token)?;
        transform.ProcessMessage(MFT_MESSAGE_SET_D3D_MANAGER, manager.as_raw() as usize)?;
        let codec: Option<ICodecAPI> = transform.cast().ok();
        if let Some(codec) = &codec {
            media::apply_codec_settings(codec, settings);
        }
        transform.SetOutputType(0, &media::output_type(settings)?, 0)?;
        transform.SetInputType(0, &media::input_type(settings)?, 0)?;
        // Some encoders take these only once the types are set, so they are set again; what
        // is refused then stays refused.
        let refused = codec
            .as_ref()
            .map(|codec| media::apply_codec_settings(codec, settings))
            .unwrap_or_default();
        let (provides_samples, buffer_bytes) = media::output_stream(transform)?;
        transform.ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0)?;
        transform.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)?;
        transform.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)?;
        let events: IMFMediaEventGenerator = transform.cast()?;
        Ok(Configured {
            events,
            codec,
            manager,
            provides_samples,
            buffer_bytes,
            refused,
        })
    }
}

/// The event generator, moved to the thread that waits on it.
struct EventSource(IMFMediaEventGenerator);

// SAFETY: an asynchronous transform's event generator must be callable from any thread, which
// is how Media Foundation itself waits on it; the wrapper is used by one thread at a time.
unsafe impl Send for EventSource {}

fn forward_events(source: EventSource, sender: Sender<Message>) {
    let _apartment = ComApartment::multithreaded();
    loop {
        // SAFETY: blocks until the transform posts an event or shuts down.
        let event = unsafe { source.0.GetEvent(MEDIA_EVENT_GENERATOR_GET_EVENT_FLAGS(0)) };
        let Ok(event) = event else {
            let _ = sender.send(Message::EventsEnded);
            return;
        };
        // SAFETY: reads the type and status of a live event.
        let (kind, status) = unsafe { (event.GetType(), event.GetStatus()) };
        let message = Message::Event(kind.unwrap_or(0), status.unwrap_or_default());
        if sender.send(message).is_err() {
            return;
        }
    }
}

/// Encodes frames until stopped or failed.
pub(super) fn run(encoder: HardwareEncoder, worker: &Worker, mut stage: OutputStage) -> Result<()> {
    let source = EventSource(encoder.events.clone());
    let sender = worker.events.clone();
    let events = std::thread::Builder::new()
        .name("freerund-encoder-events".into())
        .spawn(move || forward_events(source, sender))
        .map_err(|_| windows::core::Error::from(windows::Win32::Foundation::E_FAIL));
    let result = match events {
        Ok(events) => {
            let result = feed(&encoder, worker, &mut stage);
            // SAFETY: ends streaming on the live transform; shutting it down ends its events,
            // which ends the event thread.
            unsafe {
                let _ = encoder
                    .transform
                    .ProcessMessage(MFT_MESSAGE_NOTIFY_END_STREAMING, 0);
            }
            media::shut_down(&encoder.transform);
            let _ = events.join();
            result
        }
        Err(error) => Err(error),
    };
    media::shut_down(&encoder.transform);
    result
}

fn feed(encoder: &HardwareEncoder, worker: &Worker, stage: &mut OutputStage) -> Result<()> {
    let mut wanted = 0u32;
    let mut waiting: VecDeque<FrameInput> = VecDeque::new();
    let mut drain_until: Option<Instant> = None;
    let mut has_header = false;
    loop {
        let message = match drain_until {
            Some(deadline) => {
                match worker
                    .receiver
                    .recv_timeout(deadline.saturating_duration_since(Instant::now()))
                {
                    Ok(message) => message,
                    Err(RecvTimeoutError::Timeout | RecvTimeoutError::Disconnected) => {
                        return Ok(());
                    }
                }
            }
            None => match worker.receiver.recv() {
                Ok(message) => message,
                Err(_) => return Ok(()),
            },
        };
        match message {
            Message::Frame(frame) => {
                if drain_until.is_some() {
                    stage.skip(frame);
                    continue;
                }
                waiting.push_back(frame);
                while waiting.len() > MAX_WAITING {
                    if let Some(oldest) = waiting.pop_front() {
                        stage.skip(oldest);
                    }
                }
            }
            Message::Event(kind, status) => {
                status.ok()?;
                let kind = i32::try_from(kind).unwrap_or(-1);
                if kind == METransformNeedInput.0 {
                    wanted += 1;
                } else if kind == METransformHaveOutput.0 {
                    let sample = media::pull_output(
                        &encoder.transform,
                        encoder.provides_samples,
                        encoder.buffer_bytes,
                    )?;
                    if let Some(sample) = sample {
                        if !has_header {
                            has_header = true;
                            stage.remember_header(&media::sequence_header(&encoder.transform));
                        }
                        if let Some(t_us) = media::sample_time_us(&sample) {
                            stage.emit(t_us, media::sample_bytes(&sample)?);
                        }
                    }
                    if drain_until.is_some() && stage.in_flight() == 0 {
                        return Ok(());
                    }
                } else if kind == METransformDrainComplete.0 {
                    return Ok(());
                }
            }
            Message::EventsEnded => return Ok(()),
            Message::Stop => {
                if drain_until.is_some() {
                    continue;
                }
                for frame in waiting.drain(..) {
                    stage.skip(frame);
                }
                if stage.in_flight() == 0 {
                    return Ok(());
                }
                // SAFETY: asks the live transform to return the frames it holds.
                unsafe {
                    let _ = encoder
                        .transform
                        .ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
                    let _ = encoder
                        .transform
                        .ProcessMessage(MFT_MESSAGE_COMMAND_DRAIN, 0);
                }
                drain_until = Some(Instant::now() + DRAIN_WAIT);
            }
        }
        while drain_until.is_none() && wanted > 0 {
            let Some(frame) = waiting.pop_front() else {
                break;
            };
            let decision = stage.decide(&frame);
            if decision.force_keyframe
                && let Some(codec) = &encoder.codec
            {
                let _ = media::force_keyframe(codec);
            }
            let sample = input_sample(&frame.texture, frame.t_us, encoder.frame_hns)?;
            // SAFETY: the sample wraps a live texture whose slot stays held until the encoder
            // returns the frame.
            match unsafe { encoder.transform.ProcessInput(0, &sample, 0) } {
                Ok(()) => {
                    wanted -= 1;
                    stage.accepted(frame.t_us, frame.taken_hns, decision, Some(frame.lease));
                }
                Err(error) if error.code() == MF_E_NOTACCEPTING => {
                    stage.undo(decision);
                    waiting.push_front(frame);
                    wanted = 0;
                }
                Err(error) => return Err(error),
            }
        }
    }
}

/// A sample wrapping `texture`, at capture time `t_us`.
fn input_sample(texture: &ID3D11Texture2D, t_us: u64, frame_hns: i64) -> Result<IMFSample> {
    // SAFETY: the buffer wraps a live texture; the sample is new and owned here.
    unsafe {
        let sample = MFCreateSample()?;
        let buffer = MFCreateDXGISurfaceBuffer(&ID3D11Texture2D::IID, texture, 0, false)?;
        if let Ok(planar) = buffer.cast::<IMF2DBuffer>() {
            buffer.SetCurrentLength(planar.GetContiguousLength()?)?;
        }
        sample.AddBuffer(&buffer)?;
        sample.SetSampleTime(i64::try_from(t_us).unwrap_or(i64::MAX / 10) * 10)?;
        sample.SetSampleDuration(frame_hns)?;
        Ok(sample)
    }
}
