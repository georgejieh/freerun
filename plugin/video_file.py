"""Reads frames and audio from a video file with ffmpeg."""

import dataclasses
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from .audio import audio_seek_s, clip, collect_pcm, start_audio
from .frames import (
    INTRA_TIMEOUT_ADVICE,
    SELECT_TOLERANCE_S,
    TIMEOUT_ADVICE,
    FramePlan,
    can_drop_packets,
    collect_frames,
    frames_in_range,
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
from .process import ChildProcess, ProcessFailedError, ProcessTimeoutError, ReadProcesses
from .read_request import ReadRequest
from .results import Frame, ReadResult
from .seek_failure import SeekFailedError

# `-fps_mode` needs ffmpeg 5.1 or later.
MIN_FFMPEG_VERSION = (5, 1)
# How long one read may take, from the tool call to its result.
READ_TIMEOUT_S = 30.0
# A frame read that can miss frames at the range's start runs again from a seek at least this far
# before the range, then from twice as far each time, as `_earlier_plan` says.
RESEEK_MARGIN_S = 1.0
# The most frame intervals a keyframe is taken to be shown after its decode time: the most frames
# H.264 can reorder. A frame rate that varies can stretch the interval, so this is a rule of thumb.
MAX_REORDER_FRAMES = 16
FROM_FILE_START_ADVICE = (
    "the read decodes from the start of the file, because {reason}; read a range nearer the start"
)
NO_KEYFRAME_REASON = f"no keyframe lies within {max(KEYFRAME_SEARCH_S):g} s before the range"
LISTING_FAILED_REASON = "ffprobe could not list the packets before the range"
SEEK_FAILED_REASON = "ffmpeg could not seek in it"
LATE_DECODE_REASON = "its seeks landed after the range's start"


@dataclasses.dataclass(frozen=True, slots=True)
class _Source:
    """The file a read decodes, its probe result, the tools that read it and the read's deadline.

    `version` is ffmpeg's major and minor version, None when unknown. `deadline_s` is the
    `time.monotonic` time by which every process of the read must finish.
    """

    path: Path
    info: VideoInfo
    ffmpeg: str
    ffprobe: str
    version: tuple[int, int] | None
    deadline_s: float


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
    version = _checked_version(ffmpeg, deadline_s)
    first_s, last_s = file_span(path, info)
    start_s, end_s = max(request.start_s, first_s), min(request.end_s, last_s)
    if end_s <= start_s:
        raise ValueError(f"{path} has no media between {request.start_s} and {request.end_s} s")
    request = dataclasses.replace(request, start_s=start_s, end_s=end_s)
    notes: list[str] = []
    if request.has_audio and not info.has_audio:
        notes.append("no audio in this file")
    source = _Source(path, info, ffmpeg, ffprobe, version, deadline_s)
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
    source: _Source, request: ReadRequest
) -> tuple[tuple[Frame, ...], tuple[bytes, float] | None]:
    """The frames, and the PCM with where the audio stream starts, for the request's range.

    The audio is None when no audio is read. It is read on a second thread while this one reads
    the frames; when it fails, the frame read stops and the audio's error is raised. Every
    process started is closed before this returns.
    """
    processes = ReadProcesses()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            audio = _start_audio_read(pool, source, request, processes)
            try:
                frames = _read_frames(source, request, processes) if request.has_frames else ()
            except Exception:
                # Only a failed audio read closes the processes before the frame read ends.
                if audio is not None and processes.is_closed:
                    raise audio.exception() from None
                raise
            return frames, None if audio is None else audio.result()
        finally:
            processes.close()


