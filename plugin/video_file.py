"""Reads frames and audio from a video file with ffmpeg."""

import dataclasses
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from .audio import audio_seek_s, clip, collect_pcm, start_audio
from .frame_seeks import (
    FROM_FILE_START_ADVICE,
    MAX_FRAME_PROCESSES,
    SEEK_FAILED_REASON,
    can_be_late,
    checked_plan,
    earlier_plan,
    first_plan,
    from_file_start,
)
from .frames import (
    SELECT_TOLERANCE_S,
    TIMEOUT_ADVICE,
    FrameDecode,
    FramePlan,
    collect_frames,
    frames_in_range,
    has_read_packets,
    start_frames,
    start_packet_count,
)
from .packets import FIRST_PACKET_INTERVAL, first_packet_s, start_listing
from .probe import VideoInfo, ffmpeg_version
from .process import ChildProcess, ProcessTimeoutError, ReadProcesses
from .read_request import ReadRequest, ReadSource
from .results import Frame, ReadResult
from .seek_failure import SeekFailedError

# `-fps_mode` needs ffmpeg 5.1 or later.
MIN_FFMPEG_VERSION = (5, 1)
# How long one read may take, from the tool call to its result.
READ_TIMEOUT_S = 30.0


def file_span(path: Path, info: VideoInfo) -> tuple[float, float]:
    """Where the file's media starts and ends, in seconds; ValueError when its end is unknown."""
    if info.end_s is None:
        raise ValueError(f"{path} has no known duration, so no range of it can be read")
    return info.start_s, info.end_s


# The file, its probe result, both tools, the request and the deadline are each an input.
def read_video_file(  # noqa: PLR0913
    path: Path,
    request: ReadRequest,
    ffmpeg: str,
    *,
    ffprobe: str,
    info: VideoInfo,
    deadline_s: float | None = None,
) -> ReadResult:
    """Frames and audio of `path` over the request's range, labelled with times in the file.

    `info` is the file's probe result. The range is clamped to the file's own times, which
    start at `VideoInfo.start_s`. Every frame lies in the range, and sample 0 of the clip is
    the range's start. Every process of the read finishes by `deadline_s`, a `time.monotonic`
    time, or within `READ_TIMEOUT_S` when it is None, and is closed before this returns.
    """
    if deadline_s is None:
        deadline_s = time.monotonic() + READ_TIMEOUT_S
    version = _checked_version(path, ffmpeg, deadline_s)
    first_s, last_s = file_span(path, info)
    start_s, end_s = max(request.start_s, first_s), min(request.end_s, last_s)
    if end_s <= start_s:
        raise ValueError(f"{path} has no media between {request.start_s} and {request.end_s} s")
    request = dataclasses.replace(request, start_s=start_s, end_s=end_s)
    notes: list[str] = []
    if request.has_audio and not info.has_audio:
        notes.append("no audio in this file")
    source = ReadSource(path, info, ffmpeg, ffprobe, version, deadline_s)
    frames, audio = _read_streams(source, request)
    if request.has_frames:
        notes.extend(_frame_notes(frames, (start_s, end_s), info))
    wav_b64 = None
    if audio is not None:
        pcm, audio_start_s = audio
        audio_info = dataclasses.replace(info, audio_start_s=audio_start_s)
        wav_b64, audio_notes = clip(pcm, (start_s, end_s), audio_info)
        notes.extend(audio_notes)
    return ReadResult(
        start_s=start_s, end_s=end_s, frames=frames, wav_b64=wav_b64, notes=tuple(notes)
    )


def _read_streams(
    source: ReadSource, request: ReadRequest
) -> tuple[tuple[Frame, ...], tuple[bytes, float] | None]:
    """The frames, and the PCM with where the audio stream starts, for the request's range.

    The audio is None when no audio is read. It is read on a second thread while this one reads
    the frames; when it fails, the frame read stops and the audio's error is raised, unless the
    frame read ran out of time too. Every process started is closed before this returns.
    """
    processes = ReadProcesses()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            audio = _start_audio_read(pool, source, request, processes)
            try:
                frames = _read_frames(source, request, processes) if request.has_frames else ()
            except Exception as error:
                # Only a failed audio read closes the processes before the frame read ends.
                is_timeout = isinstance(error, ProcessTimeoutError)
                if audio is not None and processes.is_closed and not is_timeout:
                    raise audio.exception() from None
                raise
            return frames, None if audio is None else audio.result()
        finally:
            processes.close()


