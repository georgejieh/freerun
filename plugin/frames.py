"""The ffmpeg process that writes the frames of a range as JPEG images, and the frames it wrote."""

import base64
import math
import re
from dataclasses import dataclass
from pathlib import Path

from .probe import VideoInfo
from .process import ChildProcess, ProcessFailedError
from .read_request import ReadRequest
from .results import Frame
from .seek_failure import INPUT_LOG_PREFIX, check_seek

FRAME_CEILING_BYTES = 2 * 1024 * 1024
# `select` compares times that carry rounding error, so a frame 1 ms early still counts.
SELECT_TOLERANCE_S = 0.001
# Codecs whose every frame decodes alone, so packets between picked frames can be dropped unread.
INTRA_CODECS = frozenset(
    {"mjpeg", "png", "prores", "dnxhd", "rawvideo", "huffyuv", "ffvhuff", "utvideo", "magicyuv"}
)
# Input bitstream filters need ffmpeg 7.0 or later.
PACKET_FILTER_MIN_VERSION = (7, 0)
# `-enc_time_base filter` needs ffmpeg 6.1 or later.
FILTER_TIME_BASE_MIN_VERSION = (6, 1)
# What ffmpeg 7.0 and later write when a read has no frame to encode.
NO_FRAME_ERROR = "Could not open encoder before EOF"
JPEG_BOUNDARY = b"\xff\xd9\xff\xd8"
JPEG_START = b"\xff\xd8"
# A line starts after a newline, or after the carriage return that ends a progress line.
SHOWINFO_PREFIX = r"(?:^|\r)\[Parsed_showinfo_\d+ @ (?:0x)?[0-9a-fA-F]+\] "
SHOWINFO_TIME_BASE = re.compile(SHOWINFO_PREFIX + r"config in time_base: (\d+)/(\d+)", re.MULTILINE)
SHOWINFO_PATTERN = re.compile(
    SHOWINFO_PREFIX + r"n:\s*\d+ pts:\s*(-?\d+) pts_time:(\S+)", re.MULTILINE
)
# What ffmpeg writes at the verbose level in its final statistics, for each input stream it used;
# 6.1 and later write it under the input's log name.
PACKETS_READ_PATTERN = re.compile(
    rf"(?:^|\r)(?:{INPUT_LOG_PREFIX})? *Input stream #\d+:\d+ \(video\): (\d+) packets read",
    re.MULTILINE,
)
TIMEOUT_ADVICE = "read a shorter range"
INTRA_TIMEOUT_ADVICE = "read a shorter range or lower fps"


@dataclass(frozen=True, slots=True)
class FramePlan:
    """How the frame read runs: where it seeks to, in file time, and whether it drops packets.

    `timeout_advice` is what the error tells the model when the read runs out of time.
    `has_filter_time_base` is whether the encoder takes the time base of the filters' output.
    """

    seek_s: float
    can_drop_packets: bool
    timeout_advice: str
    has_filter_time_base: bool = False


@dataclass(frozen=True, slots=True)
class FrameDecode:
    """What one frame process returned.

    `frames` are the frames it wrote, each with its time in seconds, from the first frame the
    decoder output. Every frame time is a whole multiple of `time_base_s`, the time base ffmpeg
    reported for them, which is 0 when it reported none. `has_packets` is False when ffmpeg
    reported that it read no packet of the video stream, and True when it reported no count.
    """

    frames: tuple[Frame, ...]
    time_base_s: float = 0.0
    has_packets: bool = True

    @property
    def first_s(self) -> float | None:
        """Time of the first frame the decoder output, or None when the process wrote none."""
        return self.frames[0].t_s if self.frames else None


