//! Reads of a live recording through the `freerund` binary and its pipe, timed from sending
//! the request to receiving the blob's last message. The daemon records an animated 960x540
//! test window, every frame of which differs, with system audio, so every read decodes
//! changing pictures and carries a clip.

// The test helpers panic on a daemon or window that fails, which ends the bench as plainly as
// an error would.
#[allow(dead_code, clippy::expect_used, clippy::unwrap_used)]
#[path = "../../tests/support/pipe.rs"]
mod pipe;
#[allow(dead_code, clippy::expect_used, clippy::unwrap_used)]
#[path = "../../tests/support/window.rs"]
mod window;

use std::time::{Duration, Instant};

use pipe::{Daemon, Pipe, read_parts};
use serde_json::{Value, json};
use window::{TestWindow, WindowSpec};

const BINARY: &str = env!("CARGO_BIN_EXE_freerund");
/// How long the recording runs before the first read, so the ring holds the reads' 10 s.
const FILL: Duration = Duration::from_secs(12);
const READ_US: u64 = 10_000_000;
const WARMUP_RUNS: usize = 3;
const RUNS: usize = 30;

/// Runs every case and prints one line for each.
pub fn run() -> Result<(), String> {
    let window = TestWindow::open(WindowSpec {
        left: 100,
        top: 100,
        width: 960,
        height: 540,
        color: 0x0050_7030,
        is_topmost: false,
    });
    window.animate();
    let daemon = Daemon::start(BINARY, "read-bench");
    let mut pipe = daemon.attach();
    let target = format!("window:{}", window.raw());
    let start = pipe.request(
        1,
        "start",
        json!({"target": target, "audio_sources": ["system"]}),
    );
    if start.get("ok") != Some(&json!(true)) {
        return Err(format!("the recording did not start: {start:?}"));
    }
    std::thread::sleep(FILL);
    let status = pipe.request(2, "status", json!({}));
    println!(
        "live read through the pipe: encoder {}, decoder {}, size {}",
        status["encoder"]["kind"], status["decoder"], status["size"]
    );
    time_reads(
        "20 frames, last 10 s at 2 fps, with audio",
        &mut pipe,
        &|now_us| json!({"start_us": now_us - READ_US, "end_us": now_us, "fps": 2}),
    );
    time_reads(
        "50 frames, last 10 s at 5 fps, with audio",
        &mut pipe,
        &|now_us| json!({"start_us": now_us - READ_US, "end_us": now_us, "fps": 5}),
    );
    let keyframe_us = first_keyframe(&mut pipe)?;
    time_reads(
        "20 frames on keyframes, 10 s at 2 fps from a keyframe, with audio",
        &mut pipe,
        &|_| json!({"start_us": keyframe_us, "end_us": keyframe_us + READ_US, "fps": 2}),
    );
    pipe.request(3, "stop", json!({}));
    Ok(())
}

/// Times `RUNS` reads with the arguments `arguments` makes from the recording's time, and
/// prints the times and what the last read returned.
fn time_reads(name: &str, pipe: &mut Pipe, arguments: &dyn Fn(u64) -> Value) {
    let mut times = Vec::with_capacity(RUNS);
    let mut summary = String::new();
    for run in 0..WARMUP_RUNS + RUNS {
        let now_us = pipe.request(10, "status", json!({}))["duration_us"]
            .as_u64()
            .unwrap_or(0);
        let asked = Instant::now();
        pipe.send_request(11, "read", arguments(now_us));
        let (blob, _) = pipe.blob();
        let elapsed = asked.elapsed();
        if run >= WARMUP_RUNS {
            times.push(elapsed);
        }
        let (header, _) = read_parts(&blob);
        let frames = header["frames"].as_array().cloned().unwrap_or_default();
        let keyframes = frames
            .iter()
            .filter(|frame| frame["keyframe"] == true)
            .count();
        summary = format!(
            "{} frames ({keyframes} keyframes), {:.2} MB, notes {}",
            frames.len(),
            blob.data.len() as f64 / 1e6,
            header["notes"]
        );
    }
    times.sort_unstable();
    println!(
        "{name}: {summary}; median {:.1} ms, p95 {:.1} ms, min {:.1} ms, max {:.1} ms, {RUNS} runs",
        millis(times[RUNS / 2]),
        millis(times[RUNS * 95 / 100]),
        millis(times[0]),
        millis(times[RUNS - 1]),
    );
}

/// The time of a keyframe about 11 s back, from a read of every unit of 1 s there.
fn first_keyframe(pipe: &mut Pipe) -> Result<u64, String> {
    let now_us = pipe.request(4, "status", json!({}))["duration_us"]
        .as_u64()
        .unwrap_or(0);
    let start_us = now_us.saturating_sub(READ_US + 1_000_000);
    pipe.send_request(
        5,
        "read",
        json!({"start_us": start_us, "end_us": start_us + 1_000_000, "fps": 30, "audio_sources": []}),
    );
    let (blob, _) = pipe.blob();
    let (header, _) = read_parts(&blob);
    header["frames"]
        .as_array()
        .into_iter()
        .flatten()
        .find(|frame| frame["keyframe"] == true)
        .and_then(|frame| frame["t_us"].as_u64())
        .ok_or_else(|| "no keyframe in the probe read".into())
}

fn millis(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1_000.0
}
