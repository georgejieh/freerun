"""Reads frames and audio from a video file with ffmpeg."""

import base64
import dataclasses
import io
import math
import re
import wave
from dataclasses import dataclass
from pathlib import Path

from .onsets import audio_onsets
from .packets import has_gaps, keyframe_before, read_packets
from .probe import VideoInfo, ffmpeg_version
from .process import ChildProcess, ProcessFailedError, ProcessTimeoutError
from .read_request import ReadRequest
from .results import Frame, ReadResult

PROCESS_TIMEOUT_S = 30.0
SAMPLE_RATE_HZ = 16_000
BYTES_PER_SAMPLE = 2
FRAME_CEILING_BYTES = 2 * 1024 * 1024
AUDIO_SEEK_MIN_S = 0.05
AUDIO_MARGIN_BYTES = SAMPLE_RATE_HZ * BYTES_PER_SAMPLE
# A gap shorter than this between the range and the audio stream's edges goes unmentioned.
AUDIO_COVERAGE_TOLERANCE_S = 0.05
# `select` compares times that carry rounding error, so a frame 1 ms early still counts.
SELECT_TOLERANCE_S = 0.001
# Codecs whose every frame decodes alone, so packets between picked frames can be dropped unread.
INTRA_CODECS = frozenset(
    {"mjpeg", "png", "prores", "dnxhd", "rawvideo", "huffyuv", "ffvhuff", "utvideo", "magicyuv"}
)
# `-fps_mode` needs ffmpeg 5.1 or later, and input bitstream filters need 7.0 or later.
MIN_FFMPEG_VERSION = (5, 1)
PACKET_FILTER_MIN_VERSION = (7, 0)
# Containers without a keyframe index: a seek lands near the target, not on a keyframe, and
# often after the keyframe that precedes it. Reads start this far before the range, or before
# the keyframe that precedes the range when that is earlier.
SEEK_MARGIN_CONTAINERS = frozenset({"mpegts", "mpeg"})
SEEK_MARGIN_S = 3.0
# A seek to a keyframe's decode time can land just after the keyframe; one this much earlier
# lands before it.
KEYFRAME_SEEK_LEAD_S = 0.5
# Containers whose header gives a constant rate even when frames were skipped. ffmpeg reads no
# packet for a skipped frame, so the packets around it leave a gap.
GAP_CHECK_CONTAINERS = frozenset({"avi"})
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
TIMEOUT_ADVICE = "read a shorter range"
INTRA_TIMEOUT_ADVICE = "read a shorter range or lower fps"


@dataclass(frozen=True, slots=True)
class _FramePlan:
    """Where the frame read seeks to, in file time, and whether it drops packets unread."""

    seek_s: float
    can_drop_packets: bool


def read_video_file(
    path: Path, request: ReadRequest, ffmpeg: str, *, ffprobe: str, info: VideoInfo
) -> ReadResult:
    """Frames and audio of `path` over the request's range, labelled with times in the file.

    `info` is the file's probe result. The range is clamped to the file's own times, which
    start at `VideoInfo.start_s`. Every frame lies in the range, and sample 0 of the clip is
    the range's start.
    """
    _check_version(ffmpeg)
    if info.end_s is None:
        raise ValueError(f"{path} has no known duration, so no range of it can be read")
    start_s = max(request.start_s, info.start_s)
    end_s = min(request.end_s, info.end_s)
    if end_s <= start_s:
        raise ValueError(f"{path} has no media between {request.start_s} and {request.end_s} s")
    span_s = (start_s, end_s)
    request = dataclasses.replace(request, start_s=start_s, end_s=end_s)
    has_audio = request.has_audio and info.has_audio
    notes: list[str] = []
    if request.has_audio and not info.has_audio:
        notes.append("no audio in this file")

    plan = _first_plan(info, ffmpeg, start_s) if request.has_frames else None
    frame_job = audio_job = None
    try:
        if has_audio:
            audio_job = _start_audio(path, ffmpeg, info, span_s)
        if plan:
            frame_job = _start_frames(path, request, ffmpeg, info, plan)
            checked = _checked_plan(path, ffprobe, info, span_s, plan)
            if checked != plan:
                frame_job.close()
                plan = checked
                frame_job = _start_frames(path, request, ffmpeg, info, plan)
        frames = _collect_frames(frame_job) if frame_job else ()
        pcm = audio_job.finish()[0] if audio_job else b""
    except ProcessTimeoutError as error:
        advice = INTRA_TIMEOUT_ADVICE if plan and plan.can_drop_packets else TIMEOUT_ADVICE
        raise ProcessTimeoutError(f"{error}; {advice}") from error
    finally:
        for job in (frame_job, audio_job):
            if job:
                job.close()

    if request.has_frames:
        notes.extend(_frame_notes(frames, span_s, info))
    wav_b64 = None
    if audio_job:
        wav_b64, audio_notes = _clip(pcm, span_s, info)
        notes.extend(audio_notes)
    return ReadResult(
        start_s=start_s, end_s=end_s, frames=frames, wav_b64=wav_b64, notes=tuple(notes)
    )


