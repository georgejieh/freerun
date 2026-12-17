"""Reads frames and audio from a video file with ffmpeg."""

import dataclasses
import time
from pathlib import Path

from .audio import clip, collect_pcm, start_audio
from .frames import (
    INTRA_TIMEOUT_ADVICE,
    SELECT_TOLERANCE_S,
    TIMEOUT_ADVICE,
    FramePlan,
    can_drop_packets,
    collect_frames,
    start_frames,
)
from .packets import (
    FIRST_PACKET_INTERVAL,
    KEYFRAME_SEARCH_S,
    SEEK_MARGIN_CONTAINERS,
    SEEK_MARGIN_S,
    first_packet_s,
    keyframe_before,
    start_listing,
)
from .probe import VideoInfo, ffmpeg_version
from .process import ChildProcess, ProcessFailedError, ProcessTimeoutError
from .read_request import ReadRequest
from .results import Frame, ReadResult
from .seek_failure import SeekFailedError

# `-fps_mode` needs ffmpeg 5.1 or later.
MIN_FFMPEG_VERSION = (5, 1)
# How long the processes of one read may take together.
READ_TIMEOUT_S = 30.0
FROM_FILE_START_ADVICE = (
    "the read decodes from the start of the file, because {reason}; read a range nearer the start"
)
NO_KEYFRAME_REASON = f"no keyframe lies within {max(KEYFRAME_SEARCH_S):g} s before the range"
LISTING_FAILED_REASON = "ffprobe could not list the packets before the range"
SEEK_FAILED_REASON = "ffmpeg could not seek in it"


@dataclasses.dataclass(frozen=True, slots=True)
class _Source:
    """The file a read decodes, its probe result, the tools that read it and the read's deadline.

    `deadline_s` is the `time.monotonic` time by which every process of the read must finish.
    """

    path: Path
    info: VideoInfo
    ffmpeg: str
    ffprobe: str
    deadline_s: float


def file_span(path: Path, info: VideoInfo) -> tuple[float, float]:
    """Where the file's media starts and ends, in seconds; ValueError when its end is unknown."""
    if info.end_s is None:
        raise ValueError(f"{path} has no known duration, so no range of it can be read")
    return info.start_s, info.end_s


def read_video_file(
    path: Path, request: ReadRequest, ffmpeg: str, *, ffprobe: str, info: VideoInfo
) -> ReadResult:
    """Frames and audio of `path` over the request's range, labelled with times in the file.

    `info` is the file's probe result. The range is clamped to the file's own times, which
    start at `VideoInfo.start_s`. Every frame lies in the range, and sample 0 of the clip is
    the range's start.
    """
    _check_version(ffmpeg)
    first_s, last_s = file_span(path, info)
    start_s, end_s = max(request.start_s, first_s), min(request.end_s, last_s)
    if end_s <= start_s:
        raise ValueError(f"{path} has no media between {request.start_s} and {request.end_s} s")
    request = dataclasses.replace(request, start_s=start_s, end_s=end_s)
    notes: list[str] = []
    if request.has_audio and not info.has_audio:
        notes.append("no audio in this file")
    frames, pcm, audio_start_s = _read_streams(path, request, ffmpeg, ffprobe, info)
    if request.has_frames:
        notes.extend(_frame_notes(frames, (start_s, end_s), info))
    wav_b64 = None
    if pcm is not None:
        audio_info = dataclasses.replace(info, audio_start_s=audio_start_s)
        wav_b64, audio_notes = clip(pcm, (start_s, end_s), audio_info)
        notes.extend(audio_notes)
    return ReadResult(
        start_s=start_s, end_s=end_s, frames=frames, wav_b64=wav_b64, notes=tuple(notes)
    )


def _read_streams(
    path: Path, request: ReadRequest, ffmpeg: str, ffprobe: str, info: VideoInfo
) -> tuple[tuple[Frame, ...], bytes | None, float]:
    """The frames, the PCM and where the audio stream starts, for the request's range.

    The PCM is None when no audio is read. Every process of the read finishes within
    `READ_TIMEOUT_S` of its start, and every process started is closed before this returns.
    """
    source = _Source(path, info, ffmpeg, ffprobe, time.monotonic() + READ_TIMEOUT_S)
    jobs: list[ChildProcess] = []
    try:
        audio_job = first_packet_job = None
        if request.has_audio and info.has_audio:
            span_s = (request.start_s, request.end_s)
            audio_job = _started(jobs, start_audio(path, ffmpeg, info, span_s))
            first_packet_job = _first_packet_listing(source, jobs)
        frames = _read_frames(source, request, jobs) if request.has_frames else ()
        audio_start_s = _audio_start_s(source, first_packet_job)
        pcm = _read_audio(source, request, audio_job, jobs) if audio_job else None
    finally:
        for job in jobs:
            job.close()
    return frames, pcm, audio_start_s


