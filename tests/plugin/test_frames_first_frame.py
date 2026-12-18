"""Tests for frame processes judged from their first frame, and for counting a seek's packets."""

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

import pytest
from freerun.plugin import frames, process, video_file
from freerun.plugin.frame_log import SHOWINFO_PATTERN
from freerun.plugin.frames import (
    FrameDecode,
    FramePlan,
    collect_frames,
    has_read_packets,
    start_packet_count,
)
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.process import ChildProcess, ProcessTimeoutError
from freerun.plugin.seek_failure import SeekFailedError
from freerun.plugin.video_file import read_video_file
from media_reads import FailedJob, request

PATH = Path("clip.mp4")
TIME_BASE_LINE = "[Parsed_showinfo_3 @ 0x1] config in time_base: 1/1000, frame_rate: 30/1\n"
SEEK_FAILED_LINE = "[in#0/mov @ 000001f7ccc02a40] could not seek to position 5.528\n"
# How long the stand-in processes run after their first frame unless they are stopped.
CHILD_SLEEP_S = 60
# A collect that waits for such a process to end takes far longer than this.
PROMPT_S = 10.0
JPEG = b"\xff\xd8\x00\xff\xd9"


def frame_line(t_s: float) -> str:
    """A `showinfo` line for a frame at `t_s`, in the time base of `TIME_BASE_LINE`."""
    return f"[Parsed_showinfo_3 @ 0x1] n:   0 pts: {round(t_s * 1000)} pts_time:{t_s:g} \n"


def writer(stderr: str = "", stdout: bytes = b"", sleep_s: float = CHILD_SLEEP_S) -> ChildProcess:
    """A process that writes `stdout` and `stderr`, then sleeps for `sleep_s`."""
    script = (
        "import sys, time\n"
        f"sys.stdout.buffer.write({stdout!r}); sys.stdout.flush()\n"
        f"sys.stderr.write({stderr!r}); sys.stderr.flush()\n"
        f"time.sleep({sleep_s})\n"
    )
    return ChildProcess([sys.executable, "-c", script], limit_bytes=1000, label="test")


@pytest.fixture
def stderr_pipe(monkeypatch: pytest.MonkeyPatch) -> Iterator[BinaryIO]:
    """The write end of a pipe that the next process started has as its stderr."""
    read_fd, write_fd = os.pipe()
    real_start = process._start

    def piped_start(command: list[str]) -> tuple[subprocess.Popen[bytes], object]:
        child, job = real_start(command)
        child.stderr.close()
        child.stderr = os.fdopen(read_fd, "rb")
        return child, job

    monkeypatch.setattr(process, "_start", piped_start)
    with os.fdopen(write_fd, "wb", buffering=0) as pipe:
        yield pipe


class WatchedPattern:
    """`SHOWINFO_PATTERN`, which sets `has_searched_head` once it searches text that is `head`."""

    def __init__(self, head: str) -> None:
        self.head = head
        self.has_searched_head = threading.Event()

    def search(self, text: str) -> re.Match[str] | None:
        if text == self.head:
            self.has_searched_head.set()
        return SHOWINFO_PATTERN.search(text)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """Each process `process` starts from now on."""
    processes: list[subprocess.Popen[bytes]] = []
    real_start = process._start

    def recording_start(command: list[str]) -> tuple[subprocess.Popen[bytes], object]:
        child = real_start(command)
        processes.append(child[0])
        return child

    monkeypatch.setattr(process, "_start", recording_start)
    return processes


def test_a_decode_whose_first_frame_is_late_is_stopped_at_that_frame(
    started: list[subprocess.Popen[bytes]],
) -> None:
    job = writer(TIME_BASE_LINE + frame_line(1.5))
    started_s = time.monotonic()
    decode = collect_frames(job, PATH, deadline_s=started_s + 30.0, range_start_s=1.0)
    assert time.monotonic() - started_s < PROMPT_S
    assert started[0].poll() is not None
    assert decode.frames == ()
    assert decode.first_s == 1.5
    assert decode.time_base_s == 1 / 1000
    assert decode.has_packets


def test_a_decode_whose_first_frame_is_in_time_is_read_to_its_end() -> None:
    job = writer(TIME_BASE_LINE + frame_line(0.9), stdout=JPEG, sleep_s=0)
    decode = collect_frames(job, PATH, deadline_s=time.monotonic() + 30.0, range_start_s=1.0)
    assert [frame.t_s for frame in decode.frames] == [0.9]


def test_a_decode_is_read_to_its_end_when_no_range_start_is_given() -> None:
    job = writer(TIME_BASE_LINE + frame_line(1.5), stdout=JPEG, sleep_s=0)
    decode = collect_frames(job, PATH, deadline_s=time.monotonic() + 30.0)
    assert [frame.t_s for frame in decode.frames] == [1.5]


def test_a_decode_that_writes_no_frame_by_its_deadline_is_stopped(
    started: list[subprocess.Popen[bytes]],
) -> None:
    started_s = time.monotonic()
    with pytest.raises(ProcessTimeoutError):
        collect_frames(writer(TIME_BASE_LINE), PATH, deadline_s=started_s + 1.0, range_start_s=1.0)
    assert time.monotonic() - started_s < PROMPT_S
    assert started[0].poll() is not None


