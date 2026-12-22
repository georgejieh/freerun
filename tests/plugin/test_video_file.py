"""Tests for reading video files: ranges, notes, the ffmpeg version, processes and the deadline.

The seeks of a read are tested in `test_video_file_seeks.py`, the seeks that follow a late
decode in `test_video_file_reseeks.py`, and its audio in `test_video_file_audio.py`.
"""

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import frames, process, video_file
from freerun.plugin import probe as probe_module
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.process import ProcessTimeoutError
from freerun.plugin.results import Frame
from freerun.plugin.video_file import read_video_file
from media_reads import (
    FRAME_30_S,
    end_reads_after,
    onset_times,
    read_file,
    record_commands,
    record_processes,
    request,
)

INFO = VideoInfo(
    duration_s=1.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, audio_stream=1
)
# Enough for a version lookup that waits on a lock to give up, well before the read's own limit.
VERSION_WAIT_S = 0.05
# A deadline minus the read timeout can round to just below the time the read began.
FLOAT_SLACK_S = 1e-6


@pytest.mark.media
def test_range_is_clamped_to_the_file(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["offset.mp4"], request(0.0, 20.0, fps=1.0), ffmpeg, ffprobe=ffprobe)
    assert result.start_s == pytest.approx(1.48, abs=0.03)
    assert result.end_s == pytest.approx(4.5, abs=0.03)
    assert result.frames[0].t_s >= result.start_s - 0.001


