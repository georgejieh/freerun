//! Tests of a recording's end: capture ending and a stop set one end, at once and under the
//! timeline's lock, and nothing reported at or after it is kept.

use std::sync::mpsc;

use super::*;
use crate::audio::{AudioEvent, AudioEventKind};
use crate::timeline::{Entry, UserEvent};

fn end_capture_at(recording: &Recording, t_us: u64) {
    recording.timeline.capture_event(CaptureEvent {
        t_us,
        kind: CaptureEventKind::Ended(EndReason::TargetClosed),
    });
}

#[test]
fn publishing_the_capture_end_ends_the_recording_at_once() {
    let recording = silent_recording();
    end_capture_at(&recording, 1_000);
    assert_eq!(recording.ended_us(), Some(1_000));
    assert_eq!(recording.now_us(), 1_000);
    let status = recording.status();
    assert_eq!(status["state"], "ended");
    assert_eq!(status["reason"], "target_closed");
    assert_eq!(status["duration_us"], 1_000);
}

#[test]
fn reports_at_or_after_the_end_are_dropped_and_earlier_ones_kept() {
    let recording = silent_recording();
    end_capture_at(&recording, 1_000);
    let timeline = &recording.timeline;
    timeline.add_reported(900, Entry::Mark("before".into()));
    timeline.add_reported(1_000, Entry::Mark("at".into()));
    timeline.add_reported(1_500, Entry::User(UserEvent::Active));
    timeline.audio_progress(&mut vec![
        AudioEvent {
            t_us: 500,
            kind: AudioEventKind::Onset,
        },
        AudioEvent {
            t_us: 3_000,
            kind: AudioEventKind::Onset,
        },
    ]);
    timeline.unit_stored(2_000, 1.0);
    let names: Vec<(u64, &str)> = timeline
        .lock()
        .events_in(0, u64::MAX)
        .iter()
        .map(|event| (event.t_us, event.name()))
        .collect();
    assert_eq!(
        names,
        [
            (500, "audio_onset"),
            (900, "mark"),
            (1_000, "capture_ended")
        ]
    );
}

#[test]
fn hotkey_input_after_the_end_is_dropped() {
    let recording = Arc::new(silent_recording());
    end_capture_at(&recording, 1_000);
    let (sender, receiver) = mpsc::channel();
    sender.send(UserCommand::Mark { t_us: 800 }).unwrap();
    sender.send(UserCommand::Mark { t_us: 2_000 }).unwrap();
    sender.send(UserCommand::Active { t_us: 3_000 }).unwrap();
    drop(sender);
    let slot = controls::StopSlot {
        recording: Arc::new(Mutex::new(None)),
        last_user_stop: Arc::new(Mutex::new(None)),
    };
    controls::run(receiver, Arc::downgrade(&recording), slot);
    let state = recording.timeline.lock();
    let marks: Vec<u64> = state.marks().map(|(t_us, _)| *t_us).collect();
    assert_eq!(marks, [800]);
    assert!(
        state
            .events_in(0, u64::MAX)
            .iter()
            .all(|event| event.name() != "user_active")
    );
}

#[test]
fn a_capture_end_never_falls_before_an_entry_already_on_the_timeline() {
    let recording = silent_recording();
    let accepted = recording
        .timeline
        .add(5_000, Entry::Mark("accepted".into()));
    assert_eq!(accepted, Ok(()));
    end_capture_at(&recording, 4_000);
    assert_eq!(recording.ended_us(), Some(5_000));
    assert_eq!(recording.timeline.lock().capture_ended_us(), Some(5_000));
}

#[test]
fn a_stop_after_capture_ended_keeps_the_end_of_capture() {
    let recording = silent_recording();
    end_capture_at(&recording, 1_000);
    recording.stop().unwrap();
    assert_eq!(recording.ended_us(), Some(1_000));
    assert_eq!(recording.status()["state"], "ended");
}

#[test]
fn a_stop_ends_the_timeline_before_it_stops_capture() {
    let (entered, stop_entered) = mpsc::channel();
    let (finish, finished) = mpsc::channel();
    let recording = Arc::new(recording_of(Box::new(SlowToStop {
        entered,
        finish: finished,
    })));
    let stopper = Arc::clone(&recording);
    let stopping = std::thread::spawn(move || stopper.stop());
    stop_entered.recv_timeout(Duration::from_secs(5)).unwrap();
    let ended_us = recording
        .ended_us()
        .expect("the end is set before capture stops");
    assert_eq!(recording.timeline.lock().ended_us(), Some(ended_us));
    assert_eq!(recording.status()["state"], "stopped");
    end_capture_at(&recording, ended_us + 10);
    assert_eq!(recording.timeline.lock().capture_ended_us(), None);
    finish.send(()).unwrap();
    stopping.join().unwrap().unwrap();
    assert_eq!(recording.ended_us(), Some(ended_us));
}

/// Waits until `condition` holds, failing with `what` after five seconds.
fn wait_until(what: &str, condition: impl Fn() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(5);
    while !condition() {
        assert!(Instant::now() < deadline, "{what} never happened");
        std::thread::yield_now();
    }
}

/// Watches `recording` until an event, reports the event `report` adds once the watch waits,
/// stops the recording within the second the watch settles for, and returns the header.
fn watch_cut_short_after(report: impl FnOnce(&Recording, u64)) -> Map<String, Value> {
    let recording = Arc::new(silent_recording());
    let watcher = Arc::clone(&recording);
    let watching = std::thread::spawn(move || {
        let mut renew = StopSignal::new;
        let args = WatchArgs {
            duration_us: 10_000_000,
            until_event: true,
            frames: frames(2.0),
        };
        watch(&watcher, &args, Cancel::new(StopSignal::new(), &mut renew)).map(|out| header(&out))
    });
    // The watch holds the timeline once it waits on it, after it has checked that the
    // recording runs.
    wait_until("the watch waiting on the timeline", || {
        Arc::strong_count(&recording.timeline) > 1
    });
    report(&recording, recording.clock.now_us());
    recording.stop().unwrap();
    let header = watching.join().unwrap().unwrap();
    assert_eq!(header["end_us"], recording.ended_us().unwrap());
    header
}

#[test]
fn a_watch_cut_short_after_a_change_says_the_recording_ended_and_keeps_the_change() {
    let header = watch_cut_short_after(|recording, t_us| {
        recording.timeline.unit_stored(t_us, 1.0);
    });
    assert_eq!(header["ended_by"], "recording_ended");
    assert_eq!(header["event"]["kind"], "change");
}

#[test]
fn a_watch_cut_short_after_an_audio_onset_says_the_recording_ended_and_keeps_the_onset() {
    let header = watch_cut_short_after(|recording, t_us| {
        recording.timeline.audio_progress(&mut vec![AudioEvent {
            t_us,
            kind: AudioEventKind::Onset,
        }]);
    });
    assert_eq!(header["ended_by"], "recording_ended");
    assert_eq!(header["event"]["kind"], "audio_onset");
}