def _start_audio_read(
    pool: ThreadPoolExecutor, source: _Source, request: ReadRequest, processes: ReadProcesses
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
        if done.exception() is not None:
            processes.close()

    audio.add_done_callback(stop_after_failure)
    return audio


def _read_frames(
    source: _Source, request: ReadRequest, processes: ReadProcesses
) -> tuple[Frame, ...]:
    """The frames of the request's range; every process started is added to `processes`.

    A frame process whose seek fails runs again from the start of the file. One that can have
    missed frames at the range's start runs again from an earlier seek, as `_earlier_plan` says.
    """
    path, info, ffmpeg = source.path, source.info, source.ffmpeg
    plan = _first_plan(source, request.start_s)
    try:
        job = processes.add(start_frames(path, request, ffmpeg, info, plan))
        checked = _checked_plan(source, request.start_s, plan)
        if checked != plan:
            job.close()
            plan = checked
            job = processes.add(start_frames(path, request, ffmpeg, info, plan))
        while True:
            try:
                decoded = collect_frames(job, path, deadline_s=source.deadline_s)
            except SeekFailedError:
                if plan.seek_s <= info.start_s:
                    raise
                plan = _from_file_start(plan, info, SEEK_FAILED_REASON)
            else:
                earlier = _earlier_plan(info, request, plan, decoded)
                if earlier is None:
                    return frames_in_range(decoded, request)
                plan = earlier
            job = processes.add(start_frames(path, request, ffmpeg, info, plan))
    except ProcessTimeoutError as error:
        raise _timeout_error(source, plan.timeout_advice) from error


def _read_audio(
    source: _Source, request: ReadRequest, processes: ReadProcesses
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
        raise _timeout_error(source, advice) from error
    return pcm, _stream_start_s(source, audio_listing, info.audio_start_s)


def _timeout_error(source: _Source, advice: str) -> ProcessTimeoutError:
    """The error for a read of `source` that ran past its deadline, ending with `advice`."""
    return ProcessTimeoutError(
        f"{source.path} took longer than {READ_TIMEOUT_S:g} s to read; {advice}"
    )


def _first_packet_listing(
    source: _Source, processes: ReadProcesses, stream: int, probed_s: float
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


def _stream_start_s(source: _Source, listing: ChildProcess | None, probed_s: float) -> float:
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


def _checked_version(ffmpeg: str, deadline_s: float) -> tuple[int, int] | None:
    """The version of the ffmpeg at `ffmpeg`; ValueError when it is older than the reads need."""
    version = ffmpeg_version(ffmpeg, deadline_s=deadline_s)
    if version is not None and version < MIN_FFMPEG_VERSION:
        raise ValueError(
            f"ffmpeg {version[0]}.{version[1]} is installed; freerun needs ffmpeg "
            f"{MIN_FFMPEG_VERSION[0]}.{MIN_FFMPEG_VERSION[1]} or later"
        )
    return version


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


def _first_plan(source: _Source, start_s: float) -> FramePlan:
    """The frame read's plan from the probe alone, before any packet is looked at.

    The seek lies at the range's start, or in MPEG-TS and MPEG-PS `SEEK_MARGIN_S` before it. A
    range that starts when a keyframe is shown can decode from that keyframe in MP4 and MOV
    files. In Matroska, AVI and FLV files with B-frames, ffmpeg seeks 3/23 s (about 130 ms)
    earlier, as for every format whose demuxer does not seek by presentation time, so the read
    can decode from the keyframe before; ASF seeks can land a keyframe or more early. In MP4
    files without an edit list, MP4 files with open GOPs and NUT files, a seek shortly before a
    keyframe is shown can land on that keyframe, and `_earlier_plan` seeks again.
    """
    info = source.info
    seek_s = max(info.start_s, start_s)
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    can_drop = can_drop_packets(info, source.version)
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


def _earlier_plan(
    info: VideoInfo, request: ReadRequest, plan: FramePlan, decoded: tuple[Frame, ...]
) -> FramePlan | None:
    """A plan that seeks further before the range, when the decode of `plan` can miss frames.

    `decoded` are the frames the process wrote, the first frame it decoded among them. A seek
    can land on a keyframe shown after the range's start, such as a keyframe of an MP4 file with
    B-frames and no edit list, which is decoded before the time it is shown. The frames shown
    before that keyframe are then not decoded. The next seek lies `RESEEK_MARGIN_S` before the
    range, or twice as far before it as `plan`'s.

    Returns None when no frame can be missing: the decode started by the range's start; or the
    first frame decoded lies less than one unit of the time base after it, so the frame before
    lies before the range; or no frame of the video lies before the seek. Outside MPEG-TS and
    MPEG-PS a seek is taken to land on a keyframe decoded by its target and shown at most
    `MAX_REORDER_FRAMES` frame intervals later. None is taken to be missing either when the
    seek lies that far before the range, or, outside AVI, when the first frame decoded, or the
    range's end when none was, lies further than that after the seek: the decode then started
    on a keyframe shown before that frame. With ffmpeg 9.0.1 an AVI seek onto the first frame
    after a run of empty video chunks was seen to label the frames it decodes late.
    """
    start_s = request.start_s
    if plan.seek_s <= max(info.start_s, info.video_start_s):
        return None
    if decoded and (
        decoded[0].t_s <= start_s + SELECT_TOLERANCE_S
        or decoded[0].t_s - info.time_base_s < start_s - 2 * SELECT_TOLERANCE_S
    ):
        return None
    if info.fps > 0 and info.container not in SEEK_MARGIN_CONTAINERS:
        reorder_s = MAX_REORDER_FRAMES / info.fps
        if plan.seek_s < start_s - SELECT_TOLERANCE_S - reorder_s:
            return None
        first_s = decoded[0].t_s if decoded else request.end_s
        if info.container != "avi" and first_s > plan.seek_s + reorder_s:
            return None
    seek_s = start_s - max(RESEEK_MARGIN_S, 2 * (start_s - plan.seek_s))
    if seek_s <= info.start_s:
        return _from_file_start(plan, info, LATE_DECODE_REASON)
    return dataclasses.replace(plan, seek_s=seek_s)


def _from_file_start(plan: FramePlan, info: VideoInfo, reason: str) -> FramePlan:
    """`plan` changed to decode from the start of the file, for `reason`."""
    advice = FROM_FILE_START_ADVICE.format(reason=reason)
    return dataclasses.replace(plan, seek_s=info.start_s, timeout_advice=advice)
