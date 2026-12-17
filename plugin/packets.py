"""Packet timing of a video stream, read with ffprobe without decoding: keyframes and gaps."""

import json
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from .process import run

PACKETS_TIMEOUT_S = 30.0
PACKETS_CEILING_BYTES = 16 * 1024 * 1024
# Spans searched, one after another, for the keyframe before a time.
KEYFRAME_SEARCH_S = (10.0, 60.0)
# Timestamps in a listing are rounded to the microsecond.
TIME_TOLERANCE_S = 0.000_01


@dataclass(frozen=True, slots=True)
class Packet:
    """One packet of a stream: presentation and decode times, duration, and keyframe flag."""

    pts_s: float | None
    dts_s: float | None
    duration_s: float | None
    is_keyframe: bool


def read_packets(
    path: Path, ffprobe: str, stream: int, span_s: tuple[float | None, float]
) -> tuple[Packet, ...]:
    """The packets of stream `stream` between two times in the file.

    Reading starts with a seek to the span's start, which lands at or before it, so the first
    packets can be earlier; with a start of None it starts at the beginning of the file.
    """
    start_s, end_s = span_s
    interval = f"%{end_s:.6f}" if start_s is None else f"{start_s:.6f}%{end_s:.6f}"
    command = [
        ffprobe,
        "-v", "error",
        "-select_streams", str(stream),
        "-read_intervals", interval,
        "-show_entries", "packet=pts_time,dts_time,duration_time,flags",
        "-print_format", "json",
        str(path),
    ]  # fmt: skip
    stdout, _ = run(
        command, limit_bytes=PACKETS_CEILING_BYTES, timeout_s=PACKETS_TIMEOUT_S, label=str(path)
    )
    try:
        entries = json.loads(stdout).get("packets", [])
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} could not be read: ffprobe gave no packet list") from error
    return tuple(
        Packet(
            pts_s=_seconds(entry.get("pts_time")),
            dts_s=_seconds(entry.get("dts_time")),
            duration_s=_seconds(entry.get("duration_time")),
            is_keyframe=str(entry.get("flags", "")).startswith("K"),
        )
        for entry in entries
    )


def keyframe_before(
    path: Path, ffprobe: str, stream: int, time_s: float, *, earliest_s: float
) -> float | None:
    """Decode time of the last keyframe shown at or before `time_s`.

    The search goes back no further than `earliest_s` and the last span of `KEYFRAME_SEARCH_S`;
    None when it finds no keyframe there.
    """
    for search_s in KEYFRAME_SEARCH_S:
        from_s = max(earliest_s, time_s - search_s)
        # A seek lands on a packet decoded at or before its target, which can be the packet after
        # a keyframe shown at the target, so a search back to the earliest time does not seek.
        start_s = None if from_s <= earliest_s else from_s
        packets = read_packets(path, ffprobe, stream, (start_s, time_s + TIME_TOLERANCE_S))
        keyframes = [
            packet
            for packet in packets
            if packet.is_keyframe
            and packet.pts_s is not None
            and packet.pts_s <= time_s + TIME_TOLERANCE_S
        ]
        if keyframes:
            last = max(keyframes, key=lambda packet: packet.pts_s)
            return min(last.pts_s, last.dts_s if last.dts_s is not None else last.pts_s)
        if from_s <= earliest_s:
            return None
    return None


def has_gaps(packets: tuple[Packet, ...]) -> bool:
    """Whether a packet starts later than the previous packet's start plus its own duration.

    A container that stores no packet for a skipped frame, such as AVI, leaves such a gap.
    """
    times = [packet for packet in packets if packet.pts_s is not None]
    return any(
        later.duration_s is not None
        and later.pts_s - earlier.pts_s > later.duration_s + TIME_TOLERANCE_S
        for earlier, later in pairwise(times)
    )


def _seconds(value: object) -> float | None:
    """A time from ffprobe's JSON, which writes N/A or nothing when there is none."""
    try:
        return float(value)
    except TypeError, ValueError:
        return None
