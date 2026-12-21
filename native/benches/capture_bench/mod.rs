//! The Windows cases of the capture bench: capture alone into a counting sink, and recording,
//! where capture feeds the encoder and the encoder the hot tier. With the argument `audio`, it
//! measures audio capture instead, and with `controls`, recording with the indicator shown and
//! with excluded apps.

mod audio;
mod controls;
mod ffplay;
mod record;

use std::process::ExitCode;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use freerund::capture::{CaptureEvent, SourceMethod};
use freerund::change::{THUMB_HEIGHT, THUMB_PIXELS, THUMB_WIDTH, change_score, luma_from_bgra};
use freerund::clock::RecordingClock;
use freerund::platform::windows::capture::{
    Capture, CaptureOptions, CaptureTarget, FrameSink, ScaledFrame,
};
use freerund::platform::windows::gpu::Gpu;
use freerund::platform::windows::timer::qpc_now_hns;
use windows::Win32::Foundation::FILETIME;
use windows::Win32::System::Threading::{GetCurrentProcess, GetProcessTimes};
use windows::Win32::System::WindowsProgramming::QueryProcessCycleTime;

/// Time capture runs before measuring starts.
pub(super) const WARMUP: Duration = Duration::from_secs(2);
const DEFAULT_SECONDS: u64 = 10;
const SCORE_RUNS: usize = 20_000;

/// What the bench sink saw.
#[derive(Debug, Default)]
struct Seen {
    latencies_us: Vec<u64>,
    repeats: u64,
    is_measuring: bool,
}

struct BenchSink(Arc<Mutex<Seen>>);

impl FrameSink for BenchSink {
    fn frame(&mut self, _gpu: &Gpu, frame: ScaledFrame<'_>) {
        let latency_us = u64::try_from((qpc_now_hns() - frame.taken_hns).max(0) / 10).unwrap_or(0);
        if let Ok(mut seen) = self.0.lock()
            && seen.is_measuring
        {
            if frame.is_repeat {
                seen.repeats += 1;
            } else {
                seen.latencies_us.push(latency_us);
            }
        }
    }

    fn event(&mut self, _event: CaptureEvent) {}
}

pub fn main() -> ExitCode {
    let seconds = std::env::args()
        .skip(1)
        .find_map(|arg| arg.parse::<u64>().ok())
        .unwrap_or(DEFAULT_SECONDS);
    let measure = Duration::from_secs(seconds);
    let cycles_per_second = cycle_rate();
    match cycles_per_second {
        Some(rate) => println!("processor cycle counter: {:.3} GHz", rate / 1e9),
        None => println!("processor cycle counter: not measured on this processor"),
    }
    if std::env::args().any(|arg| arg == "audio") {
        return match audio::case(measure, cycles_per_second) {
            Ok(()) => ExitCode::SUCCESS,
            Err(()) => ExitCode::FAILURE,
        };
    }
    if std::env::args().any(|arg| arg == "controls") {
        return match controls::cases(measure, cycles_per_second) {
            Ok(()) => ExitCode::SUCCESS,
            Err(()) => ExitCode::FAILURE,
        };
    }
    score_cost();
    let mut failed = false;
    let monitor = CaptureTarget::Monitor(0);
    let dxgi = Some(SourceMethod::Dxgi);
    let still = "monitor, duplication, still desktop";
    failed |= case(still, monitor, dxgi, measure, cycles_per_second).is_err();
    failed |= record::case(still, monitor, dxgi, false, measure, cycles_per_second).is_err();
    match ffplay::Player::full_screen() {
        Ok(player) => {
            let video = "monitor, duplication, full-motion video";
            failed |= case(video, monitor, dxgi, measure, cycles_per_second).is_err();
            for force_software in [false, true] {
                failed |= record::case(
                    video,
                    monitor,
                    dxgi,
                    force_software,
                    measure,
                    cycles_per_second,
                )
                .is_err();
            }
            failed |= case(
                "monitor, graphics capture, full-motion video",
                CaptureTarget::Monitor(0),
                Some(SourceMethod::Wgc),
                measure,
                cycles_per_second,
            )
            .is_err();
            drop(player);
        }
        Err(error) => println!("full-motion monitor cases left out: {error}"),
    }
    match ffplay::Player::windowed() {
        Ok(player) => {
            let window = "1280x720 window, graphics capture, full-motion video";
            let target = CaptureTarget::Window(player.window());
            failed |= case(window, target, None, measure, cycles_per_second).is_err();
            failed |=
                record::case(window, target, None, false, measure, cycles_per_second).is_err();
            drop(player);
        }
        Err(error) => println!("full-motion window case left out: {error}"),
    }
    if failed {
        ExitCode::FAILURE
    } else {
        ExitCode::SUCCESS
    }
}

