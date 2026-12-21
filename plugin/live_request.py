"""Live reads and watches from the model's arguments, and the settings a start passes on.

The model gives times in seconds from the start of the recording; freerund takes microseconds on
the recording clock, which starts at 0 with the recording, so a time converts by its unit alone.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass

from .budget import route_audio_note
from .read_request import parse_modalities
from .route import Route
from .settings import AUDIO_SOURCES, Settings

SINCE = ("last_mark", "last_action")
# How far back a read with neither a start nor `since` goes from its end.
DEFAULT_SPAN_US = 10_000_000
MAX_FPS = 60.0
MAX_FRAMES = 50
MIN_WATCH_S = 0.5
MAX_WATCH_S = 30.0
DEFAULT_WATCH_S = 5.0


@dataclass(frozen=True, slots=True)
class LiveRequest:
    """A `read` or `watch` as freerund takes it.

    `fields` are the request's arguments on the wire. `needs_start` says the read named neither
    a start nor `since`, so its start is `DEFAULT_SPAN_US` before its end, which is now when the
    read named no end. `has_frames` is False when the model asked for audio only; the read then
    asks for one frame and drops it. `notes` say what was changed to fit.
    """

    fields: dict[str, object]
    needs_start: bool
    has_frames: bool
    notes: tuple[str, ...]


def optional_number(args: Mapping[str, object], key: str) -> float | None:
    """Finite numeric argument `key`, or None when it is absent."""
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{key} must be a number, got {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    return float(value)


def flag(args: Mapping[str, object], key: str, *, default: bool) -> bool:
    """Boolean argument `key`, or `default` when it is absent."""
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false, got {value!r}")
    return value


def time_us(args: Mapping[str, object], key: str) -> int | None:
    """Argument `key`, a time in seconds from the recording's start, in microseconds."""
    value_s = optional_number(args, key)
    if value_s is None:
        return None
    if value_s < 0:
        raise ValueError(f"{key} must be 0 or more seconds from the recording's start")
    return round(value_s * 1_000_000)


def audio_sources(value: object) -> list[str] | None:
    """The `audio_sources` argument: a list of `app`, `system` and `mic`, or None when absent."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(name in AUDIO_SOURCES for name in value):
        raise ValueError(f"audio_sources must be a list of {', '.join(AUDIO_SOURCES)}")
    return list(dict.fromkeys(value))


def frame_fields(
    args: Mapping[str, object], settings: Settings, route: Route
) -> tuple[dict[str, object], bool, list[str]]:
    """The wire arguments a read and a watch share, whether frames are wanted, and the notes."""
    notes: list[str] = []
    fps = optional_number(args, "fps")
    fps = settings.read_fps if fps is None else fps
    if fps <= 0:
        raise ValueError(f"fps must be above 0, got {fps:g}")
    if fps > MAX_FPS:
        notes.append(f"fps lowered from {fps:g} to {MAX_FPS:g}")
        fps = MAX_FPS
    frame_cap = min(settings.max_frames_per_read, MAX_FRAMES)
    max_frames = optional_number(args, "max_frames")
    if max_frames is not None and (max_frames < 1 or max_frames != int(max_frames)):
        raise ValueError(f"max_frames must be a whole number from 1 to {frame_cap}")
    if max_frames is not None and max_frames > frame_cap:
        notes.append(f"max_frames lowered from {max_frames:g} to {frame_cap}")
    max_frames = frame_cap if max_frames is None else min(int(max_frames), frame_cap)
    modalities = parse_modalities(args.get("modalities", ["frames", "audio"]))
    has_frames = "frames" in modalities
    sources = audio_sources(args.get("audio_sources"))
    audio_note = route_audio_note(route)
    if "audio" not in modalities:
        sources = []
    elif audio_note is not None and sources != []:
        notes.append(audio_note)
        sources = []
    fields: dict[str, object] = {
        "fps": fps,
        "max_frames": max_frames if has_frames else 1,
        "skip_unchanged": flag(args, "skip_unchanged", default=True),
    }
    if sources is not None:
        fields["audio_sources"] = sources
    for detail in ("size", "crop"):
        if args.get(detail) is not None:
            fields[detail] = args[detail]
    return fields, has_frames, notes


def parse_live_read(args: Mapping[str, object], settings: Settings, route: Route) -> LiveRequest:
    """The `read` the model's arguments ask for. Raises ValueError for arguments that make no sense.

    The range is `start_s` or `since` to `end_s`, by default now; an end in the future, at most
    30 s ahead, makes the read wait for it.
    """
    start_us, end_us = time_us(args, "start_s"), time_us(args, "end_s")
    since = args.get("since")
    if since is not None and since not in SINCE:
        raise ValueError(f"since must be one of {', '.join(SINCE)}, got {since!r}")
    if since is not None and start_us is not None:
        raise ValueError("pass start_s or since, not both")
    if start_us is not None and end_us is not None and end_us <= start_us:
        raise ValueError(f"end_s ({end_us / 1e6:g}) must be after start_s ({start_us / 1e6:g})")
    fields, has_frames, notes = frame_fields(args, settings, route)
    needs_start = start_us is None and since is None
    if since is not None:
        fields["since"] = since
    if start_us is not None:
        fields["start_us"] = start_us
    elif needs_start and end_us is not None:
        fields["start_us"] = max(0, end_us - DEFAULT_SPAN_US)
        needs_start = False
    if end_us is not None:
        fields["end_us"] = end_us
    return LiveRequest(fields, needs_start, has_frames, tuple(notes))


def parse_watch(args: Mapping[str, object], settings: Settings, route: Route) -> LiveRequest:
    """The `watch` the model's arguments ask for: `seconds` from now, or until a change or a sound.

    Raises ValueError for arguments that make no sense.
    """
    seconds = optional_number(args, "seconds")
    seconds = DEFAULT_WATCH_S if seconds is None else seconds
    if not MIN_WATCH_S <= seconds <= MAX_WATCH_S:
        raise ValueError(f"seconds must be from {MIN_WATCH_S:g} to {MAX_WATCH_S:g}")
    fields, has_frames, notes = frame_fields(args, settings, route)
    fields["seconds"] = seconds
    fields["until_event"] = flag(args, "until_event", default=False)
    return LiveRequest(fields, needs_start=False, has_frames=has_frames, notes=tuple(notes))


def start_controls(settings: Settings) -> dict[str, object]:
    """The hotkeys, double Esc stop and excluded apps `start` passes to freerund."""
    return {
        "hotkey_mark": settings.hotkey_mark,
        "hotkey_stop": settings.hotkey_stop,
        "stop_on_double_esc": settings.stop_on_double_esc,
        "excluded_apps": list(settings.excluded_apps),
    }
