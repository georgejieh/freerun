"""Where the frame read of a video file seeks, and when it seeks again from earlier."""

import dataclasses

from .frames import (
    INTRA_TIMEOUT_ADVICE,
    SELECT_TOLERANCE_S,
    TIMEOUT_ADVICE,
    FramePlan,
    can_drop_packets,
    has_filter_time_base,
)
from .packets import (
    KEYFRAME_SEARCH_S,
    SEEK_MARGIN_CONTAINERS,
    SEEK_MARGIN_S,
    TIME_TOLERANCE_S,
    keyframe_before,
    listed_packets,
    start_listing,
)
from .probe import VideoInfo
from .process import ProcessFailedError, ProcessTimeoutError, ReadProcesses
from .read_request import ReadRequest, ReadSource
from .results import Frame

# A frame read that can miss frames at the range's start runs again from a seek at least this far
# before the range, then from twice as far each time, as `earlier_plan` says.
RESEEK_MARGIN_S = 1.0
# In AVI, how many units of the time base before the range a seek may lie before a late decode is
# kept. AVI gives each video chunk, written or empty, one unit, and H.264 reorders at most 16
# frames; the limit is a chosen margin, not a bound on how late a keyframe can be shown.
MAX_REORDER_FRAMES = 16
FROM_FILE_START_ADVICE = (
    "the read decodes from the start of the file, because {reason}; read a range nearer the start"
)
NO_KEYFRAME_REASON = f"no keyframe lies within {max(KEYFRAME_SEARCH_S):g} s before the range"
LISTING_FAILED_REASON = "ffprobe could not list the packets before the range"
SEEK_FAILED_REASON = "ffmpeg could not seek in it"
LATE_DECODE_REASON = "its seeks landed after the range's start"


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
    the start of the file. The listings are added to `processes`.
    """
    info = source.info
    if info.container not in SEEK_MARGIN_CONTAINERS or plan.seek_s <= info.start_s:
        return plan
    try:
        keyframe_s = keyframe_before(
            source.path,
            source.ffprobe,
            info,
            start_s,
            deadline_s=source.deadline_s,
            processes=processes,
        )
    except ProcessFailedError:
        return from_file_start(plan, info, LISTING_FAILED_REASON)
    if keyframe_s is None:
        return from_file_start(plan, info, NO_KEYFRAME_REASON)
    if keyframe_s < plan.seek_s:
        return dataclasses.replace(plan, seek_s=max(info.start_s, keyframe_s))
    return plan


def earlier_plan(
    source: ReadSource,
    request: ReadRequest,
    plan: FramePlan,
    decoded: tuple[Frame, ...],
    processes: ReadProcesses,
) -> FramePlan | None:
    """A plan that seeks further before the range, when the decode of `plan` can miss frames.

    `decoded` are the frames the process wrote, the first frame it decoded among them. A seek
    can land on a keyframe shown after the range's start, such as a keyframe of an MP4 file with
    B-frames and no edit list, which is decoded before the time it is shown. The frames shown
    before that keyframe are then not decoded. The next seek lies `RESEEK_MARGIN_S` before the
    range, twice as far before it as `plan`'s, or as far before it as that keyframe is shown
    after its decode, whichever is furthest: a keyframe decoded that much before the range is
    shown by its start when it waits no longer than the one the seek landed on.

    In MPEG-TS and MPEG-PS a late decode always seeks again. In AVI it does until its seek lies
    `MAX_REORDER_FRAMES` units of the time base before the range: with ffmpeg 9.0.1, an AVI seek
    that lands after a run of empty video chunks gives later times than the file holds, both to
    the frames and to the packets ffprobe lists. Elsewhere it seeks again only when
    `_landing_delay_s` finds that the decode can have missed frames.
    """
    info, start_s = source.info, request.start_s
    if not _is_late(info, start_s, plan, decoded):
        return None
    if info.container == "avi":
        reorder_s = MAX_REORDER_FRAMES * info.time_base_s
        if info.time_base_s > 0 and plan.seek_s < start_s - SELECT_TOLERANCE_S - reorder_s:
            return None
    delay_s = 0.0
    if info.container not in {"avi", *SEEK_MARGIN_CONTAINERS}:
        delay_s = _landing_delay_s(source, start_s, plan, processes)
        if delay_s is None:
            return None
    seek_s = start_s - max(RESEEK_MARGIN_S, 2 * (start_s - plan.seek_s), delay_s)
    if seek_s <= info.start_s:
        return from_file_start(plan, info, LATE_DECODE_REASON)
    return dataclasses.replace(plan, seek_s=seek_s)


def _is_late(info: VideoInfo, start_s: float, plan: FramePlan, decoded: tuple[Frame, ...]) -> bool:
    """Whether the decode of `plan` started after the range's start, at `start_s`.

    It did not when it started by the range's start; when the first frame decoded lies less than
    one unit of the time base after it, so the frame before lies before the range; or when the
    seek lies at the start of the file or of the video, before which no frame lies.
    """
    if plan.seek_s <= max(info.start_s, info.video_start_s):
        return False
    return not decoded or (
        decoded[0].t_s > start_s + SELECT_TOLERANCE_S
        and decoded[0].t_s - info.time_base_s >= start_s - 2 * SELECT_TOLERANCE_S
    )


def _landing_delay_s(
    source: ReadSource, start_s: float, plan: FramePlan, processes: ReadProcesses
) -> float | None:
    """How long after its decode the packet a seek of `plan` lands on is shown, in seconds.

    None when a late decode of `plan` cannot have missed frames of the range that starts at
    `start_s`, and 0 when the packets cannot be listed.

    ffprobe lists the first video packet that a seek to the plan's time reaches; the listing is
    added to `processes`. Frames can be missing when that packet is decoded by the seek's time
    and shown after the range's start: a seek lands on a keyframe, here one shown after its
    decode, and frames decoded before it can be shown in the range. Whether the packet is a
    keyframe is not checked. A packet decoded after the seek's time, or no packet with a time,
    is taken to mean the seek found no keyframe at or before its time, as before a video that
    starts late or past the cut of a truncated file.
    """
    interval = f"{plan.seek_s:.6f}%+#1"
    listing = processes.add(
        start_listing(source.path, source.ffprobe, source.info.video_stream, interval)
    )
    try:
        packets = listed_packets(listing, source.path, deadline_s=source.deadline_s)
    except ProcessTimeoutError:
        raise
    except ValueError:
        return 0.0
    landing = next((packet for packet in packets if packet.pts_s is not None), None)
    if landing is None:
        return None
    decode_s = landing.pts_s if landing.dts_s is None else landing.dts_s
    if decode_s > plan.seek_s + TIME_TOLERANCE_S or landing.pts_s <= start_s - SELECT_TOLERANCE_S:
        return None
    return landing.pts_s - decode_s


def from_file_start(plan: FramePlan, info: VideoInfo, reason: str) -> FramePlan:
    """`plan` changed to decode from the start of the file, for `reason`."""
    advice = FROM_FILE_START_ADVICE.format(reason=reason)
    return dataclasses.replace(plan, seek_s=info.start_s, timeout_advice=advice)
