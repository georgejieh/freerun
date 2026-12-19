"""Tests for locating ffmpeg and probing video files."""

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from freerun.plugin import probe as probe_module
from freerun.plugin.probe import (
    VideoInfo,
    duration,
    ffmpeg_version,
    find_tool,
    frame_rate,
    is_main_video,
    parse_version,
    probe,
    stream_rotation,
)
from freerun.plugin.process import ProcessTimeoutError

# How long a version lookup that waits for another may take, and how long the test waits for it.
LOOKUP_DEADLINE_S = 0.05
LOOKUP_WAIT_S = 5.0
# The average rate ffprobe gives `paused.mp4`, whose bursts at 30 fps alternate with pauses.
PAUSED_AVERAGE_FPS = 120 / 11


@pytest.mark.media
def test_count_fixture_metadata(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["count.mp4"], ffprobe)
    assert (info.width, info.height, info.has_audio, info.rotation) == (640, 360, True, 0)
    assert info.fps == pytest.approx(30.0)
    assert info.duration_s == pytest.approx(10.0, abs=0.1)
    assert info.start_s == pytest.approx(0.0, abs=0.05)


@pytest.mark.media
def test_silent_fixture_has_no_audio(media: dict[str, Path], ffprobe: str) -> None:
    assert not probe(media["silent.mp4"], ffprobe).has_audio


@pytest.mark.media
def test_portrait_fixture_is_taller_than_wide(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["portrait.mp4"], ffprobe)
    assert (info.width, info.height) == (360, 640)


@pytest.mark.media
def test_rotated_fixture_reports_display_dimensions(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["rotated.mp4"], ffprobe)
    assert info.rotation in {90, 270}
    assert (info.width, info.height) == (360, 640)


@pytest.mark.media
def test_vfr_fixture_probes_its_full_duration(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["vfr.mkv"], ffprobe)
    assert info.duration_s == pytest.approx(8.0, abs=0.2)
    assert info.fps > 0


@pytest.mark.media
def test_a_stream_that_states_no_duration_has_an_unknown_one(
    media: dict[str, Path], ffprobe: str
) -> None:
    info = probe(media["no_duration.h264"], ffprobe)
    assert (info.duration_s, info.end_s) == (None, None)


@pytest.mark.media
def test_a_matroska_file_that_starts_late_ends_at_its_stated_duration(
    media: dict[str, Path], ffprobe: str
) -> None:
    info = probe(media["late_start.mkv"], ffprobe)
    assert info.start_s == pytest.approx(12000.0)
    assert info.duration_s == pytest.approx(2.0, abs=0.05)
    assert info.end_s == pytest.approx(12002.0, abs=0.05)


def test_duration_falls_back_to_the_video_stream() -> None:
    assert duration({"duration": "N/A"}, {"duration": "4.5"}, "h264", 0.0) == 4.5
    assert duration({}, {}, "h264", 0.0) is None


@pytest.mark.media
def test_offset_fixture_starts_late(media: dict[str, Path], ffprobe: str) -> None:
    assert probe(media["offset.mp4"], ffprobe).start_s == pytest.approx(1.5, abs=0.05)


@pytest.mark.media
def test_loop60_fixture_is_60_fps(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["loop60.avi"], ffprobe)
    assert info.fps == pytest.approx(60.0)
    assert info.has_audio


@pytest.mark.media
def test_truncated_file_raises_naming_the_path(media: dict[str, Path], ffprobe: str) -> None:
    with pytest.raises(ValueError, match=r"broken\.mp4"):
        probe(media["broken.mp4"], ffprobe)


@pytest.mark.media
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
        ({"avg_frame_rate": "15/1", "r_frame_rate": "30/1"}, 30.0),
        ({}, 0.0),
    ],
)
def test_frame_rate_reads_fractions(stream: dict[str, object], expected: float) -> None:
    assert frame_rate(stream) == pytest.approx(expected, abs=0.01)


def test_stream_rotation_normalises_negative_angles() -> None:
    assert stream_rotation({"side_data_list": [{"rotation": -90}]}) == 270
    assert stream_rotation({}) == 0


