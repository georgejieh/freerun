"""Tests for where a frame read seeks, and when a late decode seeks again from earlier."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import frame_seeks
from freerun.plugin.frames import SELECT_TOLERANCE_S, FramePlan
from freerun.plugin.packets import TIME_TOLERANCE_S
from freerun.plugin.probe import VideoInfo
from freerun.plugin.process import ProcessFailedError, ProcessTimeoutError, ReadProcesses
from freerun.plugin.read_request import ReadSource
from freerun.plugin.results import Frame
from media_reads import request

MP4 = "mov,mp4,m4a,3gp,3g2,mj2"
INFO = VideoInfo(
    duration_s=10.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, container=MP4
)
AVI_INFO = replace(INFO, container="avi", time_base_s=1 / 30)
PLAN = FramePlan(seek_s=5.0, can_drop_packets=False, timeout_advice="read less")
READ = request(5.0, 6.0)
# The first packet a seek to 5 s reaches in an MP4 file without an edit list: a keyframe decoded
# at 4.9 s and shown at 5.1 s, after the range's start.
HIDING_LANDING = (5.1, 4.9)


class ListingJob:
    """An ffprobe listing that finishes at once with the packets given as (pts, dts) times."""

    def __init__(self, packets: list[tuple[float | None, float | None]]) -> None:
        entries = [{"pts_time": pts, "dts_time": dts, "flags": "K__"} for pts, dts in packets]
        self.stdout = json.dumps({"packets": entries}).encode()

    def finish(self, _: float) -> tuple[bytes, str]:
        return self.stdout, ""

    is_closed = False

    def close(self) -> None:
        """Nothing to stop; the call is recorded."""
        self.is_closed = True


def decoded_from(first_s: float) -> tuple[Frame, ...]:
    """What a frame process wrote whose first decoded frame lies at `first_s`."""
    return (Frame(t_s=first_s, jpeg_b64=""),)


def list_landing(
    monkeypatch: pytest.MonkeyPatch, *packets: tuple[float | None, float | None]
) -> list[str]:
    """Make every packet listing find `packets`; returns the interval of each listing started."""
    intervals: list[str] = []

    def start_listing(_: Path, __: str, ___: int, interval: str) -> ListingJob:
        intervals.append(interval)
        return ListingJob(list(packets))

    monkeypatch.setattr(frame_seeks, "start_listing", start_listing)
    return intervals


def next_seek_s(info: VideoInfo, plan: FramePlan, decoded: tuple[Frame, ...]) -> float | None:
    """Where the next frame process of `READ` seeks after `plan` decoded `decoded`; None if none."""
    source = ReadSource(Path("clip.mp4"), info, "ffmpeg", "ffprobe", None, 0.0)
    earlier = frame_seeks.earlier_plan(source, READ, plan, decoded, ReadProcesses())
    return None if earlier is None else earlier.seek_s


@pytest.mark.parametrize(
    ("seek_s", "expected_s"), [(5.0, 4.0), (4.0, 3.0), (3.0, 1.0)], ids=["first", "second", "third"]
)
def test_each_seek_after_a_late_decode_lies_twice_as_far_before_the_range(
    monkeypatch: pytest.MonkeyPatch, seek_s: float, expected_s: float
) -> None:
    list_landing(monkeypatch, (5.1, seek_s))
    assert next_seek_s(INFO, replace(PLAN, seek_s=seek_s), decoded_from(5.1)) == expected_s


@pytest.mark.parametrize(
    ("landing", "expected_s"),
    [((7.5, 4.5), 2.0), ((6.0, 5.0), 4.0)],
    ids=["shown 3 s after its decode", "shown 1 s after its decode"],
)
def test_a_seek_after_a_late_decode_lies_as_far_before_the_range_as_its_keyframe_waits(
    monkeypatch: pytest.MonkeyPatch, landing: tuple[float, float], expected_s: float
) -> None:
    list_landing(monkeypatch, landing)
    assert next_seek_s(INFO, PLAN, decoded_from(5.1)) == expected_s


def test_a_seek_after_a_late_decode_that_passes_the_file_start_decodes_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_landing(monkeypatch, (5.1, 1.0))
    source = ReadSource(Path("clip.mp4"), INFO, "ffmpeg", "ffprobe", None, 0.0)
    plan = replace(PLAN, seek_s=1.0)
    earlier = frame_seeks.earlier_plan(source, READ, plan, (), ReadProcesses())
    assert earlier.seek_s == INFO.start_s
    assert "because its seeks landed after the range's start" in earlier.timeout_advice


@pytest.mark.parametrize(
    ("seek_s", "first_s"),
    [(5.0, 4.0), (5.0, 5.001), (0.0, 5.5)],
    ids=["decode from before the range", "decode within the tolerance", "decode from file start"],
)
def test_a_decode_that_starts_by_the_range_start_is_kept(
    monkeypatch: pytest.MonkeyPatch, seek_s: float, first_s: float
) -> None:
    intervals = list_landing(monkeypatch, HIDING_LANDING)
    assert next_seek_s(INFO, replace(PLAN, seek_s=seek_s), decoded_from(first_s)) is None
    assert intervals == []


@pytest.mark.parametrize(
    ("first_s", "expected_s"),
    [
        (5.0 + 1 / 60 - 0.003, None),
        (5.0 + 1 / 60 - 0.0015, 4.0),
        (5.0 + 1 / 60 - 0.0005, 4.0),
        (5.0 + 1 / 60, 4.0),
    ],
    ids=[
        "frame before lies before the range",
        "frame before can lie within the tolerance once times are rounded",
        "frame before can lie within the tolerance",
        "frame before can lie in the range",
    ],
)
def test_a_decode_less_than_a_time_base_unit_late_seeks_no_earlier(
    first_s: float, expected_s: float | None
) -> None:
    info = replace(AVI_INFO, time_base_s=1 / 60)
    assert next_seek_s(info, PLAN, decoded_from(first_s)) == expected_s


@pytest.mark.parametrize(
    ("landing", "expected_s"),
    [
        (HIDING_LANDING, 4.0),
        ((5.1, 5.0), 4.0),
        ((5.1, None), None),
        ((5.1, 5.000_005), 4.0),
        ((5.1, 5.0 + TIME_TOLERANCE_S), 4.0),
        ((5.1, 5.000_1), None),
        ((4.999_5, 4.9), 4.0),
        ((4.998, 4.9), None),
        (None, None),
    ],
    ids=[
        "keyframe decoded before the seek and shown in the range",
        "decoded at the seek",
        "time to decode unknown and shown after the seek",
        "decoded within the listing's rounding after the seek",
        "decoded at the listing's rounding after the seek",
        "decoded after the seek",
        "shown within the tolerance before the range",
        "shown before the range",
        "no packet",
    ],
)
@pytest.mark.parametrize("decoded", [decoded_from(5.6), ()], ids=["frame", "nothing"])
def test_a_late_decode_seeks_again_when_its_seek_lands_on_a_keyframe_shown_after_the_range_start(
    monkeypatch: pytest.MonkeyPatch,
    landing: tuple[float, float | None] | None,
    expected_s: float | None,
    decoded: tuple[Frame, ...],
) -> None:
    intervals = list_landing(monkeypatch, *([] if landing is None else [landing]))
    assert next_seek_s(INFO, PLAN, decoded) == expected_s
    assert intervals == ["5.000000%+#1"]


def test_the_landing_is_the_first_listed_packet_with_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_landing(monkeypatch, (None, None), (5.1, 5.01), HIDING_LANDING)
    assert next_seek_s(INFO, PLAN, decoded_from(5.6)) is None


def test_a_late_decode_whose_landing_cannot_be_listed_seeks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_listing(*_: object, **__: object) -> object:
        raise ProcessFailedError("ffprobe could not read the file", "")

    list_landing(monkeypatch)
    monkeypatch.setattr(frame_seeks, "listed_packets", failing_listing)
    assert next_seek_s(INFO, PLAN, decoded_from(5.6)) == 4.0


def test_a_landing_listing_that_runs_out_of_time_ends_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_listing(*_: object, **__: object) -> object:
        raise ProcessTimeoutError("ffprobe took long")

    list_landing(monkeypatch)
    monkeypatch.setattr(frame_seeks, "listed_packets", slow_listing)
    with pytest.raises(ProcessTimeoutError):
        next_seek_s(INFO, PLAN, decoded_from(5.6))


@pytest.mark.parametrize("container", ["avi", "mpegts", "mpeg"])
def test_a_late_decode_seeks_again_without_a_listing_where_timestamps_or_index_cannot_tell(
    monkeypatch: pytest.MonkeyPatch, container: str
) -> None:
    intervals = list_landing(monkeypatch, (5.1, 5.01))
    info = replace(AVI_INFO, container=container)
    assert next_seek_s(info, PLAN, decoded_from(5.6)) == 4.0
    assert intervals == []


@pytest.mark.parametrize(
    ("info", "expected_s"),
    [
        (AVI_INFO, None),
        (replace(AVI_INFO, time_base_s=1.0), 3.0),
        (replace(AVI_INFO, time_base_s=0.0), 3.0),
        (replace(AVI_INFO, container="mpegts"), 3.0),
    ],
    ids=["30 fps AVI", "1 fps AVI", "AVI with unknown time base", "transport stream"],
)
def test_a_late_decode_from_16_avi_frames_before_the_range_is_kept(
    info: VideoInfo, expected_s: float | None
) -> None:
    assert next_seek_s(info, replace(PLAN, seek_s=4.0), decoded_from(6.0)) == expected_s


@pytest.mark.parametrize(
    "past_bound_s", [0.0, -SELECT_TOLERANCE_S / 2], ids=["at the limit", "inside the tolerance"]
)
def test_a_late_decode_from_no_further_than_16_avi_frames_and_the_tolerance_seeks_again(
    past_bound_s: float,
) -> None:
    seek_s = READ.start_s - SELECT_TOLERANCE_S - 16 * AVI_INFO.time_base_s - past_bound_s
    assert next_seek_s(AVI_INFO, replace(PLAN, seek_s=seek_s), decoded_from(6.0)) is not None


def test_a_landing_listing_is_stopped_with_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs: list[ListingJob] = []

    def start_listing(_: Path, __: str, ___: int, ____: str) -> ListingJob:
        jobs.append(ListingJob([HIDING_LANDING]))
        return jobs[-1]

    monkeypatch.setattr(frame_seeks, "start_listing", start_listing)
    source = ReadSource(Path("clip.mp4"), INFO, "ffmpeg", "ffprobe", None, 0.0)
    processes = ReadProcesses()
    frame_seeks.earlier_plan(source, READ, PLAN, decoded_from(5.1), processes)
    processes.close()
    assert [job.is_closed for job in jobs] == [True]


def test_a_late_decode_from_10_avi_frames_before_the_range_seeks_again() -> None:
    info = replace(AVI_INFO, time_base_s=1.0)
    read = request(30.0, 31.0)
    source = ReadSource(Path("clip.avi"), info, "ffmpeg", "ffprobe", None, 0.0)
    plan = replace(PLAN, seek_s=20.0)
    earlier = frame_seeks.earlier_plan(source, read, plan, decoded_from(31.0), ReadProcesses())
    assert earlier.seek_s == 10.0