def _start_audio_read(
    pool: ThreadPoolExecutor, source: ReadSource, request: ReadRequest, processes: ReadProcesses
) -> Future[tuple[bytes, float]] | None:
    """Start `_read_audio` on `pool`, or return None when the read has no audio.

    An audio read that fails closes `processes`, which stops the frame read.
    """
    if not (request.has_audio and source.info.has_audio):
        return None
    try:
        audio = pool.submit(_read_audio, source, request, processes)
    except RuntimeError as error:
        raise ValueError(
            f"{source.path} could not be read: no thread could read its audio: {error}"
        ) from error

    def stop_after_failure(done: Future[tuple[bytes, float]]) -> None:
        error = done.exception()
        if error is not None:
            processes.close(has_timed_out=isinstance(error, ProcessTimeoutError))

    audio.add_done_callback(stop_after_failure)
    return audio


def _read_frames(
    source: ReadSource, request: ReadRequest, processes: ReadProcesses
) -> tuple[Frame, ...]:
    """The frames of the request's range; every process started is added to `processes`.

    A frame process whose seek fails runs again from the start of the file. One that can have
    missed frames at the range's start runs again from an earlier seek, as `earlier_plan` says,
    until one decode is complete or one decodes from the start of the file. The read starts at
    most `MAX_FRAME_PROCESSES` frame processes. A frame read that fails once its deadline has
    passed, such as one stopped by an audio read that ran out of time, raises the timeout error
    with the plan's advice.
    """
    path, info, ffmpeg = source.path, source.info, source.ffmpeg
    plan = first_plan(source, request.start_s)
    decodes: list[FrameDecode] = []
    try:
        job = processes.add(start_frames(path, request, ffmpeg, info, plan))
        started = 1
        checked = checked_plan(source, request.start_s, plan, processes)
        if checked != plan:
            job.close()
            plan = checked
            job = processes.add(start_frames(path, request, ffmpeg, info, plan))
            started += 1
        while True:
            try:
                decode = _collected(source, request, plan, job, processes, decodes=tuple(decodes))
            except SeekFailedError:
                if plan.seek_s <= info.start_s:
                    raise
                plan = from_file_start(plan, info, SEEK_FAILED_REASON)
            else:
                decodes.append(decode)
                processes_left = MAX_FRAME_PROCESSES - started
                earlier = earlier_plan(
                    info, request.start_s, plan, tuple(decodes), processes_left=processes_left
                )
                if earlier is None:
                    return frames_in_range(decode.frames, request)
                plan = earlier
            job = processes.add(start_frames(path, request, ffmpeg, info, plan))
            started += 1
    except ValueError as error:
        has_timed_out = isinstance(error, ProcessTimeoutError) or processes.has_timed_out
        if has_timed_out or time.monotonic() >= source.deadline_s:
            raise _timeout_error(source.path, plan.timeout_advice) from error
        raise


# The read, its request, the plan, its process, the read's processes and the decodes before it;
# a record of some of them would have this one user.
def _collected(  # noqa: PLR0913
    source: ReadSource,
    request: ReadRequest,
    plan: FramePlan,
    job: ChildProcess,
    processes: ReadProcesses,
    *,
    decodes: tuple[FrameDecode, ...],
) -> FrameDecode:
    """What the frame process `job` of `plan` returned, after the late `decodes` before it.

    A process whose seek can be late is stopped at its first frame when that frame shows that
    the decode is late. When a decode that drops packets returns no frame after decodes that read
    no packet, a second process from the same seek counts its packets, which the frame process
    does not log.
    """
    can_decode_be_late = can_be_late(source.info, plan)
    range_start_s = request.start_s if can_decode_be_late else None
    decode = collect_frames(
        job, source.path, deadline_s=source.deadline_s, range_start_s=range_start_s
    )
    is_unknown_count = plan.can_drop_packets and decode.first_s is None and can_decode_be_late
    if is_unknown_count and not any(earlier.has_packets for earlier in decodes):
        count = processes.add(start_packet_count(source.path, source.ffmpeg, source.info, plan))
        has_packets = has_read_packets(count, deadline_s=source.deadline_s)
        decode = dataclasses.replace(decode, has_packets=has_packets)
    return decode


