//! Tests of the timeline: bursts, merging, rendering and waiting.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::Duration;

use serde_json::{Value, json};

use super::*;
use crate::audio::{AudioEventKind, AudioSource};
use crate::capture::{EndReason, PauseReason};

fn action(edge: ActionEdge, label: Option<String>) -> Action {
    Action {
        edge,
        label,
        delivery: None,
    }
}

#[test]
fn spikes_close_together_collapse_into_one_burst() {
    let timeline = Timeline::new();
    for (t_us, score) in [
        (0, 0.0),
        (100_000, 0.05),
        (133_000, 0.3),
        (166_000, 0.001),
        (900_000, 0.04),
        (2_500_000, 0.03),
    ] {
        timeline.unit_stored(t_us, score);
    }
    let events = timeline.lock().events_in(0, 10_000_000);
    let bursts: Vec<ChangeBurst> = events
        .iter()
        .filter_map(|event| match event.kind {
            EventKind::Change(burst) => Some(burst),
            _ => None,
        })
        .collect();
    assert_eq!(
        bursts,
        [
            ChangeBurst {
                start_us: 100_000,
                end_us: 900_000,
                peak_score: 0.3
            },
            ChangeBurst {
                start_us: 2_500_000,
                end_us: 2_500_000,
                peak_score: 0.03
            },
        ]
    );
    assert_eq!(timeline.lock().newest_unit_us(), Some(2_500_000));
}

#[test]
fn events_merge_in_time_order_within_the_range() {
    let timeline = Timeline::new();
    timeline.add_reported(300, Entry::Mark("b".into()));
    timeline.capture_event(CaptureEvent {
        t_us: 200,
        kind: CaptureEventKind::Resumed,
    });
    timeline.audio_progress(&mut vec![AudioEvent {
        t_us: 100,
        kind: AudioEventKind::Ended(AudioSource::Mic),
    }]);
    timeline.add_reported(250, Entry::Action(action(ActionEdge::Start, None)));
    timeline.add_reported(
        50,
        Entry::Action(action(ActionEdge::End, Some("click".into()))),
    );
    let state = timeline.lock();
    let names: Vec<(u64, &str)> = state
        .events_in(60, 1_000)
        .iter()
        .map(|event| (event.t_us, event.name()))
        .collect();
    assert_eq!(
        names,
        [
            (100, "audio_ended"),
            (200, "capture_resumed"),
            (250, "action_start"),
            (300, "mark"),
        ]
    );
    assert_eq!(state.last_action_start_us(), Some(250));
    assert_eq!(state.last_mark(), Some(&(300, "b".to_string())));
}

#[test]
fn events_render_their_fields() {
    let ended = Event {
        t_us: 5,
        kind: EventKind::Capture(CaptureEventKind::Ended(EndReason::TargetClosed)),
    };
    assert_eq!(
        ended.to_json(),
        json!({"t_us": 5, "kind": "capture_ended", "reason": "target_closed"})
    );
    let mark = Event {
        t_us: 7,
        kind: EventKind::Mark("here".into()),
    };
    assert_eq!(
        mark.to_json(),
        json!({"t_us": 7, "kind": "mark", "label": "here"})
    );
}

#[test]
fn actions_render_their_delivery_and_cursor_taken_its_label() {
    let start = Event {
        t_us: 9,
        kind: EventKind::Action(Action {
            edge: ActionEdge::Start,
            label: Some("click".into()),
            delivery: Some(Delivery {
                mode: DeliveryMode::Foreground,
                bring_to_front: true,
            }),
        }),
    };
    assert_eq!(
        start.to_json(),
        json!({"t_us": 9, "kind": "action_start", "label": "click",
               "delivery": "foreground", "bring_to_front": true})
    );
    let end = Event {
        t_us: 10,
        kind: EventKind::Action(action(ActionEdge::End, None)),
    };
    assert_eq!(end.to_json(), json!({"t_us": 10, "kind": "action_end"}));
    let taken = Event {
        t_us: 9,
        kind: EventKind::CursorTaken(Some("click".into())),
    };
    assert_eq!(
        taken.to_json(),
        json!({"t_us": 9, "kind": "cursor_taken", "label": "click"})
    );
}

#[test]
fn user_events_render_their_fields_and_never_a_key() {
    let render = |kind: UserEvent| {
        Event {
            t_us: 4,
            kind: EventKind::User(kind),
        }
        .to_json()
    };
    assert_eq!(
        render(UserEvent::Active),
        json!({"t_us": 4, "kind": "user_active"})
    );
    assert_eq!(
        render(UserEvent::Stop(StopTrigger::DoubleEscape)),
        json!({"t_us": 4, "kind": "user_stop", "trigger": "double_esc"})
    );
    assert_eq!(
        render(UserEvent::HotkeyFailed {
            action: HotkeyAction::Stop,
            keys: "ctrl+alt+shift+x".into(),
        }),
        json!({"t_us": 4, "kind": "hotkey_failed", "action": "stop",
               "keys": "ctrl+alt+shift+x"})
    );
}

#[test]
fn user_events_are_listed_in_time_order_after_the_others() {
    let timeline = Timeline::new();
    timeline.add_reported(300, Entry::User(UserEvent::Stop(StopTrigger::Hotkey)));
    timeline.add_reported(100, Entry::User(UserEvent::Active));
    timeline.add_reported(100, Entry::Mark("hotkey".into()));
    let names: Vec<(u64, &str)> = timeline
        .lock()
        .events_in(0, 1_000)
        .iter()
        .map(|event| (event.t_us, event.name()))
        .collect();
    assert_eq!(
        names,
        [(100, "mark"), (100, "user_active"), (300, "user_stop")]
    );
}

