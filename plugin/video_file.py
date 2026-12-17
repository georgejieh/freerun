"""Reads frames and audio from a video file with ffmpeg, and finds sound onsets in audio."""

import base64
import io
import math
import os
import re
import subprocess
import sys
import threading
import time
import wave
from array import array
from bisect import bisect_left, insort
from collections import deque
from pathlib import Path

from .probe import VideoInfo
from .read_request import ReadRequest
from .results import Frame, ReadResult

PROCESS_TIMEOUT_S = 30.0
SAMPLE_RATE_HZ = 16_000
BYTES_PER_SAMPLE = 2
FRAME_CEILING_BYTES = 2 * 1024 * 1024
AUDIO_SEEK_MIN_S = 0.05
AUDIO_MARGIN_BYTES = SAMPLE_RATE_HZ * BYTES_PER_SAMPLE
STDERR_CEILING_BYTES = 8 * 1024 * 1024
PIPE_CHUNK_BYTES = 64 * 1024
# `select` compares times that carry rounding error, so a frame 1 ms early still counts.
SELECT_TOLERANCE_S = 0.001
# Codecs whose every frame decodes alone, so packets between picked frames can be dropped unread.
INTRA_CODECS = frozenset(
    {"mjpeg", "png", "prores", "dnxhd", "rawvideo", "huffyuv", "ffvhuff", "utvideo", "magicyuv"}
)
JPEG_BOUNDARY = b"\xff\xd9\xff\xd8"
JPEG_START = b"\xff\xd8"
SHOWINFO_PATTERN = re.compile(r"\] n:\s*\d+ pts:\s*-?\d+ pts_time:(-?[\d.]+)")

ONSET_WINDOW_S = 0.01
ONSET_FLOOR_SPAN_S = 0.5
ONSET_FACTOR = 3.0
ONSET_MIN_LEVEL = 500.0
ONSET_REFRACTORY_S = 0.1


class _Process:
    """An ffmpeg child process: stdout is read up to a byte limit and stderr is kept."""

    def __init__(self, command: list[str], limit_bytes: int, label: str) -> None:
        self._limit_bytes = limit_bytes
        self._label = label
        self._stdout = bytearray()
        self._stderr = bytearray()
        self.is_over_limit = False
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_environment(),
        )
        self._deadline_s = time.monotonic() + PROCESS_TIMEOUT_S
        self._threads = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _read_stdout(self) -> None:
        """Collect stdout; kill the process when it passes the byte limit."""
        pipe = self._process.stdout
        while chunk := pipe.read1(PIPE_CHUNK_BYTES):
            self._stdout += chunk
            if len(self._stdout) > self._limit_bytes:
                self.is_over_limit = True
                self._process.kill()
                return

    def _read_stderr(self) -> None:
        """Collect stderr up to its ceiling and discard the rest."""
        pipe = self._process.stderr
        while chunk := pipe.read1(PIPE_CHUNK_BYTES):
            if len(self._stderr) < STDERR_CEILING_BYTES:
                self._stderr += chunk

    def kill(self) -> None:
        """Stop the process if it still runs."""
        if self._process.poll() is None:
            self._process.kill()

    def finish(self) -> tuple[bytes, str]:
        """Wait for the process and return its stdout and stderr; raises on failure."""
        for thread in self._threads:
            thread.join(max(0.0, self._deadline_s - time.monotonic()))
        if any(thread.is_alive() for thread in self._threads):
            self.kill()
            raise ValueError(f"ffmpeg took longer than {PROCESS_TIMEOUT_S:g} s on {self._label}")
        self._process.wait()
        self._process.stdout.close()
        self._process.stderr.close()
        text = bytes(self._stderr).decode("utf-8", errors="replace")
        if self.is_over_limit:
            raise ValueError(f"ffmpeg output for {self._label} passed {self._limit_bytes} bytes")
        if self._process.returncode != 0:
            lines = [line for line in text.splitlines() if line.strip()]
            reason = lines[-1] if lines else f"exit code {self._process.returncode}"
            raise ValueError(f"{self._label} could not be read: {reason}")
        return bytes(self._stdout), text


def _environment() -> dict[str, str]:
    """The environment ffmpeg runs with: the search path, and the system root on Windows."""
    environment = {"PATH": os.environ.get("PATH", "")}
    if "SYSTEMROOT" in os.environ:
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return environment


