"""Tests for frame reads of H.264 with intra refresh, whose seeks land on recovery points."""

from pathlib import Path

import pytest
from freerun.plugin.probe import probe
from media_reads import H264, encoded, frame_commands, read_file, record_commands, request, seek_of

# In these files x264 writes one IDR frame, then marks a recovery point every `keyint` frames. A
# seek lands on a recovery point, but ffmpeg's H.264 decoder outputs no frame until the refresh has
# crossed the picture, 18 frames later at 320x180: 0.6 s at 30 fps, and 1.8 s at 10 fps.
REFRESH = "intra-refresh=1:min-keyint={0}:keyint={0}:scenecut=0"
# Starts of reads within each second of `intra_refresh_mp4`, whose recovery points lie 1 s apart.
STARTS_IN_SECOND_S = (0.05, 0.35, 0.65, 0.95)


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


@pytest.mark.media
@pytest.mark.parametrize("second", [1, 2, 3, 4, 5])
def test_reads_after_recovery_points_return_the_pixels_of_a_decode_from_the_file_start(
    intra_refresh_mp4: Path, ffmpeg: str, ffprobe: str, second: int
) -> None:
    every_frame = request(0.0, 6.0, fps=30.0)
    whole = read_file(intra_refresh_mp4, every_frame, ffmpeg, ffprobe=ffprobe).frames
    images = {round(frame.t_s, 3): frame.jpeg_b64 for frame in whole}
    for start_s in (second + lead_s for lead_s in STARTS_IN_SECOND_S):
        read = request(start_s, start_s + 0.4, fps=30.0)
        frames = read_file(intra_refresh_mp4, read, ffmpeg, ffprobe=ffprobe).frames
        assert frames[0].t_s == pytest.approx(start_s, abs=1 / 30 + 0.001)
        for frame in frames:
            assert frame.jpeg_b64 == images[round(frame.t_s, 3)], f"{frame.t_s} s from {start_s} s"
