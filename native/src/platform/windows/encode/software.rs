//! The software encoder: the system's H.264 encoder, a synchronous Media Foundation transform,
//! fed frames read back from the GPU to memory at a lower rate than capture.

use windows::Win32::Graphics::Direct3D11::{
    D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_NV12;
use windows::Win32::Media::MediaFoundation::{
    CLSID_MSH264EncoderMFT, ICodecAPI, IMFMediaBuffer, IMFTransform, MFCreateMemoryBuffer,
    MFCreateSample, MFT_MESSAGE_COMMAND_DRAIN, MFT_MESSAGE_NOTIFY_BEGIN_STREAMING,
    MFT_MESSAGE_NOTIFY_END_OF_STREAM, MFT_MESSAGE_NOTIFY_END_STREAMING,
    MFT_MESSAGE_NOTIFY_START_OF_STREAM,
};
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::core::{Interface, Result};

use super::media::{self, OutputStream, Settings};
use super::output::OutputStage;
use super::{FrameInput, Message, RunError, Worker};
use crate::encoder::FramePacer;
use crate::platform::windows::gpu::Gpu;
use crate::scale::Size;

/// The name status reports give the software encoder.
pub(super) const NAME: &str = "Microsoft H.264 Encoder";

/// A started software encoder and what it reads frames back with.
pub(super) struct SoftwareEncoder {
    /// Codec settings the encoder refused.
    pub(super) refused: Vec<&'static str>,
    transform: IMFTransform,
    codec: Option<ICodecAPI>,
    stream: OutputStream,
    staging: ID3D11Texture2D,
    frame: IMFMediaBuffer,
    size: Size,
    fps: u32,
    frame_hns: i64,
}

/// Starts the software encoder with `settings`, reading frames back on `gpu`.
pub(super) fn open(gpu: &Gpu, settings: &Settings) -> Result<SoftwareEncoder> {
    let size = settings.size;
    let frame_bytes = size.width * size.height * 3 / 2;
    // SAFETY: every call configures the new transform on this thread.
    let transform: IMFTransform =
        unsafe { CoCreateInstance(&CLSID_MSH264EncoderMFT, None, CLSCTX_INPROC_SERVER) }?;
    let started = (|| -> Result<SoftwareEncoder> {
        let codec: Option<ICodecAPI> = transform.cast().ok();
        // SAFETY: as above.
        unsafe {
            if let Some(codec) = &codec {
                media::apply_codec_settings(codec, settings);
            }
            transform.SetOutputType(0, &media::output_type(settings)?, 0)?;
            transform.SetInputType(0, &media::input_type(settings)?, 0)?;
            let refused = codec
                .as_ref()
                .map(|codec| media::apply_codec_settings(codec, settings))
                .unwrap_or_default();
            let stream = media::output_stream(&transform)?;
            transform.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)?;
            transform.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)?;
            Ok(SoftwareEncoder {
                refused,
                transform: transform.clone(),
                codec,
                stream,
                staging: gpu.staging(size, DXGI_FORMAT_NV12)?,
                frame: MFCreateMemoryBuffer(frame_bytes)?,
                size,
                fps: settings.fps,
                frame_hns: 10_000_000 / i64::from(settings.fps.max(1)),
            })
        }
    })();
    if started.is_err() {
        media::shut_down(&transform);
    }
    started
}

/// Encodes frames until stopped or failed.
pub(super) fn run(
    mut encoder: SoftwareEncoder,
    worker: &Worker,
    stage: &mut OutputStage,
) -> std::result::Result<(), RunError> {
    let frame_us = 1_000_000 / u64::from(worker.capture_fps.max(1));
    let mut pacer = FramePacer::new(encoder.fps, frame_us);
    let mut has_header = false;
    let result = loop {
        let Ok(message) = worker.receiver.recv() else {
            break Ok(());
        };
        let frame = match message {
            Message::Frame(frame) => frame,
            Message::Stop => break drain(&mut encoder, stage),
            // Left over from a hardware encoder this recording used before.
            Message::Event(..) | Message::EventsEnded => continue,
        };
        if !pacer.admit(frame.t_us, frame.is_restart) {
            stage.skip(frame);
            continue;
        }
        if let Err(error) = encode(&mut encoder, &worker.gpu, frame, stage, &mut has_header) {
            break Err(error);
        }
    };
    // SAFETY: ends streaming on the live transform before shutting it down.
    unsafe {
        let _ = encoder
            .transform
            .ProcessMessage(MFT_MESSAGE_NOTIFY_END_STREAMING, 0);
    }
    media::shut_down(&encoder.transform);
    result
}

