//! Recording real windows into the hot tier through each encoder path. These need a signed-in
//! desktop and a GPU with a hardware H.264 encoder, so they are ignored by default; run them
//! with `cargo test --test encode_windows -- --ignored`. When `ffprobe` is on
//! `PATH`, the recorded stream is also decoded by it.

#![cfg(windows)]

mod support;

use std::process::Command;
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use freerund::clock::RecordingClock;
use freerund::encoder::{
    EncoderKind, FallbackReason, KEYFRAME_BACKSTOP_SECONDS, KEYFRAME_INTERVAL_US, SOFTWARE_FPS,
};
use freerund::h264::inspect;
use freerund::hot::STEP_TOLERANCE_US;
use freerund::platform::windows::capture::CaptureTarget;
use freerund::platform::windows::encode::EncodeOptions;
use freerund::platform::windows::record::{RecordOptions, Recorder};
use freerund::timeline::Timeline;
use support::window::TestWindow;

/// Time each recording runs.
const RECORD_FOR: Duration = Duration::from_secs(4);
/// Most sessions tried when looking for the hardware encoder's limit.
const MAX_SESSIONS: usize = 16;

/// Held by each test: the session-limit test takes every hardware session for a while, which
/// would turn another test's recording to software.
static ENCODERS: Mutex<()> = Mutex::new(());

fn lock_encoders() -> MutexGuard<'static, ()> {
    ENCODERS.lock().unwrap_or_else(PoisonError::into_inner)
}

/// One access unit read back from the hot tier.
struct Unit {
    t_us: u64,
    is_keyframe: bool,
    data: Vec<u8>,
}

fn animated_window() -> TestWindow {
    let window = support::window(160, 120, 960, 540, 0x0040_6080);
    window.animate();
    window
}

fn record(window: &TestWindow, encode: EncodeOptions) -> Recorder {
    Recorder::start(
        CaptureTarget::Window(window.raw()),
        RecordOptions {
            encode,
            ..RecordOptions::default()
        },
        RecordingClock::start(),
        Arc::new(Timeline::new()),
    )
    .expect("recording starts")
}

