"""The events of a recording's timeline, parsed from freerund's `events` answer, as header lines.

Times on the wire are microseconds on the recording clock, which starts at 0 when the recording
starts; the lines give them in seconds from that start.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# Most events of one kind a line lists; the rest are counted.
MAX_LISTED = 20
CAPTURE_KINDS = frozenset(
    {
        "capture_paused",
        "capture_resumed",
        "capture_ended",
        "capture_resized",
        "capture_excluded",
        "capture_blacked_out",
    }
)
USER_KINDS = frozenset({"user_active", "user_stop", "hotkey_failed"})
AUDIO_STATE_KINDS = frozenset(
    {"audio_lost", "audio_reopened", "audio_discontinuity", "audio_ended"}
)


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    """One event of a recording's timeline at `t_us`.

    Which fields are set depends on `kind`: `label` for a mark, an action event,
    `cursor_taken` or `agent_paused`, `duration_us` and `gave_up` for `agent_paused`,
    `delivery` and `bring_to_front` for an action event whose delivery is known, `source` and
    `reason` for an audio event, `reason` for a capture pause or end, `end_us` and `peak_score`
    for a change burst, `width` and `height` for `capture_resized`, `windows` for
    `capture_excluded` and `capture_blacked_out`, `trigger` for `user_stop`, and `action` and
    `keys` for `hotkey_failed`.
    """

    t_us: int
    kind: str
    label: str | None = None
    source: str | None = None
    reason: str | None = None
    end_us: int | None = None
    peak_score: float | None = None
    width: int | None = None
    height: int | None = None
    windows: int | None = None
    delivery: str | None = None
    bring_to_front: bool | None = None
    trigger: str | None = None
    action: str | None = None
    keys: str | None = None
    duration_us: int | None = None
    gave_up: bool | None = None


def _optional_int(entry: Mapping[str, object], name: str) -> int | None:
    value = entry.get(name)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"event field `{name}` is not a whole number: {value!r}")
    return value


def _optional_text(entry: Mapping[str, object], name: str) -> str | None:
    value = entry.get(name)
    return None if value is None else str(value)


def parse_events(answer: Mapping[str, object]) -> tuple[TimelineEvent, ...]:
    """The events in an `events` answer. Raises ValueError for a malformed one."""
    entries = answer.get("events")
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("the `events` answer holds no list of events")
    events = []
    for entry in entries:
        t_us = _optional_int(entry, "t_us")
        if t_us is None or not isinstance(entry.get("kind"), str):
            raise ValueError(f"an event without a time or kind: {entry!r}")
        peak = entry.get("peak_score")
        bring_to_front = entry.get("bring_to_front")
        gave_up = entry.get("gave_up")
        events.append(
            TimelineEvent(
                t_us=t_us,
                kind=str(entry["kind"]),
                label=_optional_text(entry, "label"),
                source=_optional_text(entry, "source"),
                reason=_optional_text(entry, "reason"),
                end_us=_optional_int(entry, "end_us"),
                peak_score=float(peak) if isinstance(peak, int | float) else None,
                width=_optional_int(entry, "width"),
                height=_optional_int(entry, "height"),
                windows=_optional_int(entry, "windows"),
                delivery=_optional_text(entry, "delivery"),
                bring_to_front=bring_to_front if isinstance(bring_to_front, bool) else None,
                trigger=_optional_text(entry, "trigger"),
                action=_optional_text(entry, "action"),
                keys=_optional_text(entry, "keys"),
                duration_us=_optional_int(entry, "duration_us"),
                gave_up=gave_up if isinstance(gave_up, bool) else None,
            )
        )
    return tuple(events)


def seconds(t_us: int) -> str:
    """`t_us` as seconds with two decimals and the unit."""
    return f"{t_us / 1_000_000:.2f} s"


def listed(title: str, items: Sequence[str]) -> str:
    """`title`, then the first `MAX_LISTED` items and a count of the rest."""
    shown = "; ".join(items[:MAX_LISTED])
    rest = len(items) - MAX_LISTED
    more = f"; and {rest} more" if rest > 0 else ""
    return f"{title}: {shown}{more}."


def mark_item(event: TimelineEvent) -> str:
    """A mark in a list of marks."""
    return f"{event.label!r} at {seconds(event.t_us)}" if event.label else seconds(event.t_us)


def action_item(event: TimelineEvent) -> str:
    """An `action_start` or `action_end` in a list of agent actions, with its delivery."""
    edge = "started" if event.kind == "action_start" else "ended"
    details = [event.label] if event.label else []
    if event.delivery:
        details.append(event.delivery)
    if event.bring_to_front:
        details.append("brought to front")
    detail = f" ({', '.join(details)})" if details else ""
    return f"{edge} at {seconds(event.t_us)}{detail}"


def cursor_taken_item(event: TimelineEvent) -> str:
    """A `cursor_taken` event in a list of them."""
    label = f" ({event.label})" if event.label else ""
    return f"{seconds(event.t_us)}{label}"


def pause_item(event: TimelineEvent) -> str:
    """An `agent_paused` event in the list of agent actions that waited for the user."""
    waited = f" for {seconds(event.duration_us)}" if event.duration_us is not None else ""
    outcome = ", then gave up" if event.gave_up else ""
    label = f" ({event.label})" if event.label else ""
    return f"from {seconds(event.t_us)}{waited}{outcome}{label}"


def change_item(event: TimelineEvent) -> str:
    """A change burst in a list of screen changes."""
    span = seconds(event.t_us)
    if event.end_us is not None and event.end_us > event.t_us:
        span = f"{event.t_us / 1_000_000:.2f} to {seconds(event.end_us)}"
    peak = f" (peak {event.peak_score:.2f})" if event.peak_score is not None else ""
    return f"{span}{peak}"


def capture_item(event: TimelineEvent) -> str:
    """A capture event in a list of capture events."""
    at = seconds(event.t_us)
    reason = f" ({event.reason})" if event.reason else ""
    match event.kind:
        case "capture_paused":
            return f"paused at {at}{reason}"
        case "capture_resumed":
            return f"resumed at {at}"
        case "capture_ended":
            return f"ended at {at}{reason}"
        case "capture_resized":
            return f"resized to {event.width}x{event.height} at {at}"
        case "capture_blacked_out":
            return f"{event.windows} windows of excluded apps blacked out from {at}"
        case _:
            return f"{event.windows} windows excluded by their apps at {at}"


def user_item(event: TimelineEvent) -> str:
    """A user event in the list of what the user did."""
    at = seconds(event.t_us)
    match event.kind:
        case "user_active":
            return f"input after a pause at {at}"
        case "user_stop":
            how = "two Esc presses" if event.trigger == "double_esc" else "the stop hotkey"
            return f"stopped the recording with {how} at {at}"
        case _:
            return f"{event.action} hotkey {event.keys} could not be registered at {at}"


def audio_item(event: TimelineEvent) -> str:
    """An audio event other than an onset in a list of audio events."""
    what = event.kind.removeprefix("audio_")
    reason = f" ({event.reason})" if event.reason else ""
    return f"{event.source or 'audio'} {what} at {seconds(event.t_us)}{reason}"


def timeline_lines(events: Sequence[TimelineEvent]) -> list[str]:
    """The header lines for `events`, one per kind present.

    The lines come in this order: marks, agent actions, foreground input that took the user's
    cursor, agent actions that waited for the user, the user's own input and hotkeys, screen
    changes, sounds starting, capture, then audio sources. Event kinds freerun does not know are
    left out.
    """
    marks = [mark_item(event) for event in events if event.kind == "mark"]
    actions = [
        action_item(event) for event in events if event.kind in {"action_start", "action_end"}
    ]
    taken = [cursor_taken_item(event) for event in events if event.kind == "cursor_taken"]
    paused = [pause_item(event) for event in events if event.kind == "agent_paused"]
    user = [user_item(event) for event in events if event.kind in USER_KINDS]
    changes = [change_item(event) for event in events if event.kind == "change"]
    onsets = [seconds(event.t_us) for event in events if event.kind == "audio_onset"]
    capture = [capture_item(event) for event in events if event.kind in CAPTURE_KINDS]
    audio = [audio_item(event) for event in events if event.kind in AUDIO_STATE_KINDS]
    lines = []
    if marks:
        lines.append(listed("Marks", marks))
    if actions:
        lines.append(listed("Agent actions", actions))
    if taken:
        lines.append(listed("Foreground input took the user's cursor and focus at", taken))
    if paused:
        lines.append(listed("Agent actions waited while the user was active", paused))
    if user:
        lines.append(listed("The user", user))
    if changes:
        lines.append(listed("Screen changes", changes))
    if onsets:
        lines.append(listed("Sounds start at", onsets))
    if capture:
        lines.append(listed("Capture", capture))
    if audio:
        lines.append(listed("Audio sources", audio))
    return lines
