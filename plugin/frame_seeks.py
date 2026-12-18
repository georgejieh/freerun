"""Where the frame read of a video file seeks, and when it decodes again from earlier."""

import dataclasses

from .frames import (
    INTRA_TIMEOUT_ADVICE,
    SELECT_TOLERANCE_S,
    TIMEOUT_ADVICE,
    FrameDecode,
    FramePlan,
    can_drop_packets,
    has_filter_time_base,
)
from .packets import KEYFRAME_SEARCH_S, SEEK_MARGIN_CONTAINERS, SEEK_MARGIN_S, keyframe_before
from .probe import VideoInfo
from .process import ProcessFailedError, ReadProcesses
from .read_request import ReadSource

# The most frame processes one read starts. When every decode of a range outside MPEG-TS and
# MPEG-PS is late, seven seek 0, 1, 2, 4, 8, 16 and 32 s before it and the eighth decodes from the
# file start.
MAX_FRAME_PROCESSES = 8
# The first decode that can have missed frames at the range's start is followed by one from a seek
# at least this far before the range.
RESEEK_MARGIN_S = 1.0
FROM_FILE_START_ADVICE = (
    "the read decodes from the start of the file, because {reason}; read a range nearer the start"
)
LATE_DECODE_ADVICE = (
    "the read decodes again from earlier, because its seeks landed after the range's start; "
    "start the range a few seconds earlier or later"
)
NO_KEYFRAME_REASON = f"no keyframe lies within {max(KEYFRAME_SEARCH_S):g} s before the range"
LISTING_FAILED_REASON = "ffprobe could not list the packets before the range"
SEEK_FAILED_REASON = "ffmpeg could not seek in it"


def first_plan(source: ReadSource, start_s: float) -> FramePlan:
    """The frame read's plan from the probe alone, before any packet is looked at.

    The seek lies at the range's start, or in MPEG-TS and MPEG-PS `SEEK_MARGIN_S` before it. A
    range that starts when a keyframe is shown can decode from that keyframe in MP4 and MOV
    files. In Matroska, AVI and FLV files with B-frames, ffmpeg seeks 3/23 s (about 130 ms)
    earlier, as for every format whose demuxer does not seek by presentation time, so the read
    can decode from the keyframe before; ASF seeks can land a keyframe or more early. In MP4
    files without an edit list, MP4 files with open GOPs and NUT files, a seek shortly before a
    keyframe is shown can land on that keyframe, and `earlier_plan` seeks again.
    """
    info = source.info
    seek_s = max(info.start_s, start_s)
    if info.container in SEEK_MARGIN_CONTAINERS:
        seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    can_drop = can_drop_packets(info, source.version)
    advice = INTRA_TIMEOUT_ADVICE if can_drop else TIMEOUT_ADVICE
    return FramePlan(
        seek_s=seek_s,
        can_drop_packets=can_drop,
        timeout_advice=advice,
        has_filter_time_base=has_filter_time_base(source.version),
    )


def checked_plan(
    source: ReadSource, start_s: float, plan: FramePlan, processes: ReadProcesses
) -> FramePlan:
    """`plan` corrected from the keyframes before the range, in containers without an index.

    The seek moves to the keyframe that precedes the range when that keyframe is earlier than
    the seek. When no keyframe is found, or the packets cannot be listed, the read decodes from
    the start of the file. The listings are added to `processes`; a listing stopped because the
    read has ended raises its error.
    """
    info = source.info
    if info.container not in SEEK_MARGIN_CONTAINERS or plan.seek_s <= info.start_s:
        return plan
    try:
        keyframe_s = keyframe_before(source, start_s, processes)
    except ProcessFailedError:
        if processes.is_closed:
            raise
        return from_file_start(plan, info, LISTING_FAILED_REASON)
    if keyframe_s is None:
        return from_file_start(plan, info, NO_KEYFRAME_REASON)
    if keyframe_s < plan.seek_s:
        return dataclasses.replace(plan, seek_s=max(info.start_s, keyframe_s))
    return plan


def earlier_plan(
    info: VideoInfo,
    start_s: float,
    plan: FramePlan,
    decodes: tuple[FrameDecode, ...],
    *,
    processes_left: int,
) -> FramePlan | None:
    """The plan of the next frame process when the last of `decodes` can miss frames, or None.

    `decodes` are what the read's frame processes returned, in order: the last is the decode of
    `plan`, and each one before it was late. `processes_left` is how many more frame processes
    the read may start. A decode that `_is_late` finds complete is kept. Otherwise frames shown
    before its first frame can lie in the range, such as frames decoded before a keyframe the
    seek landed on. The next process seeks twice as far before the range as `plan`, and at least
    `RESEEK_MARGIN_S` before it. The last one the read may start, or one whose seek would lie at
    or before the file's start, decodes from the file's start instead, which gives the frames a
    decode without a seek gives. When ffmpeg read no packet of the video stream in any of two or
    more late decodes, as when their seeks land past the cut of a truncated file, the read keeps
    the last decode rather than decode the whole file.
    """
    if not _is_late(info, start_s, plan, decodes[-1]):
        return None
    if len(decodes) > 1 and not any(decode.has_packets for decode in decodes):
        return None
    seek_s = start_s - max(RESEEK_MARGIN_S, 2 * (start_s - plan.seek_s))
    if processes_left <= 1 or seek_s <= info.start_s:
        seek_s = info.start_s
    return dataclasses.replace(plan, seek_s=seek_s, timeout_advice=LATE_DECODE_ADVICE)


def _is_late(info: VideoInfo, start_s: float, plan: FramePlan, decode: FrameDecode) -> bool:
    """Whether the `decode` of `plan` can have missed frames of the range that starts at `start_s`.

    It cannot when its seek lies at the start of the file or of the video, before which no frame
    lies; when its first frame is shown by the range's start, within `SELECT_TOLERANCE_S`; or
    when one unit of the decode's time base before that frame lies more than twice that tolerance
    before the range's start, so that no frame shown before it lies in the range, even after
    rounding. The last two assume that the decoder outputs frames in the order they are shown.
    """
    if plan.seek_s <= max(info.start_s, info.video_start_s):
        return False
    first_s = decode.first_s
    return first_s is None or (
        first_s > start_s + SELECT_TOLERANCE_S
        and first_s - decode.time_base_s >= start_s - 2 * SELECT_TOLERANCE_S
    )


def from_file_start(plan: FramePlan, info: VideoInfo, reason: str) -> FramePlan:
    """`plan` changed to decode from the start of the file, for `reason`."""
    advice = FROM_FILE_START_ADVICE.format(reason=reason)
    return dataclasses.replace(plan, seek_s=info.start_s, timeout_advice=advice)
