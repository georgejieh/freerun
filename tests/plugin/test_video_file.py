"""Tests for reading frames and audio from video files: ranges, seeks and processes."""

import math
import shutil
import time
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import frames, process, video_file
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.process import ProcessFailedError, ProcessTimeoutError
from freerun.plugin.read_request import ReadRequest
from freerun.plugin.seek_failure import SeekFailedError
from freerun.plugin.video_file import read_video_file
from media_reads import (
    FRAME_30_S,
    is_frame_command,
    onset_times,
    read_file,
    record_commands,
    record_processes,
    request,
    seek_of,
)

INFO = VideoInfo(
    duration_s=1.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, audio_stream=1
)
SEEK_FAILED_LINE = "[in#0/mpeg @ 0000012b2e5e7d80] could not seek to position 5.528\n"
# How far the B-frames of `bframes.ts` put each keyframe's decode before its presentation.
BFRAMES_DECODE_LEAD_S = 0.3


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
def test_range_outside_the_file_raises(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    with pytest.raises(ValueError, match=r"count\.mp4"):
        read_file(media["count.mp4"], request(20.0, 30.0), ffmpeg, ffprobe=ffprobe)


def test_a_file_without_a_known_end_raises() -> None:
    with pytest.raises(ValueError, match="no known duration"):
        video_file.file_span(Path("clip.h264"), replace(INFO, duration_s=None))


@pytest.mark.media
@pytest.mark.parametrize("offset_s", [0.5, 2.5, 3.0, 5.1])
def test_frames_of_a_transport_stream_lie_in_the_range(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, offset_s: float
) -> None:
    path = media["gop2.ts"]
    info = probe(path, ffprobe)
    start_s = info.start_s + offset_s
    result = read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(10)], abs=FRAME_30_S)
    assert not any(note.startswith("the first frame") for note in result.notes)


@pytest.mark.media
def test_late_first_frame_is_noted(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    path = media["gop2.ts"]
    info = replace(probe(path, ffprobe), container="")
    start_s = info.start_s + 2.5
    result = read_video_file(
        path, request(start_s, start_s + 2.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    assert result.frames
    assert all(start_s <= frame.t_s < start_s + 2.0 for frame in result.frames)
    first_s = result.frames[0].t_s
    assert first_s > start_s + 0.5
    late_s = first_s - start_s
    assert f"the first frame read is at {first_s:.2f} s, {late_s:.2f} s into the range" in (
        result.notes
    )


@pytest.mark.media
@pytest.mark.parametrize("name", ["gop5.ts", "gop5.mpg"])
@pytest.mark.parametrize("offset_s", [0.5, 3.9, 4.95, 7.0, 9.95, 11.0])
def test_frames_after_a_long_gop_lie_in_the_range(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, offset_s: float
) -> None:
    path = media[name]
    info = probe(path, ffprobe)
    start_s = info.start_s + offset_s
    end_s = min(start_s + 1.0, info.end_s)
    result = read_video_file(
        path, request(start_s, end_s, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    step_count = math.ceil((end_s - start_s) * 10 - 0.01)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(step_count)], abs=FRAME_30_S)


@pytest.mark.media
@pytest.mark.parametrize("name", ["gop70.ts", "gop70.mpg"])
def test_a_range_more_than_60_s_after_its_keyframe_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str
) -> None:
    path = media[name]
    info = probe(path, ffprobe)
    start_s = info.start_s + 65.0
    result = read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(10)], abs=0.01)


