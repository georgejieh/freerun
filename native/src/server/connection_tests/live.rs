//! The recording ops through a connection, on the `test_pattern` target.

use std::time::{Duration, Instant};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use serde_json::{Map, Value, json};

use super::{TestClient, error_code};
use crate::live::args::StartArgs;
use crate::live::pattern::PatternBackend;
use crate::live::recording::{Backend, Recording};
use crate::server::DaemonEvent;
use crate::server::response::Failure;
use crate::wire::{Blob, BlobAssembler, Output, decode};

/// A client attached to a daemon that records the test pattern with `system` audio.
pub(super) fn recording() -> TestClient {
    let client = TestClient::attached();
    let start = client.request(
        1,
        "start",
        json!({"target": "test_pattern", "audio_sources": ["system"], "fps": 30}),
    );
    assert_eq!(start["ok"], true, "{start:?}");
    assert_eq!(start["recording_id"].as_str().unwrap().len(), 16);
    assert_eq!(start["size"], json!({"width": 768, "height": 432}));
    client
}

/// The blob of request `id` and the control messages that came while it streamed.
fn blob(client: &TestClient, id: u32) -> (Blob, Vec<Map<String, Value>>) {
    let mut assembler = BlobAssembler::new();
    let mut controls = Vec::new();
    loop {
        let message = decode(&client.next().unwrap()).unwrap();
        match assembler.feed(message).unwrap() {
            Some(Output::Blob(blob)) => {
                assert_eq!(blob.id, id);
                return (blob, controls);
            }
            Some(Output::Control(control)) => {
                let fields = control.fields().clone();
                assert!(fields["ok"] != false || fields["id"] != id, "{fields:?}");
                controls.push(fields);
            }
            Some(Output::BlobError(error)) => panic!("{error:?}"),
            None => {}
        }
    }
}

/// The header and payload of a read blob.
fn split(blob: &Blob) -> (Map<String, Value>, &[u8]) {
    let line_end = blob.data.iter().position(|&byte| byte == b'\n').unwrap();
    let header: Value = serde_json::from_slice(&blob.data[..line_end]).unwrap();
    (
        header.as_object().cloned().unwrap(),
        &blob.data[line_end + 1..],
    )
}

/// Waits until the recording of `client`'s daemon has stored a frame, so a read from 0 has a
/// range and something to send.
fn wait_for_a_frame(client: &TestClient) {
    let recording = client.daemon.live().current().unwrap();
    let end = recording.timeline.wait(
        Instant::now() + super::WAIT,
        None,
        || false,
        |state| state.newest_unit_us().is_some(),
    );
    assert_eq!(end, crate::timeline::WaitEnd::Done, "no frame was stored");
}

fn now_us(client: &TestClient) -> u64 {
    client.request(90, "status", json!({}))["duration_us"]
        .as_u64()
        .unwrap()
}

#[test]
fn a_read_returns_frames_and_audio_and_a_future_end_waits() {
    let client = recording();
    std::thread::sleep(Duration::from_millis(1_300));
    let end_us = now_us(&client) + 700_000;
    let asked = Instant::now();
    client.send_json(json!({
        "v": 1, "id": 2, "op": "read", "start_us": 0, "end_us": end_us, "fps": 4,
    }));
    let (blob, _) = blob(&client, 2);
    assert!(
        asked.elapsed() >= Duration::from_millis(600),
        "{:?}",
        asked.elapsed()
    );
    assert_eq!(blob.content_type, "application/x-freerun-read");
    let (header, payload) = split(&blob);
    let frames = header["frames"].as_array().unwrap();
    let times: Vec<u64> = frames
        .iter()
        .map(|frame| frame["t_us"].as_u64().unwrap())
        .collect();
    assert!(times.len() >= 7 && times.len() <= 9, "{times:?}");
    assert!(
        times.windows(2).all(|pair| pair[1] - pair[0] >= 200_000),
        "{times:?}"
    );
    assert!(*times.last().unwrap() < end_us);
    for frame in frames {
        let offset = frame["offset"].as_u64().unwrap() as usize;
        let length = frame["length"].as_u64().unwrap() as usize;
        let jpeg = STANDARD.decode(&payload[offset..offset + length]).unwrap();
        assert_eq!(&jpeg[..2], [0xff, 0xd8]);
    }
    let audio = &header["audio"];
    let offset = audio["offset"].as_u64().unwrap() as usize;
    let wav = STANDARD
        .decode(&payload[offset..offset + audio["length"].as_u64().unwrap() as usize])
        .unwrap();
    assert_eq!(&wav[..4], b"RIFF");
    assert_eq!(wav.len() - 44, (end_us as usize * 16_000 / 1_000_000) * 2);
    assert_eq!(header["audio_onsets_us"], json!([1_000_000]));
    assert_eq!(header["cancelled"], false);
}

