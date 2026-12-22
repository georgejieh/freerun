"""Tests for turning freerund's timeline events into header lines."""

import pytest
from freerun.plugin.timeline import MAX_LISTED, TimelineEvent, parse_events, timeline_lines


def test_events_parse_with_the_fields_of_their_kind() -> None:
    answer = {
        "events": [
            {"t_us": 5, "kind": "mark", "label": "go"},
            {"t_us": 6, "kind": "change", "end_us": 9, "peak_score": 0.25},
            {"t_us": 7, "kind": "audio_lost", "source": "mic", "reason": "device_lost"},
            {"t_us": 8, "kind": "capture_resized", "width": 800, "height": 600},
        ]
    }
    assert parse_events(answer) == (
        TimelineEvent(5, "mark", label="go"),
        TimelineEvent(6, "change", end_us=9, peak_score=0.25),
        TimelineEvent(7, "audio_lost", source="mic", reason="device_lost"),
        TimelineEvent(8, "capture_resized", width=800, height=600),
    )


@pytest.mark.parametrize(
    "answer",
    [{}, {"events": {}}, {"events": [{"kind": "mark"}]}, {"events": [{"t_us": "1", "kind": "x"}]}],
)
def test_a_malformed_events_answer_is_refused(answer: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="event"):
        parse_events(answer)


def test_each_kind_of_event_gets_one_line_in_a_fixed_order() -> None:
    events = [
        TimelineEvent(500_000, "audio_onset"),
        TimelineEvent(1_000_000, "action_start", label="click"),
        TimelineEvent(1_200_000, "change", end_us=1_900_000, peak_score=0.4),
        TimelineEvent(1_500_000, "action_end"),
        TimelineEvent(2_000_000, "capture_paused", reason="minimised"),
        TimelineEvent(2_000_000, "mark", label="here"),
        TimelineEvent(3_000_000, "capture_resumed"),
        TimelineEvent(3_100_000, "audio_lost", source="system", reason="device_changed"),
        TimelineEvent(3_200_000, "audio_reopened", source="system"),
        TimelineEvent(4_000_000, "capture_excluded", windows=2),
        TimelineEvent(4_500_000, "capture_ended", reason="target_closed"),
        TimelineEvent(5_000_000, "something_new"),
    ]
    assert timeline_lines(events) == [
        "Marks: 'here' at 2.00 s.",
        "Agent actions: started at 1.00 s (click); ended at 1.50 s.",
        "Screen changes: 1.20 to 1.90 s (peak 0.40).",
        "Sounds start at: 0.50 s.",
        "Capture: paused at 2.00 s (minimised); resumed at 3.00 s; 2 windows excluded by their "
        "apps at 4.00 s; ended at 4.50 s (target_closed).",
        "Audio sources: system lost at 3.10 s (device_changed); system reopened at 3.20 s.",
    ]


def test_a_single_spike_shows_one_time_and_an_unlabelled_mark_its_time() -> None:
    events = [TimelineEvent(1_000_000, "change", end_us=1_000_000), TimelineEvent(2, "mark")]
    assert timeline_lines(events) == ["Marks: 0.00 s.", "Screen changes: 1.00 s."]


def test_a_long_list_counts_what_it_leaves_out() -> None:
    events = [TimelineEvent(index * 100_000, "audio_onset") for index in range(MAX_LISTED + 3)]
    (line,) = timeline_lines(events)
    assert line.endswith("; 1.90 s; and 3 more.")


def test_no_events_give_no_lines() -> None:
    assert timeline_lines([]) == []


def test_actions_show_their_delivery_and_cursor_taken_gets_its_own_line() -> None:
    answer = {
        "events": [
            {"t_us": 1_000_000, "kind": "action_start", "label": "computer_use click",
             "delivery": "foreground", "bring_to_front": True},
            {"t_us": 1_000_000, "kind": "cursor_taken", "label": "computer_use click"},
            {"t_us": 1_400_000, "kind": "action_end", "delivery": "background",
             "bring_to_front": False},
        ]
    }  # fmt: skip
    events = parse_events(answer)
    assert events[0] == TimelineEvent(
        1_000_000, "action_start", label="computer_use click", delivery="foreground",
        bring_to_front=True,
    )  # fmt: skip
    assert timeline_lines(events) == [
        "Agent actions: started at 1.00 s (computer_use click, foreground, brought to front); "
        "ended at 1.40 s (background).",
        "Foreground input took the user's cursor and focus at: 1.00 s (computer_use click).",
    ]


def test_user_events_and_blacked_out_windows_get_their_lines() -> None:
    answer = {
        "events": [
            {"t_us": 0, "kind": "hotkey_failed", "action": "stop", "keys": "ctrl+alt+shift+x"},
            {"t_us": 300_000, "kind": "capture_blacked_out", "windows": 2},
            {"t_us": 1_000_000, "kind": "user_active"},
            {"t_us": 4_000_000, "kind": "user_stop", "trigger": "double_esc"},
        ]
    }
    events = parse_events(answer)
    assert events[0] == TimelineEvent(0, "hotkey_failed", action="stop", keys="ctrl+alt+shift+x")
    assert events[3].trigger == "double_esc"
    assert timeline_lines(events) == [
        "The user: stop hotkey ctrl+alt+shift+x could not be registered at 0.00 s; input after "
        "a pause at 1.00 s; stopped the recording with two Esc presses at 4.00 s.",
        "Capture: 2 windows of excluded apps blacked out from 0.30 s.",
    ]


def test_a_hotkey_stop_is_named_as_such() -> None:
    events = (TimelineEvent(2_000_000, "user_stop", trigger="hotkey"),)
    assert timeline_lines(events) == [
        "The user: stopped the recording with the stop hotkey at 2.00 s."
    ]


def test_agent_pauses_say_how_long_they_waited_and_whether_they_gave_up() -> None:
    answer = {
        "events": [
            {"t_us": 2_000_000, "kind": "agent_paused", "duration_us": 1_300_000,
             "gave_up": False, "label": "computer_use click at (10, 20)"},
            {"t_us": 6_000_000, "kind": "agent_paused", "duration_us": 10_000_000,
             "gave_up": True},
            {"t_us": 2_100_000, "kind": "user_active"},
        ]
    }  # fmt: skip
    events = parse_events(answer)
    assert events[1] == TimelineEvent(
        6_000_000, "agent_paused", duration_us=10_000_000, gave_up=True
    )
    assert timeline_lines(events) == [
        "Agent actions waited while the user was active: from 2.00 s for 1.30 s "
        "(computer_use click at (10, 20)); from 6.00 s for 10.00 s, then gave up.",
        "The user: input after a pause at 2.10 s.",
    ]
