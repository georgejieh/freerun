"""The result of a `read` or `watch` of the live recording, parsed from freerund's blob.

The blob is a JSON header on one line, then a line feed, then the payload: each frame's base64 JPEG
and the clip's base64 WAV, back to back. The header gives each one's `offset` and `length` in
the payload. The payloads stay base64 text, the form a data URL takes them in.
"""

import json
from dataclasses import dataclass

from . import wire
from .daemon import DaemonError
from .screen import ScreenTransform, parse_screen

CONTENT_TYPE = "application/x-freerun-read"


class LiveReadError(ValueError):
    """A blob that is not a well-formed read result."""


@dataclass(frozen=True, slots=True)
class LiveFrame:
    """One frame at `t_us` on the recording clock.

    `change_score` is how much it differs from the previous frame of the read, from 0 to 1.
    """

    t_us: int
    change_score: float
    keyframe: bool
    jpeg_b64: str


@dataclass(frozen=True, slots=True)
class SkippedSpan:
    """Picks left out as unchanged: `frames` of them, captured from `start_us` to `end_us`."""

    start_us: int
    end_us: int
    frames: int


@dataclass(frozen=True, slots=True)
class LiveAudio:
    """The clip of the read: a 16 kHz mono WAV of `start_us` to `end_us`, base64-encoded."""

    start_us: int
    end_us: int
    wav_b64: str


@dataclass(frozen=True, slots=True)
class LiveRead:
    """The frames, clip and timeline facts of one read or watch.

    `owner` is who started the recording, None when the start named nobody. `ended_by` is set
    for a watch only: `end`, `change`, `audio_onset` or `cancelled`.
    `screen` maps the frames to the screen as of the time of the report, not per frame, when
    freerund knows where the target lies; it can be None.
    """

    recording_id: str
    owner: str | None
    start_us: int
    end_us: int
    fps: float
    width: int
    height: int
    frames: tuple[LiveFrame, ...]
    skipped: tuple[SkippedSpan, ...]
    audio: LiveAudio | None
    audio_onsets_us: tuple[int, ...]
    notes: tuple[str, ...]
    cancelled: bool
    ended_by: str | None
    screen: ScreenTransform | None


def _slice(payload: memoryview, entry: dict[str, object]) -> str:
    offset, length = entry.get("offset"), entry.get("length")
    if not isinstance(offset, int) or not isinstance(length, int) or offset < 0 or length < 0:
        raise LiveReadError(f"bad payload place {entry!r}")
    if offset + length > len(payload):
        raise LiveReadError(f"payload place {offset}+{length} is past its {len(payload)} bytes")
    try:
        return str(payload[offset : offset + length], "ascii")
    except UnicodeDecodeError:
        raise LiveReadError("a payload is not base64 text") from None


def _integer(fields: dict[str, object], name: str) -> int:
    value = fields.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise LiveReadError(f"`{name}` is not a whole number: {value!r}")
    return value


def parse_read_blob(blob: wire.Blob) -> LiveRead:
    """The read in `blob`. Raises `LiveReadError` when the blob is not a read result."""
    if blob.content_type != CONTENT_TYPE:
        raise LiveReadError(f"content type {blob.content_type!r}, not {CONTENT_TYPE!r}")
    if blob.is_stopped:
        raise LiveReadError("the read result was cut short")
    line_end = blob.data.find(b"\n")
    if line_end < 0:
        raise LiveReadError("no header line")
    try:
        header = json.loads(blob.data[:line_end])
    except ValueError as error:
        raise LiveReadError(f"the header is not JSON: {error}") from None
    if not isinstance(header, dict):
        raise LiveReadError("the header is not an object")
    # A view, so each frame's text is copied once, by its decoding.
    payload = memoryview(blob.data)[line_end + 1 :]
    frames = tuple(
        LiveFrame(
            t_us=_integer(entry, "t_us"),
            change_score=float(entry.get("change_score", 0.0)),
            keyframe=entry.get("keyframe") is True,
            jpeg_b64=_slice(payload, entry),
        )
        for entry in header.get("frames", [])
    )
    skipped = tuple(
        SkippedSpan(_integer(span, "start_us"), _integer(span, "end_us"), _integer(span, "frames"))
        for span in header.get("skipped", [])
    )
    audio_entry = header.get("audio")
    audio = None
    if isinstance(audio_entry, dict):
        audio = LiveAudio(
            start_us=_integer(audio_entry, "start_us"),
            end_us=_integer(audio_entry, "end_us"),
            wav_b64=_slice(payload, audio_entry),
        )
    size = header.get("size") if isinstance(header.get("size"), dict) else {}
    ended_by = header.get("ended_by")
    owner = header.get("owner")
    try:
        screen = parse_screen(header.get("screen"))
    except ValueError as error:
        raise LiveReadError(str(error)) from None
    return LiveRead(
        recording_id=str(header.get("recording_id", "")),
        owner=owner if isinstance(owner, str) else None,
        start_us=_integer(header, "start_us"),
        end_us=_integer(header, "end_us"),
        fps=float(header.get("fps", 0.0)),
        width=_integer(size, "width"),
        height=_integer(size, "height"),
        frames=frames,
        skipped=skipped,
        audio=audio,
        audio_onsets_us=tuple(int(t_us) for t_us in header.get("audio_onsets_us", [])),
        notes=tuple(str(note) for note in header.get("notes", [])),
        cancelled=header.get("cancelled") is True,
        ended_by=ended_by if isinstance(ended_by, str) else None,
        screen=screen,
    )


def to_live_read(answer: dict[str, object] | wire.Blob, op: str) -> LiveRead:
    """The read in freerund's answer to a `read` or `watch`.

    Raises `DaemonError` for an answer that is not a read result.
    """
    if not isinstance(answer, wire.Blob):
        raise DaemonError(f"freerund answered `{op}` without a read result")
    try:
        return parse_read_blob(answer)
    except LiveReadError as error:
        raise DaemonError(f"freerund's `{op}` result is broken: {error}") from None
