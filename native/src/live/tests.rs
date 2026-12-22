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
use crate::capture::{CaptureEvent, CaptureEventKind, EndReason};
use crate::clock::RecordingClock;
use crate::encoder::EncoderStatus;
use crate::hot::HotRing;
use crate::live::controls::UserCommand;
use crate::server::stop::StopSignal;
use crate::timeline::{HotkeyAction, StopTrigger, Timeline};

fn pattern_args() -> StartArgs {
    StartArgs {
        target: TargetSpec::TestPattern,
        audio_sources: vec![AudioSource::System],
        fps: 30,
        controls: controls::Controls::default(),
        owner: None,
    }
}

fn owned_args(owner: &str) -> StartArgs {
    StartArgs {
        owner: Some(owner.into()),
        ..pattern_args()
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

/// Waits until `condition` holds, failing with `what` after five seconds.
fn wait_until(what: &str, condition: impl Fn() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(5);
    while !condition() {
        assert!(Instant::now() < deadline, "{what} never happened");
        std::thread::yield_now();
    }
}

/// Waits until the hot tier of `recording` holds a frame at or after `t_us`.
fn wait_for_frame(recording: &Recording, t_us: u64) {
    let end = recording.timeline.wait(
        Instant::now() + Duration::from_secs(5),
        None,
        || false,
        |state| state.newest_unit_us().is_some_and(|newest| newest >= t_us),
    );
    assert_eq!(end, crate::timeline::WaitEnd::Done, "no frame at {t_us} us");
}

/// A test pattern recording without the threads `Live` adds, so only the recording and the
/// pattern hold its timeline.
fn pattern_recording() -> Arc<Recording> {
    Arc::new(pattern::PatternBackend.start(&pattern_args()).unwrap())
}

/// Runs `args` as a watch of `recording` on a thread of its own, runs `before_stop` once the
/// watch waits and the clock has moved past the time it started at, then stops the recording.
/// Returns the watch's output.
fn watch_until_stopped(
    recording: &Arc<Recording>,
    args: WatchArgs,
    before_stop: impl FnOnce(&Recording),
) -> ReadOutput {
    let held = Arc::strong_count(&recording.timeline);
    let watcher = Arc::clone(recording);
    let watching = std::thread::spawn(move || {
        let mut renew = StopSignal::new;
        watch(&watcher, &args, Cancel::new(StopSignal::new(), &mut renew))
    });
    // A watch holds the timeline once more while it waits on it, after it has checked that
    // the recording runs and taken the time it starts at.
    wait_until("the watch waiting on the timeline", || {
        Arc::strong_count(&recording.timeline) > held
    });
    let watching_us = recording.clock.now_us();
    wait_until("the clock moving on", || {
        recording.clock.now_us() > watching_us
    });
    before_stop(recording);
    recording.stop().unwrap();
    watching.join().unwrap().unwrap()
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
    recording_of(Box::new(Silent))
}

fn recording_of(media: Box<dyn LiveMedia>) -> Recording {
    recording_with(media, Vec::new())
}

fn recording_with(
    media: Box<dyn LiveMedia>,
    pcm: Vec<(AudioSource, Arc<Mutex<crate::hot::PcmRing>>)>,
) -> Recording {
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
        pcm,
        workers: DecodeWorkers::start(1, factory).unwrap(),
        media,
    })
    .unwrap()
}

/// Capture that never delivers, with user input sent by the test, and that has finished once
/// the test sets `finished`.
struct Commanded {
    commands: Option<std::sync::mpsc::Receiver<UserCommand>>,
    stopped: Arc<std::sync::atomic::AtomicBool>,
    finished: Arc<std::sync::atomic::AtomicBool>,
}

impl LiveMedia for Commanded {
    fn encoder_status(&self) -> Option<EncoderStatus> {
        None
    }

    fn dropped_frames(&self) -> u64 {
        0
    }

    fn take_commands(&mut self) -> Option<std::sync::mpsc::Receiver<UserCommand>> {
        self.commands.take()
    }

    fn capture_finished(&self) -> bool {
        self.finished.load(std::sync::atomic::Ordering::Acquire)
    }

    fn stop(self: Box<Self>) -> Result<(), String> {
        self.stopped
            .store(true, std::sync::atomic::Ordering::Release);
        Ok(())
    }
}

/// A backend whose one recording takes its user input from the test.
struct CommandedBackend(Mutex<Option<Commanded>>);

