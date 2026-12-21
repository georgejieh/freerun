//! Audio capture from real devices: system loopback of tone bursts this test plays itself,
//! process loopback of a child process that plays them, and the drift of audio against the
//! recording clock over ten minutes. They need sound devices and play short, quiet bursts
//! (-24 dBFS), so they are ignored by default; run them with
//! `cargo test --test audio_windows -- --ignored --test-threads=1`.

#![cfg(windows)]

mod support;

use std::io::{BufRead, BufReader, Read, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use freerund::audio::{AudioEvent, AudioEventKind, AudioSource};
use freerund::clock::RecordingClock;
use freerund::platform::windows::audio::{AudioCapture, AudioOptions};
use freerund::timeline::Timeline;
use support::tone::{BURST_AMPLITUDE, Bursts, play, recording_us};

/// Largest distance between a burst's play time and the onset found for it, in microseconds.
const ONSET_TOLERANCE_US: u64 = 50_000;
/// Largest spread of the onset offsets over the long run, in microseconds.
const DRIFT_TOLERANCE_US: i64 = 20_000;
/// The environment variable that tells this test binary, started again as a child, what to do.
const CHILD_ROLE: &str = "FREERUN_AUDIO_TEST_CHILD";
/// What a child prints once it waits on its stdin. The test harness can print on the same line.
const CHILD_READY: &str = "freerun-audio-child-ready";
/// Longest wait for capture to deliver what a test expects.
const WAIT: Duration = Duration::from_secs(10);
/// Time between looks at what capture has delivered while a test waits.
const POLL: Duration = Duration::from_millis(20);

/// Waits until `check` returns `Some`, or panics naming `what` with the events so far.
fn wait_for<T>(
    capture: &AudioCapture,
    what: &str,
    timeout: Duration,
    mut check: impl FnMut(&[AudioEvent]) -> Option<T>,
) -> T {
    let deadline = Instant::now() + timeout;
    loop {
        let events = capture.events();
        if let Some(value) = check(&events) {
            return value;
        }
        assert!(
            Instant::now() < deadline,
            "timed out waiting for {what}: {events:?}"
        );
        std::thread::sleep(POLL);
    }
}

fn onsets(events: &[AudioEvent]) -> Vec<u64> {
    events
        .iter()
        .filter(|event| event.kind == AudioEventKind::Onset)
        .map(|event| event.t_us)
        .collect()
}

/// Plays `bursts`, captures them by system loopback, and returns each burst's onset minus its
/// play time, in microseconds. Fails when a burst has no onset within `ONSET_TOLERANCE_US`.
fn onset_offsets(bursts: &Bursts) -> Vec<i64> {
    let clock = RecordingClock::start();
    let capture = AudioCapture::start(
        AudioOptions::new(&[AudioSource::System], None),
        clock.clone(),
        Arc::new(Timeline::new()),
    )
    .expect("system loopback starts");
    let plays_hns = play(bursts);
    let plays_us: Vec<u64> = plays_hns
        .iter()
        .map(|&play_hns| recording_us(&clock, play_hns))
        .collect();
    let last_us = plays_us.last().copied().unwrap_or(0);
    let found = wait_for(&capture, "an onset after the last burst", WAIT, |events| {
        let found = onsets(events);
        found
            .iter()
            .any(|&t_us| t_us + ONSET_TOLERANCE_US >= last_us)
            .then_some(found)
    });
    capture.stop();
    plays_us
        .iter()
        .map(|&play_us| {
            let nearest = found
                .iter()
                .copied()
                .min_by_key(|&t_us| t_us.abs_diff(play_us))
                .expect("onsets were found");
            assert!(
                nearest.abs_diff(play_us) <= ONSET_TOLERANCE_US,
                "burst at {play_us} us, onsets at {found:?}"
            );
            nearest as i64 - play_us as i64
        })
        .collect()
}

#[test]
#[ignore = "needs a sound output device; plays three quiet bursts"]
fn system_loopback_onsets_land_at_the_rendered_times() {
    let offsets = onset_offsets(&Bursts {
        lead: Duration::from_millis(800),
        starts: (0..3).map(Duration::from_secs).collect(),
        length: Duration::from_millis(100),
        tail: Duration::from_millis(300),
    });
    println!("onset minus play time: {offsets:?} us");
}

#[test]
#[ignore = "needs a sound output device; runs 10 minutes and plays a quiet burst every 30 s"]
fn system_loopback_does_not_drift_from_the_recording_clock_over_ten_minutes() {
    let offsets = onset_offsets(&Bursts {
        lead: Duration::from_millis(800),
        starts: (0..20)
            .map(|index| Duration::from_secs(index * 30))
            .collect(),
        length: Duration::from_millis(50),
        tail: Duration::from_millis(300),
    });
    let spread = offsets.iter().max().unwrap() - offsets.iter().min().unwrap();
    println!("onset minus play time: {offsets:?} us; spread {spread} us");
    assert!(spread <= DRIFT_TOLERANCE_US, "{offsets:?}");
}

/// A copy of this test binary that runs `child_role` with `role`, waiting on its stdin.
fn spawn_child(role: &str) -> (Child, ChildStdin) {
    let exe = std::env::current_exe().expect("the test binary's path");
    let mut child = Command::new(exe)
        .args(["--exact", "child_role", "--ignored", "--nocapture"])
        .env(CHILD_ROLE, role)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("the child starts");
    let stdin = child.stdin.take().expect("the child's stdin");
    let mut lines = BufReader::new(child.stdout.as_mut().expect("the child's stdout")).lines();
    let ready = lines
        .find_map(|line| line.ok().filter(|line| line.contains(CHILD_READY)))
        .is_some();
    assert!(ready, "the {role} child never said it was ready");
    (child, stdin)
}

/// Run by `spawn_child`: says it is ready, waits for a line on stdin, then plays three bursts
/// (`play`) or plays nothing until stdin closes (`silent`). Run directly, it does nothing.
#[test]
#[ignore = "a helper the process loopback test starts as a child"]
fn child_role() {
    let Ok(role) = std::env::var(CHILD_ROLE) else {
        return;
    };
    println!("{CHILD_READY}");
    std::io::stdout().flush().expect("stdout flushes");
    let mut stdin = std::io::stdin().lock();
    let mut line = String::new();
    let _ = stdin.read_line(&mut line);
    if role == "play" {
        play(&Bursts {
            lead: Duration::from_millis(500),
            starts: (0..3)
                .map(|index| Duration::from_millis(index * 500))
                .collect(),
            length: Duration::from_millis(200),
            tail: Duration::from_millis(200),
        });
    } else {
        let _ = stdin.read_to_end(&mut Vec::new());
    }
}

/// Peak of a ring's samples, as a share of full scale.
fn peak(capture: &AudioCapture) -> f32 {
    let ring = capture
        .ring(AudioSource::App)
        .expect("an app ring")
        .lock()
        .expect("the ring lock");
    let (start_us, end_us) = ring.span().unwrap_or((0, 0));
    ring.slice(start_us, end_us)
        .iter()
        .map(|&sample| f32::from(sample).abs() / 32_768.0)
        .fold(0.0, f32::max)
}

#[test]
#[ignore = "needs a sound output device; a child process plays three quiet bursts"]
fn process_loopback_hears_its_target_and_not_another_process() {
    let (mut player, mut player_stdin) = spawn_child("play");
    let (mut control, control_stdin) = spawn_child("silent");
    let clock = RecordingClock::start();
    let start = |pid: u32| {
        AudioCapture::start(
            AudioOptions::new(&[AudioSource::App], Some(pid)),
            clock.clone(),
            Arc::new(Timeline::new()),
        )
        .expect("process loopback starts")
    };
    let player_capture = start(player.id());
    let control_capture = start(control.id());
    writeln!(player_stdin, "play").expect("the player is told to play");
    let status = player.wait().expect("the player exits");
    assert!(status.success(), "the player failed: {status}");
    wait_for(
        &player_capture,
        "the end of the player's audio",
        WAIT,
        |events| {
            events
                .iter()
                .any(|event| event.kind == AudioEventKind::Ended(AudioSource::App))
                .then_some(())
        },
    );
    let heard = peak(&player_capture);
    let control_heard = peak(&control_capture);
    drop(control_stdin);
    let _ = control.wait();
    println!("peak of the player {heard}, of the control {control_heard}");
    assert!(
        heard > BURST_AMPLITUDE / 2.0,
        "the player's bursts: {heard}"
    );
    assert!(
        control_heard < 0.001,
        "the control process: {control_heard}"
    );
    let player_onsets = onsets(&player_capture.events());
    assert_eq!(player_onsets.len(), 3, "{:?}", player_capture.events());
}

#[test]
#[ignore = "needs a sound input device"]
fn the_microphone_ring_advances_with_the_clock() {
    let clock = RecordingClock::start();
    let capture = AudioCapture::start(
        AudioOptions::new(&[AudioSource::Mic], None),
        clock.clone(),
        Arc::new(Timeline::new()),
    )
    .expect("the microphone opens");
    let ring = std::sync::Arc::clone(capture.ring(AudioSource::Mic).expect("a mic ring"));
    let deadline = Instant::now() + WAIT;
    loop {
        let end_us = ring
            .lock()
            .expect("the ring lock")
            .span()
            .map_or(0, |span| span.1);
        if end_us >= 1_000_000 {
            assert!(end_us <= clock.now_us(), "{end_us} is ahead of the clock");
            break;
        }
        assert!(
            Instant::now() < deadline,
            "the mic ring ends at {end_us} us"
        );
        std::thread::sleep(POLL);
    }
}

#[test]
#[ignore = "needs a sound output device"]
fn app_audio_of_a_missing_process_fails_without_falling_back() {
    let error = AudioCapture::start(
        AudioOptions::new(&[AudioSource::App, AudioSource::System], Some(u32::MAX - 3)),
        RecordingClock::start(),
        Arc::new(Timeline::new()),
    )
    .err()
    .expect("the start fails");
    let message = error.to_string();
    assert!(message.contains("process"), "{message}");
}
