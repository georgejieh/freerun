"""Tests for the packet filter, which drops the packets of intra video that no step picks."""

import re
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import process, video_file
from freerun.plugin.frames import (
    FramePlan,
    collect_frames,
    frames_in_range,
    packet_filter_for,
    start_frames,
)
from freerun.plugin.probe import probe
from freerun.plugin.video_file import READ_TIMEOUT_S, read_video_file
from media_reads import (
    decode_stats,
    frame_commands,
    is_frame_command,
    read_file,
    record_commands,
    request,
)

# `loop60.avi` holds 121 frames over 2 s, which a read at 10 fps cuts into 21 steps.
LOOP60_PACKETS = 121
LOOP60_STEPS_AT_10_FPS = 21
LOOP60_STOP_S = 2.0 + 1 / 60
# A rate at which one step of `fps` spans far more than the file.
SPARSE_FPS = 0.001
# Room for ffmpeg's header, its final statistics and the `showinfo` lines of two frames, but not
# for one line for each of the 121 packets of `loop60.avi`.
SMALL_STDERR_BYTES = 9 * 1024


def kept_packets(ffmpeg: str, path: Path, packet_filter: str, *input_options: str) -> int:
    """How many video packets of `path` pass `packet_filter`, an input bitstream filter."""
    command = [
        ffmpeg, "-v", "error", *input_options, "-bsf:v", packet_filter, "-i", str(path),
        "-map", "0:v", "-c", "copy", "-f", "framecrc", "-",
    ]  # fmt: skip
    listing = subprocess.run(
        command, capture_output=True, check=True, env=process.environment()
    ).stdout.decode("ascii")
    return sum(1 for line in listing.splitlines() if line and not line.startswith("#"))


@pytest.mark.media
@pytest.mark.parametrize("fps", [1.0, 7.0, 10.0, 60.0])
@pytest.mark.parametrize(
    "case",
    [
        ("loop60.avi", 0.25, 1.9),
        ("vfr_mjpeg.mkv", 0.25, 7.5),
        ("vfr_mjpeg.mov", 0.25, 7.5),
        ("vfr_mjpeg.avi", 0.25, 7.5),
    ],
    ids=lambda case: case[0],
)
def test_packet_filter_keeps_the_frames_select_picks(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, case: tuple[str, float, float], fps: float
) -> None:
    name, *span_s = case
    path = media[name]
    info = probe(path, ffprobe)
    assert info.codec == "mjpeg"
    read = request(*span_s, fps=fps)
    filtered = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    decoded = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=replace(info, codec=""))
    assert [f.t_s for f in filtered.frames] == [f.t_s for f in decoded.frames]
    assert [f.jpeg_b64 for f in filtered.frames] == [f.jpeg_b64 for f in decoded.frames]


@pytest.mark.media
@pytest.mark.parametrize("name", ["vfr_mjpeg.avi", "vfr_mjpeg.mkv"])
def test_the_packet_filter_runs_on_intra_video_with_uneven_frame_times(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    commands = record_commands(monkeypatch)
    read_file(media[name], request(0.25, 7.5, fps=7.0), ffmpeg, ffprobe=ffprobe)
    assert all("-bsf:v" in command for command in commands if is_frame_command(command))


@pytest.mark.media
def test_the_packet_filter_drops_all_but_the_first_packet_of_each_step(
    media: dict[str, Path], ffmpeg: str
) -> None:
    packet_filter = packet_filter_for(request(0.0, 2.0, fps=10.0), stop_s=LOOP60_STOP_S)
    assert kept_packets(ffmpeg, media["loop60.avi"], packet_filter) == LOOP60_STEPS_AT_10_FPS


@pytest.mark.media
def test_the_packet_filter_keeps_packets_without_a_time(
    media: dict[str, Path], ffmpeg: str
) -> None:
    packet_filter = packet_filter_for(request(0.0, 2.0, fps=10.0), stop_s=LOOP60_STOP_S)
    # Without `nofillin` ffmpeg gives an AVI packet its decode time as its presentation time.
    kept = kept_packets(ffmpeg, media["loop60.avi"], packet_filter, "-fflags", "+nofillin")
    assert kept == LOOP60_PACKETS


@pytest.mark.media
def test_packet_filter_is_skipped_before_ffmpeg_7(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (6, 1))
    path = media["loop60.avi"]
    result = read_video_file(
        path, request(0.25, 1.9, fps=7.0), ffmpeg, ffprobe=ffprobe, info=probe(path, ffprobe)
    )
    assert len(result.frames) == 12
    assert all("-bsf:v" not in command for command in commands)


@pytest.mark.media
def test_a_sparse_frame_read_stops_soon_after_the_range_end(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    read = request(0.0, 0.5, fps=SPARSE_FPS)
    result = read_file(media["loop60.avi"], read, ffmpeg, ffprobe=ffprobe)
    assert [frame.t_s for frame in result.frames] == [0.0]
    (command,) = frame_commands(commands)
    stats = decode_stats(command)
    packets_read = int(re.search(r"\(video\): (\d+) packets read", stats)[1])
    assert packets_read < LOOP60_PACKETS


@pytest.mark.media
def test_the_packet_filter_keeps_a_frame_at_the_tolerance_after_packets_of_its_step(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    path = media["loop60.avi"]
    info = probe(path, ffprobe)
    read = request(0.501, 1.101, fps=10.0)
    plan = FramePlan(seek_s=info.start_s, can_drop_packets=True, timeout_advice="read less")
    job = start_frames(path, read, ffmpeg, info, plan)
    decoded = collect_frames(job, path, deadline_s=time.monotonic() + READ_TIMEOUT_S)
    assert frames_in_range(decoded.frames, read)[0].t_s == pytest.approx(0.5)


@pytest.mark.media
def test_the_packet_filter_keeps_one_packet_per_step_around_a_range_inside_the_file(
    media: dict[str, Path], ffmpeg: str
) -> None:
    packet_filter = packet_filter_for(request(1.0, 2.0, fps=10.0), stop_s=LOOP60_STOP_S)
    assert kept_packets(ffmpeg, media["loop60.avi"], packet_filter) == LOOP60_STEPS_AT_10_FPS


@pytest.mark.media
def test_an_intra_read_writes_no_log_line_for_each_packet_it_drops(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process, "STDERR_CEILING_BYTES", SMALL_STDERR_BYTES)
    result = read_file(media["loop60.avi"], request(0.0, 2.0, fps=1.0), ffmpeg, ffprobe=ffprobe)
    assert len(result.frames) == 2