@pytest.mark.media
def test_unreadable_file_raises_naming_the_path(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    with pytest.raises(ValueError, match=r"broken\.mp4"):
        read_file(media["broken.mp4"], request(), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
def test_a_frame_process_that_cannot_open_the_file_reports_ffmpegs_error(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    info = probe(media["count.mp4"], ffprobe)
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video file\n" * 64)
    with pytest.raises(ValueError, match=r"Invalid data found when processing input$"):
        read_video_file(broken, request(0.0, 1.0), ffmpeg, ffprobe=ffprobe, info=info)


@pytest.mark.media
def test_range_outside_the_file_raises(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    with pytest.raises(ValueError, match=r"count\.mp4"):
        read_file(media["count.mp4"], request(20.0, 30.0), ffmpeg, ffprobe=ffprobe)


def test_a_file_without_a_known_end_raises() -> None:
    with pytest.raises(ValueError, match="no known duration"):
        video_file.file_span(Path("clip.h264"), replace(INFO, duration_s=None))


@pytest.mark.media
def test_late_first_frame_is_noted(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    read = request(0.0, 1.0, fps=10.0)
    result = read_file(media["late_video.mp4"], read, ffmpeg, ffprobe=ffprobe)
    first_s = result.frames[0].t_s
    assert first_s == pytest.approx(0.5, abs=FRAME_30_S)
    assert f"the first frame read is at {first_s:.2f} s, {first_s:.2f} s into the range" in (
        result.notes
    )


@pytest.mark.media
def test_an_avi_read_lists_no_packets(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["vfr_mjpeg.avi"]
    info = probe(path, ffprobe)
    commands = record_commands(monkeypatch)
    read_video_file(path, request(0.0, 7.5, fps=7.0), ffmpeg, ffprobe=ffprobe, info=info)
    assert [Path(command[0]).stem for command in commands] == ["ffmpeg"]


@pytest.mark.media
def test_reads_decode_the_first_video_and_audio_streams(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["multi_stream.mp4"],
        request(0.0, 2.0, fps=1.0, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert result.frames[0].t_s == 0.0
    assert onset_times(result.notes) == pytest.approx([1.0], abs=FRAME_30_S)


@pytest.mark.media
@pytest.mark.parametrize(
    "case",
    [
        ("count.mp4", r"read a shorter range$"),
        ("loop60.avi", r"read a shorter range or lower fps$"),
    ],
    ids=lambda case: case[0],
)
def test_timeout_advice_names_what_shortens_the_read(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str],
) -> None:
    name, advice = case
    end_reads_after(monkeypatch, ffmpeg, 0.001)
    with pytest.raises(ValueError, match=rf"took longer than 0.001 s to read; {advice}"):
        read_file(media[name], request(0.0, 1.5), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
def test_output_past_the_ceiling_stops_the_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(frames, "FRAME_CEILING_BYTES", 100)
    with pytest.raises(ValueError, match="passed 1300 bytes"):
        read_file(media["count.mp4"], request(0.0, 5.0), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
@pytest.mark.parametrize(
    "changes",
    [
        (),
        ((video_file, "READ_TIMEOUT_S", 0.001),),
        ((frames, "FRAME_CEILING_BYTES", 100),),
    ],
    ids=["success", "timeout", "sibling failure"],
)
def test_every_process_is_reaped_and_its_pipes_closed(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    changes: tuple[tuple[object, str, float], ...],
) -> None:
    info = probe(media["count.mp4"], ffprobe)
    processes = record_processes(monkeypatch)
    for change in changes:
        monkeypatch.setattr(*change)
    read = request(4.0, 9.0, has_audio=True)
    try:
        read_video_file(media["count.mp4"], read, ffmpeg, ffprobe=ffprobe, info=info)
    except ValueError:
        assert changes
    assert len(processes) >= 2
    for child in processes:
        assert child.returncode is not None
        assert child.stdout.closed
        assert child.stderr.closed


@pytest.mark.media
@pytest.mark.parametrize(
    "case",
    [
        ("vfr.mkv", (2.02, 2.07), False),
        ("count.mp4", (5.005, 5.03), True),
        ("late_video.mp4", (0.0, 0.4), True),
    ],
    ids=lambda case: case[0],
)
def test_a_range_without_a_frame_gets_a_note_and_keeps_its_audio(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, case: tuple[str, tuple[float, float], bool]
) -> None:
    name, span_s, has_audio = case
    read = request(*span_s, fps=30.0, has_audio=has_audio)
    result = read_file(media[name], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames == ()
    assert f"no frame could be read between {span_s[0]:.2f} and {span_s[1]:.2f} s" in result.notes
    assert (result.wav_b64 is not None) == has_audio


def test_ffmpeg_before_5_1_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (5, 0))
    with pytest.raises(ValueError, match=r"ffmpeg 5\.0 is installed; freerun needs ffmpeg 5\.1"):
        read_video_file(Path("clip.mp4"), request(), "ffmpeg", ffprobe="ffprobe", info=INFO)


@pytest.mark.media
def test_every_process_of_a_read_shares_one_deadline(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["seek_fails.vob"]
    info = probe(path, ffprobe)
    deadlines_s: list[float] = []
    real_finish = process.ChildProcess.finish

    def recording_finish(job: process.ChildProcess, deadline_s: float) -> tuple[bytes, str]:
        deadlines_s.append(deadline_s)
        return real_finish(job, deadline_s)

    monkeypatch.setattr(process.ChildProcess, "finish", recording_finish)
    start_s = info.start_s + 5.0
    read = request(start_s, start_s + 1.0, fps=10.0, has_audio=True)
    started_s = time.monotonic()
    read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    finished_s = time.monotonic()
    assert len(deadlines_s) >= 4
    assert len(set(deadlines_s)) == 1
    read_began_s = deadlines_s[0] - video_file.READ_TIMEOUT_S
    assert started_s - FLOAT_SLACK_S <= read_began_s <= finished_s + FLOAT_SLACK_S


@pytest.mark.parametrize(
    ("info", "first_s", "note_count"),
    [
        (replace(INFO, fps=90_000.0, average_fps=30.0), 0.026, 0),
        (replace(INFO, fps=90_000.0, average_fps=30.0), 0.04, 1),
        (INFO, 0.026, 0),
        (INFO, 0.04, 1),
    ],
    ids=["jittered, one frame", "jittered, later", "average unknown, one frame", "later"],
)
def test_a_first_frame_is_late_after_one_frame_interval_of_the_average_rate(
    info: VideoInfo, first_s: float, note_count: int
) -> None:
    notes = video_file._frame_notes((Frame(t_s=first_s, jpeg_b64=""),), (0.0, 1.0), info)
    assert len(notes) == note_count


def test_a_version_lookup_that_waits_past_the_deadline_gives_the_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = threading.Lock()
    monkeypatch.setattr(probe_module, "_version_lock", lock)
    monkeypatch.setattr(probe_module, "_versions", {})
    deadline_s = time.monotonic() + VERSION_WAIT_S
    with lock, pytest.raises(ProcessTimeoutError, match=r"took longer than 30 s to read; read a "):
        read_video_file(
            Path("clip.mp4"),
            request(),
            "ffmpeg",
            ffprobe="ffprobe",
            info=INFO,
            deadline_s=deadline_s,
        )