# The display matrix ffprobe gives a stream stored with a rotation of 89.6 degrees, whose
# `rotation` field it truncates to 89.
MATRIX_89_6 = (
    "\n00000000:          457      -65534           0"
    "\n00000001:        65534         457           0"
    "\n00000002:            0           0  1073741824\n"
)


@pytest.mark.parametrize(
    ("side_data", "expected"),
    [
        ({"displaymatrix": MATRIX_89_6, "rotation": 89}, 90),
        ({"displaymatrix": MATRIX_89_6.replace(" 457", "-457"), "rotation": 90}, 90),
        ({"displaymatrix": "\n00000000: 0 0 0\n00000001: 0 0 0\n00000002: 0 0 0\n"}, 0),
        ({"rotation": 90.5}, 91),
        ({"rotation": -90.5}, 269),
    ],
    ids=["89.6", "90.4", "no scale", "90.5 rounds up", "-90.5 rounds down"],
)
def test_stream_rotation_rounds_the_angle_of_the_matrix_as_ffmpeg_does(
    side_data: dict[str, object], expected: int
) -> None:
    assert stream_rotation({"side_data_list": [side_data]}) == expected


MATRIX_90 = (
    "\n00000000:            0      -65536           0"
    "\n00000001:        65536           0           0"
    "\n00000002:            0           0  1073741824\n"
)


def test_stream_rotation_passes_over_other_side_data() -> None:
    side_data = [{}, {"side_data_type": "Content light level"}, {"displaymatrix": MATRIX_90}]
    assert stream_rotation({"side_data_list": side_data}) == 90


@pytest.mark.parametrize(
    ("matrix", "side_data", "expected"),
    [
        ("\n00000000:            0      -65536\n", {}, 0),
        ("\n00000000:            0      -65536\n", {"rotation": 90}, 90),
        ("\n00000000:            0      -65536\n", {"rotation": -90}, 270),
        ("\n00000000:            a           0           0" * 3, {"rotation": 90}, 90),
        ("\n00000000:            a           0           0" * 3, {}, 0),
        ("", {"rotation": 90}, 90),
    ],
    ids=[
        "short",
        "short, field",
        "short, negative field",
        "not a number, field",
        "not a number",
        "empty",
    ],
)
def test_a_display_matrix_that_cannot_be_read_gives_the_rotation_field_or_none(
    matrix: str, side_data: dict[str, object], expected: int
) -> None:
    entry = {"displaymatrix": matrix, **side_data}
    assert stream_rotation({"side_data_list": [entry]}) == expected


