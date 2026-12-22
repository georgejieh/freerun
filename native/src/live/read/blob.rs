//! Writing a read's blob: the header line with each frame's and the clip's place in the
//! payload, then the payload.

use serde_json::{Value, json};

use super::{Cancel, Covered};
use crate::hot::Selection;
use crate::live::recording::{Recording, object, size_json};

/// One frame of the result, in the header.
pub(super) struct FrameEntry {
    pub(super) t_us: u64,
    pub(super) change_score: f64,
    pub(super) is_keyframe: bool,
    pub(super) jpeg_base64: String,
}

/// The blob: the header line, `\n`, then each frame's base64 and the clip's.
pub(super) fn blob(
    recording: &Recording,
    covered: Covered,
    fps: f64,
    selection: &Selection,
    entries: &[FrameEntry],
    wav: Option<String>,
    cancel: &Cancel<'_>,
) -> Vec<u8> {
    let (frame_headers, payload_bytes) = frame_headers(entries);
    let audio = wav.as_ref().map(|wav| {
        json!({
            "offset": payload_bytes,
            "length": wav.len(),
            "start_us": covered.start_us,
            "end_us": covered.end_us,
        })
    });
    let skipped: Vec<Value> = selection
        .skipped
        .iter()
        .map(|span| json!({"start_us": span.start_us, "end_us": span.end_us, "frames": span.picks}))
        .collect();
    let onsets = recording
        .timeline
        .lock()
        .onsets_in(covered.start_us, covered.end_us);
    let screen = recording.screen_json();
    let mut notes = covered.notes;
    if let Some(at_us) = screen.get("at_us").and_then(Value::as_u64)
        && at_us > 0
    {
        notes.push(format!(
            "the frame to screen mapping is where the window was at {at_us} us; frames from \
             before the window last moved or resized may not match it"
        ));
    }
    let mut header = object(json!({
        "recording_id": recording.id,
        "owner": recording.owner,
        "start_us": covered.start_us,
        "end_us": covered.end_us,
        "fps": (fps * 1_000.0).round() / 1_000.0,
        "size": size_json(recording.info.size),
        "screen": screen,
        "frames": frame_headers,
        "skipped": skipped,
        "audio": audio,
        "audio_onsets_us": onsets,
        "notes": notes,
        "cancelled": cancel.was_cancelled,
    }));
    header.extend(covered.extra);
    let mut blob = serde_json::to_vec(&Value::Object(header)).unwrap_or_default();
    blob.reserve(payload_bytes + wav.as_ref().map_or(0, String::len) + 1);
    blob.push(b'\n');
    for entry in entries {
        blob.extend_from_slice(entry.jpeg_base64.as_bytes());
    }
    if let Some(wav) = wav {
        blob.extend_from_slice(wav.as_bytes());
    }
    blob
}

/// Each frame's entry in the header, and the payload bytes the frames take.
fn frame_headers(entries: &[FrameEntry]) -> (Vec<Value>, usize) {
    let mut payload_bytes = 0usize;
    let headers = entries
        .iter()
        .map(|entry| {
            let offset = payload_bytes;
            payload_bytes += entry.jpeg_base64.len();
            json!({
                "t_us": entry.t_us,
                "change_score": (entry.change_score * 10_000.0).round() / 10_000.0,
                "keyframe": entry.is_keyframe,
                "offset": offset,
                "length": entry.jpeg_base64.len(),
            })
        })
        .collect();
    (headers, payload_bytes)
}