def _read_frames(
    source: _Source, request: ReadRequest, jobs: list[ChildProcess]
) -> tuple[Frame, ...]:
    """The frames of the request's range; every process started is added to `jobs`.

    A frame process whose seek fails runs again from the start of the file.
    """
    path, info, ffmpeg = source.path, source.info, source.ffmpeg
    plan = _first_plan(info, ffmpeg, request.start_s)
    try:
        job = _started(jobs, start_frames(path, request, ffmpeg, info, plan))
        checked = _checked_plan(source, request.start_s, plan)
        if checked != plan:
            job.close()
            plan = checked
            job = _started(jobs, start_frames(path, request, ffmpeg, info, plan))
        try:
            return collect_frames(job, path, deadline_s=source.deadline_s)
        except SeekFailedError:
            plan = _from_file_start(plan, info, SEEK_FAILED_REASON)
            retry = _started(jobs, start_frames(path, request, ffmpeg, info, plan))
            return collect_frames(retry, path, deadline_s=source.deadline_s)
    except ProcessTimeoutError as error:
        raise _timeout_error(source, plan.timeout_advice) from error


def _read_audio(
    source: _Source, request: ReadRequest, job: ChildProcess, jobs: list[ChildProcess]
) -> bytes:
    """The PCM of the request's range from the audio process `job`.

    When its seek fails, a process that decodes from the start of the file takes its place, and
    is added to `jobs`.
    """
    advice = TIMEOUT_ADVICE
    try:
        try:
            return collect_pcm(job, source.path, deadline_s=source.deadline_s)
        except SeekFailedError:
            advice = FROM_FILE_START_ADVICE.format(reason=SEEK_FAILED_REASON)
            span_s = (request.start_s, request.end_s)
            retry = start_audio(source.path, source.ffmpeg, source.info, span_s, should_seek=False)
            return collect_pcm(_started(jobs, retry), source.path, deadline_s=source.deadline_s)
    except ProcessTimeoutError as error:
        raise _timeout_error(source, advice) from error


def _timeout_error(source: _Source, advice: str) -> ProcessTimeoutError:
    """The error for a read of `source` that ran past its deadline, ending with `advice`."""
    return ProcessTimeoutError(
        f"{source.path} took longer than {READ_TIMEOUT_S:g} s to read; {advice}"
    )


def _started(jobs: list[ChildProcess], job: ChildProcess) -> ChildProcess:
    """`job`, added to `jobs`."""
    jobs.append(job)
    return job


def _first_packet_listing(source: _Source, jobs: list[ChildProcess]) -> ChildProcess | None:
    """Start listing the audio stream's first packet when its probed start needs checking.

    When probing stops before an audio stream's first packet, ffprobe gives the stream the start
    time of the file. A start time equal to the file's is therefore checked against the stream's
    first packet; the listing runs while the read's other processes do and is added to `jobs`.
    Returns None when no check is needed.
    """
    info = source.info
    if info.audio_stream is None or info.audio_start_s > info.start_s:
        return None
    listing = start_listing(source.path, source.ffprobe, info.audio_stream, FIRST_PACKET_INTERVAL)
    return _started(jobs, listing)


def _audio_start_s(source: _Source, listing: ChildProcess | None) -> float:
    """Where the audio stream starts, in seconds, from the probe and the first-packet `listing`.

    The probe's time is kept when there is no listing, when it fails, or when it finds a packet
    no later than that time.
    """
    start_s = source.info.audio_start_s
    if listing is None:
        return start_s
    try:
        first_s = first_packet_s(listing, source.path, deadline_s=source.deadline_s)
    except ValueError:
        return start_s
    return start_s if first_s is None else max(start_s, first_s)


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


def _first_plan(info: VideoInfo, ffmpeg: str, start_s: float) -> FramePlan:
    """The frame read's plan from the probe alone, before any packet is looked at.

    The seek lies at the range's start, where it lands on a keyframe shown at that start, or in
    MPEG-TS and MPEG-PS `SEEK_MARGIN_S` before it.
    """
    seek_s = max(info.start_s, start_s)
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    can_drop = can_drop_packets(info, ffmpeg)
    advice = INTRA_TIMEOUT_ADVICE if can_drop else TIMEOUT_ADVICE
    return FramePlan(seek_s=seek_s, can_drop_packets=can_drop, timeout_advice=advice)


def _checked_plan(source: _Source, start_s: float, plan: FramePlan) -> FramePlan:
    """`plan` corrected from the keyframes before the range, in containers without an index.

    The seek moves to the keyframe that precedes the range when that keyframe is earlier than
    the seek. When no keyframe is found, or the packets cannot be listed, the read decodes from
    the start of the file.
    """
    info = source.info
    if info.container not in SEEK_MARGIN_CONTAINERS or plan.seek_s <= info.start_s:
        return plan
    try:
        keyframe_s = keyframe_before(
            source.path, source.ffprobe, info, start_s, deadline_s=source.deadline_s
        )
    except ProcessFailedError:
        return _from_file_start(plan, info, LISTING_FAILED_REASON)
    if keyframe_s is None:
        return _from_file_start(plan, info, NO_KEYFRAME_REASON)
    if keyframe_s < plan.seek_s:
        return dataclasses.replace(plan, seek_s=max(info.start_s, keyframe_s))
    return plan


def _from_file_start(plan: FramePlan, info: VideoInfo, reason: str) -> FramePlan:
    """`plan` changed to decode from the start of the file, for `reason`."""
    advice = FROM_FILE_START_ADVICE.format(reason=reason)
    return dataclasses.replace(plan, seek_s=info.start_s, timeout_advice=advice)
