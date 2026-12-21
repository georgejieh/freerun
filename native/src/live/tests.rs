//! Tests of the daemon's recording state and of reads, on the test pattern and on a recording
//! whose capture never delivers.

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{Map, Value};

use super::args::{FrameArgs, ReadArgs, ReadStart, StartArgs, TargetSpec, WatchArgs};
use super::read::{Cancel, ReadOutput, read, watch};
use super::recording::{LiveMedia, Recording, RecordingInfo, RecordingParts};
use super::workers::{DecodeWorkers, DecoderFactory};
use super::*;
use crate::audio::AudioSource;
use crate::clock::RecordingClock;
use crate::encoder::EncoderStatus;
use crate::hot::HotRing;
use crate::server::stop::StopSignal;
use crate::timeline::Timeline;

fn pattern_args() -> StartArgs {
    StartArgs {
        target: TargetSpec::TestPattern,
        audio_sources: vec![AudioSource::System],
        fps: 30,
    }
}

fn frames(fps: f64) -> FrameArgs {
    FrameArgs {
        fps,
        max_frames: args::MAX_FRAMES,
        audio_sources: None,
        skip_unchanged: false,
    }
}

fn header(output: &ReadOutput) -> Map<String, Value> {
    let line_end = output.blob.iter().position(|&byte| byte == b'\n').unwrap();
    serde_json::from_slice(&output.blob[..line_end]).unwrap()
}

fn run_read(recording: &Recording, args: &ReadArgs) -> Result<ReadOutput, Failure> {
    let mut renew = StopSignal::new;
    read(recording, args, Cancel::new(StopSignal::new(), &mut renew))
}

/// Capture that never delivers a frame.
struct Silent;

impl LiveMedia for Silent {
    fn encoder_status(&self) -> Option<EncoderStatus> {
        None
    }

    fn dropped_frames(&self) -> u64 {
        0
    }

    fn stop(self: Box<Self>) -> Result<(), String> {
        Ok(())
    }
}

fn silent_recording() -> Recording {
    let factory: DecoderFactory =
        Arc::new(|| Ok(Box::new(pattern::PatternDecoder::default()) as Box<_>));
    Recording::new(RecordingParts {
        info: RecordingInfo {
            target: "nothing".into(),
            size: pattern::PATTERN_SIZE,
            source_size: pattern::PATTERN_SIZE,
            fps: 30,
            method: "test_pattern",
            audio_sources: Vec::new(),
            screen: None,
        },
        clock: RecordingClock::start(),
        timeline: Arc::new(Timeline::new()),
        ring: Arc::new(Mutex::new(HotRing::new(1 << 20))),
        pcm: Vec::new(),
        workers: DecodeWorkers::start(1, factory).unwrap(),
        media: Box::new(Silent),
    })
    .unwrap()
}

#[test]
fn one_recording_at_a_time_and_stop_forgets_it() {
    let live = Live::new(Box::new(Unsupported));
    assert_eq!(live.require().unwrap_err().code, ErrorCode::NotRecording);
    let recording = live.start(&pattern_args()).unwrap();
    assert_eq!(
        live.start(&pattern_args()).unwrap_err().code,
        ErrorCode::Busy
    );
    let screen = StartArgs {
        target: TargetSpec::Screen,
        ..pattern_args()
    };
    assert_eq!(live.start(&screen).unwrap_err().code, ErrorCode::Busy);
    assert_eq!(live.stop().unwrap().id, recording.id);
    assert!(!recording.is_running());
    assert_eq!(live.stop().unwrap_err().code, ErrorCode::NotRecording);
    assert_eq!(
        live.start(&screen).unwrap_err().code,
        ErrorCode::Unsupported
    );
}

#[test]
fn read_slots_are_limited_and_given_back() {
    let live = Live::new(Box::new(Unsupported));
    let first = live.read_slot().unwrap();
    let _second = live.read_slot().unwrap();
    assert_eq!(live.read_slot().unwrap_err().code, ErrorCode::Busy);
    assert_eq!(live.reads_running(), 2);
    drop(first);
    assert!(live.read_slot().is_ok());
}

#[test]
fn a_wait_for_media_that_never_comes_ends_two_seconds_after_the_range() {
    let recording = silent_recording();
    let end_us = recording.clock.now_us() + 200_000;
    let asked = Instant::now();
    let output = run_read(
        &recording,
        &ReadArgs {
            start: ReadStart::At(0),
            end_us: Some(end_us),
            frames: frames(2.0),
        },
    )
    .unwrap();
    let waited = asked.elapsed();
    assert!(waited >= Duration::from_millis(2_150), "{waited:?}");
    assert!(waited < Duration::from_millis(3_000), "{waited:?}");
    let header = header(&output);
    assert!(
        header["notes"][0]
            .as_str()
            .unwrap()
            .contains("had not all arrived")
    );
    assert_eq!(header["frames"], Value::Array(Vec::new()));
}

