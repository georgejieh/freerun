//! Unit tests of the capture state machine.

use super::*;

const FULL_HD: Size = Size::new(1920, 1080);

fn live() -> Observation {
    Observation {
        content_size: Some(FULL_HD),
        ..Observation::default()
    }
}

/// Feeds `observation` at `t_us` and returns the verdict and the events it gave.
fn step(
    tracker: &mut CaptureTracker,
    t_us: u64,
    observation: Observation,
) -> (Verdict, Vec<CaptureEventKind>) {
    let mut events = Vec::new();
    let verdict = tracker.observe(t_us, &observation, &mut events);
    assert!(events.iter().all(|event| event.t_us == t_us));
    (
        verdict,
        events.into_iter().map(|event| event.kind).collect(),
    )
}

#[test]
fn live_capture_gives_no_events() {
    let mut tracker = CaptureTracker::new();
    assert_eq!(step(&mut tracker, 0, live()), (Verdict::Capture, vec![]));
    assert_eq!(
        step(&mut tracker, 33_333, live()),
        (Verdict::Capture, vec![])
    );
}

#[test]
fn minimise_pauses_once_and_restore_resumes() {
    let mut tracker = CaptureTracker::new();
    let minimised = Observation {
        is_minimised: true,
        ..Observation::default()
    };
    assert_eq!(
        step(&mut tracker, 10, minimised),
        (
            Verdict::Pause,
            vec![CaptureEventKind::Paused(PauseReason::Minimised)]
        )
    );
    assert_eq!(step(&mut tracker, 20, minimised), (Verdict::Pause, vec![]));
    assert_eq!(
        step(&mut tracker, 30, live()),
        (Verdict::Capture, vec![CaptureEventKind::Resumed])
    );
}

#[test]
fn a_closed_window_ends_capture_for_good() {
    let mut tracker = CaptureTracker::new();
    let gone = Observation {
        is_target_gone: true,
        ..Observation::default()
    };
    assert_eq!(
        step(&mut tracker, 10, gone),
        (
            Verdict::End,
            vec![CaptureEventKind::Ended(EndReason::TargetClosed)]
        )
    );
    // Nothing afterwards brings it back, not even a live observation.
    assert_eq!(step(&mut tracker, 20, live()), (Verdict::End, vec![]));
}

#[test]
fn a_source_that_cannot_reopen_ends_capture() {
    let mut tracker = CaptureTracker::new();
    let failed = Observation {
        has_source_failed: true,
        ..Observation::default()
    };
    assert_eq!(
        step(&mut tracker, 10, failed),
        (
            Verdict::End,
            vec![CaptureEventKind::Ended(EndReason::SourceFailed)]
        )
    );
}

#[test]
fn closing_wins_over_a_pause() {
    let mut tracker = CaptureTracker::new();
    let observation = Observation {
        is_target_gone: true,
        is_minimised: true,
        ..Observation::default()
    };
    assert_eq!(step(&mut tracker, 10, observation).0, Verdict::End);
}

#[test]
fn the_secure_desktop_takes_over_the_pause_reason() {
    let mut tracker = CaptureTracker::new();
    let minimised = Observation {
        is_minimised: true,
        ..Observation::default()
    };
    let locked = Observation {
        is_secure_desktop: true,
        ..minimised
    };
    step(&mut tracker, 10, minimised);
    assert_eq!(
        step(&mut tracker, 20, locked),
        (
            Verdict::Pause,
            vec![CaptureEventKind::Paused(PauseReason::SecureDesktop)]
        )
    );
    assert_eq!(
        step(&mut tracker, 30, minimised),
        (
            Verdict::Pause,
            vec![CaptureEventKind::Paused(PauseReason::Minimised)]
        )
    );
}

#[test]
fn a_lost_source_pauses_as_a_display_change() {
    let mut tracker = CaptureTracker::new();
    let lost = Observation {
        is_source_lost: true,
        ..Observation::default()
    };
    assert_eq!(
        step(&mut tracker, 10, lost),
        (
            Verdict::Pause,
            vec![CaptureEventKind::Paused(PauseReason::DisplayChange)]
        )
    );
}