#[test]
fn marks_events_and_since_work_together() {
    let client = recording();
    std::thread::sleep(Duration::from_millis(300));
    let mark = client.request(2, "mark", json!({"label": "go"}));
    assert_eq!(mark["label"], "go");
    let mark_us = mark["t_us"].as_u64().unwrap();
    let action = client.request(3, "event", json!({"kind": "action_start", "t_us": 100_000}));
    assert_eq!(action["kind"], "action_start");
    let future = client.request(
        4,
        "event",
        json!({"kind": "action_end", "t_us": u64::MAX / 2}),
    );
    assert_eq!(error_code(&future), "bad_request");
    std::thread::sleep(Duration::from_millis(1_100));
    let events = client.request(5, "events", json!({}));
    let kinds: Vec<&str> = events["events"]
        .as_array()
        .unwrap()
        .iter()
        .map(|event| event["kind"].as_str().unwrap())
        .collect();
    assert!(
        kinds.contains(&"mark") && kinds.contains(&"action_start"),
        "{kinds:?}"
    );
    assert!(
        kinds.contains(&"change") && kinds.contains(&"audio_onset"),
        "{kinds:?}"
    );
    assert_eq!(events["truncated"], false);
    let metadata = client.request(6, "metadata", json!({}));
    assert_eq!(metadata["marks"], json!([{"t_us": mark_us, "label": "go"}]));
    assert_eq!(metadata["has_audio"], true);
    assert!(metadata["started_unix_ms"].as_u64().unwrap() > 1_600_000_000_000);

    client.send_json(json!({"v": 1, "id": 7, "op": "read", "since": "last_action", "fps": 2}));
    let (since_action, _) = blob(&client, 7);
    assert_eq!(split(&since_action).0["start_us"], 100_000);
    client.send_json(json!({"v": 1, "id": 8, "op": "read", "since": "last_mark", "fps": 2}));
    let (since_mark, _) = blob(&client, 8);
    assert_eq!(split(&since_mark).0["start_us"], mark_us);

    let stop = client.request(9, "stop", json!({}));
    assert_eq!(stop["ok"], true);
    assert_eq!(
        error_code(&client.request(10, "metadata", json!({}))),
        "not_recording"
    );
}

#[test]
fn action_events_carry_their_delivery_and_cursor_taken_is_counted() {
    let client = recording();
    std::thread::sleep(Duration::from_millis(400));
    let start = client.request(
        2,
        "event",
        json!({"kind": "action_start", "ago_us": 300_000, "label": "click",
               "delivery": "foreground", "bring_to_front": false}),
    );
    let end = client.request(
        3,
        "event",
        json!({"kind": "action_end", "delivery": "foreground"}),
    );
    let start_us = start["t_us"].as_u64().unwrap();
    let end_us = end["t_us"].as_u64().unwrap();
    assert!(end_us >= start_us + 300_000, "{start_us} {end_us}");
    assert_eq!(start["recording_id"], end["recording_id"]);
    let taken = client.request(
        4,
        "event",
        json!({"kind": "cursor_taken", "t_us": start_us, "label": "click"}),
    );
    assert_eq!(taken["kind"], "cursor_taken");
    let status = client.request(5, "status", json!({}));
    assert_eq!(status["cursor_taken"], 1);
    let events = client.request(6, "events", json!({"start_us": start_us}));
    let ours: Vec<&Value> = events["events"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|event| event["kind"] != "change" && event["kind"] != "audio_onset")
        .collect();
    assert_eq!(
        ours,
        [
            &json!({"t_us": start_us, "kind": "action_start", "label": "click",
                    "delivery": "foreground", "bring_to_front": false}),
            &json!({"t_us": start_us, "kind": "cursor_taken", "label": "click"}),
            &json!({"t_us": end_us, "kind": "action_end",
                    "delivery": "foreground", "bring_to_front": false}),
        ]
    );
}

