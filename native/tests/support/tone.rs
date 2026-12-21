//! Quiet tone bursts played through this process's own WASAPI render stream on the default
//! output device, with the performance counter time at which each burst starts to play.

use std::time::Duration;

use windows::Win32::Media::Audio::{
    AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK, IAudioClient, IAudioClock,
    IAudioRenderClient, IMMDeviceEnumerator, MMDeviceEnumerator, WAVEFORMATEX,
    WAVEFORMATEXTENSIBLE, eConsole, eRender,
};
use windows::Win32::Media::KernelStreaming::WAVE_FORMAT_EXTENSIBLE;
use windows::Win32::Media::Multimedia::{KSDATAFORMAT_SUBTYPE_IEEE_FLOAT, WAVE_FORMAT_IEEE_FLOAT};
use windows::Win32::System::Com::{
    CLSCTX_ALL, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoTaskMemFree,
};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};
use windows::core::PCWSTR;

use freerund::platform::windows::timer::qpc_now_hns;

/// Peak level of the bursts: -24 dBFS.
pub const BURST_AMPLITUDE: f32 = 0.063;
/// Pitch of the bursts, in Hz.
const BURST_HZ: f32 = 1_000.0;
/// Length of the render buffer, in 100 ns units: 20 ms.
const BUFFER_HNS: i64 = 200_000;

/// When the bursts play, after silence first.
#[derive(Debug, Clone)]
pub struct Bursts {
    /// Silence before the first burst, so the capture side hears a quiet floor first.
    pub lead: Duration,
    /// Start of each burst after the lead.
    pub starts: Vec<Duration>,
    /// Length of each burst.
    pub length: Duration,
    /// Silence after the last burst.
    pub tail: Duration,
}

/// The sample format of the render stream.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Sample {
    F32,
    I16,
}

/// Plays `bursts` and returns, for each, the performance counter time in 100 ns units at which
/// its first frame reaches the device. Blocks until the tail has been written.
pub fn play(bursts: &Bursts) -> Vec<i64> {
    // SAFETY: test code on its own thread; every COM object is used on this thread only, and
    // every pointer handed to Windows is a valid local or a buffer Windows gave.
    unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        let enumerator: IMMDeviceEnumerator =
            CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL).expect("device enumerator");
        let device = enumerator
            .GetDefaultAudioEndpoint(eRender, eConsole)
            .expect("a default output device");
        let client: IAudioClient = device.Activate(CLSCTX_ALL, None).expect("an audio client");
        let mix = client.GetMixFormat().expect("the mix format");
        let header: WAVEFORMATEX = mix.read_unaligned();
        let tag = u32::from(header.wFormatTag);
        let is_float = tag == WAVE_FORMAT_IEEE_FLOAT
            || (tag == WAVE_FORMAT_EXTENSIBLE && {
                let sub_format = mix
                    .cast::<WAVEFORMATEXTENSIBLE>()
                    .read_unaligned()
                    .SubFormat;
                sub_format == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
            });
        let sample = match (is_float, header.wBitsPerSample) {
            (true, 32) => Sample::F32,
            (false, 16) => Sample::I16,
            (_, bits) => panic!("the test renders float or 16-bit audio, not {bits}-bit"),
        };
        let rate = header.nSamplesPerSec;
        let channels = usize::from(header.nChannels);
        client
            .Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                BUFFER_HNS,
                0,
                mix,
                None,
            )
            .expect("the render stream initialises");
        CoTaskMemFree(Some(mix.cast_const().cast()));
        let event = CreateEventW(None, false, false, PCWSTR::null()).expect("an event");
        client.SetEventHandle(event).expect("the event is set");
        let render: IAudioRenderClient = client.GetService().expect("a render client");
        let clock: IAudioClock = client.GetService().expect("the stream clock");
        let frequency = clock.GetFrequency().expect("the clock frequency");
        let buffer_frames = client.GetBufferSize().expect("the buffer size");
        let frame_of = |at: Duration| (at.as_secs_f64() * f64::from(rate)).round() as u64;
        let length_frames = frame_of(bursts.length);
        let start_frames: Vec<u64> = bursts
            .starts
            .iter()
            .map(|&start| frame_of(bursts.lead + start))
            .collect();
        let end_frame =
            start_frames.last().copied().unwrap_or(0) + length_frames + frame_of(bursts.tail);
        let mut plays = vec![None; start_frames.len()];
        let mut written: u64 = 0;
        client.Start().expect("the render stream starts");
        while written < end_frame {
            WaitForSingleObject(event, 200);
            let padding = client.GetCurrentPadding().expect("the padding");
            let free = buffer_frames - padding;
            if free == 0 {
                continue;
            }
            let data = render.GetBuffer(free).expect("a render buffer");
            for index in 0..u64::from(free) {
                let frame = written + index;
                let value = start_frames
                    .iter()
                    .find(|&&start| frame >= start && frame < start + length_frames)
                    .map_or(0.0, |&start| {
                        let phase = (frame - start) as f32 / rate as f32;
                        BURST_AMPLITUDE * (2.0 * std::f32::consts::PI * BURST_HZ * phase).sin()
                    });
                for channel in 0..channels {
                    let slot = index as usize * channels + channel;
                    match sample {
                        Sample::F32 => data.cast::<f32>().add(slot).write_unaligned(value),
                        Sample::I16 => data
                            .cast::<i16>()
                            .add(slot)
                            .write_unaligned((value * 32_767.0) as i16),
                    }
                }
            }
            render
                .ReleaseBuffer(free, 0)
                .expect("the buffer is released");
            let mut position = 0u64;
            let mut position_qpc = 0u64;
            clock
                .GetPosition(&mut position, Some(&mut position_qpc))
                .expect("the stream position");
            let played_frames = position as f64 * f64::from(rate) / frequency as f64;
            for (play, &start) in plays.iter_mut().zip(&start_frames) {
                if play.is_none() && start < written + u64::from(free) {
                    let ahead_s = (start as f64 - played_frames) / f64::from(rate);
                    *play = Some(position_qpc as i64 + (ahead_s * 1e7).round() as i64);
                }
            }
            written += u64::from(free);
        }
        let _ = client.Stop();
        plays
            .into_iter()
            .map(|play| play.expect("every burst was written"))
            .collect()
    }
}

/// The recording time, in microseconds on `clock`, of a performance counter time in 100 ns
/// units, mapped the way audio capture maps packet times.
pub fn recording_us(clock: &freerund::clock::RecordingClock, qpc_hns: i64) -> u64 {
    let now_us = clock.now_us();
    let age_hns = qpc_now_hns() - qpc_hns;
    if age_hns >= 0 {
        now_us.saturating_sub((age_hns / 10) as u64)
    } else {
        now_us + (-age_hns / 10) as u64
    }
}
