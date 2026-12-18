"""Tests for frame reads that seek again because the first decode can miss frames of the range."""

import subprocess
from pathlib import Path

import pytest
from media_reads import frame_commands, read_file, record_commands, request

# `fragmented.mp4` and `open_gop.mp4` are 30 fps with a keyframe every 2 s.
KEYFRAME_FPS = 30
SECOND_KEYFRAME_S = 2.0
# `late_video.mkv` has video from 6 s that the probe does not see.
LATE_MKV_VIDEO_S = 6.0
# In `paused.mp4` the keyframe shown at 4.067 s is decoded at 3.067 s, and the frame before it is
# shown at 3.567 s. In `jittered.mp4` the keyframe shown at 1.069 s is decoded at 0.995 s, and the
# frame before it is shown at 1.026 s.
PAUSED_FRAME_BEFORE_KEYFRAME_S = 3.567
JITTERED_FRAME_BEFORE_KEYFRAME_S = 1.026
# The frame times of both files are set when they are built, so they only carry rounding.
SET_TIME_S = 0.01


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
def test_a_frame_read_just_before_a_late_matroska_video_starts_one_frame_process(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    start_s = LATE_MKV_VIDEO_S - 0.2
    read = request(start_s, start_s + 0.6, fps=10.0)
    result = read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(LATE_MKV_VIDEO_S, abs=0.001)
    assert len(frame_commands(commands)) == 1


@pytest.fixture
def truncated_mp4(media: dict[str, Path], ffmpeg: str, tmp_path: Path) -> Path:
    """The first half of `count.mp4`, whose index at the start lists frames it no longer holds."""
    whole = tmp_path / "whole.mp4"
    copy = [ffmpeg, "-v", "error", "-i", str(media["count.mp4"]), "-c", "copy"]
    subprocess.run([*copy, "-movflags", "faststart", str(whole)], check=True)
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 2])
    return cut


@pytest.mark.media
@pytest.mark.parametrize("duration_s", [1.0, 0.5])
def test_a_frame_read_past_the_cut_of_a_truncated_mp4_starts_one_frame_process(
    truncated_mp4: Path,
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    duration_s: float,
) -> None:
    commands = record_commands(monkeypatch)
    read = request(8.0, 8.0 + duration_s, fps=10.0)
    result = read_file(truncated_mp4, read, ffmpeg, ffprobe=ffprobe)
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


@pytest.mark.media
@pytest.mark.parametrize("start_s", [3.3, 3.5])
def test_a_frame_shown_before_a_keyframe_after_a_pause_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, start_s: float
) -> None:
    read = request(start_s, start_s + 1.0, fps=10.0)
    result = read_file(media["paused.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(PAUSED_FRAME_BEFORE_KEYFRAME_S, abs=SET_TIME_S)


@pytest.mark.media
def test_a_read_that_ends_before_the_keyframe_its_seek_lands_on_returns_its_frame(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["paused.mp4"], request(3.1, 3.9, fps=10.0), ffmpeg, ffprobe=ffprobe)
    assert [frame.t_s for frame in result.frames] == pytest.approx(
        [PAUSED_FRAME_BEFORE_KEYFRAME_S], abs=SET_TIME_S
    )


@pytest.mark.media
def test_a_frame_before_a_keyframe_is_read_when_the_probed_rate_is_the_time_base(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["jittered.mp4"], request(1.01, 2.01), ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(JITTERED_FRAME_BEFORE_KEYFRAME_S, abs=SET_TIME_S)


@pytest.mark.media
def test_a_first_frame_less_than_an_average_interval_into_the_range_gets_no_note(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["jittered.mp4"], request(1.01, 2.01), ffmpeg, ffprobe=ffprobe)
    assert not any(note.startswith("the first frame read") for note in result.notes)
