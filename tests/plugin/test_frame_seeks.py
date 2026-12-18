"""Tests for where a frame read seeks, and when a late decode is followed by an earlier one."""

from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import frame_seeks
from freerun.plugin.frames import FrameDecode, FramePlan
from freerun.plugin.probe import VideoInfo
from freerun.plugin.process import ProcessFailedError, ReadProcesses
from freerun.plugin.read_request import ReadSource
from freerun.plugin.results import Frame
from media_reads import request

MP4 = "mov,mp4,m4a,3gp,3g2,mj2"
INFO = VideoInfo(
    duration_s=10.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, container=MP4
)
PLAN = FramePlan(seek_s=5.0, can_drop_packets=False, timeout_advice="read less")
READ = request(5.0, 6.0)
SOURCE = ReadSource(Path("clip.mp4"), INFO, "ffmpeg", "ffprobe", None, 0.0)


def decoded_from(
    first_s: float | None, time_base_s: float = 0.0, *, has_packets: bool = True
) -> FrameDecode:
    """What a frame process returned whose first decoded frame lies at `first_s`, or none."""
    frames = () if first_s is None else (Frame(t_s=first_s, jpeg_b64=""),)
    return FrameDecode(frames, time_base_s, has_packets=has_packets)


NO_PACKETS = decoded_from(None, has_packets=False)


def next_plan(
    decode: FrameDecode,
    *,
    plan: FramePlan = PLAN,
    info: VideoInfo = INFO,
    late: FrameDecode | None = None,
    processes_left: int = 2,
) -> FramePlan | None:
    """The plan of the frame process of `READ` that follows `decode` of `plan`; None if none.

    `late` is the decode before it, when there was one.
    """
    decodes = (decode,) if late is None else (late, decode)
    return frame_seeks.earlier_plan(
        info, READ.start_s, plan, decodes, processes_left=processes_left
    )


def next_seek_s(decode: FrameDecode, **changes: object) -> float | None:
    """Where the frame process that follows `decode` seeks; None if none follows."""
    following = next_plan(decode, **changes)
    return None if following is None else following.seek_s


@pytest.mark.parametrize(
    ("seek_s", "first_s"),
    [(5.0, 4.0), (5.0, 5.001), (0.0, 5.5), (0.0, None)],
    ids=[
        "decode from before the range",
        "decode within the tolerance",
        "decode from the file start",
        "nothing decoded from the file start",
    ],
)
def test_a_decode_that_starts_by_the_range_start_is_kept(
    seek_s: float, first_s: float | None
) -> None:
    assert next_seek_s(decoded_from(first_s), plan=replace(PLAN, seek_s=seek_s)) is None


@pytest.mark.parametrize("video_start_s", [5.5, 5.0], ids=["after the seek", "at the seek"])
def test_a_decode_from_a_seek_at_or_before_the_video_start_is_kept(video_start_s: float) -> None:
    info = replace(INFO, video_start_s=video_start_s)
    assert next_seek_s(decoded_from(5.6), info=info) is None


@pytest.mark.parametrize(
    ("first_s", "expected_s"),
    [
        (5.0 + 1 / 60 - 0.003, None),
        (5.0 + 1 / 60 - 0.002, 4.0),
        (5.0 + 1 / 60 - 0.0015, 4.0),
        (5.0 + 1 / 60 - 0.0005, 4.0),
        (5.0 + 1 / 60, 4.0),
    ],
    ids=[
        "frame before lies before the range",
        "frame before can lie at the edge of the tolerance once times are rounded",
        "frame before can lie within the tolerance once times are rounded",
        "frame before can lie within the tolerance",
        "frame before can lie in the range",
    ],
)
def test_a_decode_less_than_a_unit_of_its_time_base_late_seeks_no_earlier(
    first_s: float, expected_s: float | None
) -> None:
    assert next_seek_s(decoded_from(first_s, time_base_s=1 / 60)) == expected_s


def test_a_decode_without_a_time_base_seeks_again_when_its_first_frame_is_late() -> None:
    assert next_seek_s(decoded_from(5.0 + 1 / 60 - 0.003)) == 4.0


@pytest.mark.parametrize(
    "decode",
    [decoded_from(5.6), decoded_from(None), NO_PACKETS],
    ids=["frame in the range", "no frame", "no packet"],
)
def test_a_late_decode_seeks_again_1_s_before_the_range(decode: FrameDecode) -> None:
    assert next_seek_s(decode) == 4.0


