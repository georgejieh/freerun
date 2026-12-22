//! Tests of what `status` and `metadata` report: a span that agrees with the duration, and the
//! marks latest in time.

use super::*;
use crate::hot::{AccessUnit, PushOutcome};
use crate::live::recording::MAX_METADATA_MARKS;
use crate::timeline::Entry;

/// Stores a keyframe at `t_us` in `recording`'s hot tier.
fn store_unit(recording: &Recording, t_us: u64) {
    let stored = recording.ring.lock().unwrap().push(AccessUnit {
        t_us,
        is_keyframe: true,
        change_score: 0.0,
        data: vec![0; 16],
    });
    assert!(matches!(stored, Ok(PushOutcome::Stored)));
}

/// Ends `recording`'s capture at `t_us`.
fn end_capture(recording: &Recording, t_us: u64) {
    recording.timeline.capture_event(CaptureEvent {
        t_us,
        kind: CaptureEventKind::Ended(EndReason::TargetClosed),
    });
}

#[test]
fn the_span_never_lies_past_the_duration() {
    let recording = silent_recording();
    store_unit(&recording, 500);
    end_capture(&recording, 1_000);
    store_unit(&recording, 2_000);
    for answer in [recording.status(), recording.metadata()] {
        assert_eq!(answer["duration_us"], 1_000);
        assert_eq!(
            answer["span"],
            serde_json::json!({"start_us": 500, "end_us": 1_000}),
            "{answer:?}"
        );
    }
}

#[test]
fn a_span_with_no_unit_before_the_end_is_null() {
    let recording = silent_recording();
    end_capture(&recording, 1_000);
    store_unit(&recording, 2_000);
    for answer in [recording.status(), recording.metadata()] {
        assert_eq!(answer["duration_us"], 1_000);
        assert!(answer["span"].is_null(), "{answer:?}");
    }
}

#[test]
fn metadata_lists_the_marks_latest_in_time_whatever_their_order() {
    let recording = silent_recording();
    let timeline = &recording.timeline;
    timeline.add(33_000, Entry::Mark("latest".into())).unwrap();
    for index in 1..=32_u64 {
        let label = format!("earlier {index}");
        timeline.add(index * 1_000, Entry::Mark(label)).unwrap();
    }
    let metadata = recording.metadata();
    let marks = metadata["marks"].as_array().unwrap();
    assert_eq!(metadata["mark_count"], 33);
    assert_eq!(marks.len(), MAX_METADATA_MARKS);
    assert_eq!(marks[MAX_METADATA_MARKS - 1]["label"], "latest");
    assert_eq!(marks[0]["t_us"], 2_000);
    let last = timeline.lock().last_mark().map(|(t_us, _)| *t_us);
    assert_eq!(last, Some(33_000));
}
