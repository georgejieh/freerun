//! Tests of parsing the recording ops' arguments.

use serde_json::json;

use super::*;

fn fields(value: Value) -> Map<String, Value> {
    value.as_object().cloned().unwrap()
}

#[test]
fn targets_parse_from_text() {
    assert_eq!(parse_target("screen").unwrap(), TargetSpec::Screen);
    assert_eq!(parse_target("monitor:1").unwrap(), TargetSpec::Monitor(1));
    assert_eq!(
        parse_target("window:0x1f").unwrap(),
        TargetSpec::Window(0x1f)
    );
    assert_eq!(parse_target("window:42").unwrap(), TargetSpec::Window(42));
    for text in ["", "monitor:", "window:0", "window:zz", "app:x", "screen:1"] {
        assert!(parse_target(text).is_err(), "{text}");
    }
}

#[test]
fn start_defaults_to_the_screen_without_audio() {
    let start = parse_start(&Map::new()).unwrap();
    assert_eq!(start.target, TargetSpec::Screen);
    assert!(start.audio_sources.is_empty());
    assert_eq!(start.fps, 30);
    assert_eq!(start.controls, crate::live::controls::Controls::default());
    let start = parse_start(&fields(json!({"hotkey_stop": "ctrl+alt+shift+x"}))).unwrap();
    assert!(start.controls.stop.is_some());
    assert!(parse_start(&fields(json!({"hotkey_stop": "ctrl+f12"}))).is_err());
    let start = parse_start(&fields(
        json!({"audio_sources": ["mic", "system", "mic"], "fps": 15}),
    ))
    .unwrap();
    assert_eq!(start.audio_sources, [AudioSource::Mic, AudioSource::System]);
    assert_eq!(start.fps, 15);
    assert!(parse_start(&fields(json!({"audio_sources": ["speakers"]}))).is_err());
    assert!(parse_start(&fields(json!({"fps": 0}))).is_err());
}

#[test]
fn an_explicit_null_target_or_excluded_apps_is_refused() {
    for request in [json!({"target": null}), json!({"excluded_apps": null})] {
        let failure = parse_start(&fields(request.clone())).unwrap_err();
        assert_eq!(failure.code, ErrorCode::BadRequest, "{request}");
        let name = request.as_object().unwrap().keys().next().unwrap().clone();
        assert!(failure.message.contains(&name), "{}", failure.message);
    }
}

#[test]
fn a_read_takes_a_start_or_since_but_not_both() {
    let read = parse_read(&fields(json!({"start_us": 5, "end_us": 9, "fps": 2})), 768).unwrap();
    assert_eq!(read.start, ReadStart::At(5));
    assert_eq!(read.end_us, Some(9));
    assert_eq!(read.frames.max_frames, MAX_FRAMES);
    assert!(!read.frames.skip_unchanged);
    let since = parse_read(&fields(json!({"since": "last_action", "fps": 2})), 768).unwrap();
    assert_eq!(since.start, ReadStart::LastAction);
    for bad_read in [
        json!({"fps": 2}),
        json!({"start_us": 5, "since": "last_mark", "fps": 2}),
        json!({"since": "yesterday", "fps": 2}),
        json!({"start_us": 9, "end_us": 9, "fps": 2}),
        json!({"start_us": 0, "fps": 0}),
        json!({"start_us": 0, "fps": 61}),
        json!({"start_us": 0, "fps": 2, "max_frames": 51}),
        json!({"start_us": -1, "fps": 2}),
    ] {
        let error = parse_read(&fields(bad_read.clone()), 768).unwrap_err();
        assert_eq!(error.code, ErrorCode::BadRequest, "{bad_read}");
    }
}

#[test]
fn crop_and_other_sizes_need_the_full_resolution_tier() {
    for read in [
        json!({"start_us": 0, "fps": 2, "crop": [0, 0, 0.5, 0.5]}),
        json!({"start_us": 0, "fps": 2, "size": 1280}),
        json!({"start_us": 0, "fps": 2, "size": 384}),
    ] {
        let error = parse_read(&fields(read), 768).unwrap_err();
        assert_eq!(error.code, ErrorCode::Unsupported);
        assert!(error.message.contains("full-resolution tier"));
    }
    assert!(parse_read(&fields(json!({"start_us": 0, "fps": 2, "size": 768})), 768).is_ok());
}

#[test]
fn watch_seconds_are_bounded() {
    let watch = parse_watch(&fields(json!({"seconds": 1.5, "fps": 4})), 768).unwrap();
    assert_eq!(watch.duration_us, 1_500_000);
    assert!(!watch.until_event);
    for seconds in [json!(0.4), json!(31), json!("5"), Value::Null] {
        let watch = fields(json!({"seconds": seconds, "fps": 2}));
        assert_eq!(
            parse_watch(&watch, 768).unwrap_err().code,
            ErrorCode::BadRequest
        );
    }
}