#[test]
fn an_excluded_window_pauses_as_excluded() {
    let mut tracker = CaptureTracker::new();
    let excluded = Observation {
        is_excluded: true,
        content_size: Some(FULL_HD),
        ..Observation::default()
    };
    assert_eq!(
        step(&mut tracker, 10, excluded),
        (
            Verdict::Pause,
            vec![CaptureEventKind::Paused(PauseReason::Excluded)]
        )
    );
}

#[test]
fn excluded_windows_on_a_monitor_are_reported_when_their_count_changes() {
    let mut tracker = CaptureTracker::new();
    let counted = |count| Observation {
        excluded_windows: Some(count),
        ..live()
    };
    assert_eq!(step(&mut tracker, 10, counted(0)).1, vec![]);
    assert_eq!(
        step(&mut tracker, 20, counted(2)),
        (Verdict::Capture, vec![CaptureEventKind::ExcludedWindows(2)])
    );
    assert_eq!(step(&mut tracker, 30, live()).1, vec![]);
    assert_eq!(
        step(&mut tracker, 40, counted(0)).1,
        vec![CaptureEventKind::ExcludedWindows(0)]
    );
}

#[test]
fn blacked_out_windows_are_reported_when_their_count_changes() {
    let mut tracker = CaptureTracker::new();
    let counted = |count| Observation {
        blacked_out_windows: Some(count),
        ..live()
    };
    assert_eq!(step(&mut tracker, 10, counted(0)).1, vec![]);
    assert_eq!(
        step(&mut tracker, 20, counted(1)),
        (Verdict::Capture, vec![CaptureEventKind::BlackedOut(1)])
    );
    assert_eq!(step(&mut tracker, 30, counted(1)).1, vec![]);
    assert_eq!(
        step(&mut tracker, 40, counted(0)).1,
        vec![CaptureEventKind::BlackedOut(0)]
    );
    assert_eq!(
        CaptureEventKind::BlackedOut(0).name(),
        "capture_blacked_out"
    );
}

#[test]
fn a_resize_is_reported_once_it_settles() {
    let mut tracker = CaptureTracker::new();
    let sized = |width, height| Observation {
        content_size: Some(Size::new(width, height)),
        ..Observation::default()
    };
    assert_eq!(step(&mut tracker, 0, sized(800, 600)).1, vec![]);
    assert_eq!(step(&mut tracker, 100_000, sized(900, 600)).1, vec![]);
    assert_eq!(step(&mut tracker, 200_000, sized(1000, 600)).1, vec![]);
    assert_eq!(step(&mut tracker, 600_000, sized(1000, 600)).1, vec![]);
    assert_eq!(
        step(&mut tracker, 700_000, sized(1000, 600)).1,
        vec![CaptureEventKind::Resized(Size::new(1000, 600))]
    );
    assert_eq!(step(&mut tracker, 1_500_000, sized(1000, 600)).1, vec![]);
}

#[test]
fn a_size_that_returns_before_settling_is_not_reported() {
    let mut tracker = CaptureTracker::new();
    let sized = |width| Observation {
        content_size: Some(Size::new(width, 600)),
        ..Observation::default()
    };
    step(&mut tracker, 0, sized(800));
    step(&mut tracker, 100_000, sized(900));
    assert_eq!(step(&mut tracker, 200_000, sized(800)).1, vec![]);
    assert_eq!(step(&mut tracker, 900_000, sized(800)).1, vec![]);
}

#[test]
fn event_names_match_the_timeline() {
    assert_eq!(
        CaptureEventKind::Paused(PauseReason::SecureDesktop).name(),
        "capture_paused"
    );
    assert_eq!(CaptureEventKind::Resumed.name(), "capture_resumed");
    assert_eq!(
        CaptureEventKind::Ended(EndReason::TargetClosed).name(),
        "capture_ended"
    );
    assert_eq!(CaptureEventKind::Resized(FULL_HD).name(), "capture_resized");
    assert_eq!(
        CaptureEventKind::ExcludedWindows(1).name(),
        "capture_excluded"
    );
    assert_eq!(PauseReason::DisplayChange.as_str(), "display_change");
    assert_eq!(EndReason::SourceFailed.as_str(), "source_failed");
    assert_eq!(EndReason::EncoderFailed.as_str(), "encoder_failed");
}
