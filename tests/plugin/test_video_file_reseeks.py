"""Tests for frame reads that seek again because the first decode can miss frames of the range."""

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import video_file
from freerun.plugin.frames import FramePlan
from freerun.plugin.probe import VideoInfo
from freerun.plugin.results import Frame
from media_reads import frame_commands, read_file, record_commands, request

MP4 = "mov,mp4,m4a,3gp,3g2,mj2"
INFO = VideoInfo(
    duration_s=10.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, container=MP4
)
# At 1 fps a keyframe can be shown 16 s after its decode, so seeks go on doubling.
LOW_FPS_INFO = replace(INFO, fps=1.0)
# In AVI a decode that starts long after its seek still seeks again.
AVI_INFO = replace(INFO, container="avi")
PLAN = FramePlan(seek_s=5.0, can_drop_packets=False, timeout_advice="read less")
READ = request(5.0, 6.0)
# `fragmented.mp4` and `open_gop.mp4` are 30 fps with a keyframe every 2 s.
KEYFRAME_FPS = 30
SECOND_KEYFRAME_S = 2.0
# `late_video.mkv` has video from 6 s that the probe does not see.
LATE_MKV_VIDEO_S = 6.0


def decoded_from(first_s: float) -> tuple[Frame, ...]:
    """What a frame process wrote whose first decoded frame lies at `first_s`."""
    return (Frame(t_s=first_s, jpeg_b64=""),)


def next_seek_s(info: VideoInfo, plan: FramePlan, decoded: tuple[Frame, ...]) -> float | None:
    """Where the next frame process of `READ` seeks after `plan` decoded `decoded`; None if none."""
    earlier = video_file._earlier_plan(info, READ, plan, decoded)
    return None if earlier is None else earlier.seek_s


@pytest.mark.media
@pytest.mark.parametrize(
    ("name", "start_s"),
    [
        ("fragmented.mp4", SECOND_KEYFRAME_S),
        ("open_gop.mp4", SECOND_KEYFRAME_S - 1 / KEYFRAME_FPS),
    ],
    ids=["decode time of a keyframe without an edit list", "frame before an open-GOP keyframe"],
)
def test_frames_shown_before_the_keyframe_a_seek_lands_on_are_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, start_s: float
) -> None:
    read = request(start_s, start_s + 0.5, fps=KEYFRAME_FPS)
    result = read_file(media[name], read, ffmpeg, ffprobe=ffprobe)
    times_s = [frame.t_s for frame in result.frames]
    expected_s = [start_s + i / KEYFRAME_FPS for i in range(15)]
    assert times_s == pytest.approx(expected_s, abs=0.001)


