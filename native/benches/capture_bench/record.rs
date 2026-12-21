//! Recording cases: capture joined to the encoder, filling the hot tier.

use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

use freerund::capture::SourceMethod;
use freerund::clock::RecordingClock;
use freerund::platform::windows::capture::{CaptureOptions, CaptureTarget};
use freerund::platform::windows::encode::EncodeOptions;
use freerund::platform::windows::record::{RecordOptions, Recorder};
use freerund::timeline::Timeline;

use super::{WARMUP, cycle_share, process_cpu, process_cycles};

/// Records `target` for `measure` after the warm-up and prints what it cost.
pub(super) fn case(
    name: &str,
    target: CaptureTarget,
    method: Option<SourceMethod>,
    force_software: bool,
    measure: Duration,
    cycles_per_second: Option<f64>,
) -> Result<(), ()> {
    let options = RecordOptions {
        capture: CaptureOptions {
            method,
            ..CaptureOptions::default()
        },
        encode: EncodeOptions { force_software },
        ..RecordOptions::default()
    };
    let recorder = match Recorder::start(
        target,
        options,
        RecordingClock::start(),
        Arc::new(Timeline::new()),
    ) {
        Ok(recorder) => recorder,
        Err(error) => {
            println!("{name}: recording did not start: {error}");
            return Err(());
        }
    };
    std::thread::sleep(WARMUP);
    let encoded_before = encoded(&recorder);
    let cpu_before = process_cpu();
    let cycles_before = process_cycles();
    let started = Instant::now();
    std::thread::sleep(measure);
    let cpu = process_cpu().saturating_sub(cpu_before);
    let cycles = process_cycles().saturating_sub(cycles_before);
    let wall = started.elapsed();
    let units = encoded(&recorder) - encoded_before;
    let mut latencies = recorder.latencies_us();
    let (ring_bytes, span_us) = {
        let ring = recorder.ring().lock().map_err(|_| ())?;
        let span = ring.span().map_or(0, |(first, last)| last - first);
        (ring.ring_bytes(), span)
    };
    let status = recorder.encoder_status();
    let skipped = recorder
        .encoder_counters()
        .map_or(0, |counters| counters.skipped.load(Ordering::Relaxed));
    let keyframes = recorder
        .encoder_counters()
        .map_or(0, |counters| counters.keyframes.load(Ordering::Relaxed));
    let refusals = recorder.ring_refusals();
    let _ = recorder.stop();
    latencies.sort_unstable();
    let percentile = |share: usize| {
        latencies
            .get(latencies.len() * share / 100)
            .copied()
            .unwrap_or(0)
    };
    let per_minute_mb = if span_us == 0 {
        0.0
    } else {
        ring_bytes as f64 / (span_us as f64 / 1e6) * 60.0 / 1e6
    };
    let encoder = status.map_or_else(
        || "an unknown encoder".to_string(),
        |status| {
            format!(
                "{} ({}, {} fps)",
                status.name,
                status.kind.as_str(),
                status.fps
            )
        },
    );
    println!(
        "{name}, recorded with {encoder}: one core: {} by cycles, {:.1}% by process times; {units} units ({keyframes} keyframes in all, {skipped} frames skipped, {refusals} refused by the ring) in {:.1} s; take to ring median {} us, p95 {} us; {per_minute_mb:.1} MB per 60 s",
        cycle_share(cycles, wall, cycles_per_second),
        cpu.as_secs_f64() / wall.as_secs_f64() * 100.0,
        wall.as_secs_f64(),
        percentile(50),
        percentile(95),
    );
    Ok(())
}

fn encoded(recorder: &Recorder) -> u64 {
    recorder
        .encoder_counters()
        .map_or(0, |counters| counters.encoded.load(Ordering::Relaxed))
}
