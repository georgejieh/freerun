//! Tests of what `status` and `metadata` report: a span that agrees with the duration, and the
//! marks latest in time.

use super::*;
use crate::hot::{AccessUnit, PushOutcome};
use crate::live::recording::MAX_METADATA_MARKS;
use crate::timeline::Entry;

#[test]
fn the_span_never_lies_past_the_duration() {
    let recording = silent_recording();
    recording.timeline.capture_event(CaptureEvent {
        t_us: 1_000,
        kind: CaptureEventKind::Ended(EndReason::TargetClosed),
    });
    let stored = recording.ring.lock().unwrap().push(AccessUnit {
        t_us: 2_000,
        is_keyframe: true,
        change_score: 0.0,
        data: vec![0; 16],
    });
    assert!(matches!(stored, Ok(PushOutcome::Stored)));
    for answer in [recording.status(), recording.metadata()] {
        assert_eq!(answer["duration_us"], 1_000);
        assert_eq!(answer["span"]["end_us"], 1_000, "{answer:?}");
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