# Over 50 lines: one ffmpeg command, whose options the docstring explains together.
def start_frames(
    path: Path, request: ReadRequest, ffmpeg: str, info: VideoInfo, plan: FramePlan
) -> ChildProcess:
    """Start the ffmpeg process that writes the JPEG frames of the request's range to stdout.

    `-copyts` keeps the file's own timestamps. `-ss` counts from the file's start time and is
    left out when the seek lies at that start: in an H.264 FLV file whose video starts after
    the file, a seek to the start fails and ffmpeg reads on from a later keyframe. `-ss` is
    written to the microsecond, so a seek less than half a microsecond after that start is left
    out too. `-noaccurate_seek` keeps the frames decoded before the range for the filters, and
    `select` drops them, so a seek at the range's start still keeps a frame up to
    `SELECT_TOLERANCE_S` before it. The end of `trim` lies one frame interval past the range's
    end: in a container whose time base is one frame, such as AVI, it is rounded to a frame time,
    which can drop a frame that starts less than a frame before it. `select` ends the range. The
    process also writes the first frame that reaches `select`, wherever that frame lies. A plan
    that keeps every packet logs at the verbose level, whose final statistics say how many
    packets of the stream ffmpeg read; one that drops packets does not, because the packet filter
    logs a line for each packet at that level. When the plan allows, the encoder keeps the
    filters' time base: its default, one frame of the stream's rate, can fail a read of frames
    that lie closer together than that.
    """
    start_s, end_s = request.start_s, request.end_s
    frame_interval_s = 1 / info.fps if info.fps > 0 else 0.0
    stop_s = end_s + frame_interval_s
    packet_filter = (
        ["-bsf:v", packet_filter_for(request, stop_s=stop_s)] if plan.can_drop_packets else []
    )
    offset_s = round(plan.seek_s - info.start_s, 6)
    seek = ["-noaccurate_seek", "-ss", f"{offset_s:.6f}"] if offset_s > 0 else []
    time_base = ["-enc_time_base", "filter"] if plan.has_filter_time_base else []
    log_level = [] if plan.can_drop_packets else ["-v", "verbose"]
    command = [
        ffmpeg,
        "-hide_banner",
        *log_level,
        "-nostats",
        "-nostdin",
        "-copyts",
        *packet_filter,
        *seek,
        "-i",
        str(path),
        "-map",
        f"0:{info.video_stream}",
        "-vf",
        frame_filter(request, stop_s=stop_s),
        "-fps_mode",
        "passthrough",
        *time_base,
        "-f",
        "image2pipe",
        "-c:v",
        "mjpeg",
        "-q:v",
        "4",
        "-",
    ]
    # One frame for each step, one for a step the tolerance adds, and the first frame decoded.
    frame_count = math.ceil((end_s - start_s) * request.fps) + 3
    return ChildProcess(
        command,
        limit_bytes=frame_count * FRAME_CEILING_BYTES,
        label=str(path),
    )


def has_filter_time_base(version: tuple[int, int] | None) -> bool:
    """Whether ffmpeg `version` can give the encoder the filters' time base: 6.1 or later."""
    return version is not None and version >= FILTER_TIME_BASE_MIN_VERSION


def can_drop_packets(info: VideoInfo, version: tuple[int, int] | None) -> bool:
    """Whether the packet filter can run: intra-only video, and ffmpeg `version` 7.0 or later."""
    return (
        info.codec in INTRA_CODECS and version is not None and version >= PACKET_FILTER_MIN_VERSION
    )


def _step(request: ReadRequest, time: str) -> str:
    """The expression for the index of the `1 / fps` step of the range that `time` falls in."""
    tolerance = SELECT_TOLERANCE_S * request.fps
    return f"floor(({time}-({request.start_s:.6f}))*{request.fps:g}+{tolerance:.6f})"


