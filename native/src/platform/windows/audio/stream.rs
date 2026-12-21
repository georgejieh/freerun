//! WASAPI capture streams in shared mode, event driven: loopback of the default output device,
//! the default input device, and process loopback, each stamped on the recording clock.

use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};

use windows::Win32::Foundation::HANDLE;
use windows::Win32::Media::Audio::{
    AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY, AUDCLNT_BUFFERFLAGS_SILENT,
    AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR, AUDCLNT_SHAREMODE_SHARED,
    AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM, AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
    AUDCLNT_STREAMFLAGS_LOOPBACK, AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY, IAudioCaptureClient,
    IAudioClient, IMMDeviceEnumerator, WAVE_FORMAT_PCM, WAVEFORMATEX, WAVEFORMATEXTENSIBLE,
    eCapture, eConsole, eRender,
};
use windows::Win32::Media::KernelStreaming::{KSDATAFORMAT_SUBTYPE_PCM, WAVE_FORMAT_EXTENSIBLE};
use windows::Win32::Media::Multimedia::{KSDATAFORMAT_SUBTYPE_IEEE_FLOAT, WAVE_FORMAT_IEEE_FLOAT};
use windows::Win32::System::Com::{CLSCTX_ALL, CoTaskMemFree};
use windows::Win32::System::Threading::CreateEventW;
use windows::core::PCWSTR;

use super::AudioError;
use super::activate::process_loopback_client;
use crate::audio::{
    AudioSource, AudioStream, Packet, RING_RATE, SampleFormat, StreamFault, StreamFormat,
    StreamOpener,
};
use crate::clock::RecordingClock;
use crate::platform::windows::timer::qpc_now_hns;

/// Length of the buffer asked of Windows for each stream, in 100 ns units: 200 ms. Windows may
/// grant a different size. A reader later than the buffer holds loses audio, which shows as a
/// discontinuity.
const BUFFER_HNS: i64 = 2_000_000;

/// The format process loopback is asked for. Windows converts the process's audio to it.
const PROCESS_FORMAT: StreamFormat = StreamFormat {
    rate: RING_RATE,
    channels: 2,
    sample: SampleFormat::F32,
    channel_mask: 0x3,
};

/// One running capture stream. Dropping it stops the stream. Fields drop in order, so the client
/// and its capture service are released before the event handle they signal is closed.
pub struct WasapiStream {
    client: IAudioClient,
    capture: IAudioCaptureClient,
    event: OwnedHandle,
    format: StreamFormat,
    clock: RecordingClock,
}

impl WasapiStream {
    /// The event Windows sets when a packet is ready.
    pub fn event(&self) -> HANDLE {
        HANDLE(self.event.as_raw_handle())
    }