def read_video_file(
    path: Path, request: ReadRequest, ffmpeg: str, *, info: VideoInfo
) -> ReadResult:
    """Frames and audio of `path` over the request's range, labelled with times in the file.

    `info` is the file's probe result. The range is clamped to the file's own timeline, which
    starts at `VideoInfo.start_s`.
    """
    start_s = max(request.start_s, info.start_s)
    end_s = min(request.end_s, info.start_s + info.duration_s)
    if end_s <= start_s:
        raise ValueError(f"{path} has no media between {request.start_s} and {request.end_s} s")
    has_audio = request.has_audio and info.has_audio
    notes: list[str] = []
    if request.has_audio and not info.has_audio:
        notes.append("no audio in this file")

    frame_job = audio_job = None
    try:
        if request.has_frames:
            frame_job = _start_frames(path, request, ffmpeg, info, (start_s, end_s))
        if has_audio:
            audio_job = _start_audio(path, ffmpeg, info, (start_s, end_s))
        frames = _collect_frames(frame_job) if frame_job else ()
        pcm = audio_job.finish()[0] if audio_job else b""
    finally:
        for job in (frame_job, audio_job):
            if job:
                job.kill()

    wav_b64 = None
    if audio_job:
        wav_b64 = base64.b64encode(_wav_bytes(pcm)).decode("ascii")
        onsets = audio_onsets(pcm, SAMPLE_RATE_HZ)
        if onsets:
            times = ", ".join(f"{start_s + onset:.2f}" for onset in onsets)
            notes.append(f"audio onsets: {times} s")
    return ReadResult(
        start_s=start_s, end_s=end_s, frames=frames, wav_b64=wav_b64, notes=tuple(notes)
    )


def _start_frames(
    path: Path, request: ReadRequest, ffmpeg: str, info: VideoInfo, span_s: tuple[float, float]
) -> _Process:
    """Start the ffmpeg process that writes the JPEG frames of a range to stdout.

    `-copyts` keeps the file's own timestamps. `-ss` and `-to` count from the file's start time.
    """
    start_s, end_s = span_s
    packet_filter = (
        ["-bsf:v", _packet_filter(request, start_s)] if info.codec in INTRA_CODECS else []
    )
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-copyts",
        *packet_filter,
        "-ss",
        f"{start_s - info.start_s:.6f}",
        "-to",
        f"{end_s - info.start_s:.6f}",
        "-i",
        str(path),
        "-an",
        "-vf",
        _frame_filter(request, start_s),
        "-fps_mode",
        "passthrough",
        "-f",
        "image2pipe",
        "-c:v",
        "mjpeg",
        "-q:v",
        "4",
        "-",
    ]
    frame_count = math.ceil((end_s - start_s) * request.fps) + 2
    return _Process(command, frame_count * FRAME_CEILING_BYTES, str(path))


def _frame_filter(request: ReadRequest, start_s: float) -> str:
    """The ffmpeg filter chain: pick frames at `fps`, crop, fit to `size` and report times.

    The range from `start_s` is cut into steps of `1 / fps`, and the first frame in each step is
    picked. A step with no frame gives no frame.
    """
    step = f"floor((t-({start_s:.6f}))*{request.fps:g}+{SELECT_TOLERANCE_S * request.fps:.6f})"
    previous = step.replace("(t-", "(prev_selected_t-")
    chain = [f"select='isnan(prev_selected_t)+gt({step},{previous})'"]
    if request.crop:
        x, y, w, h = request.crop
        chain.append(f"crop=iw*{w}:ih*{h}:iw*{x}:ih*{y}")
    size = request.size
    chain.append(
        f"scale=w={size}:h={size}:force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    chain.append("showinfo")
    return ",".join(chain)


def _packet_filter(request: ReadRequest, start_s: float) -> str:
    """An input bitstream filter that drops packets `select` would not pick, before decoding.

    A packet is kept when a step boundary falls less than one packet duration before it, or when
    its duration is unknown. Only valid for codecs in `INTRA_CODECS`.
    """
    interval_s = 1 / request.fps
    offset = f"pts*tb-({start_s:.6f})+{SELECT_TOLERANCE_S}"
    drop = f"gt(d\\,0)*gte(mod({offset}\\,{interval_s:.9f})\\,d*tb+{SELECT_TOLERANCE_S})"
    return f"noise=drop={drop}"


def _start_audio(path: Path, ffmpeg: str, info: VideoInfo, span_s: tuple[float, float]) -> _Process:
    """Start the ffmpeg process that writes a range as 16 kHz mono PCM to stdout.

    A seek under 50 ms into the file is applied after decoding: an input seek that close to the
    start drops the leading samples of an AAC stream and shifts the rest earlier.
    """
    start_s, end_s = span_s
    offset = f"{start_s - info.start_s:.6f}"
    is_near_start = start_s - info.start_s < AUDIO_SEEK_MIN_S
    input_seek = [] if is_near_start else ["-ss", offset]
    output_seek = ["-ss", offset] if is_near_start and start_s > info.start_s else []
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        *input_seek,
        "-i",
        str(path),
        *output_seek,
        "-t",
        f"{end_s - start_s:.6f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE_HZ),
        "-f",
        "s16le",
        "-",
    ]
    limit_bytes = math.ceil((end_s - start_s) * SAMPLE_RATE_HZ * BYTES_PER_SAMPLE)
    return _Process(command, limit_bytes + AUDIO_MARGIN_BYTES, str(path))