#[test]
fn metadata_and_read_headers_map_frames_to_the_screen() {
    let client = recording();
    std::thread::sleep(Duration::from_millis(300));
    let expected = json!({
        "area": "monitor", "x": -1536, "y": 0, "width": 1536, "height": 864,
        "content": {"left": 0, "top": 0, "width": 768, "height": 432},
        "scale_x": 2.0, "scale_y": 2.0, "at_us": 0,
    });
    let metadata = client.request(2, "metadata", json!({}));
    assert_eq!(metadata["screen"], expected);
    client.send_json(json!({"v": 1, "id": 3, "op": "read", "start_us": 0, "fps": 2}));
    let (read, _) = blob(&client, 3);
    assert_eq!(split(&read).0["screen"], expected);
}

#[test]
fn a_second_start_is_busy_and_a_repeated_key_gets_the_first_result() {
    let client = recording();
    let again = client.request(2, "start", json!({"target": "test_pattern"}));
    assert_eq!(error_code(&again), "busy");
    let first = client.request(3, "mark", json!({"request_key": "mark-1"}));
    std::thread::sleep(Duration::from_millis(20));
    let second = client.request(4, "mark", json!({"request_key": "mark-1"}));
    assert_eq!(second["id"], 4);
    assert_eq!(second["t_us"], first["t_us"]);
}

#[test]
fn the_owner_is_reported_and_only_the_owner_stops_by_owner() {
    let client = TestClient::attached();
    let start = client.request(
        1,
        "start",
        json!({"target": "test_pattern", "owner": "conversation-a"}),
    );
    assert_eq!(start["ok"], true, "{start:?}");
    let status = client.request(2, "status", json!({}));
    assert_eq!(status["owner"], "conversation-a");
    let other = client.request(
        3,
        "start",
        json!({"target": "test_pattern", "owner": "conversation-b"}),
    );
    assert_eq!(error_code(&other), "not_owner");
    client.send_json(json!({"v": 1, "id": 4, "op": "read", "start_us": 0, "fps": 2}));
    let (read, _) = blob(&client, 4);
    assert_eq!(split(&read).0["owner"], "conversation-a");
    let refused = client.request(5, "stop", json!({"owner": "conversation-b"}));
    assert_eq!(error_code(&refused), "not_owner");
    assert_eq!(client.request(6, "status", json!({}))["recording"], true);
    let paused = client.request(
        7,
        "event",
        json!({"kind": "agent_paused", "duration_us": 0, "gave_up": false}),
    );
    assert_eq!(paused["kind"], "agent_paused");
    let stopped = client.request(8, "stop", json!({"owner": "conversation-a"}));
    assert_eq!(stopped["ok"], true, "{stopped:?}");
    assert_eq!(client.request(9, "status", json!({}))["recording"], false);
}

#[test]
fn a_request_that_names_another_recording_is_refused() {
    let client = recording();
    let id = client.request(1, "status", json!({}))["recording_id"].clone();
    assert_eq!(client.request(2, "stop", json!({}))["ok"], true);
    let next = client.request(3, "start", json!({"target": "test_pattern"}));
    assert_eq!(next["ok"], true, "{next:?}");
    let old = json!({"recording_id": id, "kind": "action_end", "start_us": 0, "fps": 1});
    for (index, op) in ["mark", "event", "metadata", "events", "read", "watch"]
        .into_iter()
        .enumerate()
    {
        let answer = client.request(10 + index as u32, op, old.clone());
        assert_eq!(error_code(&answer), "recording_changed", "{op}: {answer:?}");
    }
    let current = json!({"recording_id": next["recording_id"], "label": "here"});
    assert_eq!(client.request(20, "mark", current)["ok"], true);
    let bad = client.request(21, "mark", json!({"recording_id": 7}));
    assert_eq!(error_code(&bad), "bad_request");
}

#[test]
fn a_stop_that_names_an_ended_recording_leaves_the_running_one() {
    let client = TestClient::attached();
    let owned = json!({"target": "test_pattern", "owner": "conversation-a"});
    let first = client.request(1, "start", owned.clone());
    assert_eq!(client.request(2, "stop", json!({}))["ok"], true);
    let later = client.request(3, "start", owned);
    assert_eq!(later["ok"], true, "{later:?}");
    let old = json!({"owner": "conversation-a", "recording_id": first["recording_id"]});
    assert_eq!(
        error_code(&client.request(4, "stop", old)),
        "recording_changed"
    );
    assert_eq!(client.request(5, "status", json!({}))["recording"], true);
    let current = json!({"owner": "conversation-a", "recording_id": later["recording_id"]});
    let stopped = client.request(6, "stop", current);
    assert_eq!(stopped["recording_id"], later["recording_id"]);
}

