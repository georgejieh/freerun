"""Reads frames and audio from a video file with ffmpeg."""

import dataclasses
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
    KEYFRAME_SEARCH_S,
    SEEK_MARGIN_CONTAINERS,
    SEEK_MARGIN_S,
    first_packet_s,
    keyframe_before,
)
from .probe import VideoInfo, ffmpeg_version
from .process import ChildProcess, ProcessTimeoutError, SeekFailedError
from .read_request import ReadRequest
from .results import Frame, ReadResult

# `-fps_mode` needs ffmpeg 5.1 or later.
MIN_FFMPEG_VERSION = (5, 1)
FROM_FILE_START_ADVICE = (
    "the read decodes from the start of the file, because {reason}; read a range nearer the start"
)
NO_KEYFRAME_REASON = f"no keyframe lies within {max(KEYFRAME_SEARCH_S):g} s before the range"
SEEK_FAILED_REASON = "ffmpeg could not seek in it"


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

    The PCM is None when no audio is read. A process whose seek fails runs again from the start
    of the file. Every process started is closed before this returns.
    """
    span_s = (request.start_s, request.end_s)
    jobs: list[ChildProcess] = []
    plan = frame_job = audio_job = None
    try:
        if request.has_audio and info.has_audio:
            audio_job = _started(jobs, start_audio(path, ffmpeg, info, span_s))
        if request.has_frames:
            plan = _first_plan(info, ffmpeg, request.start_s)
            frame_job = _started(jobs, start_frames(path, request, ffmpeg, info, plan))
            checked = _checked_plan(path, ffprobe, info, request.start_s, plan)
            if checked != plan:
                frame_job.close()
                plan = checked
                frame_job = _started(jobs, start_frames(path, request, ffmpeg, info, plan))
        audio_start_s = _audio_start_s(path, ffprobe, info) if audio_job else info.audio_start_s
        frames: tuple[Frame, ...] = ()
        if frame_job:
            try:
                frames = collect_frames(frame_job)
            except SeekFailedError:
                plan = _from_file_start(plan, info, SEEK_FAILED_REASON)
                retry = start_frames(path, request, ffmpeg, info, plan)
                frames = collect_frames(_started(jobs, retry))
        pcm = None
        if audio_job:
            try:
                pcm = collect_pcm(audio_job)
            except SeekFailedError:
                retry = start_audio(path, ffmpeg, info, span_s, should_seek=False)
                pcm = collect_pcm(_started(jobs, retry))
    except ProcessTimeoutError as error:
        advice = plan.timeout_advice if plan else TIMEOUT_ADVICE
        raise ProcessTimeoutError(f"{error}; {advice}") from error
    finally:
        for job in jobs:
            job.close()
    return frames, pcm, audio_start_s


def _started(jobs: list[ChildProcess], job: ChildProcess) -> ChildProcess:
    """`job`, added to `jobs`."""
    jobs.append(job)
    return job


def _audio_start_s(path: Path, ffprobe: str, info: VideoInfo) -> float:
    """Where the audio stream starts, in seconds.

    When probing stops before an audio stream's first packet, ffprobe gives the stream the start
    time of the file. A start time equal to the file's is therefore checked against the stream's
    first packet, while the read's ffmpeg processes run.
    """
    if info.audio_stream is None or info.audio_start_s > info.start_s:
        return info.audio_start_s
    try:
        first_s = first_packet_s(path, ffprobe, info.audio_stream)
    except ValueError:
        return info.audio_start_s
    return info.audio_start_s if first_s is None else max(info.audio_start_s, first_s)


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

    The seek lies `SELECT_TOLERANCE_S` before the range, because ffmpeg drops the frames before
    an input seek's time, and `select` picks a frame that early.
    """
    seek_s = max(info.start_s, start_s - SELECT_TOLERANCE_S)
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    can_drop = can_drop_packets(info, ffmpeg)
    advice = INTRA_TIMEOUT_ADVICE if can_drop else TIMEOUT_ADVICE
    return FramePlan(seek_s=seek_s, can_drop_packets=can_drop, timeout_advice=advice)


def _checked_plan(
    path: Path, ffprobe: str, info: VideoInfo, start_s: float, plan: FramePlan
) -> FramePlan:
    """`plan` corrected from the keyframes before the range, in containers without an index.

    The seek moves to the keyframe that precedes the range when that keyframe is earlier than
    the seek. When no keyframe is found, the read decodes from the start of the file.
    """
    if info.container not in SEEK_MARGIN_CONTAINERS or plan.seek_s <= info.start_s:
        return plan
    keyframe_s = keyframe_before(path, ffprobe, info.video_stream, start_s, earliest_s=info.start_s)
    if keyframe_s is None:
        return _from_file_start(plan, info, NO_KEYFRAME_REASON)
    if keyframe_s < plan.seek_s:
        return dataclasses.replace(plan, seek_s=max(info.start_s, keyframe_s))
    return plan


def _from_file_start(plan: FramePlan, info: VideoInfo, reason: str) -> FramePlan:
    """`plan` changed to decode from the start of the file, for `reason`."""
    advice = FROM_FILE_START_ADVICE.format(reason=reason)
    return dataclasses.replace(plan, seek_s=info.start_s, timeout_advice=advice)