@pytest.mark.media
def test_the_keyframe_search_looks_back_60_s(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["gop70.ts"]
    info = probe(path, ffprobe)
    commands = record_commands(monkeypatch)
    start_s = info.start_s + 90.0
    read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    last_frame_command = [command for command in commands if is_frame_command(command)][-1]
    assert seek_of(last_frame_command) == pytest.approx(70.0, abs=0.01)


@pytest.mark.media
def test_a_read_from_the_file_start_says_so_when_it_runs_out_of_time(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["gop70.ts"]
    info = probe(path, ffprobe)
    timeout = ProcessTimeoutError("ffmpeg took long")
    monkeypatch.setattr(video_file, "collect_frames", failing_then(timeout, timeout))
    start_s = info.start_s + 65.0
    with pytest.raises(ValueError, match="decodes from the start of the file, because no keyframe"):
        read_video_file(
            path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
        )


@pytest.mark.media
def test_a_superseded_frame_process_is_stopped_before_the_next_starts(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["gop5.ts"]
    info = probe(path, ffprobe)
    processes = record_processes(monkeypatch)
    real_start = video_file.start_frames
    were_stopped: list[bool] = []

    def recording_start(*args: object) -> object:
        frame_processes = [p for p in processes if is_frame_command(p.args)]
        were_stopped.append(all(p.returncode is not None for p in frame_processes))
        return real_start(*args)

    monkeypatch.setattr(video_file, "start_frames", recording_start)
    start_s = info.start_s + 4.95
    read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    assert were_stopped == [True, True]


@pytest.mark.media
def test_frames_and_audio_are_read_from_a_file_whose_seeks_fail(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    path = media["seek_fails.vob"]
    info = probe(path, ffprobe)
    start_s = info.start_s + 5.0
    read = request(start_s, start_s + 1.0, fps=10.0, has_audio=True)
    result = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(10)], abs=FRAME_30_S)
    assert onset_times(result.notes) == pytest.approx([info.start_s + 5.5], abs=0.02)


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
    monkeypatch.setattr(video_file, "READ_TIMEOUT_S", 0.001)
    with pytest.raises(ValueError, match=rf"took longer than 0.001 s to read; {advice}"):
        read_file(media[name], request(0.0, 1.5), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
def test_output_past_the_ceiling_stops_the_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(frames, "FRAME_CEILING_BYTES", 100)
    with pytest.raises(ValueError, match="passed 1200 bytes"):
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
    read = request(0.0, 5.0, has_audio=True)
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
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda _: (5, 0))
    with pytest.raises(ValueError, match=r"ffmpeg 5\.0 is installed; freerun needs ffmpeg 5\.1"):
        read_video_file(Path("clip.mp4"), request(), "ffmpeg", ffprobe="ffprobe", info=INFO)


class FailedJob:
    """An ffmpeg process that exited with an error after writing `stderr`."""

    def __init__(self, stderr: str) -> None:
        self.stderr = stderr

    def finish(self, _: float) -> tuple[bytes, str]:
        raise ProcessFailedError("clip.mp4 could not be read", self.stderr)

    def close(self) -> None:
        """Nothing to stop."""


def failing_then(first: Exception, then: Exception) -> object:
    """A stand-in for a collect function that raises `first`, then `then` on every later call."""
    errors = [first]

    def collect(*_: object, **__: object) -> object:
        raise errors.pop() if errors else then

    return collect


@pytest.mark.media
@pytest.mark.parametrize("start_s", [0.0, 0.05])
def test_an_h264_flv_is_read_from_its_start(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, start_s: float
) -> None:
    path = media["h264_aac.flv"]
    info = probe(path, ffprobe)
    assert info.video_start_s > info.start_s
    read = request(start_s, 1.0, fps=10.0, has_audio=True)
    result = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([info.video_start_s + 0.1 * i for i in range(10)], abs=0.001)
    assert result.wav_b64 is not None


@pytest.mark.media
@pytest.mark.parametrize(
    ("name", "offset_s"), [("seek_fails.vob", 10.4), ("late_video.vob", 10.97)]
)
def test_frames_are_read_when_the_keyframe_listing_cannot_seek(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, offset_s: float
) -> None:
    path = media[name]
    info = probe(path, ffprobe)
    start_s = info.start_s + offset_s
    end_s = min(start_s + 1.0, info.end_s)
    result = read_video_file(
        path, request(start_s, end_s, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    step_count = math.ceil((end_s - start_s) * 10 - 0.01)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(step_count)], abs=FRAME_30_S)


@pytest.mark.media
def test_the_keyframe_seek_of_a_transport_stream_with_b_frames_uses_its_decode_time(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["bframes.ts"]
    info = probe(path, ffprobe)
    keyframe_s = info.start_s + 5.1
    start_s = keyframe_s + 3.2
    commands = record_commands(monkeypatch)
    result = read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(10)], abs=0.001)
    last_frame_command = [command for command in commands if is_frame_command(command)][-1]
    expected_seek_s = keyframe_s - BFRAMES_DECODE_LEAD_S - info.start_s
    assert seek_of(last_frame_command) == pytest.approx(expected_seek_s, abs=0.001)


@pytest.mark.media
@pytest.mark.parametrize("source", ["title", "file name"])
def test_the_words_of_a_failed_seek_in_a_title_or_file_name_do_not_fail_a_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, tmp_path: Path, source: str
) -> None:
    if source == "title":
        path = media["seek_title.mp4"]
    else:
        path = tmp_path / "could not seek to position 1.0.mp4"
        shutil.copy(media["count.mp4"], path)
    result = read_file(path, request(1.0, 2.0, fps=10.0, has_audio=True), ffmpeg, ffprobe=ffprobe)
    assert len(result.frames) == 10
    assert result.wav_b64 is not None