#[test]
fn an_ended_recording_takes_no_marks_events_or_watches_and_no_source_is_live() {
    let client = recording();
    let recording = client.daemon.live().current().unwrap();
    assert_eq!(
        client.request(30, "mark", json!({"label": "early"}))["ok"],
        true
    );
    // The requests below follow the capture end at once, without waiting for the recording's
    // threads to stop.
    recording
        .timeline
        .capture_event(crate::capture::CaptureEvent {
            t_us: recording.clock.now_us(),
            kind: crate::capture::CaptureEventKind::Ended(crate::capture::EndReason::TargetClosed),
        });
    let status = client.request(1, "status", json!({}));
    assert_eq!(status["state"], "ended");
    assert_eq!(
        status["audio_sources"],
        json!([{"source": "system", "state": "ended"}])
    );
    for (index, (op, arguments)) in [
        ("mark", json!({"label": "late"})),
        ("event", json!({"kind": "action_start"})),
        ("watch", json!({"seconds": 1, "fps": 1})),
    ]
    .into_iter()
    .enumerate()
    {
        let answer = client.request(2 + index as u32, op, arguments);
        assert_eq!(error_code(&answer), "recording_ended", "{op}: {answer:?}");
    }
    let ended_us = recording.ended_us().unwrap();
    let events = client.request(9, "events", json!({"start_us": 0}));
    let events = events["events"].as_array().unwrap();
    assert!(
        events
            .iter()
            .all(|event| event["t_us"].as_u64() <= Some(ended_us)),
        "{events:?}"
    );
    assert_eq!(
        events.last().unwrap(),
        &json!({"t_us": ended_us, "kind": "capture_ended", "reason": "target_closed"})
    );
    let read = client.request(10, "metadata", json!({}));
    assert_eq!(read["duration_us"], ended_us);
}

