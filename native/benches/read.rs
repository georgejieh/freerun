//! Time of `HotRing::select` for the default read: 2 fps over the last 10 s of a ring holding
//! 60 s at 30 fps with a keyframe every 0.5 s, with `skip_unchanged`. On Windows it then times
//! whole reads of a live recording through the daemon's pipe (`read_bench`). Run with
//! `cargo bench --bench read` from `native/`; it prints the median and the 95th percentile.

#[cfg(windows)]
mod read_bench;

use std::hint::black_box;
use std::process::ExitCode;
use std::time::{Duration, Instant};

use freerund::hot::{AccessUnit, HotRing};

/// 30 fps in whole microseconds.
const FRAME_US: u64 = 33_333;
/// 60 s at 30 fps.
const UNITS: u64 = 1_800;
/// A keyframe every 0.5 s.
const KEYFRAME_EVERY: u64 = 15;
/// Unit sizes that put 60 s at about 15 MB, the size measured for 768x432 at 30 fps.
const KEYFRAME_BYTES: usize = 40_000;
const DELTA_BYTES: usize = 6_000;
const READ_US: u64 = 10_000_000;
const READ_FPS: f64 = 2.0;
const WARMUP_RUNS: usize = 1_000;
const RUNS: usize = 20_000;

fn main() -> ExitCode {
    let mut ring = HotRing::new(64 * 1024 * 1024);
    // A fixed xorshift sequence gives each unit a change score; about one in four changes.
    let mut seed: u32 = 0x2545_f491;
    for index in 0..UNITS {
        seed ^= seed << 13;
        seed ^= seed >> 17;
        seed ^= seed << 5;
        let is_keyframe = index % KEYFRAME_EVERY == 0;
        let unit = AccessUnit {
            t_us: index * FRAME_US,
            is_keyframe,
            change_score: if seed.is_multiple_of(4) { 0.05 } else { 0.0 },
            data: vec![
                0;
                if is_keyframe {
                    KEYFRAME_BYTES
                } else {
                    DELTA_BYTES
                }
            ],
        };
        if let Err(error) = ring.push(unit) {
            eprintln!("bench setup failed: {error}");
            return ExitCode::FAILURE;
        }
    }
    let end_us = UNITS * FRAME_US;
    let start_us = end_us - READ_US;
    let mut times = Vec::with_capacity(RUNS);
    let mut plans = 0;
    for run in 0..WARMUP_RUNS + RUNS {
        let started = Instant::now();
        let selection = ring.select(black_box(start_us), black_box(end_us), READ_FPS, true);
        let elapsed = started.elapsed();
        match selection {
            Ok(selection) => plans = black_box(selection).plans.len(),
            Err(error) => {
                eprintln!("select failed: {error}");
                return ExitCode::FAILURE;
            }
        }
        if run >= WARMUP_RUNS {
            times.push(elapsed);
        }
    }
    times.sort_unstable();
    let median = times[RUNS / 2];
    let p95 = times[RUNS * 95 / 100];
    println!(
        "select, 2 fps over the last 10 s of 60 s at 30 fps: {plans} plans, median {:.1} us, p95 {:.1} us, {RUNS} runs",
        micros(median),
        micros(p95),
    );
    #[cfg(windows)]
    if let Err(error) = read_bench::run() {
        eprintln!("live read bench failed: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}

fn micros(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1_000_000.0
}