@pytest.mark.media
def test_audio_whose_seek_fails_with_an_error_is_read_from_the_file_start(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_start = video_file.start_audio
    seeks: list[bool] = []

    def failing_first_start(*args: object, should_seek: bool = True) -> object:
        seeks.append(should_seek)
        if len(seeks) == 1:
            return FailedJob(SEEK_FAILED_LINE)
        return real_start(*args, should_seek=should_seek)

    monkeypatch.setattr(video_file, "start_audio", failing_first_start)
    read = request(2.0, 4.0, has_frames=False, has_audio=True)
    result = read_file(media["av_offset.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert seeks == [True, False]
    assert onset_times(result.notes) == pytest.approx([3.3], abs=0.02)


@pytest.mark.media
@pytest.mark.parametrize(
    "case",
    [
        ("collect_frames", request(1.0, 2.0)),
        ("collect_pcm", request(1.0, 2.0, has_frames=False, has_audio=True)),
    ],
    ids=["frames", "audio"],
)
def test_a_retry_from_the_file_start_that_runs_out_of_time_says_so(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, ReadRequest],
) -> None:
    collect, read = case
    seek_failed = SeekFailedError("ffmpeg could not seek to position 1.000")
    monkeypatch.setattr(
        video_file, collect, failing_then(seek_failed, ProcessTimeoutError("ffmpeg took long"))
    )
    advice = "decodes from the start of the file, because ffmpeg could not seek in it"
    with pytest.raises(ProcessTimeoutError, match=rf"{advice}; read a range nearer the start$"):
        read_file(media["count.mp4"], read, ffmpeg, ffprobe=ffprobe)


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
    assert started_s <= deadlines_s[0] - video_file.READ_TIMEOUT_S <= finished_s


@pytest.mark.media
def test_the_first_packet_listing_reads_one_packet_alongside_the_keyframe_listing(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["seek_fails.vob"]
    info = probe(path, ffprobe)
    commands = record_commands(monkeypatch)
    start_s = info.start_s + 5.0
    read = request(start_s, start_s + 1.0, fps=10.0, has_audio=True)
    read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    intervals = [
        command[command.index("-read_intervals") + 1]
        for command in commands
        if "-read_intervals" in command
    ]
    assert intervals[0] == "%+#1"
    assert len(intervals) >= 2


@pytest.mark.media
def test_a_first_packet_listing_that_fails_keeps_the_probed_audio_start(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_listing(*_: object, **__: object) -> float:
        raise ProcessFailedError("ffprobe failed", "")

    monkeypatch.setattr(video_file, "first_packet_s", failing_listing)
    read = request(2.0, 4.0, has_frames=False, has_audio=True)
    result = read_file(media["av_offset.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert onset_times(result.notes) == pytest.approx([3.3], abs=0.02)


@pytest.mark.parametrize(("first_packet_s", "expected_s"), [(0.98, 1.0), (1.5, 1.5)])
def test_the_audio_starts_at_the_later_of_the_probe_and_the_first_packet(
    monkeypatch: pytest.MonkeyPatch, first_packet_s: float, expected_s: float
) -> None:
    monkeypatch.setattr(video_file, "first_packet_s", lambda *_, **__: first_packet_s)
    info = replace(INFO, start_s=1.0, audio_start_s=1.0)
    source = video_file._Source(Path("clip.mp4"), info, "ffmpeg", "ffprobe", deadline_s=0.0)
    assert video_file._audio_start_s(source, FailedJob("")) == expected_s