def _check_version(ffmpeg: str) -> None:
    """Raise ValueError when the ffmpeg at `ffmpeg` is older than the reads need."""
    version = ffmpeg_version(ffmpeg)
    if version is not None and version < MIN_FFMPEG_VERSION:
        raise ValueError(
            f"ffmpeg {version[0]}.{version[1]} is installed; freerun needs ffmpeg "
            f"{MIN_FFMPEG_VERSION[0]}.{MIN_FFMPEG_VERSION[1]} or later"
        )


def _frame_notes(
    frames: tuple[Frame, ...], span_s: tuple[float, float], info: VideoInfo
) -> list[str]:
    """Notes on frames missing from the start of the range."""
    start_s, end_s = span_s
    if not frames:
        return [f"no frame could be read between {start_s:.2f} and {end_s:.2f} s"]
    late_s = frames[0].t_s - start_s
    if info.fps > 0 and late_s > 1 / info.fps + SELECT_TOLERANCE_S:
        return [f"the first frame read is at {frames[0].t_s:.2f} s, {late_s:.2f} s into the range"]
    return []


def _clip(pcm: bytes, span_s: tuple[float, float], info: VideoInfo) -> tuple[str | None, list[str]]:
    """The base64 WAV of the range and its notes, from PCM whose sample 0 is the range's start.

    The PCM ends where the audio stream ends; the clip is padded with silence to the range's end.
    """
    start_s, end_s = span_s
    audio_from_s = max(start_s, info.audio_start_s)
    audio_to_s = min(end_s, start_s + len(pcm) // BYTES_PER_SAMPLE / SAMPLE_RATE_HZ)
    if audio_to_s <= audio_from_s:
        return None, [f"no audio between {start_s:.2f} and {end_s:.2f} s"]
    notes = []
    gaps_s = (audio_from_s - start_s, end_s - audio_to_s)
    if max(gaps_s) > AUDIO_COVERAGE_TOLERANCE_S:
        notes.append(f"audio covers {audio_from_s:.2f} to {audio_to_s:.2f} s")
    span_bytes = round((end_s - start_s) * SAMPLE_RATE_HZ) * BYTES_PER_SAMPLE
    pcm = pcm[:span_bytes] + bytes(max(0, span_bytes - len(pcm)))
    onsets = audio_onsets(pcm, SAMPLE_RATE_HZ)
    if onsets:
        notes.append(f"audio onsets: {', '.join(f'{start_s + t:.2f}' for t in onsets)} s")
    else:
        notes.append("no audio onsets found")
    return base64.b64encode(_wav_bytes(pcm)).decode("ascii"), notes


def _first_plan(info: VideoInfo, ffmpeg: str, start_s: float) -> _FramePlan:
    """The frame read's plan from the probe alone, before any packet is looked at."""
    seek_s = start_s
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    return _FramePlan(seek_s=seek_s, can_drop_packets=_can_drop_packets(info, ffmpeg))


def _checked_plan(
    path: Path, ffprobe: str, info: VideoInfo, span_s: tuple[float, float], plan: _FramePlan
) -> _FramePlan:
    """`plan` corrected from the packets around the range.

    The seek moves before the keyframe that precedes the range when that keyframe is earlier
    than the seek, and packets are not dropped when the range has a gap between packets.
    """
    if info.container in SEEK_MARGIN_CONTAINERS:
        keyframe_s = keyframe_before(
            path, ffprobe, info.video_stream, span_s[0], earliest_s=info.start_s
        )
        if keyframe_s is not None and keyframe_s < plan.seek_s:
            seek_s = max(info.start_s, keyframe_s - KEYFRAME_SEEK_LEAD_S)
            plan = dataclasses.replace(plan, seek_s=seek_s)
    if (
        plan.can_drop_packets
        and info.container in GAP_CHECK_CONTAINERS
        and has_gaps(read_packets(path, ffprobe, info.video_stream, span_s))
    ):
        plan = dataclasses.replace(plan, can_drop_packets=False)
    return plan


def _start_frames(
    path: Path, request: ReadRequest, ffmpeg: str, info: VideoInfo, plan: _FramePlan
) -> ChildProcess:
    """Start the ffmpeg process that writes the JPEG frames of the request's range to stdout.

    `-copyts` keeps the file's own timestamps. `-ss` and `-to` count from the file's start time.
    """
    start_s, end_s = request.start_s, request.end_s
    packet_filter = ["-bsf:v", _packet_filter(request, start_s)] if plan.can_drop_packets else []
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-nostdin",
        "-copyts",
        *packet_filter,
        "-ss",
        f"{plan.seek_s - info.start_s:.6f}",
        "-to",
        f"{end_s - info.start_s:.6f}",
        "-i",
        str(path),
        "-map",
        f"0:{info.video_stream}",
        "-vf",
        _frame_filter(request, (start_s, end_s)),
        "-fps_mode",
        "passthrough",
        "-f",
        "image2pipe",
        "-c:v",
        "mjpeg",
        "-q:v",
        "4",
        "-",
    ]
    frame_count = math.ceil((end_s - start_s) * request.fps) + 2
    return ChildProcess(
        command,
        limit_bytes=frame_count * FRAME_CEILING_BYTES,
        timeout_s=PROCESS_TIMEOUT_S,
        label=str(path),
    )