/// Times the CPU part of the change score: luma of a 64x36 BGRA thumbnail, then the score.
fn score_cost() {
    let row_pitch = THUMB_WIDTH * 4;
    let bgra: Vec<u8> = (0..row_pitch * THUMB_HEIGHT)
        .map(|index| (index * 7 % 251) as u8)
        .collect();
    let previous = [128u8; THUMB_PIXELS];
    let mut luma = [0u8; THUMB_PIXELS];
    let mut times = Vec::with_capacity(SCORE_RUNS);
    let mut total = 0.0;
    for _ in 0..SCORE_RUNS {
        let started = Instant::now();
        if luma_from_bgra(std::hint::black_box(&bgra), row_pitch, &mut luma).is_err() {
            println!("change score: the thumbnail did not convert");
            return;
        }
        total += change_score(&previous, std::hint::black_box(&luma));
        times.push(started.elapsed());
    }
    times.sort_unstable();
    println!(
        "change score, CPU part (luma and score of one thumbnail): median {:.2} us, p95 {:.2} us over {SCORE_RUNS} runs (sum {total:.1})",
        micros(times[times.len() / 2]),
        micros(times[times.len() * 95 / 100]),
    );
}

fn micros(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1e6
}

fn case(
    name: &str,
    target: CaptureTarget,
    method: Option<SourceMethod>,
    measure: Duration,
    cycles_per_second: Option<f64>,
) -> Result<(), ()> {
    let seen = Arc::new(Mutex::new(Seen::default()));
    let sink = BenchSink(Arc::clone(&seen));
    let options = CaptureOptions {
        method,
        ..CaptureOptions::default()
    };
    let capture = match Capture::start(target, options, RecordingClock::start(), move |_, _| {
        Ok(sink)
    }) {
        Ok(capture) => capture,
        Err(error) => {
            println!("{name}: capture did not start: {error}");
            return Err(());
        }
    };
    std::thread::sleep(WARMUP);
    if let Ok(mut seen) = seen.lock() {
        seen.is_measuring = true;
    }
    let cpu_before = process_cpu();
    let cycles_before = process_cycles();
    let started = Instant::now();
    std::thread::sleep(measure);
    let cpu = process_cpu().saturating_sub(cpu_before);
    let cycles = process_cycles().saturating_sub(cycles_before);
    let wall = started.elapsed();
    let cycle_share = cycle_share(cycles, wall, cycles_per_second);
    let info = *capture.info();
    let _ = capture.stop();
    let Ok(mut seen) = seen.lock() else {
        return Err(());
    };
    let new_frames = seen.latencies_us.len();
    seen.latencies_us.sort_unstable();
    let percentile = |share: usize| {
        seen.latencies_us
            .get(new_frames * share / 100)
            .copied()
            .unwrap_or(0)
    };
    println!(
        "{name}: {}x{} to {}x{} by {}; one core: {cycle_share} by cycles, {:.1}% by process times; {new_frames} new and {} repeated pictures in {:.1} s; take to sink median {} us, p95 {} us",
        info.source_size.width,
        info.source_size.height,
        info.read_size.width,
        info.read_size.height,
        info.method.as_str(),
        cpu.as_secs_f64() / wall.as_secs_f64() * 100.0,
        seen.repeats,
        wall.as_secs_f64(),
        percentile(50),
        percentile(95),
    );
    Ok(())
}

/// `cycles` over `wall` as a share of one core.
pub(super) fn cycle_share(cycles: u64, wall: Duration, cycles_per_second: Option<f64>) -> String {
    cycles_per_second.map_or_else(
        || "not measured".to_string(),
        |rate| format!("{:.1}%", cycles as f64 / rate / wall.as_secs_f64() * 100.0),
    )
}

/// Cycles the threads of this process have run so far.
pub(super) fn process_cycles() -> u64 {
    let mut cycles = 0;
    // SAFETY: the pseudo handle of the current process needs no closing; the out pointer is a
    // valid local.
    let _ = unsafe { QueryProcessCycleTime(GetCurrentProcess(), &mut cycles) };
    cycles
}

/// The rate of the processor's time-stamp counter, which process cycle times count, measured
/// against the clock over a quarter second.
fn cycle_rate() -> Option<f64> {
    #[cfg(target_arch = "x86_64")]
    {
        // SAFETY: RDTSC has no preconditions on x86-64.
        let read = || unsafe { std::arch::x86_64::_rdtsc() };
        let started = Instant::now();
        let first = read();
        std::thread::sleep(Duration::from_millis(250));
        let last = read();
        Some((last - first) as f64 / started.elapsed().as_secs_f64())
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        None
    }
}

/// User and kernel time of this process so far. Windows charges this time at clock ticks, so
/// work in bursts shorter than a tick can go uncounted.
pub(super) fn process_cpu() -> Duration {
    let mut creation = FILETIME::default();
    let mut exit = FILETIME::default();
    let mut kernel = FILETIME::default();
    let mut user = FILETIME::default();
    // SAFETY: the pseudo handle of the current process needs no closing; the out pointers are
    // valid locals.
    let ok = unsafe {
        GetProcessTimes(
            GetCurrentProcess(),
            &mut creation,
            &mut exit,
            &mut kernel,
            &mut user,
        )
    };
    if ok.is_err() {
        return Duration::ZERO;
    }
    let hns =
        |time: FILETIME| (u64::from(time.dwHighDateTime) << 32) | u64::from(time.dwLowDateTime);
    Duration::from_nanos((hns(kernel) + hns(user)) * 100)
}