@pytest.mark.parametrize(
    ("seek_s", "expected_s"), [(4.5, 4.0), (4.0, 3.0), (3.0, 1.0)], ids=["0.5 s", "1 s", "2 s"]
)
def test_a_late_decode_seeks_again_at_least_twice_as_far_before_the_range(
    seek_s: float, expected_s: float
) -> None:
    assert next_seek_s(decoded_from(5.6), plan=replace(PLAN, seek_s=seek_s)) == expected_s


@pytest.mark.parametrize("seek_s", [2.5, 1.0], ids=["reaches the file start", "passes it"])
def test_a_seek_again_that_reaches_the_file_start_decodes_from_it(seek_s: float) -> None:
    following = next_plan(decoded_from(5.6), plan=replace(PLAN, seek_s=seek_s))
    assert following.seek_s == INFO.start_s
    assert following.timeout_advice == frame_seeks.LATE_DECODE_ADVICE


@pytest.mark.parametrize(
    ("late", "decode"),
    [
        (decoded_from(5.6), decoded_from(5.6)),
        (decoded_from(5.6), decoded_from(5.3)),
        (decoded_from(None), decoded_from(None)),
        (NO_PACKETS, decoded_from(5.6)),
        (decoded_from(5.6), NO_PACKETS),
        (decoded_from(None), NO_PACKETS),
    ],
    ids=[
        "same first frame",
        "earlier first frame",
        "no frame after no frame",
        "frame after no packet",
        "no packet after a frame",
        "no packet after no frame",
    ],
)
def test_a_second_late_decode_seeks_again_twice_as_far_before_the_range(
    late: FrameDecode, decode: FrameDecode
) -> None:
    following = next_plan(decode, plan=replace(PLAN, seek_s=4.0), late=late)
    assert following.seek_s == 3.0
    assert following.timeout_advice == frame_seeks.LATE_DECODE_ADVICE


def test_a_decode_that_reads_no_packet_after_another_that_read_none_is_kept() -> None:
    assert next_plan(NO_PACKETS, plan=replace(PLAN, seek_s=4.0), late=NO_PACKETS) is None


def test_a_late_decode_that_leaves_one_process_is_followed_by_one_from_the_file_start() -> None:
    following = next_plan(decoded_from(5.6), processes_left=1)
    assert following.seek_s == INFO.start_s
    assert following.timeout_advice == frame_seeks.LATE_DECODE_ADVICE


def test_a_read_whose_every_decode_is_late_seeks_up_to_32_s_before_the_range() -> None:
    info = replace(INFO, duration_s=100.0)
    start_s = 50.0
    plans = [replace(PLAN, seek_s=start_s)]
    decodes: tuple[FrameDecode, ...] = ()
    while plans[-1].seek_s > info.start_s:
        decodes = (*decodes, decoded_from(None))
        processes_left = frame_seeks.MAX_FRAME_PROCESSES - len(plans)
        plans.append(
            frame_seeks.earlier_plan(
                info, start_s, plans[-1], decodes, processes_left=processes_left
            )
        )
    seeks_s = [start_s - plan.seek_s for plan in plans]
    assert seeks_s == [0.0, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, start_s]
    assert len(plans) == frame_seeks.MAX_FRAME_PROCESSES
    assert {plan.timeout_advice for plan in plans[1:]} == {frame_seeks.LATE_DECODE_ADVICE}


def test_a_keyframe_listing_stopped_with_the_read_raises_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes = ReadProcesses()
    stopped = ProcessFailedError("ffprobe was stopped", "")

    def stopped_listing(*_: object) -> float:
        processes.close(has_timed_out=True)
        raise stopped

    monkeypatch.setattr(frame_seeks, "keyframe_before", stopped_listing)
    source = replace(SOURCE, info=replace(INFO, container="mpegts"))
    with pytest.raises(ProcessFailedError) as raised:
        frame_seeks.checked_plan(source, 5.0, replace(PLAN, seek_s=2.0), processes)
    assert raised.value is stopped


def test_a_keyframe_listing_that_fails_decodes_from_the_file_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_listing(*_: object) -> float:
        raise ProcessFailedError("ffprobe could not read the file", "")

    monkeypatch.setattr(frame_seeks, "keyframe_before", failing_listing)
    source = replace(SOURCE, info=replace(INFO, container="mpegts"))
    plan = frame_seeks.checked_plan(source, 5.0, replace(PLAN, seek_s=2.0), ReadProcesses())
    assert plan.seek_s == INFO.start_s
    assert "ffprobe could not list the packets" in plan.timeout_advice