fn encode(
    encoder: &mut SoftwareEncoder,
    gpu: &Gpu,
    frame: FrameInput,
    stage: &mut OutputStage,
    has_header: &mut bool,
) -> std::result::Result<(), RunError> {
    read_back(encoder, gpu, &frame.texture)?;
    let decision = stage.decide(&frame);
    if decision.force_keyframe
        && let Some(codec) = &encoder.codec
    {
        let _ = media::force_keyframe(codec);
    }
    // SAFETY: the sample is new and owned here; the frame's bytes were copied into its buffer.
    unsafe {
        let sample = MFCreateSample()?;
        sample.AddBuffer(&encoder.frame)?;
        sample.SetSampleTime(i64::try_from(frame.t_us).unwrap_or(i64::MAX / 10) * 10)?;
        sample.SetSampleDuration(encoder.frame_hns)?;
        if let Err(error) = encoder.transform.ProcessInput(0, &sample, 0) {
            stage.undo(decision);
            return Err(error.into());
        }
    }
    // The texture was read back, so its slot is free again at once.
    stage.accepted(frame.t_us, frame.taken_hns, decision, None);
    pull_all(encoder, stage, has_header)
}

/// Hands on every sample the encoder has ready.
fn pull_all(
    encoder: &mut SoftwareEncoder,
    stage: &mut OutputStage,
    has_header: &mut bool,
) -> std::result::Result<(), RunError> {
    while let Some(sample) = media::pull_output(&encoder.transform, &mut encoder.stream)? {
        if !*has_header {
            *has_header = true;
            stage.remember_header(&media::sequence_header(&encoder.transform));
        }
        if let Some(t_us) = media::sample_time_us(&sample) {
            stage.emit(t_us, media::sample_bytes(&sample)?)?;
        }
    }
    Ok(())
}

fn drain(
    encoder: &mut SoftwareEncoder,
    stage: &mut OutputStage,
) -> std::result::Result<(), RunError> {
    // SAFETY: asks the live transform to return the frames it holds.
    unsafe {
        encoder
            .transform
            .ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0)?;
        encoder
            .transform
            .ProcessMessage(MFT_MESSAGE_COMMAND_DRAIN, 0)?;
    }
    let mut has_header = true;
    pull_all(encoder, stage, &mut has_header)
}

/// Copies an NV12 texture into the encoder's frame buffer, rows packed without padding.
fn read_back(encoder: &SoftwareEncoder, gpu: &Gpu, texture: &ID3D11Texture2D) -> Result<()> {
    let width = encoder.size.width as usize;
    let height = encoder.size.height as usize;
    let context = gpu.context();
    // SAFETY: the staging texture matches the frame's size and format; it is mapped only while
    // its rows are copied, and the frame buffer is locked only while written, within its length.
    unsafe {
        context.CopyResource(&encoder.staging, texture);
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        context.Map(&encoder.staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
        let mut target: *mut u8 = std::ptr::null_mut();
        let mut capacity = 0u32;
        let locked = encoder.frame.Lock(&mut target, Some(&mut capacity), None);
        let is_locked = locked.is_ok();
        let copied = locked.and_then(|()| {
            let rows = height + height / 2;
            if target.is_null() || (capacity as usize) < rows * width {
                return Err(windows::core::Error::from(
                    windows::Win32::Foundation::E_UNEXPECTED,
                ));
            }
            let source = mapped.pData.cast::<u8>();
            let pitch = mapped.RowPitch as usize;
            for row in 0..rows {
                std::ptr::copy_nonoverlapping(
                    source.add(row * pitch),
                    target.add(row * width),
                    width,
                );
            }
            Ok(())
        });
        if is_locked {
            let _ = encoder.frame.Unlock();
        }
        context.Unmap(&encoder.staging, 0);
        copied?;
        encoder
            .frame
            .SetCurrentLength(u32::try_from(width * (height + height / 2)).unwrap_or(u32::MAX))
    }
}
