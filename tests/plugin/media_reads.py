"""Requests, reads, stand-in processes and checks that the tests of video file reads share."""

import array
import base64
import io
import math
import re
import subprocess
import time
import wave
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import process, video_file
from freerun.plugin.probe import ffmpeg_version, probe
from freerun.plugin.process import ProcessFailedError
from freerun.plugin.read_request import ReadRequest
from freerun.plugin.results import ReadResult
from freerun.plugin.video_file import read_video_file

RATE_HZ = 16_000
H264 = ("-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p")
SEEK_FAILED_LINE = "[in#0/mpeg @ 0000012b2e5e7d80] could not seek to position 5.528\n"
# One frame at 30 fps: the most a time may be off.
FRAME_30_S = 0.034
VERSION_LOOKUP_S = 10.0

BASE_REQUEST = ReadRequest(
    source="file",
    start_s=0.0,
    end_s=2.0,
    fps=2.0,
    size=320,
    crop=None,
    has_frames=True,
    has_audio=False,
)


def encoded(ffmpeg: str, out: Path, source: str, codec: Sequence[str]) -> Path:
    """`out` written from the lavfi `source` with the encoder options `codec`."""
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", source, *codec, str(out)], check=True
    )
    return out


def read_file(path: Path, request: ReadRequest, ffmpeg: str, *, ffprobe: str) -> ReadResult:
    """Probe `path`, then read it."""
    return read_video_file(path, request, ffmpeg, ffprobe=ffprobe, info=probe(path, ffprobe))


def request(start_s: float = 0.0, end_s: float = 2.0, **changes: object) -> ReadRequest:
    """`BASE_REQUEST` over another range, with other fields changed."""
    return replace(BASE_REQUEST, start_s=start_s, end_s=end_s, **changes)


def onset_times(notes: tuple[str, ...]) -> list[float]:
    """The times in the `audio onsets` note."""
    note = next(n for n in notes if n.startswith("audio onsets: "))
    return [float(t) for t in re.findall(r"\d+\.\d+", note)]


def tone(duration_s: float, amplitude: float = 0.5, hertz: float = 1000.0) -> bytes:
    """16 kHz mono 16-bit PCM of a sine tone."""
    count = round(duration_s * RATE_HZ)
    samples = array.array(
        "h",
        (
            round(amplitude * 32767 * math.sin(2 * math.pi * hertz * i / RATE_HZ))
            for i in range(count)
        ),
    )
    return samples.tobytes()


def wav_frame_count(wav_b64: str) -> int:
    """The number of samples in a base64 WAV."""
    with wave.open(io.BytesIO(base64.b64decode(wav_b64))) as wav:
        return wav.getnframes()


def record_commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Commands of every child process started from now on."""
    commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        commands.append(command)
        return real_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    return commands


def record_processes(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """Every ffmpeg and ffprobe process started from now on."""
    processes: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        process = real_popen(command, **kwargs)
        if Path(command[0]).stem.lower() in {"ffmpeg", "ffprobe"}:
            processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    return processes


def is_frame_command(command: list[str]) -> bool:
    """Whether `command` is an ffmpeg frame read, which has a video filter."""
    return "-vf" in command


def decode_stats(command: list[str]) -> str:
    """The stderr of an ffmpeg `command` run again on one thread with its decode statistics."""
    counted = [command[0], "-v", "verbose", "-threads", "1", *command[1:]]
    return subprocess.run(
        counted, capture_output=True, check=True, env=process.environment()
    ).stderr.decode("utf-8", errors="replace")


def seek_of(command: list[str]) -> float:
    """The input seek of an ffmpeg command, in seconds from the file's start."""
    return float(command[command.index("-ss") + 1])


class FailedJob:
    """An ffmpeg process that exited with an error after writing `stderr`."""

    def __init__(self, stderr: str) -> None:
        self.stderr = stderr

    def finish(self, _: float) -> tuple[bytes, str]:
        raise ProcessFailedError("clip.mp4 could not be read", self.stderr)

    def wait_for_stderr(self, *_: object) -> None:
        """Nothing: stderr is read only when the process finishes."""

    def close(self) -> None:
        """Nothing to stop."""


def failing_then(first: Exception, then: Exception) -> object:
    """A stand-in for a collect function that raises `first`, then `then` on every later call."""
    errors = [first]

    def collect(*_: object, **__: object) -> object:
        raise errors.pop() if errors else then

    return collect


def frame_commands(commands: list[list[str]]) -> list[list[str]]:
    """The ffmpeg frame reads among `commands`."""
    return [command for command in commands if is_frame_command(command)]


def end_reads_after(monkeypatch: pytest.MonkeyPatch, ffmpeg: str, timeout_s: float) -> None:
    """Make every read end `timeout_s` after it starts, with ffmpeg's version looked up first."""
    ffmpeg_version(ffmpeg, deadline_s=time.monotonic() + VERSION_LOOKUP_S)
    monkeypatch.setattr(video_file, "READ_TIMEOUT_S", timeout_s)