    /// Loopback of the default output device for `System`, or capture of the default input
    /// device for `Mic`, in the device's own mix format.
    fn endpoint(
        enumerator: &IMMDeviceEnumerator,
        audio_source: AudioSource,
        clock: RecordingClock,
    ) -> Result<Self, AudioError> {
        let failed = |step: &'static str, error: windows::core::Error| AudioError::Device {
            audio_source,
            step,
            code: error.code().0 as u32,
            message: error.message(),
        };
        let (flow, flags) = if audio_source == AudioSource::Mic {
            (eCapture, AUDCLNT_STREAMFLAGS_EVENTCALLBACK)
        } else {
            (
                eRender,
                AUDCLNT_STREAMFLAGS_EVENTCALLBACK | AUDCLNT_STREAMFLAGS_LOOPBACK,
            )
        };
        // SAFETY: plain COM calls on a live enumerator from a thread in the multithreaded
        // apartment.
        let client: IAudioClient = unsafe {
            let device = enumerator
                .GetDefaultAudioEndpoint(flow, eConsole)
                .map_err(|error| failed("GetDefaultAudioEndpoint", error))?;
            device
                .Activate(CLSCTX_ALL, None)
                .map_err(|error| failed("IMMDevice::Activate", error))?
        };
        // SAFETY: GetMixFormat returns a format Windows allocated, freed by the guard.
        let mix =
            MixFormat(unsafe { client.GetMixFormat() }.map_err(|e| failed("GetMixFormat", e))?);
        // SAFETY: the pointer is the live, non-null format GetMixFormat returned.
        let format = unsafe { stream_format(mix.0) }?;
        Self::start(client, format, flags, mix.0, clock)
            .map_err(|error| failed("IAudioClient::Initialize", error))
    }

    /// Process loopback of process `pid` and its child processes, converted by Windows to
    /// 48 kHz stereo `f32`.
    fn process(pid: u32, clock: RecordingClock) -> Result<Self, AudioError> {
        let client = process_loopback_client(pid)?;
        let wave = wave_format(&PROCESS_FORMAT);
        let flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK
            | AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
        Self::start(client, PROCESS_FORMAT, flags, &raw const wave.Format, clock).map_err(|error| {
            AudioError::ProcessLoopback {
                pid,
                step: "IAudioClient::Initialize",
                code: error.code().0 as u32,
                message: error.message(),
            }
        })
    }

    /// Initialises `client` with `wave` and starts it.
    fn start(
        client: IAudioClient,
        format: StreamFormat,
        flags: u32,
        wave: *const WAVEFORMATEX,
        clock: RecordingClock,
    ) -> windows::core::Result<Self> {
        // SAFETY: `wave` points at a live format for the whole call; the client is used from
        // this apartment only.
        unsafe { client.Initialize(AUDCLNT_SHAREMODE_SHARED, flags, BUFFER_HNS, 0, wave, None) }?;
        // SAFETY: CreateEventW returns a new auto-reset event handle or an error.
        let event = unsafe { CreateEventW(None, false, false, PCWSTR::null()) }?;
        // SAFETY: the handle was just created and nothing else owns it.
        let event = unsafe { OwnedHandle::from_raw_handle(event.0) };
        // SAFETY: the event handle is live; on failure the client is released before it below.
        let started = unsafe {
            client
                .SetEventHandle(HANDLE(event.as_raw_handle()))
                .and_then(|()| client.GetService::<IAudioCaptureClient>())
                .and_then(|capture| client.Start().map(|()| capture))
        };
        match started {
            Ok(capture) => Ok(Self {
                client,
                capture,
                event,
                format,
                clock,
            }),
            Err(error) => {
                drop(client);
                drop(event);
                Err(error)
            }
        }
    }
}

impl Drop for WasapiStream {
    fn drop(&mut self) {
        // SAFETY: stopping a started client; a failure leaves nothing to clean up.
        let _ = unsafe { self.client.Stop() };
    }
}

impl AudioStream for WasapiStream {
    fn format(&self) -> StreamFormat {
        self.format
    }

    fn read(&mut self, take: &mut dyn FnMut(&Packet<'_>)) -> Result<(), StreamFault> {
        let now_us = self.clock.now_us();
        let now_hns = qpc_now_hns();
        let frame_bytes = self.format.frame_bytes();
        loop {
            // SAFETY: the capture client is live; a failure, such as a removed device, ends
            // the read.
            let size = unsafe { self.capture.GetNextPacketSize() }.map_err(|_| StreamFault)?;
            if size == 0 {
                return Ok(());
            }
            let mut data = std::ptr::null_mut();
            let mut frames = 0u32;
            let mut flags = 0u32;
            let mut qpc_hns = 0u64;
            // SAFETY: every out pointer is a valid local.
            unsafe {
                self.capture
                    .GetBuffer(&mut data, &mut frames, &mut flags, None, Some(&mut qpc_hns))
            }
            .map_err(|_| StreamFault)?;
            let acquired = Acquired {
                capture: Some(&self.capture),
                frames,
            };
            let has_time = flags & AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR.0 as u32 == 0;
            let age_hns = now_hns.saturating_sub(i64::try_from(qpc_hns).unwrap_or(i64::MAX));
            let age_us = u64::try_from(age_hns.max(0) / 10).unwrap_or(u64::MAX);
            let is_silent = flags & AUDCLNT_BUFFERFLAGS_SILENT.0 as u32 != 0 || data.is_null();
            let bytes = (!is_silent).then(|| {
                // SAFETY: GetBuffer gave `frames` whole frames of this stream's format at
                // `data`, valid until ReleaseBuffer below.
                unsafe { std::slice::from_raw_parts(data, frames as usize * frame_bytes) }
            });
            take(&Packet {
                t_us: has_time.then(|| now_us.saturating_sub(age_us)),
                frames,
                data: bytes,
                is_discontinuity: flags & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY.0 as u32 != 0,
            });
            acquired.release()?;
        }
    }
}

/// A packet taken with `GetBuffer`, released with `ReleaseBuffer` once, even when the code
/// between them unwinds.
struct Acquired<'a> {
    capture: Option<&'a IAudioCaptureClient>,
    frames: u32,
}