@pytest.mark.media
@pytest.mark.parametrize(
    "case",
    [("open_gop.mp4", SECOND_KEYFRAME_S, SECOND_KEYFRAME_S), ("count.mp4", 1.01, 31 / 30)],
    ids=["from a keyframe", "from between two frames"],
)
def test_a_read_whose_seek_lands_in_time_decodes_once(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, float, float],
) -> None:
    name, start_s, first_s = case
    commands = record_commands(monkeypatch)
    read = request(start_s, start_s + 0.5, fps=KEYFRAME_FPS)
    result = read_file(media[name], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(first_s, abs=0.001)
    assert len(frame_commands(commands)) == 1


@pytest.mark.parametrize(
    ("seek_s", "expected_s"), [(5.0, 4.0), (4.0, 3.0), (3.0, 1.0)], ids=["first", "second", "third"]
)
def test_each_seek_after_a_late_decode_lies_twice_as_far_before_the_range(
    seek_s: float, expected_s: float
) -> None:
    plan = replace(PLAN, seek_s=seek_s)
    earlier = video_file._earlier_plan(LOW_FPS_INFO, READ, plan, decoded_from(5.1))
    assert earlier.seek_s == expected_s


def test_a_seek_after_a_late_decode_that_passes_the_file_start_decodes_from_it() -> None:
    earlier = video_file._earlier_plan(LOW_FPS_INFO, READ, replace(PLAN, seek_s=1.0), ())
    assert earlier.seek_s == INFO.start_s
    assert "because its seeks landed after the range's start" in earlier.timeout_advice


@pytest.mark.parametrize(
    ("seek_s", "first_s"),
    [(5.0, 4.0), (5.0, 5.001), (0.0, 5.5)],
    ids=["decode from before the range", "decode within the tolerance", "decode from file start"],
)
def test_a_decode_that_starts_by_the_range_start_is_kept(seek_s: float, first_s: float) -> None:
    plan = replace(PLAN, seek_s=seek_s)
    assert video_file._earlier_plan(INFO, READ, plan, decoded_from(first_s)) is None


@pytest.mark.parametrize(
    ("first_s", "expected_s"),
    [(5.0 + 1 / 60 - 0.003, None), (5.0 + 1 / 60 - 0.0005, 4.0), (5.0 + 1 / 60, 4.0)],
    ids=[
        "frame before lies before the range",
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
    ("info", "expected_s"),
    [(AVI_INFO, None), (replace(AVI_INFO, fps=1.0), 3.0), (replace(AVI_INFO, fps=0.0), 3.0)],
    ids=["30 fps", "1 fps", "unknown rate"],
)
def test_a_late_decode_from_16_frames_before_the_range_is_kept(
    info: VideoInfo, expected_s: float | None
) -> None:
    assert next_seek_s(info, replace(PLAN, seek_s=4.0), decoded_from(5.1)) == expected_s


@pytest.mark.parametrize("decoded", [decoded_from(5.6), ()], ids=["frame", "nothing"])
@pytest.mark.parametrize(
    ("container", "expected_s"),
    [(MP4, None), ("matroska,webm", None), ("avi", 4.0), ("mpegts", 4.0), ("mpeg", 4.0)],
)
def test_a_decode_that_starts_later_than_a_keyframe_can_be_shown_seeks_no_earlier(
    decoded: tuple[Frame, ...], container: str, expected_s: float | None
) -> None:
    info = replace(INFO, container=container)
    assert next_seek_s(info, PLAN, decoded) == expected_s


def test_a_late_decode_in_a_transport_stream_seeks_twice_as_far() -> None:
    info = replace(INFO, container="mpegts")
    earlier = video_file._earlier_plan(info, READ, replace(PLAN, seek_s=4.0), decoded_from(5.1))
    assert earlier.seek_s == 3.0


@pytest.mark.media
@pytest.mark.parametrize("lead_s", [0.0133, 0.0, -0.0067], ids=["13 ms early", "on it", "after"])
def test_an_avi_read_that_starts_near_its_late_first_frame_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, lead_s: float
) -> None:
    path = media["late_video.avi"]
    late_frames = read_file(path, request(0.3, 1.0, fps=KEYFRAME_FPS), ffmpeg, ffprobe=ffprobe)
    first_s = late_frames.frames[0].t_s
    start_s = first_s - lead_s
    result = read_file(path, request(start_s, start_s + 0.6, fps=10.0), ffmpeg, ffprobe=ffprobe)
    assert len(result.frames) == 6
    assert 0 <= result.frames[0].t_s - start_s + 0.001 < 1 / KEYFRAME_FPS + 0.002


@pytest.mark.media
def test_an_intra_avi_read_that_starts_between_two_frames_starts_one_frame_process(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    read = request(1.01, 1.5, fps=10.0)
    result = read_file(media["loop60.avi"], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(61 / 60)
    assert len(frame_commands(commands)) == 1


@pytest.mark.media
@pytest.mark.parametrize("start_s", [1.5, 4.0])
def test_a_frame_read_before_a_late_matroska_video_starts_one_frame_process(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    start_s: float,
) -> None:
    commands = record_commands(monkeypatch)
    read = request(start_s, start_s + 1.0, fps=10.0)
    result = read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames == ()
    assert len(frame_commands(commands)) == 1


@pytest.mark.media
def test_a_frame_read_just_before_a_late_matroska_video_starts_two_frame_processes(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    start_s = LATE_MKV_VIDEO_S - 0.2
    read = request(start_s, start_s + 0.6, fps=10.0)
    result = read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(LATE_MKV_VIDEO_S, abs=0.001)
    assert len(frame_commands(commands)) == 2


@pytest.mark.media
def test_a_frame_read_past_the_cut_of_a_truncated_mp4_starts_one_frame_process(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    whole = tmp_path / "whole.mp4"
    copy = [ffmpeg, "-v", "error", "-i", str(media["count.mp4"]), "-c", "copy"]
    subprocess.run([*copy, "-movflags", "faststart", str(whole)], check=True)
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 2])
    commands = record_commands(monkeypatch)
    result = read_file(cut, request(8.0, 9.0, fps=10.0), ffmpeg, ffprobe=ffprobe)
    assert result.frames == ()
    assert len(frame_commands(commands)) == 1


@pytest.mark.media
@pytest.mark.parametrize("start_s", [0.2, 0.3])
def test_a_frame_read_before_a_late_video_the_probe_reports_starts_one_frame_process(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    start_s: float,
) -> None:
    commands = record_commands(monkeypatch)
    read = request(start_s, start_s + 0.25, fps=10.0)
    result = read_file(media["late_video.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert len(frame_commands(commands)) == 1
    assert all(frame.t_s >= 0.5 for frame in result.frames)