/// Asks `client` for `status` until the recording has stopped.
fn wait_until_stopped(client: &TestClient) {
    let deadline = Instant::now() + Duration::from_secs(5);
    while client.request(20, "status", json!({}))["recording"] != false {
        assert!(Instant::now() < deadline, "the recording is still running");
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[test]
fn the_recording_stops_when_the_connection_that_started_it_ends() {
    let mut owner = recording();
    let other = owner.another();
    assert_eq!(other.request(1, "status", json!({}))["recording"], true);
    let recording_id = other.request(1, "status", json!({}))["recording_id"].clone();
    owner.disconnect();
    wait_until_stopped(&other);
    assert_eq!(
        other.request(4, "status", json!({}))["owner_left"],
        json!({"recording_id": recording_id})
    );
    assert_eq!(other.request(2, "hello", json!({}))["ok"], true);
    assert_eq!(
        error_code(&other.request(3, "stop", json!({}))),
        "not_recording"
    );
}

#[test]
fn the_recording_stops_when_the_client_that_started_it_releases_freerund() {
    let owner = recording();
    let other = owner.another();
    assert_eq!(owner.request(1, "release", json!({}))["ok"], true);
    owner.assert_closed();
    wait_until_stopped(&other);
    assert!(other.request(2, "status", json!({}))["owner_left"].is_object());
    let started = other.request(
        3,
        "start",
        json!({"target": "test_pattern", "audio_sources": [], "fps": 10}),
    );
    assert_eq!(started["ok"], true, "{started:?}");
    assert!(
        other
            .request(4, "status", json!({}))
            .get("owner_left")
            .is_none()
    );
}

#[test]
fn a_client_that_stops_reading_frees_its_read_slots_after_the_write_limit() {
    let owner = TestClient::handshake(TestClient::connect_with(|daemon| {
        daemon.with_write_limit(Duration::from_millis(300))
    }));
    let start = owner.request(
        1,
        "start",
        json!({"target": "test_pattern", "audio_sources": [], "fps": 30}),
    );
    assert_eq!(start["ok"], true, "{start:?}");
    wait_for_a_frame(&owner);
    let stalled = owner.another();
    stalled.stall();
    for id in 2..=3 {
        stalled.send_json(json!({"v": 1, "id": id, "op": "read", "start_us": 0, "fps": 2}));
    }
    let reads_taken = Instant::now() + Duration::from_secs(5);
    while owner.request(4, "status", json!({}))["reads"] != json!(crate::live::MAX_READS) {
        assert!(Instant::now() < reads_taken, "the stalled reads never ran");
        std::thread::sleep(Duration::from_millis(5));
    }
    let freed = Instant::now() + Duration::from_secs(5);
    while owner.request(5, "status", json!({}))["reads"] != 0 {
        assert!(
            Instant::now() < freed,
            "the stalled client still holds its read slots"
        );
        std::thread::sleep(Duration::from_millis(10));
    }
    owner.send_json(json!({"v": 1, "id": 6, "op": "read", "start_us": 0, "fps": 2}));
    let (read, _) = blob(&owner, 6);
    assert!(!read.data.is_empty());
    assert_eq!(owner.request(7, "status", json!({}))["recording"], true);
}

#[test]
fn an_owner_that_stops_reading_loses_its_connection_and_its_recording() {
    let owner = TestClient::handshake(TestClient::connect_with(|daemon| {
        daemon.with_write_limit(Duration::from_millis(300))
    }));
    let start = owner.request(
        1,
        "start",
        json!({"target": "test_pattern", "audio_sources": [], "fps": 30}),
    );
    assert_eq!(start["ok"], true, "{start:?}");
    let other = owner.another();
    owner.stall();
    owner.send_json(json!({"v": 1, "id": 2, "op": "status"}));
    wait_until_stopped(&other);
    assert_eq!(
        other.request(3, "status", json!({}))["owner_left"],
        json!({"recording_id": start["recording_id"]})
    );
}

/// A backend whose start waits until the test lets it go, then starts the test pattern, as a
/// start whose capture or audio is slow to open does.
struct SlowStart {
    entered: std::sync::mpsc::SyncSender<()>,
    go: std::sync::Mutex<std::sync::mpsc::Receiver<()>>,
}

impl Backend for SlowStart {
    fn start(&self, args: &StartArgs) -> Result<Recording, Failure> {
        let _ = self.entered.send(());
        let _ = self.go.lock().unwrap().recv_timeout(super::WAIT);
        PatternBackend.start(args)
    }
}

#[test]
fn a_start_whose_client_left_while_it_ran_is_stopped_when_it_returns() {
    let (entered_sender, entered) = std::sync::mpsc::sync_channel(1);
    let (go_sender, go) = std::sync::mpsc::channel();
    let backend = SlowStart {
        entered: entered_sender,
        go: std::sync::Mutex::new(go),
    };
    let mut owner = TestClient::handshake(TestClient::connect_with(|daemon| {
        daemon.with_backend(Box::new(backend))
    }));
    let other = owner.another();
    owner.send_json(json!({"v": 1, "id": 1, "op": "start", "target": "screen", "fps": 10}));
    entered.recv_timeout(super::WAIT).unwrap();
    owner.disconnect();
    go_sender.send(()).unwrap();
    wait_until_stopped(&other);
    assert!(other.request(2, "status", json!({}))["owner_left"].is_object());
}

#[test]
fn another_client_leaving_keeps_the_recording() {
    let owner = recording();
    let mut other = owner.another();
    other.disconnect();
    owner.wait_for_event(&DaemonEvent::ClientLeft);
    assert_eq!(owner.request(1, "status", json!({}))["recording"], true);
    let other = owner.another();
    assert_eq!(other.request(1, "release", json!({}))["ok"], true);
    owner.wait_for_event(&DaemonEvent::ClientLeft);
    assert_eq!(owner.request(2, "status", json!({}))["recording"], true);
}

#[test]
fn a_cancelled_watch_returns_promptly_with_what_it_saw() {
    let client = recording();
    let asked = Instant::now();
    client.send_json(json!({"v": 1, "id": 2, "op": "watch", "seconds": 10, "fps": 2}));
    std::thread::sleep(Duration::from_millis(1_200));
    let status = client.request(3, "status", json!({}));
    assert_eq!(
        (status["pending"].as_u64(), status["reads"].as_u64()),
        (Some(1), Some(1))
    );
    assert_eq!(status["recording"], true);
    client.send_json(json!({"v": 1, "id": 4, "op": "cancel", "request_id": 2}));
    let (watch, controls) = blob(&client, 2);
    assert!(
        asked.elapsed() < Duration::from_secs(4),
        "{:?}",
        asked.elapsed()
    );
    assert!(!watch.is_stopped);
    let (header, _) = split(&watch);
    assert_eq!(header["cancelled"], true);
    assert_eq!(header["ended_by"], "cancelled");
    assert!(!header["frames"].as_array().unwrap().is_empty());
    assert!(header["end_us"].as_u64().unwrap() < header["start_us"].as_u64().unwrap() + 3_000_000);
    let cancel = controls
        .into_iter()
        .find(|fields| fields["id"] == 4)
        .unwrap_or_else(|| client.next_fields());
    assert_eq!(cancel["found"], true);
}

#[test]
fn a_watch_until_an_event_ends_after_the_next_change() {
    let client = recording();
    let asked = Instant::now();
    client.send_json(json!({
        "v": 1, "id": 2, "op": "watch", "seconds": 5, "fps": 2, "until_event": true,
    }));
    let (watch, _) = blob(&client, 2);
    assert!(
        asked.elapsed() < Duration::from_millis(3_500),
        "{:?}",
        asked.elapsed()
    );
    let (header, _) = split(&watch);
    let ended_by = header["ended_by"].as_str().unwrap();
    assert!(
        ended_by == "change" || ended_by == "audio_onset",
        "{header:?}"
    );
    assert_eq!(header["event"]["kind"], ended_by);
}

#[test]
fn reads_past_the_limit_are_busy_and_bad_arguments_are_refused() {
    let client = recording();
    let far = client.request(
        2,
        "read",
        json!({"start_us": 0, "end_us": 60_000_000, "fps": 1}),
    );
    assert_eq!(error_code(&far), "bad_request");
    let no_mic = client.request(
        3,
        "read",
        json!({"start_us": 0, "fps": 1, "audio_sources": ["mic"]}),
    );
    assert_eq!(error_code(&no_mic), "bad_request");
    let no_mark = client.request(4, "read", json!({"since": "last_mark", "fps": 1}));
    assert_eq!(error_code(&no_mark), "out_of_range");
    for id in [5, 6] {
        client.send_json(json!({"v": 1, "id": id, "op": "watch", "seconds": 2, "fps": 1}));
    }
    std::thread::sleep(Duration::from_millis(100));
    let third = client.request(7, "read", json!({"start_us": 0, "fps": 1}));
    assert_eq!(error_code(&third), "busy");
    for seconds in [json!(0.4), json!(31), json!("5"), Value::Null] {
        let reply = client.request(8, "watch", json!({"seconds": seconds, "fps": 1}));
        assert_eq!(error_code(&reply), "bad_request");
    }
    let crop = client.request(
        9,
        "read",
        json!({"start_us": 0, "fps": 1, "crop": [0, 0, 1, 1]}),
    );
    assert_eq!(error_code(&crop), "unsupported");
}

#[test]
fn a_read_keeps_its_slot_until_its_blob_is_sent() {
    let (events, _events) = std::sync::mpsc::channel();
    let daemon = std::sync::Arc::new(crate::server::Daemon::new([5; 32], events));
    let (outbox, queued) = std::sync::mpsc::channel();
    let mut session = super::Session::new(std::sync::Arc::clone(&daemon), outbox);
    let request = |id: u32, fields: Value| {
        let mut fields = fields.as_object().cloned().unwrap();
        fields.insert("v".into(), json!(1));
        fields.insert("id".into(), json!(id));
        serde_json::to_vec(&Value::Object(fields)).unwrap()
    };
    session.handle(&request(
        1,
        json!({"op": "start", "target": "test_pattern", "fps": 30}),
    ));
    std::thread::sleep(Duration::from_millis(300));
    session.handle(&request(2, json!({"op": "read", "start_us": 0, "fps": 2})));
    // Nothing writes to the client here, so the finished blob waits, as for a slow client.
    let blob = loop {
        if let super::Outgoing::Blob(blob) = queued.recv_timeout(Duration::from_secs(5)).unwrap() {
            break blob;
        }
    };
    assert_eq!(daemon.live().reads_running(), 1);
    drop(blob);
    assert_eq!(daemon.live().reads_running(), 0);
    session.end();
}