impl Acquired<'_> {
    fn release(mut self) -> Result<(), StreamFault> {
        let capture = self.capture.take().ok_or(StreamFault)?;
        // SAFETY: releases exactly the frames GetBuffer gave, after the last use of its data.
        unsafe { capture.ReleaseBuffer(self.frames) }.map_err(|_| StreamFault)
    }
}

impl Drop for Acquired<'_> {
    fn drop(&mut self) {
        if let Some(capture) = self.capture.take() {
            // SAFETY: as in `release`; reached only when unwinding, after the data's last use.
            let _ = unsafe { capture.ReleaseBuffer(self.frames) };
        }
    }
}

/// Opens the streams of a recording's audio sources.
pub struct WasapiOpener {
    enumerator: IMMDeviceEnumerator,
    app_pid: Option<u32>,
    clock: RecordingClock,
}

impl WasapiOpener {
    /// An opener on `enumerator` whose `App` streams capture process `app_pid`.
    pub fn new(
        enumerator: IMMDeviceEnumerator,
        app_pid: Option<u32>,
        clock: RecordingClock,
    ) -> Self {
        Self {
            enumerator,
            app_pid,
            clock,
        }
    }
}

impl StreamOpener for WasapiOpener {
    type Stream = WasapiStream;
    type Error = AudioError;

    fn open(&mut self, audio_source: AudioSource) -> Result<WasapiStream, AudioError> {
        match audio_source {
            AudioSource::App => {
                let pid = self.app_pid.ok_or(AudioError::NoAppTarget)?;
                WasapiStream::process(pid, self.clock.clone())
            }
            AudioSource::System | AudioSource::Mic => {
                WasapiStream::endpoint(&self.enumerator, audio_source, self.clock.clone())
            }
        }
    }
}

/// A format `GetMixFormat` returned, freed when dropped.
struct MixFormat(*mut WAVEFORMATEX);

impl Drop for MixFormat {
    fn drop(&mut self) {
        // SAFETY: the pointer came from GetMixFormat, which allocates with CoTaskMemAlloc.
        unsafe { CoTaskMemFree(Some(self.0.cast_const().cast())) };
    }
}