def test_a_frame_line_split_across_two_writes_is_read_whole(
    stderr_pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a time base line, the frame's time comes from its `pts_time`.
    line = frame_line(1.5)
    head = line[: line.index("pts_time:1") + len("pts_time:1")]
    pattern = WatchedPattern(head)
    monkeypatch.setattr(frames, "SHOWINFO_PATTERN", pattern)

    def write_after_the_head_is_searched() -> None:
        stderr_pipe.write(head.encode())
        if pattern.has_searched_head.wait(PROMPT_S):
            stderr_pipe.write(line[len(head) :].encode())
        stderr_pipe.close()

    thread = threading.Thread(target=write_after_the_head_is_searched)
    thread.start()
    try:
        decode = collect_frames(
            writer(), PATH, deadline_s=time.monotonic() + PROMPT_S, range_start_s=1.0
        )
    finally:
        thread.join()
    assert pattern.has_searched_head.is_set(), "the start of the line was never searched alone"
    assert decode.first_s == 1.5


def test_a_decode_whose_first_of_two_frames_is_in_time_is_read_to_its_end(
    stderr_pipe: BinaryIO,
) -> None:
    # Both frame lines are in the pipe before the process starts, so they are read together.
    stderr_pipe.write((TIME_BASE_LINE + frame_line(0.9) + frame_line(1.5)).encode())
    stderr_pipe.close()
    job = writer(stdout=JPEG * 2, sleep_s=0)
    decode = collect_frames(job, PATH, deadline_s=time.monotonic() + 30.0, range_start_s=1.0)
    assert [frame.t_s for frame in decode.frames] == [0.9, 1.5]


def test_a_failed_seek_before_the_first_frame_stops_the_process(
    started: list[subprocess.Popen[bytes]],
) -> None:
    job = writer(SEEK_FAILED_LINE + TIME_BASE_LINE + frame_line(1.5))
    started_s = time.monotonic()
    with pytest.raises(SeekFailedError):
        collect_frames(job, PATH, deadline_s=started_s + 30.0, range_start_s=1.0)
    assert time.monotonic() - started_s < PROMPT_S
    assert started[0].poll() is not None


@pytest.fixture
def truncated_mjpeg_mov(ffmpeg: str, tmp_path: Path) -> Path:
    """The first quarter of 8 s of 160x90 MJPEG at 5 fps in MOV, whose index lists every frame."""
    whole = tmp_path / "whole.mov"
    source = "testsrc2=size=160x90:rate=5:duration=8"
    codec = ("-c:v", "mjpeg", "-q:v", "8", "-movflags", "faststart")
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", source, *codec, str(whole)], check=True
    )
    cut = tmp_path / "cut.mov"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 4])
    return cut


@pytest.mark.media
@pytest.mark.parametrize(("seek_s", "has_packets"), [(1.0, True), (6.0, False)])
def test_a_packet_count_says_whether_a_seek_reads_a_packet(
    truncated_mjpeg_mov: Path, ffmpeg: str, ffprobe: str, *, seek_s: float, has_packets: bool
) -> None:
    info = probe(truncated_mjpeg_mov, ffprobe)
    plan = FramePlan(seek_s=seek_s, can_drop_packets=True, timeout_advice="")
    job = start_packet_count(truncated_mjpeg_mov, ffmpeg, info, plan)
    assert has_read_packets(job, deadline_s=time.monotonic() + 30.0) == has_packets


class ClosedJob:
    """A frame process whose output the test supplies through `collect_frames`."""

    def close(self) -> None:
        pass


def test_a_read_counts_no_packets_after_a_decode_that_read_some(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decodes = iter([FrameDecode((), 1 / 1000, first_s=15.0), *[FrameDecode(())] * 7])
    counts: list[float] = []
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (9, 0))
    monkeypatch.setattr(video_file, "start_frames", lambda *_: ClosedJob())
    monkeypatch.setattr(video_file, "collect_frames", lambda *_, **__: next(decodes))
    monkeypatch.setattr(
        video_file, "start_packet_count", lambda *args: counts.append(args[3].seek_s)
    )
    info = VideoInfo(
        duration_s=60.0, width=160, height=90, fps=5.0, start_s=0.0, rotation=0, codec="mjpeg"
    )
    read = request(10.0, 11.0, fps=5.0)
    result = read_video_file(PATH, read, "ffmpeg", ffprobe="ffprobe", info=info)
    assert result.frames == ()
    assert counts == []


def test_an_empty_decode_from_the_file_start_counts_no_packets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts: list[float] = []
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (9, 0))
    monkeypatch.setattr(video_file, "start_frames", lambda *_: ClosedJob())
    monkeypatch.setattr(video_file, "collect_frames", lambda *_, **__: FrameDecode(()))
    monkeypatch.setattr(
        video_file, "start_packet_count", lambda *args: counts.append(args[3].seek_s)
    )
    info = VideoInfo(
        duration_s=60.0, width=160, height=90, fps=5.0, start_s=0.0, rotation=0, codec="mjpeg"
    )
    read = request(0.0, 1.0, fps=5.0)
    result = read_video_file(PATH, read, "ffmpeg", ffprobe="ffprobe", info=info)
    assert result.frames == ()
    assert counts == []


def test_a_packet_count_reads_the_video_stream_of_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(frames, "ChildProcess", lambda command, **_: commands.append(command))
    info = VideoInfo(
        duration_s=60.0, width=160, height=90, fps=5.0, start_s=0.0, rotation=0, video_stream=2
    )
    plan = FramePlan(seek_s=5.0, can_drop_packets=True, timeout_advice="")
    start_packet_count(PATH, "ffmpeg", info, plan)
    command = commands[0]
    assert command[command.index("-map") + 1] == "0:2"


@pytest.mark.parametrize(("count", "has_packets"), [(3, True), (0, False)])
def test_a_failed_packet_count_still_gives_its_count(*, count: int, has_packets: bool) -> None:
    stderr = f"[in#0/mov @ 0x1] Input stream #0:0 (video): {count} packets read (0 bytes);\n"
    job = FailedJob(stderr)
    assert has_read_packets(job, deadline_s=time.monotonic() + 30.0) == has_packets
