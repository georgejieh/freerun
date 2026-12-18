"""Packet timing of a stream, read with ffprobe without decoding: keyframes and the first packet."""

import json
from dataclasses import dataclass
from pathlib import Path

from .probe import VideoInfo
from .process import ChildProcess, ReadProcesses

PACKETS_CEILING_BYTES = 16 * 1024 * 1024
# From the start of the file up to the stream's first packet.
FIRST_PACKET_INTERVAL = "%+#1"
# Spans searched, one after another, for the keyframe before a time.
KEYFRAME_SEARCH_S = (10.0, 60.0)
# Containers without a keyframe index, MPEG-TS and MPEG-PS: a seek lands near the target, not on
# a keyframe, and often after the keyframe that precedes it. Frame reads in them seek this far
# before the range, then move the seek to the keyframe that precedes the range when that is
# earlier. Audio reads seek this far before the range in every container.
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


def start_listing(path: Path, ffprobe: str, stream: int, interval: str) -> ChildProcess:
    """Start the ffprobe process that lists the packets of stream `stream` in `interval`.

    `interval` is an entry of ffprobe's `-read_intervals`. An interval with a start time begins
    with a seek, which can land before that time, so the first packets can be earlier.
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
    return ChildProcess(command, limit_bytes=PACKETS_CEILING_BYTES, label=str(path))


def listed_packets(job: ChildProcess, path: Path, *, deadline_s: float) -> tuple[Packet, ...]:
    """The packets the listing of `path` found, once it finishes by `deadline_s`.

    `deadline_s` is a `time.monotonic` time.
    """
    stdout, _ = job.finish(deadline_s)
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


# The file, ffprobe, the probe result, the time, the deadline and the read's processes are inputs.
def keyframe_before(  # noqa: PLR0913
    path: Path,
    ffprobe: str,
    info: VideoInfo,
    time_s: float,
    *,
    deadline_s: float,
    processes: ReadProcesses,
) -> float | None:
    """Decode time of the last keyframe of the video stream shown at or before `time_s`.

    `info` is the file's probe result. The search goes back no further than the start of the
    file and the last span of `KEYFRAME_SEARCH_S`; None when it finds no keyframe there. Every
    listing is added to `processes`, the read's, and finishes by `deadline_s`, a
    `time.monotonic` time.
    """
    earliest_s = info.start_s
    for search_s in KEYFRAME_SEARCH_S:
        from_s = max(earliest_s, time_s - search_s)
        # A seek can land on the packet after a keyframe shown at its target, so a search back to
        # the earliest time does not seek.
        start = "" if from_s <= earliest_s else f"{from_s:.6f}"
        interval = f"{start}%{time_s + TIME_TOLERANCE_S:.6f}"
        job = processes.add(start_listing(path, ffprobe, info.video_stream, interval))
        packets = listed_packets(job, path, deadline_s=deadline_s)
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


def first_packet_s(job: ChildProcess, path: Path, *, deadline_s: float) -> float | None:
    """Presentation time of the first packet a `FIRST_PACKET_INTERVAL` listing finds, or None.

    The listing must finish by `deadline_s`, a `time.monotonic` time.
    """
    packets = listed_packets(job, path, deadline_s=deadline_s)
    return next((packet.pts_s for packet in packets if packet.pts_s is not None), None)


def _seconds(value: object) -> float | None:
    """A time from ffprobe's JSON, which writes N/A or nothing when there is none."""
    try:
        return float(value)
    except TypeError, ValueError:
        return None