def _can_drop_packets(info: VideoInfo, ffmpeg: str) -> bool:
    """Whether the packet filter gives the same frames as decoding every packet, as probed."""
    if info.codec not in INTRA_CODECS or not info.is_constant_rate:
        return False
    version = ffmpeg_version(ffmpeg)
    return version is not None and version >= PACKET_FILTER_MIN_VERSION


def _frame_filter(request: ReadRequest, span_s: tuple[float, float]) -> str:
    """The ffmpeg filter chain: pick frames at `fps`, crop, fit to `size` and report times.

    Frames outside the range are dropped. The range is cut into steps of `1 / fps`, and the
    first frame in each step is picked. A step with no frame gives no frame.
    """
    start_s, end_s = span_s
    tolerance = SELECT_TOLERANCE_S
    is_in_range = f"gte(t,{start_s - tolerance:.6f})*lt(t,{end_s - tolerance:.6f})"
    step = f"floor((t-({start_s:.6f}))*{request.fps:g}+{tolerance * request.fps:.6f})"
    previous = step.replace("(t-", "(prev_selected_t-")
    chain = [f"select='{is_in_range}*(isnan(prev_selected_t)+gt({step},{previous}))'"]
    if request.crop:
        x, y, w, h = request.crop
        chain.append(f"crop=iw*{w}:ih*{h}:iw*{x}:ih*{y}")
    size = request.size
    chain.append(
        f"scale=w={size}:h={size}:force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    chain.append("showinfo")
    return ",".join(chain)


def _packet_filter(request: ReadRequest, start_s: float) -> str:
    """An input bitstream filter that drops packets `select` would not pick, before decoding.

    A packet is kept when a step boundary falls less than one packet duration before it, or when
    its duration is unknown. Only valid when `_can_drop_packets` holds and packets leave no gaps.
    """
    interval_s = 1 / request.fps
    offset = f"pts*tb-({start_s:.6f})+{SELECT_TOLERANCE_S}"
    drop = f"gt(d\\,0)*gte(mod({offset}\\,{interval_s:.9f})\\,d*tb+{SELECT_TOLERANCE_S})"
    return f"noise=drop={drop}"


def _start_audio(
    path: Path, ffmpeg: str, info: VideoInfo, span_s: tuple[float, float]
) -> ChildProcess:
    """Start the ffmpeg process that writes a range as 16 kHz mono PCM to stdout.

    `-copyts` keeps the file's own timestamps, so the trim to the range and the shift that makes
    the range's start sample 0 work in file time. When the audio stream starts later than the
    range, the gap is filled with silence. The output ends where the range or the audio stream
    ends. A seek under 50 ms into the file is left out: an input seek that close to the start
    drops the leading samples of an AAC stream.
    """
    start_s, end_s = span_s
    seek_s = start_s
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    offset_s = seek_s - info.start_s
    input_seek = ["-ss", f"{offset_s:.6f}"] if offset_s >= AUDIO_SEEK_MIN_S else []
    chain = (
        f"atrim=start={start_s:.6f}:end={end_s:.6f},asetpts=PTS-{start_s:.6f}/TB,"
        "aresample=async=1:first_pts=0"
    )
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-nostdin",
        "-copyts",
        *input_seek,
        "-i",
        str(path),
        "-map",
        f"0:{info.audio_stream}",
        "-af",
        chain,
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE_HZ),
        "-f",
        "s16le",
        "-",
    ]
    limit_bytes = math.ceil((end_s - start_s) * SAMPLE_RATE_HZ * BYTES_PER_SAMPLE)
    return ChildProcess(
        command,
        limit_bytes=limit_bytes + AUDIO_MARGIN_BYTES,
        timeout_s=PROCESS_TIMEOUT_S,
        label=str(path),
    )


