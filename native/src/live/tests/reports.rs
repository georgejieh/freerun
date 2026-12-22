//! Tests of what `status` and `metadata` report: a span that agrees with the duration, and the
//! marks latest in time.

use super::*;
use crate::hot::{AccessUnit, PushOutcome};
use crate::live::recording::MAX_METADATA_MARKS;
use crate::timeline::Entry;

/// Stores a keyframe at `t_us` in `recording`'s hot tier, one the pattern decoder decodes.
fn store_unit(recording: &Recording, t_us: u64) {
    let mut data = vec![0; 16];
    data[0] = 1;
    let stored = recording.ring.lock().unwrap().push(AccessUnit {
        t_us,
        is_keyframe: true,
        change_score: 0.0,
        data,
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

/// A read of `recording` from `start_us` to its end, at 30 fps.
fn read_from(recording: &Recording, start_us: u64) -> Result<ReadOutput, Failure> {
    run_read(
        recording,
        &ReadArgs {
            start: ReadStart::At(start_us),
            end_us: None,
            frames: frames(30.0),
        },
    )
}

/// The times of the frames a read returned.
fn frame_times(output: &ReadOutput) -> Vec<u64> {
    header(output)["frames"]
        .as_array()
        .unwrap()
        .iter()
        .map(|frame| frame["t_us"].as_u64().unwrap())
        .collect()
}

#[test]
fn the_span_never_lies_past_the_duration_and_a_read_of_it_picks_its_first_unit() {
    let recording = silent_recording();
    store_unit(&recording, 500);
    end_capture(&recording, 2_000);
    store_unit(&recording, 3_000);
    for answer in [recording.status(), recording.metadata()] {
        assert_eq!(answer["duration_us"], 2_000);
        assert_eq!(
            answer["span"],
            serde_json::json!({"start_us": 500, "end_us": 2_000}),
            "{answer:?}"
        );
    }
    let output = read_from(&recording, 500).unwrap();
    assert_eq!(frame_times(&output), [500]);
}

#[test]
fn a_span_is_null_exactly_when_a_read_to_the_end_picks_no_unit() {
    for (unit_us, has_span) in [(999, true), (1_000, false), (1_500, false)] {
        let recording = silent_recording();
        store_unit(&recording, unit_us);
        end_capture(&recording, 2_000);
        let status = recording.status();
        assert_eq!(!status["span"].is_null(), has_span, "{unit_us}: {status:?}");
        let picked = frame_times(&read_from(&recording, 0).unwrap());
        let expected: &[u64] = if has_span { &[unit_us] } else { &[] };
        assert_eq!(picked, expected, "{unit_us}");
    }
}

#[test]
fn a_span_with_no_unit_before_the_end_is_null_and_its_range_is_out_of_range() {
    let recording = silent_recording();
    end_capture(&recording, 1_000);
    store_unit(&recording, 2_000);
    for answer in [recording.status(), recording.metadata()] {
        assert_eq!(answer["duration_us"], 1_000);
        assert!(answer["span"].is_null(), "{answer:?}");
    }
    let refused = read_from(&recording, 0).unwrap_err();
    assert_eq!(refused.code, ErrorCode::OutOfRange);
}

#[test]
fn audio_held_before_the_first_frame_is_read_without_frames() {
    let mut ring = crate::hot::PcmRing::new(10, crate::audio::RING_RATE, 2).unwrap();
    ring.push(0, &vec![100; 4_800 * 2]).unwrap();
    let recording = recording_with(
        Box::new(Silent),
        vec![(AudioSource::Mic, Arc::new(Mutex::new(ring)))],
    );
    end_capture(&recording, 50_000);
    store_unit(&recording, 80_000);
    assert!(recording.status()["span"].is_null());
    let output = read_from(&recording, 0).unwrap();
    let header = header(&output);
    assert_eq!(header["frames"], Value::Array(Vec::new()));
    assert_eq!(header["audio"]["end_us"], 50_000);
    assert!(
        header["notes"].as_array().unwrap().iter().any(|note| note
            .as_str()
            .unwrap()
            .starts_with("no frame: the replay buffer")),
        "{header:?}"
    );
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
