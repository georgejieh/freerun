"""A read or watch of the live recording as the model receives it, with times in seconds.

The frames' base64 JPEGs and the clip's base64 WAV come from freerund ready for data URLs; the
plugin joins strings and encodes nothing.
"""

import re
from collections.abc import Mapping, Sequence

from .budget import Limits, fit_result
from .live_read import LiveRead
from .results import LIVE_UNTRUSTED_NOTE, Frame, ReadResult, envelope
from .screen import screen_line
from .timeline import TimelineEvent, timeline_lines

MICROSECONDS_TEXT = re.compile(r"\b(\d+) us\b")
WIRE_NAMES = {"`start_us`": "`start_s`", "`end_us`": "`end_s`", "`t_us`": "`t_s`"}
ENDED_BY = {
    "end": "The watch ran for its full time.",
    "change": "The watch ended 1 s after the screen changed.",
    "audio_onset": "The watch ended 1 s after a sound started.",
    "cancelled": "The watch was cancelled.",
    "recording_ended": "The watch ended early: the recording ended.",
}
CANCELLED_NOTE = "This read was cancelled; it holds what was read before the cancel."


def in_seconds(text: str) -> str:
    """`text` from freerund with times in seconds and arguments named as the tools name them."""
    text = MICROSECONDS_TEXT.sub(lambda match: f"{int(match[1]) / 1_000_000:.2f} s", text)
    for wire_name, tool_name in WIRE_NAMES.items():
        text = text.replace(wire_name, tool_name)
    return text


def seconds_fields(fields: Mapping[str, object]) -> dict[str, object]:
    """`fields` of a freerund answer with every `*_us` field renamed `*_s` and in seconds."""
    return {_seconds_key(key, value): _in_seconds(key, value) for key, value in fields.items()}


def _is_microseconds(key: str, value: object) -> bool:
    return key.endswith("_us") and isinstance(value, int) and not isinstance(value, bool)


def _seconds_key(key: str, value: object) -> str:
    return key.removesuffix("_us") + "_s" if _is_microseconds(key, value) else key


def _in_seconds(key: str, value: object) -> object:
    if _is_microseconds(key, value):
        return round(value / 1_000_000, 3)
    if isinstance(value, dict):
        return seconds_fields(value)
    if isinstance(value, list):
        return [seconds_fields(item) if isinstance(item, dict) else item for item in value]
    return value


def skipped_line(read: LiveRead) -> str | None:
    """The line listing the spans `skip_unchanged` left out, or None when it left none out."""
    if not read.skipped:
        return None
    spans = "; ".join(
        f"{span.start_us / 1_000_000:.2f} to {span.end_us / 1_000_000:.2f} s ({span.frames})"
        for span in read.skipped
    )
    return f"Left out as unchanged since the frame before (frames in each span): {spans}."


def live_envelope(
    read: LiveRead,
    events: Sequence[TimelineEvent],
    *,
    title: str,
    notes: Sequence[str],
    limits: Limits,
) -> dict[str, object]:
    """`read` as a Hermes multimodal tool result: a header, timed frames, then the clip.

    The header is `title` with the range, then `notes` and freerund's notes, how a watch ended,
    the frame times, how frame pixels map to the screen, the spans left out as unchanged, and
    the lines of `events`. Frames are thinned to fit `limits`.
    """
    frames = tuple(Frame(frame.t_us / 1_000_000, frame.jpeg_b64) for frame in read.frames)
    all_notes = [*notes, *(in_seconds(note) for note in read.notes)]
    if read.ended_by is not None:
        all_notes.append(ENDED_BY.get(read.ended_by, f"The watch ended by {read.ended_by}."))
    elif read.cancelled:
        all_notes.append(CANCELLED_NOTE)
    result = fit_result(
        ReadResult(
            start_s=read.start_us / 1_000_000,
            end_s=read.end_us / 1_000_000,
            frames=frames,
            wav_b64=read.audio.wav_b64 if read.audio is not None else None,
            notes=tuple(all_notes),
        ),
        limits,
    )
    lines = [
        f"{title}: {result.start_s:.2f} to {result.end_s:.2f} s from the recording's start.",
        *result.notes,
    ]
    if result.frames:
        times = ", ".join(f"{frame.t_s:.2f}" for frame in result.frames)
        lines.append(f"Frames at (s): {times}.")
        if read.screen is not None:
            lines.append(screen_line(read.screen))
    skipped = skipped_line(read)
    if skipped is not None:
        lines.append(skipped)
    lines.extend(timeline_lines(events))
    return envelope(lines, result, LIVE_UNTRUSTED_NOTE)