def _read_audio(
    source: ReadSource, request: ReadRequest, processes: ReadProcesses
) -> tuple[bytes, float]:
    """The PCM of the request's range and where the audio stream starts, in seconds.

    Every process started is added to `processes`. When the probe gives the video stream the
    file's start, the video's first packet is listed: a seek before it would lose audio, so the
    process starts again without that seek. When the seek fails, a process that decodes from the
    start of the file takes its place.
    """
    path, info, ffmpeg = source.path, source.info, source.ffmpeg
    span_s = (request.start_s, request.end_s)
    advice = TIMEOUT_ADVICE
    try:
        job = processes.add(start_audio(path, ffmpeg, info, span_s))
        audio_listing = _first_packet_listing(
            source, processes, info.audio_stream, info.audio_start_s
        )
        seek_s = audio_seek_s(info, request.start_s)
        if seek_s is not None:
            video_listing = _first_packet_listing(
                source, processes, info.video_stream, info.video_start_s
            )
            video_start_s = _stream_start_s(source, video_listing, info.video_start_s)
            video_info = dataclasses.replace(info, video_start_s=video_start_s)
            if audio_seek_s(video_info, request.start_s) != seek_s:
                job.close()
                job = processes.add(start_audio(path, ffmpeg, video_info, span_s))
        try:
            pcm = collect_pcm(job, path, deadline_s=source.deadline_s)
        except SeekFailedError:
            advice = FROM_FILE_START_ADVICE.format(reason=SEEK_FAILED_REASON)
            retry = start_audio(path, ffmpeg, info, span_s, should_seek=False)
            pcm = collect_pcm(processes.add(retry), path, deadline_s=source.deadline_s)
    except ProcessTimeoutError as error:
        raise _timeout_error(source.path, advice) from error
    return pcm, _stream_start_s(source, audio_listing, info.audio_start_s)


def _timeout_error(path: Path, advice: str) -> ProcessTimeoutError:
    """The error for a read of `path` that ran past its deadline, ending with `advice`."""
    return ProcessTimeoutError(f"{path} took longer than {READ_TIMEOUT_S:g} s to read; {advice}")


def _first_packet_listing(
    source: ReadSource, processes: ReadProcesses, stream: int, probed_s: float
) -> ChildProcess | None:
    """Start listing the first packet of `stream` when its probed start, `probed_s`, needs a check.

    When probing stops before a stream's first packet, ffprobe gives the stream the start time
    of the file. A start time equal to the file's is therefore checked against the stream's
    first packet; the listing runs while the read's other processes do and is added to
    `processes`. Returns None when no check is needed.
    """
    if probed_s > source.info.start_s:
        return None
    listing = start_listing(source.path, source.ffprobe, stream, FIRST_PACKET_INTERVAL)
    return processes.add(listing)


def _stream_start_s(source: ReadSource, listing: ChildProcess | None, probed_s: float) -> float:
    """Where a stream starts, in seconds, from its probed start and its first-packet `listing`.

    The probed time `probed_s` is kept when there is no listing, when it fails, or when it finds
    a packet no later than that time.
    """
    if listing is None:
        return probed_s
    try:
        first_s = first_packet_s(listing, source.path, deadline_s=source.deadline_s)
    except ValueError:
        return probed_s
    return probed_s if first_s is None else max(probed_s, first_s)


def _checked_version(path: Path, ffmpeg: str, deadline_s: float) -> tuple[int, int] | None:
    """The version of the ffmpeg at `ffmpeg`; ValueError when it is older than the reads need.

    A lookup that runs past `deadline_s` raises the timeout error of the read of `path`.
    """
    try:
        version = ffmpeg_version(ffmpeg, deadline_s=deadline_s)
    except ProcessTimeoutError as error:
        raise _timeout_error(path, TIMEOUT_ADVICE) from error
    if version is not None and version < MIN_FFMPEG_VERSION:
        raise ValueError(
            f"ffmpeg {version[0]}.{version[1]} is installed; freerun needs ffmpeg "
            f"{MIN_FFMPEG_VERSION[0]}.{MIN_FFMPEG_VERSION[1]} or later"
        )
    return version


def _frame_notes(
    frames: tuple[Frame, ...], span_s: tuple[float, float], info: VideoInfo
) -> list[str]:
    """Notes on frames missing from the start of the range.

    The first frame is late when it lies more than one frame interval of the average rate into
    the range: ffprobe can give a file whose frame times jitter its time base's rate as its
    base rate.
    """
    start_s, end_s = span_s
    if not frames:
        return [f"no frame could be read between {start_s:.2f} and {end_s:.2f} s"]
    late_s = frames[0].t_s - start_s
    fps = info.average_fps or info.fps
    if fps > 0 and late_s > 1 / fps + SELECT_TOLERANCE_S:
        return [f"the first frame read is at {frames[0].t_s:.2f} s, {late_s:.2f} s into the range"]
    return []
