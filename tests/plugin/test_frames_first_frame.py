"""Tests for frame processes judged from their first frame, and for counting a seek's packets."""

import subprocess
import sys
import time
from pathlib import Path

import pytest
from freerun.plugin import process, video_file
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
# How long a stand-in process waits between two parts of its output.
PAUSE_S = 0.5


def frame_line(t_s: float) -> str:
    """A `showinfo` line for a frame at `t_s`, in the time base of `TIME_BASE_LINE`."""
    return f"[Parsed_showinfo_3 @ 0x1] n:   0 pts: {round(t_s * 1000)} pts_time:{t_s:g} \n"


def writer(*parts: str, stdout: bytes = b"", sleep_s: float = CHILD_SLEEP_S) -> ChildProcess:
    """A process that writes `parts` to stderr, `PAUSE_S` apart, and `stdout`, then sleeps."""
    script = (
        "import sys, time\n"
        f"sys.stdout.buffer.write({stdout!r}); sys.stdout.flush()\n"
        f"for part in {list(parts)!r}:\n"
        f"    sys.stderr.write(part); sys.stderr.flush(); time.sleep({PAUSE_S})\n"
        f"time.sleep({sleep_s})\n"
    )
    return ChildProcess([sys.executable, "-c", script], limit_bytes=1000, label="test")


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
    job = writer(TIME_BASE_LINE + frame_line(0.9), stdout=b"\xff\xd8\x00\xff\xd9", sleep_s=0)
    decode = collect_frames(job, PATH, deadline_s=time.monotonic() + 30.0, range_start_s=1.0)
    assert [frame.t_s for frame in decode.frames] == [0.9]


def test_a_decode_is_read_to_its_end_when_no_range_start_is_given() -> None:
    job = writer(TIME_BASE_LINE + frame_line(1.5), stdout=b"\xff\xd8\x00\xff\xd9", sleep_s=0)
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


def test_a_frame_line_split_across_two_writes_is_read_whole() -> None:
    # Without a time base line, the frame's time comes from its `pts_time`.
    line = frame_line(1.5)
    cut = line.index("pts_time:1") + len("pts_time:1")
    job = writer(line[:cut], line[cut:])
    decode = collect_frames(job, PATH, deadline_s=time.monotonic() + 30.0, range_start_s=1.0)
    assert decode.first_s == 1.5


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


@pytest.mark.parametrize(("count", "has_packets"), [(3, True), (0, False)])
def test_a_failed_packet_count_still_gives_its_count(*, count: int, has_packets: bool) -> None:
    stderr = f"[in#0/mov @ 0x1] Input stream #0:0 (video): {count} packets read (0 bytes);\n"
    job = FailedJob(stderr)
    assert has_read_packets(job, deadline_s=time.monotonic() + 30.0) == has_packets