#[test]
fn a_stopped_recording_ends_a_future_read_once_its_end_passes() {
    let live = Live::new(Box::new(Unsupported));
    live.start(&pattern_args()).unwrap();
    std::thread::sleep(Duration::from_millis(300));
    let recording = live.stop().unwrap();
    let end_us = recording.clock.now_us() + 300_000;
    let asked = Instant::now();
    let output = run_read(
        &recording,
        &ReadArgs {
            start: ReadStart::At(0),
            end_us: Some(end_us),
            frames: frames(10.0),
        },
    )
    .unwrap();
    let waited = asked.elapsed();
    assert!(waited < Duration::from_millis(1_000), "{waited:?}");
    assert!(header(&output)["frames"].as_array().unwrap().len() >= 2);
}

#[test]
fn skip_unchanged_leaves_out_still_picks_and_reports_them() {
    let live = Live::new(Box::new(Unsupported));
    let recording = live.start(&pattern_args()).unwrap();
    std::thread::sleep(Duration::from_millis(2_200));
    let args = |skip_unchanged| ReadArgs {
        start: ReadStart::At(0),
        end_us: Some(2_100_000),
        frames: FrameArgs {
            skip_unchanged,
            ..frames(4.0)
        },
    };
    let all = header(&run_read(&recording, &args(false)).unwrap());
    let kept = header(&run_read(&recording, &args(true)).unwrap());
    let times = |header: &Map<String, Value>| -> Vec<u64> {
        header["frames"]
            .as_array()
            .unwrap()
            .iter()
            .map(|frame| frame["t_us"].as_u64().unwrap())
            .collect()
    };
    assert_eq!(times(&all).len(), 9);
    // The first pick, and the first after the change of colour at 1 s. The units are 33 333 us
    // apart, so the one at 999 990 us still shows the first colour and the step that starts at
    // 2 s ends before a unit of the third colour comes first in a step.
    let kept_times = times(&kept);
    assert_eq!(kept_times.len(), 2, "{kept_times:?}");
    assert!(kept_times[1] > 1_000_000 && kept_times[1] < 1_300_000);
    let skipped: u64 = kept["skipped"]
        .as_array()
        .unwrap()
        .iter()
        .map(|span| span["frames"].as_u64().unwrap())
        .sum();
    assert_eq!(skipped, 7);
    assert!(kept["frames"][1]["change_score"].as_f64().unwrap() >= 0.5);
}

#[test]
fn the_frame_cap_lowers_the_rate() {
    let live = Live::new(Box::new(Unsupported));
    let recording = live.start(&pattern_args()).unwrap();
    std::thread::sleep(Duration::from_millis(1_100));
    let output = run_read(
        &recording,
        &ReadArgs {
            start: ReadStart::At(0),
            end_us: Some(1_000_000),
            frames: FrameArgs {
                max_frames: 5,
                ..frames(30.0)
            },
        },
    )
    .unwrap();
    let header = header(&output);
    assert_eq!(header["frames"].as_array().unwrap().len(), 5);
    assert_eq!(header["fps"], 5.0);
    assert!(
        header["notes"][0]
            .as_str()
            .unwrap()
            .contains("cap of 5 frames")
    );
}

#[test]
fn a_cancelled_watch_keeps_what_it_saw_and_streams_under_a_new_signal() {
    let live = Live::new(Box::new(Unsupported));
    let recording = live.start(&pattern_args()).unwrap();
    let signal = StopSignal::new();
    let canceller = signal.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(700));
        canceller.stop();
    });
    let renewed = StopSignal::new();
    let handed = renewed.clone();
    let mut renew = move || handed.clone();
    let asked = Instant::now();
    let output = watch(
        &recording,
        &WatchArgs {
            duration_us: 10_000_000,
            until_event: false,
            frames: frames(10.0),
        },
        Cancel::new(signal, &mut renew),
    )
    .unwrap();
    assert!(asked.elapsed() < Duration::from_millis(1_500));
    let header = header(&output);
    assert_eq!(header["cancelled"], true);
    assert_eq!(header["ended_by"], "cancelled");
    assert!(header["frames"].as_array().unwrap().len() >= 5);
    assert!(!output.stop.is_stopped());
    renewed.stop();
    assert!(output.stop.is_stopped());
}
