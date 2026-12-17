"""Reads frames and audio from a video file with ffmpeg, and finds sound onsets in audio."""

import base64
import io
import math
import re
import sys
import wave
from array import array
from bisect import bisect_left, insort
from collections import deque
from pathlib import Path

from .probe import VideoInfo, ffmpeg_version
from .process import ChildProcess, ProcessTimeoutError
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
# Input bitstream filters need ffmpeg 7.0 or later.
PACKET_FILTER_MIN_VERSION = (7, 0)
# Containers without a keyframe index: a seek lands near the target, often after the keyframe
# that precedes it, so frames are read from this far before the range.
SEEK_MARGIN_CONTAINERS = frozenset({"mpegts", "mpeg"})
SEEK_MARGIN_S = 3.0
JPEG_BOUNDARY = b"\xff\xd9\xff\xd8"
JPEG_START = b"\xff\xd8"
SHOWINFO_PATTERN = re.compile(
    r"\] n:\s*\d+ pts:\s*-?\d+ pts_time:(-?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)"
)
TIMEOUT_ADVICE = "read a shorter range or lower fps"

ONSET_WINDOW_S = 0.01
ONSET_FLOOR_SPAN_S = 0.5
ONSET_FACTOR = 3.0
ONSET_MIN_LEVEL = 500.0
ONSET_REFRACTORY_S = 0.1