def _collect_frames(job: _Process) -> tuple[Frame, ...]:
    """The frames the process wrote, each paired with its time from the `showinfo` lines."""
    data, stderr = job.finish()
    times_s = [float(match) for match in SHOWINFO_PATTERN.findall(stderr)]
    images = split_jpegs(data)
    if len(images) != len(times_s):
        raise ValueError(f"ffmpeg wrote {len(images)} frames and {len(times_s)} timestamps")
    return tuple(
        Frame(t_s=t_s, jpeg_b64=base64.b64encode(image).decode("ascii"))
        for t_s, image in zip(times_s, images, strict=True)
    )


def split_jpegs(data: bytes) -> list[bytes]:
    """The JPEG images in `data`, a concatenation of complete files.

    Entropy-coded data escapes every 0xFF byte, so an end marker followed by a start marker only
    occurs between two images.
    """
    images: list[bytes] = []
    start = 0
    while start < len(data):
        boundary = data.find(JPEG_BOUNDARY, start)
        end = len(data) if boundary < 0 else boundary + 2
        image = data[start:end]
        if not image.startswith(JPEG_START):
            raise ValueError("ffmpeg output is not a sequence of JPEG images")
        images.append(image)
        start = end
    return images


def _wav_bytes(pcm: bytes) -> bytes:
    """A WAV file holding 16 kHz mono 16-bit little-endian `pcm`."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(BYTES_PER_SAMPLE)
        wav.setframerate(SAMPLE_RATE_HZ)
        wav.writeframes(pcm)
    return buffer.getvalue()


def audio_onsets(pcm: bytes, rate: int) -> tuple[float, ...]:
    """Times in seconds from the start of `pcm` where a sound begins.

    `pcm` is 16-bit little-endian mono at `rate` Hz. A window of 10 ms is an onset when its level
    passes both a minimum and a multiple of the median level of the previous 500 ms, the previous
    window was not already above that bar, and 100 ms have passed since the last onset. A sound
    present from the first window is not an onset.
    """
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // BYTES_PER_SAMPLE * BYTES_PER_SAMPLE])
    if sys.byteorder == "big":
        samples.byteswap()
    window = max(1, round(rate * ONSET_WINDOW_S))
    floor_windows = round(ONSET_FLOOR_SPAN_S / ONSET_WINDOW_S)
    refractory_windows = round(ONSET_REFRACTORY_S / ONSET_WINDOW_S)

    recent: deque[float] = deque()
    ordered: list[float] = []
    onsets: list[float] = []
    is_loud = False
    last_index = -refractory_windows
    for index, level in enumerate(_window_levels(samples, window)):
        if ordered:
            bar = max(ordered[len(ordered) // 2] * ONSET_FACTOR, ONSET_MIN_LEVEL)
            is_rising = level > bar
            if is_rising and not is_loud and index - last_index >= refractory_windows:
                onsets.append(index * window / rate)
                last_index = index
        else:
            is_rising = level > ONSET_MIN_LEVEL
        is_loud = is_rising
        recent.append(level)
        insort(ordered, level)
        if len(recent) > floor_windows:
            del ordered[bisect_left(ordered, recent.popleft())]
    return tuple(onsets)


def _window_levels(samples: array[int], window: int) -> list[float]:
    """Root-mean-square level of each full window of `window` samples."""
    view = memoryview(samples)
    return [
        math.sqrt(math.sumprod(chunk, chunk) / window)
        for chunk in (view[i : i + window] for i in range(0, len(view) - window + 1, window))
    ]
