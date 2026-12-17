"""Tests for where the frame read of a video file seeks, and how it recovers from a bad seek."""

import math
import shutil
from pathlib import Path

import pytest
from freerun.plugin import video_file
from freerun.plugin.frames import FramePlan
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.process import ProcessFailedError, ProcessTimeoutError
from freerun.plugin.read_request import ReadRequest
from freerun.plugin.results import Frame
from freerun.plugin.seek_failure import SeekFailedError
from freerun.plugin.video_file import read_video_file
from media_reads import (
    FRAME_30_S,
    failing_then,
    frame_commands,
    is_frame_command,
    onset_times,
    read_file,
    record_commands,
    record_processes,
    request,
    seek_of,
)

INFO = VideoInfo(duration_s=10.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0)
# How far the B-frames of `bframes.ts` put each keyframe's decode before its presentation.
BFRAMES_DECODE_LEAD_S = 0.3
# `fragmented.mp4` and `open_gop.mp4` are 30 fps with a keyframe every 2 s.
KEYFRAME_FPS = 30
SECOND_KEYFRAME_S = 2.0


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
    assert seek_of(frame_commands(commands)[-1]) == pytest.approx(70.0, abs=0.01)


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


def failing_keyframe_listing(*_: object, **__: object) -> float:
    """A stand-in for `keyframe_before` whose ffprobe exits with an error."""
    raise ProcessFailedError("ffprobe could not read the file", "")


@pytest.mark.media
def test_a_read_whose_keyframe_listing_fails_decodes_from_the_file_start(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["gop5.ts"]
    info = probe(path, ffprobe)
    monkeypatch.setattr(video_file, "keyframe_before", failing_keyframe_listing)
    commands = record_commands(monkeypatch)
    start_s = info.start_s + 7.0
    result = read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    assert "-ss" not in frame_commands(commands)[-1]
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(10)], abs=FRAME_30_S)


@pytest.mark.media
def test_a_read_whose_keyframe_listing_fails_says_so_when_it_runs_out_of_time(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["gop5.ts"]
    info = probe(path, ffprobe)
    monkeypatch.setattr(video_file, "keyframe_before", failing_keyframe_listing)
    timeout = ProcessTimeoutError("ffmpeg took long")
    monkeypatch.setattr(video_file, "collect_frames", failing_then(timeout, timeout))
    start_s = info.start_s + 7.0
    advice = "decodes from the start of the file, because ffprobe could not list the packets"
    with pytest.raises(ProcessTimeoutError, match=advice):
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
    plan = FramePlan(seek_s=seek_s, can_drop_packets=False, timeout_advice="read less")
    late = (Frame(t_s=5.1, jpeg_b64=""),)
    assert video_file._earlier_plan(INFO, 5.0, plan, late).seek_s == expected_s


def test_a_seek_after_a_late_decode_that_passes_the_file_start_decodes_from_it() -> None:
    plan = FramePlan(seek_s=1.0, can_drop_packets=False, timeout_advice="read less")
    earlier = video_file._earlier_plan(INFO, 5.0, plan, ())
    assert earlier.seek_s == INFO.start_s
    assert "because its seeks landed after the range's start" in earlier.timeout_advice


@pytest.mark.parametrize(
    ("seek_s", "first_s"),
    [(5.0, 4.0), (5.0, 5.001), (0.0, 5.5)],
    ids=["decode from before the range", "decode within the tolerance", "decode from file start"],
)
def test_a_decode_that_starts_by_the_range_start_is_kept(seek_s: float, first_s: float) -> None:
    plan = FramePlan(seek_s=seek_s, can_drop_packets=False, timeout_advice="read less")
    decoded = (Frame(t_s=first_s, jpeg_b64=""),)
    assert video_file._earlier_plan(INFO, 5.0, plan, decoded) is None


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
    expected_seek_s = keyframe_s - BFRAMES_DECODE_LEAD_S - info.start_s
    assert seek_of(frame_commands(commands)[-1]) == pytest.approx(expected_seek_s, abs=0.001)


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
@pytest.mark.parametrize(
    "case",
    [
        ("collect_frames", request(1.0, 2.0)),
        ("collect_pcm", request(4.0, 5.0, has_frames=False, has_audio=True)),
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
