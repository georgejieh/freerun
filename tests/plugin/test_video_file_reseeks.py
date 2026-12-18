"""Tests for frame reads that seek again because the first decode can miss frames of the range."""

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from freerun.plugin import video_file
from freerun.plugin.frame_seeks import MAX_FRAME_PROCESSES
from freerun.plugin.frames import FrameDecode
from freerun.plugin.probe import probe
from freerun.plugin.process import ProcessTimeoutError
from media_reads import frame_commands, read_file, record_commands, request, seek_of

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
H264 = ("-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p")
# Bursts of 9 frames at 30 fps, 3.5 s apart. With a keyframe every 10 frames, the keyframe decoded
# at 0.333 s is the last video chunk before the pause, and the frame decoded before it is the first
# one shown after the pause, at 3.567 s.
BURSTS = "select='lt(mod(t\\,3.5)\\,0.27)'"
FIRST_FRAME_AFTER_PAUSE_S = 3.567
# In these files x264 writes one IDR frame, then marks a recovery point every `keyint` frames. A
# seek lands on a recovery point, but ffmpeg's H.264 decoder outputs no frame until the refresh has
# crossed the picture, 18 frames later at 320x180: 0.6 s at 30 fps, and 1.8 s at 10 fps.
REFRESH = "intra-refresh=1:min-keyint={0}:keyint={0}:scenecut=0"
# Frames for 6 s, then none for 4 s, with a keyframe only where the frames start again.
SCREEN = "select='lt(mod(t\\,10)\\,6)'"
SCREEN_KEYFRAMES = ("-force_key_frames", "0,10,20,30", "-g", "600", "-sc_threshold", "0")
# What the timeout error of a read whose seeks landed late tells the model to do.
OTHER_START_ADVICE = "start the range a few seconds earlier or later"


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
@pytest.mark.parametrize("span_s", [(1.5, 2.5), (4.0, 5.0), (5.8, 6.4)])
def test_a_frame_read_before_a_late_matroska_video_ends_with_a_decode_from_the_file_start(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    span_s: tuple[float, float],
) -> None:
    commands = record_commands(monkeypatch)
    read = request(*span_s, fps=10.0)
    result = read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    late_times_s = [frame.t_s for frame in result.frames if frame.t_s >= LATE_MKV_VIDEO_S - 0.001]
    assert [frame.t_s for frame in result.frames] == late_times_s
    assert len(frame_commands(commands)) <= MAX_FRAME_PROCESSES
    assert "-ss" not in frame_commands(commands)[-1]