def _collect_frames(job: ChildProcess) -> tuple[Frame, ...]:
    """The frames the process wrote, each paired with its time from the `showinfo` lines.

    A range that holds no frame gives none; ffmpeg 7.0 and later report that as a failure.
    """
    try:
        data, stderr = job.finish()
    except ProcessFailedError as error:
        if NO_FRAME_ERROR in error.stderr and not SHOWINFO_PATTERN.search(error.stderr):
            return ()
        raise
    times_s = frame_times(stderr)
    images = split_jpegs(data)
    if len(images) != len(times_s):
        raise ValueError(f"ffmpeg wrote {len(images)} frames and {len(times_s)} timestamps")
    return tuple(
        Frame(t_s=t_s, jpeg_b64=base64.b64encode(image).decode("ascii"))
        for t_s, image in zip(times_s, images, strict=True)
    )


def frame_times(stderr: str) -> list[float]:
    """Time of each frame `showinfo` reported in ffmpeg's `stderr`, in seconds.

    Times come from each frame's pts and the filter's time base, which keep full precision;
    `pts_time` is used when the time base line is missing.
    """
    matches = SHOWINFO_PATTERN.findall(stderr)
    time_base = SHOWINFO_TIME_BASE.search(stderr)
    if time_base is None or "0" in {time_base[1], time_base[2]}:
        return [float(pts_time) for _, pts_time in matches]
    numerator, denominator = int(time_base[1]), int(time_base[2])
    return [int(pts) * numerator / denominator for pts, _ in matches]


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


def _wav_bytes(pcm: bytes) -> bytes:
    """A WAV file holding 16 kHz mono 16-bit little-endian `pcm`."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(BYTES_PER_SAMPLE)
        wav.setframerate(SAMPLE_RATE_HZ)
        wav.writeframes(pcm)
    return buffer.getvalue()