/// The `StreamFormat` of a WASAPI format.
///
/// # Safety
///
/// `wave` points at a live `WAVEFORMATEX`, followed by the rest of a `WAVEFORMATEXTENSIBLE`
/// when its tag says so.
unsafe fn stream_format(wave: *const WAVEFORMATEX) -> Result<StreamFormat, AudioError> {
    // SAFETY: the caller guarantees `wave` is live; the read copies it unaligned.
    let header = unsafe { wave.read_unaligned() };
    let tag = u32::from(header.wFormatTag);
    let bits = header.wBitsPerSample;
    let block_align = header.nBlockAlign;
    let (is_float, channel_mask) = if tag == WAVE_FORMAT_EXTENSIBLE {
        // SAFETY: the tag says the extensible part follows the header.
        let extensible = unsafe { wave.cast::<WAVEFORMATEXTENSIBLE>().read_unaligned() };
        let sub_format = extensible.SubFormat;
        let channel_mask = extensible.dwChannelMask;
        let is_float = if sub_format == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT {
            true
        } else if sub_format == KSDATAFORMAT_SUBTYPE_PCM {
            false
        } else {
            return Err(AudioError::UnsupportedFormat(format!(
                "sub-format {sub_format:?}"
            )));
        };
        (is_float, channel_mask)
    } else if tag == WAVE_FORMAT_IEEE_FLOAT {
        (true, 0)
    } else if tag == WAVE_FORMAT_PCM {
        (false, 0)
    } else {
        return Err(AudioError::UnsupportedFormat(format!(
            "format tag {tag:#x}"
        )));
    };
    let sample = match (is_float, bits) {
        (true, 32) => SampleFormat::F32,
        (false, 16) => SampleFormat::I16,
        (false, 24) => SampleFormat::I24,
        (false, 32) => SampleFormat::I32,
        _ => {
            return Err(AudioError::UnsupportedFormat(format!(
                "{bits}-bit {} samples",
                if is_float { "float" } else { "integer" }
            )));
        }
    };
    let format = StreamFormat {
        rate: header.nSamplesPerSec,
        channels: header.nChannels,
        sample,
        channel_mask,
    };
    if format.rate == 0 || format.channels == 0 || usize::from(block_align) != format.frame_bytes()
    {
        return Err(AudioError::UnsupportedFormat(format!(
            "{} Hz, {} channels, {} bytes a frame",
            format.rate, format.channels, block_align
        )));
    }
    Ok(format)
}

/// The `WAVEFORMATEXTENSIBLE` of a float or integer `format`.
fn wave_format(format: &StreamFormat) -> WAVEFORMATEXTENSIBLE {
    let bits = (format.sample.bytes() * 8) as u16;
    let block_align = format.frame_bytes() as u16;
    WAVEFORMATEXTENSIBLE {
        Format: WAVEFORMATEX {
            wFormatTag: WAVE_FORMAT_EXTENSIBLE as u16,
            nChannels: format.channels,
            nSamplesPerSec: format.rate,
            nAvgBytesPerSec: format.rate * u32::from(block_align),
            nBlockAlign: block_align,
            wBitsPerSample: bits,
            cbSize: (size_of::<WAVEFORMATEXTENSIBLE>() - size_of::<WAVEFORMATEX>()) as u16,
        },
        Samples: windows::Win32::Media::Audio::WAVEFORMATEXTENSIBLE_0 {
            wValidBitsPerSample: bits,
        },
        dwChannelMask: format.channel_mask,
        SubFormat: if format.sample == SampleFormat::F32 {
            KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
        } else {
            KSDATAFORMAT_SUBTYPE_PCM
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_process_format_reads_back_from_its_wave_format() {
        let wave = wave_format(&PROCESS_FORMAT);
        // SAFETY: `wave` is a live extensible format.
        let format = unsafe { stream_format(&raw const wave.Format) }.unwrap();
        assert_eq!(format, PROCESS_FORMAT);
    }

    #[test]
    fn a_24_bit_integer_format_is_read() {
        let mut wave = wave_format(&StreamFormat {
            rate: 44_100,
            channels: 6,
            sample: SampleFormat::I24,
            channel_mask: 0x3f,
        });
        wave.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE as u16;
        // SAFETY: `wave` is a live extensible format.
        let format = unsafe { stream_format(&raw const wave.Format) }.unwrap();
        assert_eq!(format.sample, SampleFormat::I24);
        assert_eq!(format.channels, 6);
        assert_eq!(format.channel_mask, 0x3f);
    }

    #[test]
    fn an_unknown_sub_format_is_refused() {
        let mut wave = wave_format(&PROCESS_FORMAT);
        wave.SubFormat = windows::core::GUID::zeroed();
        // SAFETY: `wave` is a live extensible format.
        let refused = unsafe { stream_format(&raw const wave.Format) };
        assert!(matches!(refused, Err(AudioError::UnsupportedFormat(_))));
    }
}