@pytest.mark.media
def test_a_frame_read_just_before_a_late_matroska_video_reads_its_first_frame(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    start_s = LATE_MKV_VIDEO_S - 0.2
    read = request(start_s, start_s + 0.6, fps=10.0)
    result = read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(LATE_MKV_VIDEO_S, abs=0.001)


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
def test_a_frame_read_past_the_cut_of_a_truncated_mp4_starts_two_frame_processes(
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
    assert ["-ss" in command for command in frame_commands(commands)] == [True, True]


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


def encoded(ffmpeg: str, out: Path, source: str, codec: Sequence[str]) -> Path:
    """`out` written from the lavfi `source` with the encoder options `codec`."""
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", source, *codec, str(out)], check=True
    )
    return out


@pytest.fixture(scope="module")
def paused_avi(ffmpeg: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """8 s of 160x90 H.264 with B-frames in AVI, shown in `BURSTS`."""
    out = tmp_path_factory.mktemp("paused") / "paused.avi"
    gop = ("-g", "10", "-keyint_min", "10", "-sc_threshold", "0", "-fps_mode", "passthrough")
    return encoded(
        ffmpeg, out, "testsrc2=size=160x90:rate=30:duration=8", ("-vf", BURSTS, *H264, *gop)
    )


@pytest.mark.media
@pytest.mark.parametrize("start_s", [2.0, 3.0, 3.5])
def test_the_first_avi_frame_after_a_pause_is_read_when_its_keyframe_lies_before_the_pause(
    paused_avi: Path, ffmpeg: str, ffprobe: str, start_s: float
) -> None:
    result = read_file(paused_avi, request(start_s, 4.0, fps=10.0), ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(FIRST_FRAME_AFTER_PAUSE_S, abs=SET_TIME_S)


@pytest.mark.media
def test_an_avi_read_that_ends_at_the_first_frame_after_a_pause_returns_it(
    paused_avi: Path, ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(paused_avi, request(1.5, 3.6, fps=10.0), ffmpeg, ffprobe=ffprobe)
    assert [frame.t_s for frame in result.frames] == pytest.approx(
        [FIRST_FRAME_AFTER_PAUSE_S], abs=SET_TIME_S
    )


@pytest.fixture(scope="module")
def intra_refresh_mp4(ffmpeg: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """6 s of 320x180 H.264 at 30 fps with intra refresh, a recovery point every second."""
    out = tmp_path_factory.mktemp("refresh") / "intra_refresh.mp4"
    codec = (*H264, "-bf", "0", "-x264-params", REFRESH.format(30))
    return encoded(ffmpeg, out, "testsrc2=size=320x180:rate=30:duration=6", codec)


@pytest.mark.media
@pytest.mark.parametrize(("start_s", "end_s"), [(1.05, 1.45), (3.02, 4.32), (2.4, 2.8)])
def test_a_read_after_an_intra_refresh_recovery_point_returns_the_frames_before_recovery(
    intra_refresh_mp4: Path, ffmpeg: str, ffprobe: str, start_s: float, end_s: float
) -> None:
    read = request(start_s, end_s, fps=10.0)
    result = read_file(intra_refresh_mp4, read, ffmpeg, ffprobe=ffprobe)
    assert result.frames
    assert result.frames[0].t_s == pytest.approx(start_s, abs=1 / 30 + 0.001)


@pytest.fixture(scope="module")
def slow_refresh_mp4(ffmpeg: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """11.7 s of 320x180 H.264 at 10 fps with intra refresh, a recovery point every 5 s.

    The refresh from the recovery point at 10 s does not cross the picture before the file ends.
    """
    out = tmp_path_factory.mktemp("slow_refresh") / "slow_refresh.mp4"
    codec = (*H264, "-bf", "0", "-x264-params", REFRESH.format(50))
    return encoded(ffmpeg, out, "testsrc2=size=320x180:rate=10:duration=11.7", codec)


@pytest.mark.media
@pytest.mark.parametrize(
    "span_s",
    [(6.0, 6.5), (11.1, 11.5)],
    ids=["recovery after the range", "recovery after the file's end"],
)
def test_a_range_that_two_late_decodes_return_no_frame_of_is_read_from_a_seek_2_s_before_it(
    slow_refresh_mp4: Path,
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    span_s: tuple[float, float],
) -> None:
    commands = record_commands(monkeypatch)
    result = read_file(slow_refresh_mp4, request(*span_s, fps=10.0), ffmpeg, ffprobe=ffprobe)
    times_s = [frame.t_s for frame in result.frames]
    start_s, end_s = span_s
    expected_s = [start_s + i / 10 for i in range(round((end_s - start_s) * 10))]
    assert times_s == pytest.approx(expected_s, abs=0.001)
    seeks_s = [seek_of(command) for command in frame_commands(commands)]
    assert seeks_s == pytest.approx([start_s, start_s - 1.0, start_s - 2.0])


@pytest.fixture(scope="module")
def refresh_ts(ffmpeg: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """26 s of 1280x96 H.264 at 10 fps with intra refresh in MPEG-TS, a recovery point every 10 s.

    A decode from the last recovery point outputs no frame before the file ends.
    """
    out = tmp_path_factory.mktemp("refresh_ts") / "refresh.ts"
    codec = (*H264, "-bf", "0", "-x264-params", REFRESH.format(100))
    return encoded(ffmpeg, out, "testsrc2=size=1280x96:rate=10:duration=26", codec)


@pytest.mark.media
def test_a_late_decode_after_the_keyframe_listing_moved_the_seek_seeks_twice_as_far_before(
    refresh_ts: Path, ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    info = probe(refresh_ts, ffprobe)
    start_s = info.start_s + 25.0
    result = read_file(
        refresh_ts, request(start_s, start_s + 0.5, fps=10.0), ffmpeg, ffprobe=ffprobe
    )
    times_s = [frame.t_s - start_s for frame in result.frames]
    assert times_s == pytest.approx([0.0, 0.1, 0.2, 0.3, 0.4], abs=0.001)
    leads_s = [start_s - info.start_s - seek_of(command) for command in frame_commands(commands)]
    assert leads_s[2:] == pytest.approx([2 * leads_s[1], 4 * leads_s[1]], abs=0.001)


@pytest.fixture(scope="module")
def b_frame_asf(ffmpeg: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """4 s of 320x180 H.264 at 30 fps with B-frames in ASF."""
    out = tmp_path_factory.mktemp("asf") / "b_frames.asf"
    codec = (*H264, "-bf", "3", "-g", "30")
    return encoded(ffmpeg, out, "testsrc2=size=320x180:rate=30:duration=4", codec)


@pytest.mark.media
@pytest.mark.parametrize("start_s", [0.02, 0.055, 0.1])
def test_a_read_that_starts_just_after_the_start_of_an_asf_file_with_b_frames_returns_frames(
    b_frame_asf: Path, ffmpeg: str, ffprobe: str, start_s: float
) -> None:
    read = request(start_s, start_s + 0.4, fps=10.0)
    result = read_file(b_frame_asf, read, ffmpeg, ffprobe=ffprobe)
    assert result.frames
    assert result.frames[0].t_s == pytest.approx(start_s, abs=0.05)


@pytest.fixture(scope="module")
def screen_mp4(ffmpeg: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """40 s of 160x90 H.264 with B-frames in MP4, shown in `SCREEN`."""
    out = tmp_path_factory.mktemp("screen") / "screen.mp4"
    codec = ("-vf", SCREEN, *H264, *SCREEN_KEYFRAMES, "-fps_mode", "passthrough")
    return encoded(ffmpeg, out, "testsrc2=size=160x90:rate=30:duration=40", codec)


@pytest.mark.media
def test_a_read_in_a_pause_seeks_back_past_the_pause_instead_of_decoding_from_the_file_start(
    screen_mp4: Path, ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    result = read_file(screen_mp4, request(17.5, 18.5, fps=10.0), ffmpeg, ffprobe=ffprobe)
    assert result.frames == ()
    seeks_s = [seek_of(command) for command in frame_commands(commands)]
    assert seeks_s == pytest.approx([17.5, 16.5, 15.5])


@pytest.mark.media
def test_a_read_whose_every_decode_is_late_starts_its_last_frame_process_from_the_file_start(
    screen_mp4: Path, ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    monkeypatch.setattr(video_file, "collect_frames", lambda *_, **__: FrameDecode(()))
    read_file(screen_mp4, request(35.0, 36.0, fps=10.0), ffmpeg, ffprobe=ffprobe)
    seeks_s = [seek_of(command) for command in frame_commands(commands)[:-1]]
    assert seeks_s == pytest.approx([35.0, 34.0, 33.0, 31.0, 27.0, 19.0, 3.0])
    assert len(frame_commands(commands)) == MAX_FRAME_PROCESSES
    assert "-ss" not in frame_commands(commands)[-1]


@pytest.mark.media
@pytest.mark.parametrize("late_count", [1, MAX_FRAME_PROCESSES - 1], ids=["seek", "file start"])
def test_a_late_read_that_runs_out_of_time_says_to_start_the_range_elsewhere(
    screen_mp4: Path,
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    late_count: int,
) -> None:
    decodes = [FrameDecode(())] * late_count

    def late_then_timeout(*_: object, **__: object) -> FrameDecode:
        if decodes:
            return decodes.pop()
        raise ProcessTimeoutError("ffmpeg took long")

    monkeypatch.setattr(video_file, "collect_frames", late_then_timeout)
    with pytest.raises(ProcessTimeoutError, match=f"; {OTHER_START_ADVICE}$"):
        read_file(screen_mp4, request(35.0, 36.0, fps=10.0), ffmpeg, ffprobe=ffprobe)