impl Backend for CommandedBackend {
    fn start(&self, _args: &StartArgs) -> Result<Recording, Failure> {
        let media = self.0.lock().unwrap().take().unwrap();
        Ok(recording_of(Box::new(media)))
    }
}

#[test]
fn user_commands_mark_note_activity_and_stop_the_recording() {
    let (sender, receiver) = std::sync::mpsc::channel();
    let stopped = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let live = Live::new(Box::new(CommandedBackend(Mutex::new(Some(Commanded {
        commands: Some(receiver),
        stopped: Arc::clone(&stopped),
        finished: Arc::default(),
    })))));
    let screen = StartArgs {
        target: TargetSpec::Screen,
        ..pattern_args()
    };
    let recording = live.start(&screen).unwrap();
    sender.send(UserCommand::Active { t_us: 100 }).unwrap();
    sender.send(UserCommand::Mark { t_us: 200 }).unwrap();
    sender
        .send(UserCommand::HotkeyFailed {
            action: HotkeyAction::Mark,
            keys: "ctrl+alt+m".into(),
            t_us: 250,
        })
        .unwrap();
    sender
        .send(UserCommand::Stop {
            trigger: StopTrigger::Hotkey,
            t_us: 300,
        })
        .unwrap();
    wait_until("the stop command stopping the recording", || {
        stopped.load(std::sync::atomic::Ordering::Acquire)
    });
    assert!(
        live.current().is_none(),
        "the stop command forgets the recording"
    );
    assert_eq!(
        live.last_user_stop(),
        Some(controls::UserStop {
            recording_id: recording.id.clone(),
            trigger: StopTrigger::Hotkey,
        })
    );
    let names: Vec<(u64, &str)> = recording
        .timeline
        .lock()
        .events_in(0, 1_000)
        .iter()
        .map(|event| (event.t_us, event.name()))
        .collect();
    assert_eq!(
        names,
        [
            (100, "user_active"),
            (200, "mark"),
            (250, "hotkey_failed"),
            (300, "user_stop")
        ]
    );
    assert_eq!(
        recording
            .timeline
            .lock()
            .last_mark()
            .map(|(_, label)| label.as_str()),
        Some(controls::HOTKEY_MARK_LABEL)
    );
    assert_eq!(live.stop(None).unwrap_err().code, ErrorCode::NotRecording);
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
    assert_eq!(live.stop(None).unwrap().id, recording.id);
    assert!(!recording.is_running());
    assert_eq!(live.stop(None).unwrap_err().code, ErrorCode::NotRecording);
    assert_eq!(
        live.start(&screen).unwrap_err().code,
        ErrorCode::Unsupported
    );
}

#[test]
fn only_the_owner_stops_by_owner_and_a_start_by_another_owner_is_refused() {
    let live = Live::new(Box::new(Unsupported));
    let recording = live.start(&owned_args("conversation-a")).unwrap();
    assert_eq!(recording.owner.as_deref(), Some("conversation-a"));
    assert_eq!(recording.status()["owner"], "conversation-a");
    assert_eq!(
        live.start(&owned_args("conversation-b")).unwrap_err().code,
        ErrorCode::NotOwner
    );
    assert_eq!(
        live.start(&owned_args("conversation-a")).unwrap_err().code,
        ErrorCode::Busy
    );
    assert_eq!(
        live.start(&pattern_args()).unwrap_err().code,
        ErrorCode::Busy
    );
    assert_eq!(
        live.stop(Some("conversation-b")).unwrap_err().code,
        ErrorCode::NotOwner
    );
    assert!(recording.is_running());
    assert_eq!(live.current().unwrap().id, recording.id);
    assert_eq!(live.stop(Some("conversation-a")).unwrap().id, recording.id);
    assert!(!recording.is_running());
    assert_eq!(
        live.stop(Some("conversation-a")).unwrap_err().code,
        ErrorCode::NotRecording
    );
}

#[test]
fn a_stop_that_names_a_recording_never_stops_a_later_one_of_the_same_owner() {
    let live = Live::new(Box::new(Unsupported));
    let first = live.start(&owned_args("conversation-a")).unwrap();
    assert_eq!(live.stop(None).unwrap().id, first.id);
    let later = live.start(&owned_args("conversation-a")).unwrap();
    let refused = live
        .stop_named(Some("conversation-a"), Some(&first.id))
        .unwrap_err();
    assert_eq!(refused.code, ErrorCode::RecordingChanged);
    assert!(later.is_running());
    let stopped = live.stop_named(Some("conversation-a"), Some(&later.id));
    assert_eq!(stopped.unwrap().id, later.id);
    assert_eq!(
        live.stop_named(None, Some(&later.id)).unwrap_err().code,
        ErrorCode::NotRecording
    );
}

