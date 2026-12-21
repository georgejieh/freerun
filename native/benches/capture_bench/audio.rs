//! Audio cases: `app`, `system` and `mic` captured at once, against a baseline.
//!
//! Loopback delivers no packets while nothing plays, so both cases keep a render stream of
//! silence open on the default output device: it makes `system` and `app` (this process) deliver
//! packets at the device's rate without a sound. The baseline is that render stream alone, so the
//! difference is the cost of capture.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use freerund::audio::AudioSource;
use freerund::clock::RecordingClock;
use freerund::platform::windows::audio::{AudioCapture, AudioOptions};
use freerund::timeline::Timeline;
use windows::Win32::Media::Audio::{
    AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
    IAudioClient, IAudioRenderClient, IMMDeviceEnumerator, MMDeviceEnumerator, eConsole, eRender,
};
use windows::Win32::System::Com::{
    CLSCTX_ALL, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoTaskMemFree,
};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};
use windows::core::PCWSTR;

use super::{WARMUP, cycle_share, process_cpu, process_cycles};

/// Silence played on the default output device until dropped.
struct Silence {
    is_stopping: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Silence {
    fn play() -> Self {
        let is_stopping = Arc::new(AtomicBool::new(false));
        let thread = std::thread::spawn({
            let is_stopping = Arc::clone(&is_stopping);
            move || render_silence(&is_stopping)
        });
        Self {
            is_stopping,
            thread: Some(thread),
        }
    }
}

impl Drop for Silence {
    fn drop(&mut self) {
        self.is_stopping.store(true, Ordering::Release);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

fn render_silence(is_stopping: &AtomicBool) {
    // SAFETY: bench code on its own thread; every COM object is used on this thread only, and
    // every pointer handed to Windows is a valid local or the format Windows gave.
    unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        let Ok(enumerator) =
            CoCreateInstance::<_, IMMDeviceEnumerator>(&MMDeviceEnumerator, None, CLSCTX_ALL)
        else {
            return;
        };
        let Ok(device) = enumerator.GetDefaultAudioEndpoint(eRender, eConsole) else {
            return;
        };
        let Ok(client) = device.Activate::<IAudioClient>(CLSCTX_ALL, None) else {
            return;
        };
        let Ok(mix) = client.GetMixFormat() else {
            return;
        };
        let initialised = client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            200_000,
            0,
            mix,
            None,
        );
        CoTaskMemFree(Some(mix.cast_const().cast()));
        let Ok(event) = CreateEventW(None, false, false, PCWSTR::null()) else {
            return;
        };
        if initialised.is_err() || client.SetEventHandle(event).is_err() {
            return;
        }
        let (Ok(render), Ok(buffer_frames)) = (
            client.GetService::<IAudioRenderClient>(),
            client.GetBufferSize(),
        ) else {
            return;
        };
        let _ = client.Start();
        while !is_stopping.load(Ordering::Acquire) {
            WaitForSingleObject(event, 100);
            let Ok(padding) = client.GetCurrentPadding() else {
                break;
            };
            let free = buffer_frames - padding;
            if free > 0 && render.GetBuffer(free).is_ok() {
                let _ = render.ReleaseBuffer(free, AUDCLNT_BUFFERFLAGS_SILENT.0 as u32);
            }
        }
        let _ = client.Stop();
    }
}

/// Measures the render stream of silence alone, then with `app` (this process), `system` and
/// `mic` captured, each for `measure` after the warm-up, and prints both shares of one core.
pub(super) fn case(measure: Duration, cycles_per_second: Option<f64>) -> Result<(), ()> {
    let silence = Silence::play();
    std::thread::sleep(WARMUP);
    let (baseline, baseline_cpu) = share(measure, cycles_per_second);
    let options = AudioOptions::new(&AudioSource::ALL, Some(std::process::id()));
    let capture =
        match AudioCapture::start(options, RecordingClock::start(), Arc::new(Timeline::new())) {
            Ok(capture) => capture,
            Err(error) => {
                println!("audio: capture did not start: {error}");
                return Err(());
            }
        };
    std::thread::sleep(WARMUP);
    let (capturing, capturing_cpu) = share(measure, cycles_per_second);
    let held_s: Vec<String> = AudioSource::ALL
        .iter()
        .filter_map(|&audio_source| {
            let ring = capture.ring(audio_source)?.lock().ok()?;
            let (start_us, end_us) = ring.span()?;
            Some(format!(
                "{audio_source} {:.1} s",
                (end_us - start_us) as f64 / 1e6
            ))
        })
        .collect();
    let events = capture.events().len();
    capture.stop();
    drop(silence);
    println!(
        "audio, app + system + mic at once: one core: {capturing} by cycles ({capturing_cpu:.1}% by process times) against {baseline} ({baseline_cpu:.1}%) for the render stream of silence alone; rings hold {}; {events} audio events",
        held_s.join(", ")
    );
    Ok(())
}

/// The share of one core this process used over `measure`: by cycles, and by process times.
fn share(measure: Duration, cycles_per_second: Option<f64>) -> (String, f64) {
    let cpu_before = process_cpu();
    let cycles_before = process_cycles();
    let started = Instant::now();
    std::thread::sleep(measure);
    let cpu = process_cpu().saturating_sub(cpu_before);
    let cycles = process_cycles().saturating_sub(cycles_before);
    let wall = started.elapsed();
    (
        cycle_share(cycles, wall, cycles_per_second),
        cpu.as_secs_f64() / wall.as_secs_f64() * 100.0,
    )
}
