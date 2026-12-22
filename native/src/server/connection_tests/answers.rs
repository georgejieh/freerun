//! The size of the `status` and `metadata` answers of a recording, which must fit one control
//! message however long the recording runs.

use serde_json::json;

use super::live::recording;
use crate::live::recording::MAX_METADATA_MARKS;
use crate::timeline::MAX_LABEL_CHARS;
use crate::wire::MAX_CONTROL_BYTES;

#[test]
fn metadata_keeps_the_newest_marks_and_counts_them_all() {
    let client = recording();
    // Four bytes of UTF-8 each, so the labels alone exceed a control message.
    let wide = "\u{1D11E}".repeat(MAX_LABEL_CHARS - 4);
    let count = MAX_CONTROL_BYTES / (MAX_LABEL_CHARS * 4) + 20;
    for index in 0..count {
        let label = format!("{index:04}{wide}");
        let marked = client.request(100, "mark", json!({"label": label}));
        assert_eq!(marked["ok"], true, "{marked:?}");
    }
    let metadata = client.request(1, "metadata", json!({}));
    assert_eq!(metadata["ok"], true, "{metadata:?}");
    assert_eq!(metadata["mark_count"], count);
    let marks = metadata["marks"].as_array().unwrap();
    assert_eq!(marks.len(), MAX_METADATA_MARKS);
    let first_kept = count - MAX_METADATA_MARKS;
    for (offset, mark) in marks.iter().enumerate() {
        let label = mark["label"].as_str().unwrap();
        assert!(
            label.starts_with(&format!("{:04}", first_kept + offset)),
            "{offset}: {}",
            &label[..4]
        );
    }
    let status = client.request(2, "status", json!({}));
    assert_eq!(status["ok"], true, "{status:?}");
    assert_eq!(status["recording_id"], metadata["recording_id"]);
}

#[test]
fn status_gives_the_span_of_the_hot_tier_as_metadata_does() {
    let client = recording();
    let recording = client.daemon.live().current().unwrap();
    let deadline = std::time::Instant::now() + super::WAIT;
    let mut first_us = None;
    recording.timeline.wait(
        deadline,
        None,
        || false,
        |state| {
            first_us = state.newest_unit_us();
            first_us.is_some()
        },
    );
    // The span is null until a read to the end can pick the first unit.
    let picked_us = first_us.unwrap() + crate::hot::STEP_TOLERANCE_US;
    while recording.clock.now_us() <= picked_us {
        assert!(std::time::Instant::now() < deadline, "the clock stopped");
        std::thread::yield_now();
    }
    let status = client.request(1, "status", json!({}));
    let span = &status["span"];
    let start_us = span["start_us"].as_u64().unwrap();
    let end_us = span["end_us"].as_u64().unwrap();
    assert!(start_us <= end_us, "{span}");
    assert!(
        end_us <= status["duration_us"].as_u64().unwrap(),
        "{status:?}"
    );
    let metadata = client.request(2, "metadata", json!({}));
    let later_start_us = metadata["span"]["start_us"].as_u64().unwrap();
    assert!(later_start_us >= start_us, "{metadata:?}");
}
