"""Tests for reads whose crop or size ffmpeg cannot make into frames."""

import subprocess
from pathlib import Path

import pytest
from freerun.plugin.probe import probe
from freerun.plugin.process import ProcessFailedError
from freerun.plugin.read_request import parse_read_args
from freerun.plugin.results import ReadResult
from freerun.plugin.settings import Settings
from freerun.plugin.video_file import file_span, read_video_file
from media_reads import H264, encoded


def read_as_the_tool_does(
    path: Path, args: dict[str, object], ffmpeg: str, ffprobe: str
) -> ReadResult:
    """Probe `path`, check `args` as the read tool does, then read the frames they ask for."""
    info = probe(path, ffprobe)
    request, _ = parse_read_args(
        {"modalities": ["frames"], **args},
        Settings(),
        recording_span_s=file_span(path, info),
        capture_fps=info.fps,
        frame_size=(info.width, info.height),
    )
    return read_video_file(path, request, ffmpeg, ffprobe=ffprobe, info=info)


@pytest.mark.media
def test_a_crop_2_px_high_read_at_a_small_size_gives_frames_or_ffmpegs_reason(
    ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    # ffmpeg 9.0 refuses the 128x0 px size `scale` computes for this crop; 8.1 returns frames.
    clip = encoded(ffmpeg, tmp_path / "clip.mp4", "testsrc2=size=320x180:rate=10:duration=1", H264)
    args = {"start_s": 0.0, "end_s": 0.5, "fps": 10, "size": 128, "crop": [0, 0, 1.0, 2 / 180]}
    try:
        result = read_as_the_tool_does(clip, args, ffmpeg, ffprobe)
    except ProcessFailedError as error:
        assert "at this crop and size: Rescaled dimensions 128x0 are invalid" in str(error)
    else:
        assert result.frames, result.notes


@pytest.mark.media
def test_a_crop_that_keeps_0_px_of_4_1_0_video_gives_ffmpegs_reason(
    ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    # SVQ1 is 4:1:0, so `crop` rounds a side down to a multiple of 4 px: 3 px keeps 0.
    source = "testsrc2=size=320x240:rate=10:duration=1"
    clip = encoded(ffmpeg, tmp_path / "clip.mov", source, ("-c:v", "svq1"))
    args = {"start_s": 0.0, "end_s": 0.5, "fps": 10, "crop": [0.25, 0.25, 0.5, 3 / 240]}
    reason = "at this crop and size: Invalid too big or non positive size for width '160'"
    with pytest.raises(ProcessFailedError, match=reason):
        read_as_the_tool_does(clip, args, ffmpeg, ffprobe)


@pytest.mark.media
def test_a_crop_of_2_px_whose_size_is_a_product_under_2_gives_frames(
    ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    # (2 / 98) * 98 is just under 2; ffmpeg's crop keeps 2 px, and a size of 1 px would scale it to
    # 0 px, which ffmpeg 9.0 refuses.
    clip = encoded(ffmpeg, tmp_path / "clip.mp4", "testsrc2=size=98x98:rate=10:duration=1", H264)
    args = {"start_s": 0.0, "end_s": 0.5, "fps": 10, "crop": [0, 0, 2 / 98, 2 / 98]}
    result = read_as_the_tool_does(clip, args, ffmpeg, ffprobe)
    assert len(result.frames) == 5, result.notes


@pytest.mark.media
def test_a_range_without_a_frame_in_a_rotated_video_gives_no_frames_at_a_thin_crop(
    ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    # With no frame decoded, ffmpeg 7.0 and later set up the filters from the stream's stored
    # size, 640x360 here, without its rotation: a crop 2 px high of the 640 px shown is 1 px there.
    source = "testsrc2=size=640x360:rate=10:duration=8"
    flat = encoded(ffmpeg, tmp_path / "flat.mp4", source, (*H264, "-g", "5"))
    whole = tmp_path / "whole.mp4"
    turn = [ffmpeg, "-v", "error", "-display_rotation", "90", "-i", str(flat), "-c", "copy"]
    subprocess.run([*turn, "-movflags", "faststart", str(whole)], check=True)
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 4])
    args = {"start_s": 6.0, "end_s": 6.5, "crop": [0, 0, 1.0, 0.0035]}
    result = read_as_the_tool_does(cut, args, ffmpeg, ffprobe)
    assert result.frames == ()
    assert "no frame could be read between 6.00 and 6.50 s" in result.notes
