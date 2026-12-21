//! Capture of real windows into a recording sink. These need a signed-in desktop and a GPU, so
//! most are ignored by default; run them with `cargo test --test capture_windows -- --ignored`.

#![cfg(windows)]

mod support;

use std::sync::Arc;

use freerund::capture::{CaptureEventKind, EndReason, PauseReason, SourceMethod};
use freerund::clock::RecordingClock;
use freerund::platform::windows::capture::{Capture, CaptureOptions, CaptureTarget};
use freerund::scale::{READ_LONG_EDGE, read_size};
use support::sink::RecordingSink;
use support::window::{BLACK, TestWindow, WHITE, WindowSpec};
use support::{WAIT, event_time, frames_after, start, window};

/// Highest luma a black picture may have: 16 is black in the encoder's limited range, plus
/// rounding in the scaler.
const BLACK_LUMA: u8 = 24;

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_window_under_another_window_shows_its_own_picture() {
    let target = window(100, 100, 800, 600, BLACK);
    let cover = TestWindow::open(WindowSpec {
        left: 300,
        top: 250,
        width: 400,
        height: 300,
        color: WHITE,
        is_topmost: true,
    });
    let (capture, recording) = start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions::default(),
        true,
    );
    let frames = recording.wait_for("ten pictures", WAIT, |recorded| {
        (recorded.frames.len() >= 10).then(|| recorded.frames.clone())
    });
    // The window's own picture is black; the white window over it must not appear.
    for frame in &frames[3..] {
        let thumbnail_max = frame.thumbnail.iter().copied().max().unwrap_or(0);
        assert!(
            thumbnail_max <= BLACK_LUMA,
            "thumbnail luma {thumbnail_max}"
        );
        let luma = frame.luma.as_ref().expect("the sink reads luma");
        let luma_max = luma.iter().copied().max().unwrap_or(0);
        assert!(luma_max <= BLACK_LUMA, "picture luma {luma_max}");
    }
    // Capture shows the target's own colour once it changes, so the black was the window's.
    target.set_color(WHITE);
    recording.wait_for("a white picture of the target", WAIT, |recorded| {
        let last = recorded.frames.last()?;
        let mean = last
            .thumbnail
            .iter()
            .map(|&luma| u32::from(luma))
            .sum::<u32>()
            / last.thumbnail.len() as u32;
        (mean > 200).then_some(())
    });
    capture.stop().expect("capture stops");
    cover.close();
    target.close();
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn window_pictures_keep_the_aspect_and_the_long_edge() {
    for (width, height) in [(1000, 750), (600, 900), (400, 300)] {
        let target = window(120, 80, width, height, 0x0040_8040);
        let (capture, recording) = start(
            CaptureTarget::Window(target.raw()),
            CaptureOptions::default(),
            false,
        );
        let info = *capture.info();
        let frame = recording.wait_for("a picture", WAIT, |recorded| {
            recorded.frames.first().cloned()
        });
        capture.stop().expect("capture stops");
        target.close();
        let source = info.source_size;
        let asked = f64::from(width) / f64::from(height);
        let got = f64::from(source.width) / f64::from(source.height);
        assert!(
            (got / asked - 1.0).abs() < 0.02,
            "{width}x{height} captured as {source:?}"
        );
        assert_eq!(info.read_size, read_size(source, READ_LONG_EDGE).unwrap());
        assert_eq!(frame.size, info.read_size);
        let long_edge = info.read_size.width.max(info.read_size.height);
        assert_eq!(
            long_edge,
            READ_LONG_EDGE.min(source.width.max(source.height)) & !1
        );
        let scaled = f64::from(info.read_size.width) / f64::from(info.read_size.height);
        assert!(
            (scaled / got - 1.0).abs() < 0.01,
            "{source:?} scaled to {:?}",
            info.read_size
        );
    }
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn closing_the_window_ends_capture_for_good() {
    let target = window(150, 150, 640, 480, 0x0030_3080);
    let (capture, recording) = start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions::default(),
        false,
    );
    recording.wait_for("a picture", WAIT, |recorded| frames_after(recorded, 1));
    target.close();
    let ended_us = recording.wait_for("capture_ended", WAIT, |recorded| {
        event_time(recorded, CaptureEventKind::Ended(EndReason::TargetClosed))
    });
    let sink_recording = Arc::clone(&recording);
    capture.stop().expect("capture stops");
    let recorded = sink_recording.lock();
    assert!(recorded.frames.iter().all(|frame| frame.t_us <= ended_us));
    assert_eq!(
        recorded.events.last().map(|event| event.kind),
        Some(CaptureEventKind::Ended(EndReason::TargetClosed))
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn minimising_the_window_pauses_capture_until_it_is_restored() {
    let target = window(150, 150, 640, 480, 0x0080_3030);
    let (capture, recording) = start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions::default(),
        false,
    );
    recording.wait_for("a picture", WAIT, |recorded| frames_after(recorded, 1));
    target.minimise();
    let paused_us = recording.wait_for("capture_paused", WAIT, |recorded| {
        event_time(recorded, CaptureEventKind::Paused(PauseReason::Minimised))
    });
    target.restore();
    let resumed_us = recording.wait_for("capture_resumed", WAIT, |recorded| {
        event_time(recorded, CaptureEventKind::Resumed)
    });
    recording.wait_for("a picture after the restore", WAIT, |recorded| {
        recorded
            .frames
            .iter()
            .find(|frame| frame.t_us > resumed_us)
            .map(|frame| frame.is_restart)
    });
    capture.stop().expect("capture stops");
    target.close();
    let recorded = recording.lock();
    assert!(
        recorded
            .frames
            .iter()
            .all(|frame| frame.t_us < paused_us || frame.t_us > resumed_us),
        "no picture lies inside the pause"
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn an_excluded_window_pauses_capture_as_excluded() {
    let target = window(150, 150, 640, 480, 0x0030_8030);
    let (capture, recording) = start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions::default(),
        false,
    );
    recording.wait_for("a picture", WAIT, |recorded| frames_after(recorded, 1));
    target.set_excluded(true);
    let paused_us = recording.wait_for("capture_paused for exclusion", WAIT, |recorded| {
        event_time(recorded, CaptureEventKind::Paused(PauseReason::Excluded))
    });
    target.set_excluded(false);
    let resumed_us = recording.wait_for("capture_resumed", WAIT, |recorded| {
        event_time(recorded, CaptureEventKind::Resumed)
    });
    capture.stop().expect("capture stops");
    target.close();
    let recorded = recording.lock();
    assert!(
        recorded
            .frames
            .iter()
            .all(|frame| frame.t_us < paused_us || frame.t_us > resumed_us),
        "no black picture of the excluded window is recorded"
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_changed_window_scores_a_change_and_a_still_one_repeats_at_the_frame_rate() {
    let target = window(150, 150, 640, 480, BLACK);
    let (capture, recording) = start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions::default(),
        false,
    );
    let still = recording.wait_for("two seconds of a still window", WAIT, |recorded| {
        let first = recorded.frames.first()?.t_us;
        let last = recorded.frames.last()?.t_us;
        (last - first >= 2_000_000).then(|| recorded.frames.clone())
    });
    target.set_color(WHITE);
    let changed = recording.wait_for("the change to white", WAIT, |recorded| {
        recorded
            .frames
            .iter()
            .skip(still.len())
            .find(|frame| frame.change_score > 0.5)
            .map(|frame| frame.change_score)
    });
    capture.stop().expect("capture stops");
    target.close();
    assert!(changed >= 0.9, "black to white scored {changed}");
    // After the first picture, a still window gives repeats scored 0, about 30 a second.
    let repeats: Vec<_> = still[1..].iter().filter(|frame| frame.is_repeat).collect();
    assert!(repeats.iter().all(|frame| frame.change_score == 0.0));
    let span_us = still.last().map_or(0, |frame| frame.t_us) - still[0].t_us;
    let fps = (still.len() - 1) as f64 / (span_us as f64 / 1e6);
    // A tick that stalls a whole period is lost, as can happen while the other tests here
    // capture at the same time, so the lower bound leaves room for a few.
    assert!((25.0..=33.0).contains(&fps), "{fps} pictures a second");
    assert!(still.windows(2).all(|pair| pair[0].t_us < pair[1].t_us));
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn resizing_the_window_reports_the_new_size_and_keeps_the_picture_size() {
    let target = window(150, 150, 800, 450, 0x0060_6060);
    let (capture, recording) = start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions::default(),
        false,
    );
    let read = capture.info().read_size;
    recording.wait_for("a picture", WAIT, |recorded| frames_after(recorded, 1));
    target.resize(600, 600);
    let resized = recording.wait_for("capture_resized", WAIT, |recorded| {
        recorded.events.iter().find_map(|event| match event.kind {
            CaptureEventKind::Resized(size) => Some(size),
            _ => None,
        })
    });
    capture.stop().expect("capture stops");
    target.close();
    assert_eq!(resized.width, resized.height, "{resized:?}");
    let recorded = recording.lock();
    assert!(recorded.frames.iter().all(|frame| frame.size == read));
    assert!(
        recorded
            .frames
            .iter()
            .any(|frame| frame.source_size == resized)
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn duplication_cannot_be_forced_on_a_window() {
    let target = window(150, 150, 320, 240, BLACK);
    let (sink, _) = RecordingSink::new(false);
    let result = Capture::start(
        CaptureTarget::Window(target.raw()),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        RecordingClock::start(),
        move |_, _| Ok(sink),
    );
    assert!(result.is_err());
    target.close();
}

#[test]
fn a_window_that_does_not_exist_is_refused() {
    let (sink, _) = RecordingSink::new(false);
    let result = Capture::start(
        CaptureTarget::Window(0x7fff_fff0),
        CaptureOptions::default(),
        RecordingClock::start(),
        move |_, _| Ok(sink),
    );
    assert!(result.is_err());
}