@pytest.mark.media
def test_a_stream_turned_by_almost_90_degrees_reports_display_dimensions(
    ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    # ffmpeg turns the frames of this stream, whose rotation rounds to 90 degrees.
    flat = tmp_path / "flat.mp4"
    source = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=1"]
    subprocess.run([ffmpeg, "-v", "error", *source, "-c:v", "mpeg4", str(flat)], check=True)
    turned = tmp_path / "turned.mp4"
    turn = [ffmpeg, "-v", "error", "-display_rotation", "89.6", "-i", str(flat), "-c", "copy"]
    subprocess.run([*turn, str(turned)], check=True)
    info = probe(turned, ffprobe)
    assert (info.rotation, info.width, info.height) == (90, 180, 320)


def test_find_tool_returns_none_for_a_missing_program() -> None:
    assert find_tool("freerun-no-such-program") is None


def test_video_info_is_immutable() -> None:
    info = VideoInfo(1.0, 2, 2, 30.0, start_s=0.0, rotation=0)
    with pytest.raises(AttributeError):
        info.width = 4  # type: ignore[misc]


@pytest.mark.media
def test_probe_picks_the_first_video_and_audio_streams(
    media: dict[str, Path], ffprobe: str
) -> None:
    info = probe(media["multi_stream.mp4"], ffprobe)
    assert (info.video_stream, info.audio_stream) == (0, 2)
    assert (info.width, info.height) == (640, 360)


def test_attached_picture_is_not_the_video() -> None:
    cover = {"codec_type": "video", "disposition": {"attached_pic": 1}}
    assert not is_main_video(cover)
    assert is_main_video({"codec_type": "video", "disposition": {"attached_pic": 0}})
    assert not is_main_video({"codec_type": "audio"})


@pytest.mark.media
def test_late_audio_stream_start_is_recorded(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["late_audio.mp4"], ffprobe)
    assert info.start_s == pytest.approx(0.0, abs=0.01)
    assert info.audio_start_s == pytest.approx(0.3, abs=0.025)


@pytest.mark.media
def test_late_video_stream_start_is_recorded(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["late_video.mp4"], ffprobe)
    assert (info.start_s, info.video_start_s, info.audio_start_s) == pytest.approx((0, 0.5, 0))


@pytest.mark.media
def test_probe_asks_for_named_fields_with_a_minimal_environment(
    media: dict[str, Path], ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        calls.append((command, kwargs.get("env")))
        return real_popen(command, **kwargs)

    monkeypatch.setenv("FREERUN_TEST_SECRET", "x")
    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    probe(media["count.mp4"], ffprobe)
    command, env = calls[-1]
    assert "-show_entries" in command
    assert "-show_streams" not in command
    assert env is not None
    assert set(env) <= {"PATH", "SYSTEMROOT"}
    assert "FREERUN_TEST_SECRET" in os.environ


@pytest.mark.media
def test_probe_output_is_bounded(
    media: dict[str, Path], ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe_module, "PROBE_CEILING_BYTES", 100)
    with pytest.raises(ValueError, match="passed 100 bytes"):
        probe(media["count.mp4"], ffprobe)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ffmpeg version 7.1.1-full_build-www.gyan.dev Copyright", (7, 1)),
        ("ffmpeg version n9.0.1-11-ge47273f4d9-20260831 Copyright", (9, 0)),
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright", (6, 1)),
        ("ffmpeg version N-112345-gabcdef Copyright", None),
        ("ffmpeg version 2024-03-25-git-ecdc94b97f-full_build Copyright", None),
    ],
)
def test_parse_version_reads_major_and_minor(text: str, expected: tuple[int, int] | None) -> None:
    assert parse_version(text) == expected


def test_a_version_lookup_that_waits_for_another_ends_at_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = threading.Lock()
    monkeypatch.setattr(probe_module, "_version_lock", lock)
    monkeypatch.setattr(probe_module, "_versions", {"ffmpeg": (9, 0)})
    errors: list[ProcessTimeoutError] = []

    def look_up() -> None:
        try:
            ffmpeg_version("ffmpeg", deadline_s=time.monotonic() + LOOKUP_DEADLINE_S)
        except ProcessTimeoutError as error:
            errors.append(error)

    lookup = threading.Thread(target=look_up)
    with lock:
        lookup.start()
        lookup.join(LOOKUP_WAIT_S)
        is_waiting = lookup.is_alive()
    lookup.join()
    assert not is_waiting
    assert errors


class WatchedLock:
    """A lock that says when a thread starts to wait for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.is_awaited = threading.Event()

    def acquire(self, *, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking and timeout > 0:
            self.is_awaited.set()
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()


def test_a_version_lookup_waits_for_another_that_ends_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = WatchedLock()
    monkeypatch.setattr(probe_module, "_version_lock", lock)
    monkeypatch.setattr(probe_module, "_versions", {"ffmpeg": (9, 0)})
    versions: list[tuple[int, int] | None] = []

    def look_up() -> None:
        try:
            versions.append(ffmpeg_version("ffmpeg", deadline_s=time.monotonic() + LOOKUP_WAIT_S))
        except ProcessTimeoutError:
            versions.append(None)

    lookup = threading.Thread(target=look_up)
    lock.acquire()
    lookup.start()
    has_waited = lock.is_awaited.wait(LOOKUP_WAIT_S)
    lock.release()
    lookup.join(LOOKUP_WAIT_S)
    assert has_waited, "the lookup never waited for the lock"
    assert versions == [(9, 0)]


@pytest.mark.media
def test_the_average_frame_rate_is_recorded(media: dict[str, Path], ffprobe: str) -> None:
    info = probe(media["paused.mp4"], ffprobe)
    assert info.fps == pytest.approx(30.0)
    assert info.average_fps == pytest.approx(PAUSED_AVERAGE_FPS, rel=0.01)
