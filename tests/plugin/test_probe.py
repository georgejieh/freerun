"""Tests for locating ffmpeg and probing video files."""

from pathlib import Path

import pytest
from freerun.plugin.probe import VideoInfo, find_tool, frame_rate, probe, stream_rotation

pytestmark = pytest.mark.media


def test_count_fixture_metadata(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["count.mp4"], ffprobe)
    assert (info.width, info.height, info.has_audio, info.rotation) == (640, 360, True, 0)
    assert info.fps == pytest.approx(30.0)
    assert info.duration_s == pytest.approx(10.0, abs=0.1)
    assert info.start_s == pytest.approx(0.0, abs=0.05)


def test_silent_fixture_has_no_audio(media: dict[str, Path], ffprobe: str) -> None:
    assert not probe(media["silent.mp4"], ffprobe).has_audio


def test_portrait_fixture_is_taller_than_wide(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["portrait.mp4"], ffprobe)
    assert (info.width, info.height) == (360, 640)


def test_rotated_fixture_reports_display_dimensions(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["rotated.mp4"], ffprobe)
    assert info.rotation in {90, 270}
    assert (info.width, info.height) == (360, 640)


def test_vfr_fixture_probes_its_full_duration(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["vfr.mkv"], ffprobe)
    assert info.duration_s == pytest.approx(8.0, abs=0.2)
    assert info.fps > 0


def test_offset_fixture_starts_late(media: dict[str, Path], ffprobe: str) -> None:
    assert probe(media["offset.mp4"], ffprobe).start_s == pytest.approx(1.5, abs=0.05)


def test_loop60_fixture_is_60_fps(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["loop60.avi"], ffprobe)
    assert info.fps == pytest.approx(60.0)
    assert info.has_audio


def test_truncated_file_raises_naming_the_path(media: dict[str, Path], ffprobe: str) -> None:
    with pytest.raises(ValueError, match=r"broken\.mp4"):
        probe(media["broken.mp4"], ffprobe)


def test_non_video_file_raises_naming_the_path(tmp_path: Path, ffprobe: str) -> None:
    text = tmp_path / "notes.txt"
    text.write_text("not a video\n")
    with pytest.raises(ValueError, match=r"notes\.txt"):
        probe(text, ffprobe)


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ({"avg_frame_rate": "30000/1001"}, 29.97),
        ({"avg_frame_rate": "0/0", "r_frame_rate": "25/1"}, 25.0),
        ({}, 0.0),
    ],
)
def test_frame_rate_reads_fractions(stream: dict[str, object], expected: float) -> None:
    assert frame_rate(stream) == pytest.approx(expected, abs=0.01)


def test_stream_rotation_normalises_negative_angles() -> None:
    assert stream_rotation({"side_data_list": [{"rotation": -90}]}) == 270
    assert stream_rotation({}) == 0


def test_find_tool_returns_none_for_a_missing_program() -> None:
    assert find_tool("freerun-no-such-program") is None


def test_video_info_is_immutable() -> None:
    info = VideoInfo(1.0, 2, 2, 30.0, has_audio=False, start_s=0.0, rotation=0)
    with pytest.raises(AttributeError):
        info.width = 4  # type: ignore[misc]