def read_video_file(
    path: Path, request: ReadRequest, ffmpeg: str, *, info: VideoInfo
) -> ReadResult:
    """Frames and audio of `path` over the request's range, labelled with times in the file.

    `info` is the file's probe result. The range is clamped to the file's own timeline, which
    starts at `VideoInfo.start_s`. Every frame lies in the range, and sample 0 of the clip is
    the range's start.
    """
    start_s = max(request.start_s, info.start_s)
    end_s = min(request.end_s, info.start_s + info.duration_s)
    if end_s <= start_s:
        raise ValueError(f"{path} has no media between {request.start_s} and {request.end_s} s")
    has_audio = request.has_audio and info.has_audio
    notes: list[str] = []
    if request.has_audio and not info.has_audio:
        notes.append("no audio in this file")

    frame_job = audio_job = None
    try:
        if request.has_frames:
            frame_job = _start_frames(path, request, ffmpeg, info, (start_s, end_s))
        if has_audio:
            audio_job = _start_audio(path, ffmpeg, info, (start_s, end_s))
        frames = _collect_frames(frame_job) if frame_job else ()
        pcm = audio_job.finish()[0] if audio_job else b""
    except ProcessTimeoutError as error:
        raise ProcessTimeoutError(f"{error}; {TIMEOUT_ADVICE}") from error
    finally:
        for job in (frame_job, audio_job):
            if job:
                job.close()

    if request.has_frames:
        notes.extend(_frame_notes(frames, (start_s, end_s), info))
    wav_b64 = None
    if audio_job:
        wav_b64, audio_notes = _clip(pcm, (start_s, end_s), info)
        notes.extend(audio_notes)
    return ReadResult(
        start_s=start_s, end_s=end_s, frames=frames, wav_b64=wav_b64, notes=tuple(notes)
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
    if audio_to_s - audio_from_s < AUDIO_COVERAGE_TOLERANCE_S:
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


def _start_frames(
    path: Path, request: ReadRequest, ffmpeg: str, info: VideoInfo, span_s: tuple[float, float]
) -> ChildProcess:
    """Start the ffmpeg process that writes the JPEG frames of a range to stdout.

    `-copyts` keeps the file's own timestamps. `-ss` and `-to` count from the file's start time.
    """
    start_s, end_s = span_s
    seek_s = start_s
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    packet_filter = (
        ["-bsf:v", _packet_filter(request, start_s)] if _can_drop_packets(info, ffmpeg) else []
    )
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-copyts",
        *packet_filter,
        "-ss",
        f"{seek_s - info.start_s:.6f}",
        "-to",
        f"{end_s - info.start_s:.6f}",
        "-i",
        str(path),
        "-map",
        f"0:{info.video_stream}",
        "-vf",
        _frame_filter(request, span_s),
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
    """Whether the packet filter gives the same frames as decoding every packet."""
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
    its duration is unknown. Only valid when `_can_drop_packets` holds.
    """
    interval_s = 1 / request.fps
    offset = f"pts*tb-({start_s:.6f})+{SELECT_TOLERANCE_S}"
    drop = f"gt(d\\,0)*gte(mod({offset}\\,{interval_s:.9f})\\,d*tb+{SELECT_TOLERANCE_S})"
    return f"noise=drop={drop}"


def _start_audio(
    path: Path, ffmpeg: str, info: VideoInfo, span_s: tuple[float, float]
) -> ChildProcess:
    """Start the ffmpeg process that writes a range as 16 kHz mono PCM to stdout.

    Sample 0 is the range's start: when the audio stream starts later, the gap is filled with
    silence. The output ends where the range or the audio stream ends. A seek under 50 ms into
    the file is applied after decoding: an input seek that close to the start drops the leading
    samples of an AAC stream and shifts the rest earlier.
    """
    start_s, end_s = span_s
    offset = f"{start_s - info.start_s:.6f}"
    is_near_start = start_s - info.start_s < AUDIO_SEEK_MIN_S
    input_seek = [] if is_near_start else ["-ss", offset]
    output_seek = ["-ss", offset] if is_near_start and start_s > info.start_s else []
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        *input_seek,
        "-i",
        str(path),
        *output_seek,
        "-t",
        f"{end_s - start_s:.6f}",
        "-map",
        f"0:{info.audio_stream}",
        "-af",
        "aresample=async=1:first_pts=0",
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
    """The frames the process wrote, each paired with its time from the `showinfo` lines."""
    data, stderr = job.finish()
    times_s = [float(match) for match in SHOWINFO_PATTERN.findall(stderr)]
    images = split_jpegs(data)
    if len(images) != len(times_s):
        raise ValueError(f"ffmpeg wrote {len(images)} frames and {len(times_s)} timestamps")
    return tuple(
        Frame(t_s=t_s, jpeg_b64=base64.b64encode(image).decode("ascii"))
        for t_s, image in zip(times_s, images, strict=True)
    )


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


def audio_onsets(pcm: bytes, rate: int) -> tuple[float, ...]:
    """Times in seconds from the start of `pcm` where a sound begins.

    `pcm` is 16-bit little-endian mono at `rate` Hz. A window of 10 ms is an onset when its level
    passes both a minimum and a multiple of the median level of the previous 500 ms, the previous
    window was not already above that bar, and 100 ms have passed since the last onset. A sound
    present from the first window is not an onset.
    """
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // BYTES_PER_SAMPLE * BYTES_PER_SAMPLE])
    if sys.byteorder == "big":
        samples.byteswap()
    window = max(1, round(rate * ONSET_WINDOW_S))
    floor_windows = round(ONSET_FLOOR_SPAN_S / ONSET_WINDOW_S)
    refractory_windows = round(ONSET_REFRACTORY_S / ONSET_WINDOW_S)

    recent: deque[float] = deque()
    ordered: list[float] = []
    onsets: list[float] = []
    is_loud = False
    last_index = -refractory_windows
    for index, level in enumerate(_window_levels(samples, window)):
        if ordered:
            bar = max(ordered[len(ordered) // 2] * ONSET_FACTOR, ONSET_MIN_LEVEL)
            is_rising = level > bar
            if is_rising and not is_loud and index - last_index >= refractory_windows:
                onsets.append(index * window / rate)
                last_index = index
        else:
            is_rising = level > ONSET_MIN_LEVEL
        is_loud = is_rising
        recent.append(level)
        insort(ordered, level)
        if len(recent) > floor_windows:
            del ordered[bisect_left(ordered, recent.popleft())]
    return tuple(onsets)


def _window_levels(samples: array[int], window: int) -> list[float]:
    """Root-mean-square level of each full window of `window` samples."""
    view = memoryview(samples)
    return [
        math.sqrt(math.sumprod(chunk, chunk) / window)
        for chunk in (view[i : i + window] for i in range(0, len(view) - window + 1, window))
    ]