#[test]
fn agent_pauses_render_their_duration_and_whether_they_gave_up() {
    let timeline = Timeline::new();
    let pause = |duration_us, gave_up| AgentPause {
        duration_us,
        gave_up,
    };
    timeline.add_reported(900, Entry::AgentPaused(pause(10_000_000, true), None));
    timeline.add_reported(
        300,
        Entry::AgentPaused(pause(1_200_000, false), Some("click".into())),
    );
    timeline.add_reported(300, Entry::CursorTaken(None));
    let events: Vec<Value> = timeline
        .lock()
        .events_in(0, 1_000)
        .iter()
        .map(Event::to_json)
        .collect();
    assert_eq!(
        events,
        [
            json!({"t_us": 300, "kind": "cursor_taken"}),
            json!({"t_us": 300, "kind": "agent_paused", "duration_us": 1_200_000,
                   "gave_up": false, "label": "click"}),
            json!({"t_us": 900, "kind": "agent_paused", "duration_us": 10_000_000,
                   "gave_up": true}),
        ]
    );
}

#[test]
fn cursor_taken_events_are_counted_and_listed_in_time_order() {
    let timeline = Timeline::new();
    timeline.add_reported(500, Entry::CursorTaken(None));
    timeline.add_reported(200, Entry::CursorTaken(Some("key".into())));
    timeline.add_reported(200, Entry::Action(action(ActionEdge::Start, None)));
    let state = timeline.lock();
    assert_eq!(state.cursor_taken_count(), 2);
    let names: Vec<(u64, &str)> = state
        .events_in(0, 1_000)
        .iter()
        .map(|event| (event.t_us, event.name()))
        .collect();
    assert_eq!(
        names,
        [
            (200, "action_start"),
            (200, "cursor_taken"),
            (500, "cursor_taken")
        ]
    );
}

#[test]
fn capture_state_follows_the_newest_pause_resume_or_end() {
    let timeline = Timeline::new();
    assert_eq!(timeline.lock().capture_state(), CaptureState::Running);
    timeline.capture_event(CaptureEvent {
        t_us: 1,
        kind: CaptureEventKind::Paused(PauseReason::Minimised),
    });
    assert_eq!(
        timeline.lock().capture_state(),
        CaptureState::Paused(PauseReason::Minimised)
    );
    timeline.capture_event(CaptureEvent {
        t_us: 2,
        kind: CaptureEventKind::Resumed,
    });
    assert_eq!(timeline.lock().capture_state(), CaptureState::Running);
}

#[test]
fn first_activity_is_the_earlier_of_a_burst_and_an_onset() {
    let timeline = Timeline::new();
    timeline.unit_stored(500, 0.5);
    timeline.audio_progress(&mut vec![AudioEvent {
        t_us: 400,
        kind: AudioEventKind::Onset,
    }]);
    let state = timeline.lock();
    assert_eq!(
        state.first_activity_from(0).map(|event| event.t_us),
        Some(400)
    );
    assert_eq!(
        state.first_activity_from(450).map(|event| event.t_us),
        Some(500)
    );
    assert!(state.first_activity_from(501).is_none());
}

#[test]
fn a_wait_ends_on_a_report_on_a_stop_or_at_its_deadline() {
    let timeline = Arc::new(Timeline::new());
    let reporter = Arc::clone(&timeline);
    let feeder = thread::spawn(move || {
        thread::sleep(Duration::from_millis(20));
        reporter.unit_stored(1_000, 0.0);
    });
    let end = timeline.wait(
        Instant::now() + Duration::from_secs(5),
        None,
        || false,
        |state| state.newest_unit_us().is_some(),
    );
    assert_eq!(end, WaitEnd::Done);
    feeder.join().unwrap();

    let stopped = Arc::new(AtomicBool::new(false));
    let stopper = Arc::clone(&stopped);
    let waker = Arc::clone(&timeline);
    let stopping = thread::spawn(move || {
        thread::sleep(Duration::from_millis(20));
        stopper.store(true, Ordering::SeqCst);
        waker.notify();
    });
    let started = Instant::now();
    let end = timeline.wait(
        Instant::now() + Duration::from_secs(5),
        None,
        || stopped.load(Ordering::SeqCst),
        |_| false,
    );
    assert_eq!(end, WaitEnd::Stopped);
    assert!(started.elapsed() < Duration::from_secs(2));
    stopping.join().unwrap();

    let started = Instant::now();
    let end = timeline.wait(
        Instant::now() + Duration::from_millis(30),
        None,
        || false,
        |_| false,
    );
    assert_eq!(end, WaitEnd::TimedOut);
    assert!(started.elapsed() >= Duration::from_millis(30));
}

#[test]
fn capture_ends_once_and_the_first_end_stands() {
    let timeline = Timeline::new();
    assert_eq!(timeline.end_capture(500, EndReason::TargetClosed), 500);
    assert_eq!(timeline.end_capture(900, EndReason::CaptureFailed), 500);
    let state = timeline.lock();
    let ended: Vec<_> = state
        .capture_events()
        .map(|event| (event.t_us, event.kind))
        .collect();
    assert_eq!(
        ended,
        [(500, CaptureEventKind::Ended(EndReason::TargetClosed))]
    );
}

#[test]
fn a_request_entry_is_refused_once_the_timeline_has_ended() {
    let timeline = Timeline::new();
    assert_eq!(timeline.add(100, Entry::Mark("before".into())), Ok(()));
    assert_eq!(timeline.end(400), 400);
    assert_eq!(timeline.add(300, Entry::Mark("late".into())), Err(400));
    assert_eq!(timeline.end_capture(500, EndReason::TargetClosed), 400);
    let state = timeline.lock();
    assert_eq!(state.marks().count(), 1);
    assert_eq!(state.capture_ended_us(), None);
}