def frame_filter(request: ReadRequest, *, stop_s: float) -> str:
    """The ffmpeg filter chain: pick frames at `fps`, crop, fit to `size` and report times.

    `trim` ends the stream at `stop_s`, in seconds, which stops the decode. The range is cut
    into steps of `1 / fps`, and the first frame in each step is picked. A step with no frame
    gives no frame. The first frame decoded is picked too, so that the read can tell where the
    decode started; `frames_in_range` drops it when it lies outside the range.
    """
    lower_s, upper_s = _range_bounds_s(request)
    is_in_range = f"gte(t,{lower_s:.6f})*lt(t,{upper_s:.6f})"
    is_first_in_range = f"isnan(prev_selected_t)+lt(prev_selected_t,{lower_s:.6f})"
    is_new_step = f"gt({_step(request, 't')},{_step(request, 'prev_selected_t')})"
    chain = [
        f"trim=end={stop_s:.6f}",
        f"select='max(eq(n,0),{is_in_range}*({is_first_in_range}+{is_new_step}))'",
    ]
    if request.crop:
        x, y, w, h = request.crop
        chain.append(f"crop=iw*{w}:ih*{h}:iw*{x}:ih*{y}")
    size = request.size
    chain.append(
        f"scale=w={size}:h={size}:force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    chain.append("showinfo")
    return ",".join(chain)


def packet_filter_for(request: ReadRequest, *, stop_s: float) -> str:
    """An input bitstream filter that drops, before decoding, the packets `select` would not pick.

    `select` picks a frame when its step is later than the previous picked frame's, or when it
    is the first frame in the range. In decode order that is the first packet of each step, so a
    packet is kept when its step is later than the previous packet's, wherever that packet lies;
    gaps between packets do not matter. Variables 0 and 3 hold the previous packet's step and
    time. The first packet, the first packet in the range, a packet without a time, and every
    packet from `stop_s` on are kept: `trim` ends the decode only when a frame past its end
    reaches it, so at a low fps the read would otherwise go on to the next step's packet.
    """
    lower_s, _ = _range_bounds_s(request)
    step = _step(request, "pts*tb")
    is_first_in_range = f"gte(pts*tb,{lower_s:.6f})*lt(ld(3),{lower_s:.6f})"
    is_dropped = (
        f"gt(n,0)*lte(ld(1),ld(0))*not({is_first_in_range})*not(eq(pts,nopts))"
        f"*lt(pts*tb,{stop_s:.6f})"
    )
    expression = f"st(1,{step});st(2,{is_dropped});st(0,ld(1));st(3,pts*tb);ld(2)"
    return "noise=drop=" + expression.replace(",", "\\,")


def frames_in_range(frames: tuple[Frame, ...], request: ReadRequest) -> tuple[Frame, ...]:
    """`frames` without the first one when it lies outside the request's range.

    Only the first frame a process writes can lie outside: it is the first frame decoded.
    """
    lower_s, upper_s = _range_bounds_s(request)
    if frames and not round(lower_s, 6) <= frames[0].t_s < round(upper_s, 6):
        return frames[1:]
    return frames


def _range_bounds_s(request: ReadRequest) -> tuple[float, float]:
    """The times from which and before which `select` keeps a frame, in seconds."""
    return request.start_s - SELECT_TOLERANCE_S, request.end_s - SELECT_TOLERANCE_S


def collect_frames(job: ChildProcess, path: Path, *, deadline_s: float) -> FrameDecode:
    """What the process reading `path` wrote, each frame with its time from the `showinfo` lines.

    The process must finish by `deadline_s`, a `time.monotonic` time. A range that holds no
    frame gives none; ffmpeg 7.0 and later report that as a failure. Raises SeekFailedError when
    ffmpeg could not seek to the read's start.
    """
    try:
        data, stderr = job.finish(deadline_s)
    except ProcessFailedError as error:
        check_seek(error.stderr, path)
        if NO_FRAME_ERROR in error.stderr and not SHOWINFO_PATTERN.search(error.stderr):
            return FrameDecode((), has_packets=_has_packets(error.stderr))
        raise
    check_seek(stderr, path)
    times_s = frame_times(stderr)
    images = split_jpegs(data)
    if len(images) != len(times_s):
        raise ValueError(f"ffmpeg wrote {len(images)} frames and {len(times_s)} timestamps")
    frames = tuple(
        Frame(t_s=t_s, jpeg_b64=base64.b64encode(image).decode("ascii"))
        for t_s, image in zip(times_s, images, strict=True)
    )
    time_base = _time_base(stderr)
    time_base_s = 0.0 if time_base is None else time_base[0] / time_base[1]
    return FrameDecode(frames, time_base_s, has_packets=_has_packets(stderr))


def frame_times(stderr: str) -> list[float]:
    """Time of each frame `showinfo` reported in ffmpeg's `stderr`, in seconds.

    Times come from each frame's pts and the filter's time base, which keep full precision;
    `pts_time` is used when the time base line is missing.
    """
    matches = SHOWINFO_PATTERN.findall(stderr)
    time_base = _time_base(stderr)
    if time_base is None:
        return [float(pts_time) for _, pts_time in matches]
    numerator, denominator = time_base
    return [int(pts) * numerator / denominator for pts, _ in matches]


def _time_base(stderr: str) -> tuple[int, int] | None:
    """The numerator and denominator of the `showinfo` time base in `stderr`; None when absent."""
    match = SHOWINFO_TIME_BASE.search(stderr)
    if match is None or "0" in {match[1], match[2]}:
        return None
    return int(match[1]), int(match[2])


def _has_packets(stderr: str) -> bool:
    """Whether ffmpeg's `stderr` reports a packet read from a video stream, or reports no count."""
    counts = PACKETS_READ_PATTERN.findall(stderr)
    return not counts or any(int(count) > 0 for count in counts)


def split_jpegs(data: bytes) -> list[bytes]:
    """The JPEG images in `data`, a concatenation of complete files.

    Entropy-coded data escapes every 0xFF byte, so an end marker followed by a start marker only
    occurs between two images.
    """
    images: list[bytes] = []
    start = 0
    while start < len(data):
        boundary = data.find(JPEG_BOUNDARY, start)
        end = len(data) if boundary < 0 else boundary + 2
        image = data[start:end]
        if not image.startswith(JPEG_START):
            raise ValueError("ffmpeg output is not a sequence of JPEG images")
        images.append(image)
        start = end
    return images