#[test]
fn action_events_take_a_delivery_and_bring_to_front_only_in_the_foreground() {
    let foreground =
        json!({"kind": "action_start", "delivery": "foreground", "bring_to_front": true});
    assert_eq!(
        parse_event(&fields(foreground)).unwrap().entry,
        EventEntry::Action(
            ActionEdge::Start,
            Some(Delivery {
                mode: DeliveryMode::Foreground,
                bring_to_front: true
            })
        )
    );
    let background = json!({"kind": "action_end", "delivery": "background"});
    assert_eq!(
        parse_event(&fields(background)).unwrap().entry,
        EventEntry::Action(
            ActionEdge::End,
            Some(Delivery {
                mode: DeliveryMode::Background,
                bring_to_front: false
            })
        )
    );
    for refused in [
        json!({"kind": "action_start", "delivery": "background", "bring_to_front": true}),
        json!({"kind": "action_start", "bring_to_front": false}),
        json!({"kind": "action_start", "delivery": "sideways"}),
        json!({"kind": "cursor_taken", "delivery": "foreground"}),
    ] {
        assert_eq!(
            parse_event(&fields(refused.clone())).unwrap_err().code,
            ErrorCode::BadRequest,
            "{refused}"
        );
    }
}

#[test]
fn marks_and_events_check_their_kind_and_label() {
    let mark = parse_mark(&fields(json!({"label": "here"}))).unwrap();
    assert_eq!(
        (mark.entry, mark.time, mark.label.as_deref()),
        (EventEntry::Mark, EventTime::Now, Some("here"))
    );
    let event = parse_event(&fields(json!({"kind": "action_end", "t_us": 3}))).unwrap();
    assert_eq!(event.entry, EventEntry::Action(ActionEdge::End, None));
    assert_eq!(event.time, EventTime::At(3));
    let taken = parse_event(&fields(json!({"kind": "cursor_taken", "ago_us": 40}))).unwrap();
    assert_eq!(
        (taken.entry, taken.time),
        (EventEntry::CursorTaken, EventTime::Ago(40))
    );
    assert!(parse_event(&fields(json!({"kind": "jump"}))).is_err());
    let both = json!({"kind": "action_start", "t_us": 3, "ago_us": 4});
    assert!(parse_event(&fields(both)).is_err());
    let long = "x".repeat(MAX_LABEL_CHARS + 1);
    assert!(parse_mark(&fields(json!({"label": long}))).is_err());
}

#[test]
fn agent_paused_events_need_a_duration_and_take_gave_up() {
    let paused = parse_event(&fields(
        json!({"kind": "agent_paused", "ago_us": 1_500_000, "duration_us": 1_500_000,
               "gave_up": true, "label": "click"}),
    ))
    .unwrap();
    assert_eq!(
        (paused.entry, paused.time, paused.label.as_deref()),
        (
            EventEntry::AgentPaused(AgentPause {
                duration_us: 1_500_000,
                gave_up: true
            }),
            EventTime::Ago(1_500_000),
            Some("click")
        )
    );
    let waited = parse_event(&fields(json!({"kind": "agent_paused", "duration_us": 0}))).unwrap();
    assert_eq!(
        waited.entry,
        EventEntry::AgentPaused(AgentPause {
            duration_us: 0,
            gave_up: false
        })
    );
    for refused in [
        json!({"kind": "agent_paused"}),
        json!({"kind": "agent_paused", "duration_us": -1}),
        json!({"kind": "agent_paused", "duration_us": 5, "gave_up": "yes"}),
        json!({"kind": "agent_paused", "duration_us": 5, "delivery": "foreground"}),
    ] {
        assert_eq!(
            parse_event(&fields(refused.clone())).unwrap_err().code,
            ErrorCode::BadRequest,
            "{refused}"
        );
    }
}

#[test]
fn start_and_stop_take_an_owner_of_bounded_text() {
    assert_eq!(parse_start(&Map::new()).unwrap().owner, None);
    let start = parse_start(&fields(json!({"owner": "conversation-a"}))).unwrap();
    assert_eq!(start.owner.as_deref(), Some("conversation-a"));
    let long = "x".repeat(MAX_OWNER_BYTES + 1);
    for refused in [
        json!({"owner": null}),
        json!({"owner": ""}),
        json!({"owner": 7}),
        json!({"owner": long}),
    ] {
        assert_eq!(
            parse_owner(&fields(refused.clone())).unwrap_err().code,
            ErrorCode::BadRequest,
            "{refused}"
        );
        assert!(parse_start(&fields(refused)).is_err());
    }
}

#[test]
fn a_stop_takes_a_recording_id_of_non_empty_text() {
    assert_eq!(parse_recording_id(&Map::new()).unwrap(), None);
    let named = parse_recording_id(&fields(json!({"recording_id": "0123"}))).unwrap();
    assert_eq!(named.as_deref(), Some("0123"));
    for refused in [
        json!({"recording_id": null}),
        json!({"recording_id": ""}),
        json!({"recording_id": 7}),
    ] {
        assert_eq!(
            parse_recording_id(&fields(refused.clone()))
                .unwrap_err()
                .code,
            ErrorCode::BadRequest,
            "{refused}"
        );
    }
}
