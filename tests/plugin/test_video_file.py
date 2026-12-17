"""Tests for reading frames and audio from video files: ranges, seeks and processes."""

import math
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import audio, frames, video_file
from freerun.plugin.probe import VideoInfo, probe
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
    monkeypatch.setattr(frames, "PROCESS_TIMEOUT_S", 0.001)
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
    monkeypatch.setattr(frames, "PROCESS_TIMEOUT_S", 0.001)
    with pytest.raises(ValueError, match=rf"took longer than 0.001 s.*; {advice}"):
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
        ((frames, "PROCESS_TIMEOUT_S", 0.001), (audio, "PROCESS_TIMEOUT_S", 0.001)),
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
    for process in processes:
        assert process.returncode is not None
        assert process.stdout.closed
        assert process.stderr.closed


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