/// Waits until the ring spans `span`, failing with what it held after a while.
fn wait_for_span(recorder: &Recorder, span: Duration) {
    let deadline = Instant::now() + span + support::WAIT;
    loop {
        let held = recorder.ring().lock().expect("the ring lock").span();
        if let Some((first, last)) = held
            && last - first >= span.as_micros() as u64
        {
            return;
        }
        assert!(Instant::now() < deadline, "the ring held only {held:?}");
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// Every unit in the ring, in order, through the read path: at 1000 picks a second every unit
/// is picked, and each plan ends with its picked unit.
fn units(recorder: &Recorder) -> Vec<Unit> {
    let ring = recorder.ring().lock().expect("the ring lock");
    let (first, last) = ring.span().expect("the ring holds units");
    let selection = ring
        .select(first, last + STEP_TOLERANCE_US + 1, 1_000.0, false)
        .expect("the ring selects");
    selection
        .plans
        .iter()
        .map(|plan| Unit {
            t_us: plan.t_us,
            is_keyframe: plan.seq == plan.keyframe_seq,
            data: plan.units.last().expect("a plan has units").to_vec(),
        })
        .collect()
}

/// Checks the stream: it starts on a self-contained keyframe, the ring's keyframe flags match
/// the IDR pictures, no unit has a B slice, keyframes land by time, and none is more than the
/// backstop apart.
fn check_stream(units: &[Unit], fps: u32) {
    assert!(units.len() > 30, "only {} units", units.len());
    assert!(
        inspect(&units[0].data).is_self_contained(),
        "the first unit is a keyframe"
    );
    let frame_us = 1_000_000 / u64::from(fps);
    let mut last_keyframe = units[0].t_us;
    for unit in units {
        let info = inspect(&unit.data);
        assert!(!info.has_b_slice(), "a B slice at {} us", unit.t_us);
        assert_eq!(
            info.is_idr, unit.is_keyframe,
            "keyframe flag at {} us",
            unit.t_us
        );
        if unit.is_keyframe {
            assert!(
                info.is_self_contained(),
                "keyframe at {} us lacks parameter sets",
                unit.t_us
            );
        }
        if unit.is_keyframe && unit.t_us != units[0].t_us {
            let gap = unit.t_us - last_keyframe;
            // Forced at the first frame due, so at most one frame late, plus a frame of jitter
            // in when capture's ticks land.
            assert!(
                gap <= KEYFRAME_INTERVAL_US + 2 * frame_us,
                "keyframes {gap} us apart at {} us",
                unit.t_us
            );
            assert!(gap <= u64::from(KEYFRAME_BACKSTOP_SECONDS) * 1_000_000);
            last_keyframe = unit.t_us;
        }
    }
    let span = units[units.len() - 1].t_us - units[0].t_us;
    let keyframes = units.iter().filter(|unit| unit.is_keyframe).count() as u64;
    let times: Vec<u64> = units
        .iter()
        .filter(|unit| unit.is_keyframe)
        .map(|unit| unit.t_us)
        .collect();
    let gaps: Vec<u64> = times.windows(2).map(|pair| pair[1] - pair[0]).collect();
    println!(
        "{} units over {span} us, {keyframes} keyframes {} to {} us apart",
        units.len(),
        gaps.iter().min().unwrap_or(&0),
        gaps.iter().max().unwrap_or(&0)
    );
    assert!(
        keyframes >= span / (KEYFRAME_INTERVAL_US + 2 * frame_us),
        "{keyframes} keyframes in {span} us"
    );
    assert!(units.windows(2).all(|pair| pair[0].t_us < pair[1].t_us));
}

/// Decodes the stream with ffprobe, when it is on `PATH`, and checks every unit decodes to one
/// frame and none is a B-frame.
fn check_with_ffprobe(units: &[Unit], name: &str) {
    let path = std::env::temp_dir().join(format!("freerun-{name}-{}.h264", std::process::id()));
    let stream: Vec<u8> = units
        .iter()
        .flat_map(|unit| unit.data.iter().copied())
        .collect();
    std::fs::write(&path, stream).expect("the stream is written");
    let probed = Command::new("ffprobe")
        .args([
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pict_type",
        ])
        .args(["-of", "csv=p=0"])
        .arg(&path)
        .output();
    let _ = std::fs::remove_file(&path);
    let Ok(probed) = probed else {
        println!("ffprobe is not on PATH; the stream was not decoded");
        return;
    };
    assert!(probed.status.success(), "ffprobe failed");
    let types: Vec<String> = String::from_utf8_lossy(&probed.stdout)
        .lines()
        // A frame with side data gets more fields; the picture type is the first.
        .map(|line| line.split(',').next().unwrap_or("").trim().to_string())
        .filter(|line| !line.is_empty())
        .collect();
    assert_eq!(types.len(), units.len(), "decoded frames");
    assert!(
        types.iter().all(|kind| kind == "I" || kind == "P"),
        "{types:?}"
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU with a hardware encoder"]
fn the_hardware_encoder_lands_keyframes_by_time_without_b_frames() {
    let _encoders = lock_encoders();
    let window = animated_window();
    let recorder = record(&window, EncodeOptions::default());
    let status = recorder.encoder_status().expect("an encoder");
    assert_eq!(status.kind, EncoderKind::Hardware, "{status:?}");
    println!("{status:?}");
    assert_eq!(status.fallback, None);
    wait_for_span(&recorder, RECORD_FOR);
    let units = units(&recorder);
    // A hardware encoder that reorders frames would have been replaced by the software one.
    assert_eq!(
        recorder.encoder_status().expect("an encoder"),
        status,
        "the encoder changed"
    );
    let counters = recorder.encoder_counters().expect("encoder counters");
    assert_eq!(counters.b_units.load(Ordering::Relaxed), 0);
    assert_eq!(recorder.ring_refusals(), 0);
    recorder.stop().expect("the recording stops");
    window.close();
    check_stream(&units, 30);
    check_with_ffprobe(&units, "hardware");
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_forced_software_encoder_lands_keyframes_by_time_without_b_frames() {
    let _encoders = lock_encoders();
    let window = animated_window();
    let recorder = record(
        &window,
        EncodeOptions {
            force_software: true,
        },
    );
    let status = recorder.encoder_status().expect("an encoder");
    assert_eq!(status.kind, EncoderKind::Software, "{status:?}");
    println!("{status:?}");
    assert_eq!(status.fallback, Some(FallbackReason::Forced));
    assert_eq!(status.fps, SOFTWARE_FPS);
    wait_for_span(&recorder, RECORD_FOR);
    let units = units(&recorder);
    recorder.stop().expect("the recording stops");
    window.close();
    check_stream(&units, SOFTWARE_FPS);
    check_with_ffprobe(&units, "software");
    // About 15 units a second, from 30 captured frames a second.
    let span_s = (units[units.len() - 1].t_us - units[0].t_us) as f64 / 1e6;
    let rate = (units.len() - 1) as f64 / span_s;
    assert!((12.0..=16.0).contains(&rate), "{rate} units a second");
}

#[test]
#[ignore = "needs a desktop session and a GPU with a hardware encoder; holds every hardware encoder session for a few seconds"]
fn a_recording_past_the_session_limit_falls_back_to_software_and_says_why() {
    let _encoders = lock_encoders();
    let window = animated_window();
    let mut recorders = Vec::new();
    let fallback = loop {
        assert!(
            recorders.len() < MAX_SESSIONS,
            "{MAX_SESSIONS} hardware sessions started without reaching a limit"
        );
        let recorder = record(&window, EncodeOptions::default());
        let status = recorder.encoder_status().expect("an encoder");
        recorders.push(recorder);
        if status.kind == EncoderKind::Software {
            break status;
        }
    };
    let hardware_sessions = recorders.len() - 1;
    let last = recorders.last().expect("a recorder");
    wait_for_span(last, Duration::from_secs(1));
    let units = units(last);
    for recorder in recorders {
        recorder.stop().expect("the recording stops");
    }
    window.close();
    println!("hardware sessions before the limit: {hardware_sessions}");
    assert_eq!(
        fallback.fallback,
        Some(FallbackReason::SessionLimit),
        "{fallback:?}"
    );
    assert!(inspect(&units[0].data).is_self_contained());
}