#[test]
fn a_stop_without_an_owner_stops_any_recording_and_an_ownerless_one_refuses_owners() {
    let live = Live::new(Box::new(Unsupported));
    let owned = live.start(&owned_args("conversation-a")).unwrap();
    assert_eq!(live.stop(None).unwrap().id, owned.id);
    let ownerless = live.start(&pattern_args()).unwrap();
    assert!(ownerless.status()["owner"].is_null());
    assert_eq!(
        live.stop(Some("conversation-a")).unwrap_err().code,
        ErrorCode::NotOwner
    );
    assert_eq!(live.stop(None).unwrap().id, ownerless.id);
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
fn a_future_read_of_a_stopped_recording_ends_at_the_stop_without_waiting() {
    let live = Live::new(Box::new(Unsupported));
    live.start(&pattern_args()).unwrap();
    std::thread::sleep(Duration::from_millis(300));
    let recording = live.stop(None).unwrap();
    let stopped_us = recording.ended_us().unwrap();
    let end_us = recording.clock.now_us() + 5_000_000;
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
    assert!(waited < Duration::from_millis(2_000), "{waited:?}");
    let header = header(&output);
    assert_eq!(header["end_us"], stopped_us);
    assert!(header["notes"][0].as_str().unwrap().contains("ended at"));
    assert!(header["frames"].as_array().unwrap().len() >= 2);
}

#[test]
fn nothing_after_the_stop_is_read_and_the_duration_stays_put() {
    let live = Live::new(Box::new(Unsupported));
    live.start(&pattern_args()).unwrap();
    std::thread::sleep(Duration::from_millis(300));
    let recording = live.stop(None).unwrap();
    let stopped_us = recording.ended_us().unwrap();
    std::thread::sleep(Duration::from_millis(200));
    assert_eq!(recording.status()["duration_us"], stopped_us);
    let output = run_read(
        &recording,
        &ReadArgs {
            start: ReadStart::At(0),
            end_us: None,
            frames: frames(10.0),
        },
    )
    .unwrap();
    let header = header(&output);
    assert_eq!(header["end_us"], stopped_us);
    let frames = header["frames"].as_array().unwrap();
    assert!(
        frames
            .iter()
            .all(|frame| frame["t_us"].as_u64().unwrap() < stopped_us)
    );
    assert_eq!(header["audio"]["end_us"], stopped_us);
}

#[test]
fn a_watch_ends_when_its_recording_stops() {
    let recording = pattern_recording();
    let asked = Instant::now();
    let args = WatchArgs {
        duration_us: 10_000_000,
        until_event: true,
        frames: frames(10.0),
    };
    let output = watch_until_stopped(&recording, args, |recording| {
        wait_for_frame(recording, recording.clock.now_us() + 200_000);
    });
    assert!(asked.elapsed() < Duration::from_millis(1_500));
    let header = header(&output);
    assert_eq!(header["end_us"], recording.ended_us().unwrap());
    assert!(header["frames"].as_array().unwrap().len() >= 2);
    let mut renew = StopSignal::new;
    let refused = watch(
        &recording,
        &WatchArgs {
            duration_us: 1_000_000,
            until_event: false,
            frames: frames(10.0),
        },
        Cancel::new(StopSignal::new(), &mut renew),
    )
    .unwrap_err();
    assert_eq!(refused.code, ErrorCode::RecordingEnded);
}

#[test]
fn a_watch_cut_short_by_the_end_of_its_recording_says_so() {
    let recording = pattern_recording();
    let args = WatchArgs {
        duration_us: 10_000_000,
        until_event: false,
        frames: frames(10.0),
    };
    let output = watch_until_stopped(&recording, args, |_| {});
    let header = header(&output);
    assert_eq!(header["ended_by"], "recording_ended");
    assert_eq!(header["end_us"], recording.ended_us().unwrap());
}

#[test]
fn capture_that_stops_without_saying_why_ends_the_whole_recording() {
    let stopped = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let finished = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let live = Live::new(Box::new(CommandedBackend(Mutex::new(Some(Commanded {
        commands: None,
        stopped: Arc::clone(&stopped),
        finished: Arc::clone(&finished),
    })))));
    let screen = StartArgs {
        target: TargetSpec::Screen,
        ..pattern_args()
    };
    let recording = live.start(&screen).unwrap();
    let finished_us = recording.clock.now_us();
    finished.store(true, std::sync::atomic::Ordering::Release);
    wait_until(
        "audio, capture and the controls stopping once capture has stopped",
        || stopped.load(std::sync::atomic::Ordering::Acquire),
    );
    let ended_us = recording.ended_us().unwrap();
    assert!(ended_us >= finished_us, "{ended_us} < {finished_us}");
    let status = recording.status();
    assert_eq!(status["state"], "ended");
    assert_eq!(status["reason"], "capture_failed");
    let ended = recording
        .timeline
        .lock()
        .capture_events()
        .filter(|event| matches!(event.kind, CaptureEventKind::Ended(_)))
        .count();
    assert_eq!(ended, 1);
}

#[test]
fn capture_that_ends_by_itself_ends_the_whole_recording() {
    let stopped = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let live = Live::new(Box::new(CommandedBackend(Mutex::new(Some(Commanded {
        commands: None,
        stopped: Arc::clone(&stopped),
        finished: Arc::default(),
    })))));
    let screen = StartArgs {
        target: TargetSpec::Screen,
        ..pattern_args()
    };
    let recording = live.start(&screen).unwrap();
    let closed_us = recording.clock.now_us();
    recording.timeline.capture_event(CaptureEvent {
        t_us: closed_us,
        kind: CaptureEventKind::Ended(EndReason::TargetClosed),
    });
    wait_until(
        "audio, capture and the controls stopping with capture",
        || stopped.load(std::sync::atomic::Ordering::Acquire),
    );
    assert_eq!(recording.ended_us(), Some(closed_us));
    assert!(!recording.is_running());
    let status = recording.status();
    assert_eq!(status["state"], "ended");
    assert_eq!(status["reason"], "target_closed");
    assert_eq!(status["duration_us"], closed_us);
    assert_eq!(
        live.current().map(|held| held.id.clone()),
        Some(recording.id.clone()),
        "the ended recording stays readable until it is stopped"
    );
    let busy = live.start(&screen).unwrap_err();
    assert_eq!(busy.code, ErrorCode::Busy);
    assert!(busy.message.contains("has ended"), "{}", busy.message);
    assert_eq!(live.stop(None).unwrap().ended_us(), Some(closed_us));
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

#[test]
fn a_read_before_any_media_says_what_is_missing() {
    let mut ring = crate::hot::PcmRing::new(10, crate::audio::RING_RATE, 2).unwrap();
    ring.push(0, &vec![100; 4_800 * 2]).unwrap();
    let recording = recording_with(
        Box::new(Silent),
        vec![(AudioSource::Mic, Arc::new(Mutex::new(ring)))],
    );
    std::thread::sleep(Duration::from_millis(700));
    let output = run_read(
        &recording,
        &ReadArgs {
            start: ReadStart::At(0),
            end_us: None,
            frames: frames(2.0),
        },
    )
    .unwrap();
    let header = header(&output);
    let notes: Vec<&str> = header["notes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|note| note.as_str().unwrap())
        .collect();
    assert_eq!(
        notes,
        [
            "no frame has been stored yet",
            "the clip has no `mic` audio after 100000 us; it is silent there",
        ]
    );
    assert_eq!(header["frames"], Value::Array(Vec::new()));
}

/// Capture of a window, whose area the test sets.
struct Windowed;

impl LiveMedia for Windowed {
    fn encoder_status(&self) -> Option<EncoderStatus> {
        None
    }

    fn dropped_frames(&self) -> u64 {
        0
    }

    fn screen_area(&self) -> Option<crate::screen::ScreenArea> {
        Some(crate::screen::ScreenArea {
            kind: crate::screen::AreaKind::WindowFrame,
            x: 10,
            y: 20,
            width: 768,
            height: 432,
        })
    }

    fn stop(self: Box<Self>) -> Result<(), String> {
        Ok(())
    }
}

#[test]
fn a_window_mapping_says_when_it_holds() {
    let recording = recording_of(Box::new(Windowed));
    std::thread::sleep(Duration::from_millis(20));
    let output = run_read(
        &recording,
        &ReadArgs {
            start: ReadStart::At(0),
            end_us: None,
            frames: frames(2.0),
        },
    )
    .unwrap();
    let header = header(&output);
    let at_us = header["screen"]["at_us"].as_u64().unwrap();
    assert!(at_us >= 20_000, "{at_us}");
    assert!(
        header["notes"]
            .as_array()
            .unwrap()
            .iter()
            .any(|note| note.as_str().unwrap().contains("where the window was at")),
        "{:?}",
        header["notes"]
    );
    recording.stop().unwrap();
    assert!(recording.screen_json().is_null());
}

/// Capture whose stop waits until the test lets it finish.
struct SlowToStop {
    entered: std::sync::mpsc::Sender<()>,
    finish: std::sync::mpsc::Receiver<()>,
}

impl LiveMedia for SlowToStop {
    fn encoder_status(&self) -> Option<EncoderStatus> {
        None
    }

    fn dropped_frames(&self) -> u64 {
        0
    }

    fn stop(self: Box<Self>) -> Result<(), String> {
        let _ = self.entered.send(());
        let _ = self.finish.recv_timeout(Duration::from_secs(10));
        Ok(())
    }
}

/// A backend whose one recording is slow to stop, then pattern recordings.
struct SlowBackend(Mutex<Option<SlowToStop>>);

impl Backend for SlowBackend {
    fn start(&self, args: &StartArgs) -> Result<Recording, Failure> {
        match self.0.lock().unwrap().take() {
            Some(media) => Ok(recording_of(Box::new(media))),
            None => pattern::PatternBackend.start(args),
        }
    }
}

fn slow_to_stop() -> (
    Arc<Live>,
    std::sync::mpsc::Receiver<()>,
    std::sync::mpsc::Sender<()>,
) {
    let (entered, stop_entered) = std::sync::mpsc::channel();
    let (finish, finished) = std::sync::mpsc::channel();
    let live = Arc::new(Live::new(Box::new(SlowBackend(Mutex::new(Some(
        SlowToStop {
            entered,
            finish: finished,
        },
    ))))));
    (live, stop_entered, finish)
}

#[test]
fn a_start_waits_until_the_last_recording_has_stopped() {
    let (live, stop_entered, finish) = slow_to_stop();
    let screen = StartArgs {
        target: TargetSpec::Screen,
        ..pattern_args()
    };
    let first = live.start(&screen).unwrap();
    let stopper = Arc::clone(&live);
    let stopping = std::thread::spawn(move || stopper.stop(None).map(|_| ()));
    stop_entered.recv_timeout(Duration::from_secs(5)).unwrap();
    let busy = live.start(&screen).unwrap_err();
    assert_eq!(busy.code, ErrorCode::Busy);
    assert!(busy.message.contains("still stopping"), "{}", busy.message);
    assert!(!first.has_stopped());
    finish.send(()).unwrap();
    stopping.join().unwrap().unwrap();
    assert!(first.has_stopped());
    let second = live.start(&screen).unwrap();
    assert_ne!(second.id, first.id);
}

#[test]
fn a_stop_returns_only_once_an_end_already_under_way_has_stopped_everything() {
    let (live, stop_entered, finish) = slow_to_stop();
    let screen = StartArgs {
        target: TargetSpec::Screen,
        ..pattern_args()
    };
    let recording = live.start(&screen).unwrap();
    recording.timeline.capture_event(CaptureEvent {
        t_us: recording.clock.now_us(),
        kind: CaptureEventKind::Ended(EndReason::TargetClosed),
    });
    stop_entered.recv_timeout(Duration::from_secs(5)).unwrap();
    let stopper = Arc::clone(&live);
    let stopping = std::thread::spawn(move || stopper.stop(None).map(|_| ()));
    // Once the stop has taken the recording from the slot, all that is left to it is to stop
    // the recording's threads, which the end under way is still doing.
    wait_until("the second stop taking the recording", || {
        live.current().is_none()
    });
    assert!(
        !stopping.is_finished(),
        "the stop returned while capture was still stopping"
    );
    finish.send(()).unwrap();
    stopping.join().unwrap().unwrap();
    assert!(recording.has_stopped());
}

mod ending;
mod reports;

#[test]
fn a_stop_that_names_an_old_recording_answers_recording_changed_whoever_owns_the_new_one() {
    let live = Live::new(Box::new(Unsupported));
    let first = live.start(&owned_args("session-a")).unwrap();
    assert_eq!(live.stop(None).unwrap().id, first.id);
    let later = live.start(&owned_args("conversation-a")).unwrap();
    let refused = live
        .stop_named(Some("session-a"), Some(&first.id))
        .unwrap_err();
    assert_eq!(refused.code, ErrorCode::RecordingChanged);
    assert!(later.is_running());
}
