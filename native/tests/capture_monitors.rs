//! Capture of the primary monitor into a recording sink. These need a signed-in desktop and a
//! GPU, so most are ignored by default; run them with
//! `cargo test --test capture_monitors -- --ignored`.

#![cfg(windows)]

mod support;

use std::sync::{Mutex, MutexGuard, PoisonError};

use freerund::capture::{CaptureEventKind, SourceMethod};
use freerund::clock::RecordingClock;
use freerund::hot::UNCHANGED_SCORE;
use freerund::platform::windows::capture::{Capture, CaptureOptions, CaptureTarget};
use freerund::scale::{READ_LONG_EDGE, read_size};
use support::sink::{Recording, RecordingSink};
use support::window::{BLACK, TestWindow, WHITE, WindowSpec};
use support::{WAIT, start, window};

/// Held by tests that capture the primary monitor: one process can duplicate an output only
/// once at a time.
static MONITOR: Mutex<()> = Mutex::new(());

fn lock_monitor() -> MutexGuard<'static, ()> {
    MONITOR.lock().unwrap_or_else(PoisonError::into_inner)
}

fn capture_monitor(method: SourceMethod) {
    let _monitor = lock_monitor();
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(method),
            ..CaptureOptions::default()
        },
        false,
    );
    let info = *capture.info();
    let frames = recording.wait_for("one second of pictures", WAIT, |recorded| {
        let first = recorded.frames.first()?.t_us;
        let last = recorded.frames.last()?.t_us;
        (last - first >= 1_000_000).then(|| recorded.frames.clone())
    });
    capture.stop().expect("capture stops");
    assert_eq!(info.method, method);
    assert_eq!(
        info.read_size,
        read_size(info.source_size, READ_LONG_EDGE).unwrap()
    );
    assert!(frames.iter().all(|frame| frame.size == info.read_size));
    assert!(frames[0].is_restart);
    let span_us = frames.last().map_or(0, |frame| frame.t_us) - frames[0].t_us;
    let fps = (frames.len() - 1) as f64 / (span_us as f64 / 1e6);
    assert!((27.0..=33.0).contains(&fps), "{fps} pictures a second");
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_primary_monitor_is_captured_by_duplication() {
    capture_monitor(SourceMethod::Dxgi);
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_primary_monitor_is_captured_by_graphics_capture() {
    capture_monitor(SourceMethod::Wgc);
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn excluded_windows_on_a_monitor_are_reported() {
    let _monitor = lock_monitor();
    let excluded = window(200, 200, 320, 240, WHITE);
    excluded.set_excluded(true);
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        false,
    );
    let counted = recording.wait_for("capture_excluded", WAIT, |recorded| {
        recorded.events.iter().find_map(|event| match event.kind {
            CaptureEventKind::ExcludedWindows(count) if count >= 1 => Some(count),
            _ => None,
        })
    });
    excluded.set_excluded(false);
    recording.wait_for("capture_excluded with one window fewer", WAIT, |recorded| {
        recorded
            .events
            .iter()
            .any(|event| event.kind == CaptureEventKind::ExcludedWindows(counted - 1))
            .then_some(())
    });
    capture.stop().expect("capture stops");
    excluded.close();
}

#[test]
fn a_monitor_that_does_not_exist_is_refused() {
    let (sink, _) = RecordingSink::new(false);
    let result = Capture::start(
        CaptureTarget::Monitor(64),
        CaptureOptions::default(),
        RecordingClock::start(),
        move |_, _| Ok(sink),
    );
    assert!(result.is_err());
}

/// Pictures in a row that must repeat the one before for the screen to count as settled.
const SETTLED_REPEATS: usize = 10;

/// Waits for a new picture after the first `from` pictures, then for the screen to settle, and
/// returns how many pictures there are then.
fn wait_settled(recording: &Recording, from: usize, what: &str) -> usize {
    recording.wait_for(what, WAIT, |recorded| {
        let after = recorded.frames.get(from..)?;
        let changed = after.iter().position(|frame| !frame.is_repeat)?;
        let tail = after.get(changed + 1..)?;
        (tail.len() >= SETTLED_REPEATS
            && tail[tail.len() - SETTLED_REPEATS..]
                .iter()
                .all(|frame| frame.is_repeat))
        .then_some(recorded.frames.len())
    })
}

/// The summed change score of the pictures from when a black mark of `width` x `height`
/// appears at (`left`, `top`) over the white page until the screen settles.
fn mark_score(recording: &Recording, left: i32, top: i32, width: i32, height: i32) -> f64 {
    let before = recording.lock().frames.len();
    let mark = TestWindow::open(WindowSpec {
        left,
        top,
        width,
        height,
        color: BLACK,
        is_topmost: true,
    });
    let settled = wait_settled(recording, before, "the screen to settle with the mark");
    let score = recording.lock().frames[before..settled]
        .iter()
        .map(|frame| f64::from(frame.change_score))
        .sum();
    mark.close();
    wait_settled(recording, settled, "the screen to settle without the mark");
    score
}

/// Attempts per mark. Other changes on the desktop can only add to a score, so the lowest of a
/// few attempts is the mark's own.
const MARK_ATTEMPTS: usize = 3;

fn lowest_mark_score(recording: &Recording, left: i32, top: i32, width: i32, height: i32) -> f64 {
    (0..MARK_ATTEMPTS)
        .map(|_| mark_score(recording, left, top, width, height))
        .fold(f64::INFINITY, f64::min)
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_typed_word_counts_as_a_change_and_a_caret_blink_does_not() {
    let _monitor = lock_monitor();
    let page = TestWindow::open(WindowSpec {
        left: 200,
        top: 150,
        width: 1200,
        height: 800,
        color: WHITE,
        is_topmost: true,
    });
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        false,
    );
    wait_settled(&recording, 0, "the screen to settle");
    let caret = lowest_mark_score(&recording, 617, 433, 2, 18);
    let word = lowest_mark_score(&recording, 617, 433, 60, 16);
    let line = lowest_mark_score(&recording, 400, 300, 400, 16);
    capture.stop().expect("capture stops");
    page.close();
    assert!(caret < UNCHANGED_SCORE, "a caret scored {caret}");
    assert!(word > UNCHANGED_SCORE, "a word scored {word}");
    assert!(line > word, "a line scored {line}, a word {word}");
}
