"""Packet timing of a stream, read with ffprobe without decoding: keyframes and the first packet."""

import json
from dataclasses import dataclass
from pathlib import Path

from .process import run

PACKETS_TIMEOUT_S = 30.0
PACKETS_CEILING_BYTES = 16 * 1024 * 1024
# Spans searched, one after another, for the keyframe before a time.
KEYFRAME_SEARCH_S = (10.0, 60.0)
# Containers without a keyframe index, MPEG-TS and MPEG-PS: a seek lands near the target, not on
# a keyframe, and often after the keyframe that precedes it. Reads seek this far before the
# range. A frame read then moves its seek to the keyframe that precedes the range when that is
# earlier.
SEEK_MARGIN_CONTAINERS = frozenset({"mpegts", "mpeg"})
SEEK_MARGIN_S = 3.0
# Timestamps in a listing are rounded to the microsecond.
TIME_TOLERANCE_S = 0.000_01


@dataclass(frozen=True, slots=True)
class Packet:
    """One packet of a stream: presentation and decode times, and keyframe flag."""

    pts_s: float | None
    dts_s: float | None
    is_keyframe: bool


def read_packets(path: Path, ffprobe: str, stream: int, interval: str) -> tuple[Packet, ...]:
    """The packets of stream `stream` in `interval`, an entry of ffprobe's `-read_intervals`.

    An interval with a start time begins with a seek, which lands at or before that time, so the
    first packets can be earlier.
    """
    command = [
        ffprobe,
        "-v", "error",
        "-select_streams", str(stream),
        "-read_intervals", interval,
        "-show_entries", "packet=pts_time,dts_time,flags",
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
        start = "" if from_s <= earliest_s else f"{from_s:.6f}"
        packets = read_packets(path, ffprobe, stream, f"{start}%{time_s + TIME_TOLERANCE_S:.6f}")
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


def first_packet_s(path: Path, ffprobe: str, stream: int) -> float | None:
    """Presentation time of the first packet of stream `stream`; None when it has none.

    ffprobe reads from the start of the file up to that packet.
    """
    packets = read_packets(path, ffprobe, stream, "%+#1")
    return next((packet.pts_s for packet in packets if packet.pts_s is not None), None)


def _seconds(value: object) -> float | None:
    """A time from ffprobe's JSON, which writes N/A or nothing when there is none."""
    try:
        return float(value)
    except TypeError, ValueError:
        return None
