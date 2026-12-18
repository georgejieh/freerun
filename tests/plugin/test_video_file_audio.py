"""Tests for the audio of a video file read: where its stream starts, and failed audio seeks."""

import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import packets, video_file
from freerun.plugin.frames import INTRA_TIMEOUT_ADVICE, TIMEOUT_ADVICE
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.process import ChildProcess, ProcessFailedError, ProcessTimeoutError
from freerun.plugin.read_request import ReadSource
from freerun.plugin.video_file import read_video_file
from media_reads import (
    SEEK_FAILED_LINE,
    FailedJob,
    end_reads_after,
    onset_times,
    read_file,
    record_commands,
    record_processes,
    request,
    seek_of,
    tone,
)

INFO = VideoInfo(
    duration_s=1.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, audio_stream=1
)
# Long enough for a read whose processes finish at once; a read that waits out its deadline fails.
SHORT_READ_S = 3.0
# A deadline the tests of cancellation must end well before.
LONG_READ_S = 10.0
# Both reads of a test run past this deadline.
EXPIRING_READ_S = 0.3
# A process that runs until it is stopped.
SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]
SMALLEST_JPEG = b"\xff\xd8\xff\xd9"


@pytest.mark.media
def test_audio_whose_seek_fails_with_an_error_is_read_from_the_file_start(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_start = video_file.start_audio
    seeks: list[bool] = []

    def failing_first_start(*args: object, should_seek: bool = True) -> object:
        seeks.append(should_seek)
        if len(seeks) == 1:
            return FailedJob(SEEK_FAILED_LINE)
        return real_start(*args, should_seek=should_seek)

    monkeypatch.setattr(video_file, "start_audio", failing_first_start)
    read = request(2.0, 4.0, has_frames=False, has_audio=True)
    result = read_file(media["av_offset.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert seeks == [True, False]
    assert onset_times(result.notes) == pytest.approx([3.3], abs=0.02)


class RetryJob:
    """An audio process decoding from the file start that finishes at once, and says so."""

    def __init__(self, has_finished: threading.Event) -> None:
        self.has_finished = has_finished

    def finish(self, _: float) -> tuple[bytes, str]:
        self.has_finished.set()
        return tone(1.0), ""

    def close(self) -> None:
        """Nothing to stop."""


class FramesAfterRetryJob:
    """A frame process that writes one frame at `t_s` once the audio retry has finished."""

    def __init__(self, retry_has_finished: threading.Event, t_s: float) -> None:
        self.retry_has_finished = retry_has_finished
        self.t_s = t_s

    def finish(self, deadline_s: float) -> tuple[bytes, str]:
        if not self.retry_has_finished.wait(max(0.0, deadline_s - time.monotonic())):
            raise ProcessTimeoutError("the frame process waited for the audio retry")
        line = f"[Parsed_showinfo_3 @ 0x1] n:   0 pts:      0 pts_time:{self.t_s}\n"
        return SMALLEST_JPEG, line

    def wait_for_stderr(self, *_: object) -> None:
        """Nothing: stderr is read only when the process finishes."""

    def close(self) -> None:
        """Nothing to stop."""


@pytest.mark.media
def test_an_audio_seek_failure_is_retried_while_the_frames_decode(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["count.mp4"]
    info = probe(path, ffprobe)
    end_reads_after(monkeypatch, ffmpeg, SHORT_READ_S)
    retry_has_finished = threading.Event()

    def start_audio(*_: object, should_seek: bool = True) -> object:
        return FailedJob(SEEK_FAILED_LINE) if should_seek else RetryJob(retry_has_finished)

    monkeypatch.setattr(video_file, "start_audio", start_audio)
    start_s = 4.0
    frame_job = FramesAfterRetryJob(retry_has_finished, start_s)
    monkeypatch.setattr(video_file, "start_frames", lambda *_: frame_job)
    read = request(start_s, start_s + 1.0, fps=1.0, has_audio=True)
    result = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    assert [frame.t_s for frame in result.frames] == [start_s]
    assert result.wav_b64 is not None


@pytest.mark.media
def test_audio_before_a_late_video_stream_that_the_probe_misses_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    read = request(4.0, 5.0, has_frames=False, has_audio=True)
    result = read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert onset_times(result.notes) == pytest.approx([4.1], abs=0.04)


@pytest.mark.media
def test_a_read_without_audio_starts_no_ffprobe(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["count.mp4"]
    info = probe(path, ffprobe)
    commands = record_commands(monkeypatch)
    read_video_file(path, request(4.0, 5.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info)
    assert [Path(command[0]).stem for command in commands] == ["ffmpeg"]


@pytest.mark.media
def test_the_first_packet_listing_reads_one_packet_alongside_the_keyframe_listing(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["seek_fails.vob"]
    info = probe(path, ffprobe)
    commands = record_commands(monkeypatch)
    start_s = info.start_s + 5.0
    read = request(start_s, start_s + 1.0, fps=10.0, has_audio=True)
    read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    intervals = [
        command[command.index("-read_intervals") + 1]
        for command in commands
        if "-read_intervals" in command
    ]
    assert "%+#1" in intervals
    assert any(interval != "%+#1" for interval in intervals)


@pytest.mark.media
@pytest.mark.parametrize(
    "error",
    [ProcessFailedError("ffprobe failed", ""), ProcessTimeoutError("ffprobe took long")],
    ids=["fails", "times out"],
)
def test_a_first_packet_listing_that_fails_keeps_the_probed_audio_start(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    def failing_listing(*_: object, **__: object) -> float:
        raise error

    monkeypatch.setattr(video_file, "first_packet_s", failing_listing)
    read = request(2.0, 4.0, has_frames=False, has_audio=True)
    result = read_file(media["av_offset.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert onset_times(result.notes) == pytest.approx([3.3], abs=0.02)


@pytest.mark.parametrize(("first_packet_s", "expected_s"), [(0.98, 1.0), (1.5, 1.5)])
def test_a_stream_starts_at_the_later_of_the_probe_and_the_first_packet(
    monkeypatch: pytest.MonkeyPatch, first_packet_s: float, expected_s: float
) -> None:
    monkeypatch.setattr(video_file, "first_packet_s", lambda *_, **__: first_packet_s)
    info = replace(INFO, start_s=1.0, audio_start_s=1.0)
    source = ReadSource(Path("clip.mp4"), info, "ffmpeg", "ffprobe", None, 0.0)
    assert video_file._stream_start_s(source, FailedJob(""), info.audio_start_s) == expected_s


@pytest.mark.media
def test_an_audio_read_that_seeks_starts_one_audio_process(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    read = request(5.0, 6.0, has_frames=False, has_audio=True)
    read_file(media["count.mp4"], read, ffmpeg, ffprobe=ffprobe)
    audio_commands = [command for command in commands if "-af" in command]
    assert len(audio_commands) == 1
    assert seek_of(audio_commands[0]) == pytest.approx(2.0)


@pytest.mark.media
def test_a_superseded_audio_process_is_stopped_before_the_next_starts(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    processes = record_processes(monkeypatch)
    real_start = video_file.start_audio
    were_stopped: list[bool] = []

    def recording_start(*args: object, **options: object) -> object:
        audio_processes = [p for p in processes if "-af" in p.args]
        were_stopped.append(all(p.returncode is not None for p in audio_processes))
        return real_start(*args, **options)

    monkeypatch.setattr(video_file, "start_audio", recording_start)
    read = request(4.0, 5.0, has_frames=False, has_audio=True)
    read_file(media["late_video.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert were_stopped == [True, True]


class UntilStoppedJob:
    """A process that writes nothing until it is closed, then fails; it records a timeout."""

    def __init__(self) -> None:
        self.is_stopped = threading.Event()
        self.has_timed_out = False

    def finish(self, deadline_s: float) -> tuple[bytes, str]:
        if not self.is_stopped.wait(max(0.0, deadline_s - time.monotonic())):
            self.has_timed_out = True
            raise ProcessTimeoutError("the process was never stopped")
        raise ValueError("the process was stopped")

    def wait_for_stderr(self, *_: object) -> None:
        """Nothing: stderr is read only when the process finishes."""

    def close(self) -> None:
        self.is_stopped.set()


@pytest.mark.media
def test_a_failed_audio_read_stops_the_frame_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["count.mp4"]
    info = probe(path, ffprobe)
    end_reads_after(monkeypatch, ffmpeg, SHORT_READ_S)
    failed_audio = FailedJob("audio decoder broke\n")
    monkeypatch.setattr(video_file, "start_audio", lambda *_, **__: failed_audio)
    monkeypatch.setattr(video_file, "start_frames", lambda *_: UntilStoppedJob())
    read = request(4.0, 5.0, fps=1.0, has_audio=True)
    with pytest.raises(ProcessFailedError):
        read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)


@pytest.mark.media
def test_a_failed_frame_read_stops_the_audio_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["count.mp4"]
    info = probe(path, ffprobe)
    end_reads_after(monkeypatch, ffmpeg, SHORT_READ_S)
    audio = UntilStoppedJob()
    monkeypatch.setattr(video_file, "start_audio", lambda *_, **__: audio)
    failed_frames = FailedJob("frame decoder broke\n")
    monkeypatch.setattr(video_file, "start_frames", lambda *_: failed_frames)
    read = request(4.0, 5.0, fps=1.0, has_audio=True)
    with pytest.raises(ProcessFailedError):
        read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    assert not audio.has_timed_out


class AudioFailingAfter:
    """An audio process that exits with `error`, or an error of its own, once `event` is set."""

    def __init__(self, event: threading.Event, error: ValueError | None = None) -> None:
        self.event = event
        self.error = error or ProcessFailedError("clip.ts could not be read: audio broke", "")

    def finish(self, deadline_s: float) -> tuple[bytes, str]:
        if not self.event.wait(max(0.0, deadline_s - time.monotonic())):
            raise ProcessTimeoutError("the audio process waited for its event")
        raise self.error

    def close(self) -> None:
        """Nothing to stop."""


def listing_until_stopped(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Make every packet listing run until it is stopped; the event is set when one starts."""
    listing_has_started = threading.Event()

    def start_listing(*_: object) -> ChildProcess:
        listing = ChildProcess(SLEEPER, limit_bytes=1024, label="clip.ts")
        listing_has_started.set()
        return listing

    monkeypatch.setattr(packets, "start_listing", start_listing)
    monkeypatch.setattr(video_file, "start_frames", lambda *_: UntilStoppedJob())
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (9, 0))
    monkeypatch.setattr(video_file, "READ_TIMEOUT_S", LONG_READ_S)
    return listing_has_started


@pytest.mark.parametrize("container", ["mpegts", "mpeg"])
def test_a_failed_audio_read_stops_the_keyframe_listing(
    monkeypatch: pytest.MonkeyPatch, container: str
) -> None:
    started: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **options: object) -> subprocess.Popen[bytes]:
        started.append(real_popen(command, **options))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    audio = AudioFailingAfter(listing_until_stopped(monkeypatch))
    monkeypatch.setattr(video_file, "start_audio", lambda *_, **__: audio)
    info = replace(INFO, duration_s=60.0, container=container, audio_start_s=0.5, video_start_s=0.5)
    read = request(20.0, 21.0, fps=1.0, has_audio=True)
    started_s = time.monotonic()
    with pytest.raises(ProcessFailedError, match="audio broke"):
        read_video_file(Path("clip.ts"), read, "ffmpeg", ffprobe="ffprobe", info=info)
    assert time.monotonic() - started_s < LONG_READ_S / 2
    assert started
    assert all(process.returncode is not None for process in started)


def test_a_keyframe_listing_stopped_by_an_audio_timeout_keeps_the_timeout_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout = ProcessTimeoutError("the audio process ran out of time")
    audio = AudioFailingAfter(listing_until_stopped(monkeypatch), timeout)
    monkeypatch.setattr(video_file, "start_audio", lambda *_, **__: audio)
    info = replace(INFO, duration_s=60.0, container="mpegts", audio_start_s=0.5, video_start_s=0.5)
    read = request(20.0, 21.0, fps=1.0, has_audio=True)
    with pytest.raises(ProcessTimeoutError, match=f"to read; {TIMEOUT_ADVICE}$"):
        read_video_file(Path("clip.ts"), read, "ffmpeg", ffprobe="ffprobe", info=info)


class StoppedLateJob:
    """A frame process that ends only when it is stopped, then fails."""

    def __init__(self) -> None:
        self.is_stopped = threading.Event()

    def finish(self, _: float) -> tuple[bytes, str]:
        self.is_stopped.wait(LONG_READ_S)
        raise ProcessFailedError("clip.avi could not be read: the process was stopped", "")

    def wait_for_stderr(self, *_: object) -> None:
        """Nothing: stderr is read only when the process finishes."""

    def close(self) -> None:
        self.is_stopped.set()


class EarlyTimeoutJob:
    """An audio process that reports a timeout before the read's deadline."""

    def finish(self, _: float) -> tuple[bytes, str]:
        raise ProcessTimeoutError("the process ran out of time")

    def close(self) -> None:
        pass


def test_a_frame_read_stopped_by_an_audio_timeout_keeps_its_timeout_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(video_file, "start_frames", lambda *_: StoppedLateJob())
    monkeypatch.setattr(video_file, "start_audio", lambda *_, **__: EarlyTimeoutJob())
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (9, 0))
    info = replace(INFO, codec="mjpeg", container="avi", audio_start_s=0.5, video_start_s=0.5)
    read = request(0.2, 0.8, fps=1.0, has_audio=True)
    with pytest.raises(ProcessTimeoutError, match=f"to read; {INTRA_TIMEOUT_ADVICE}$"):
        read_video_file(
            Path("clip.avi"),
            read,
            "ffmpeg",
            ffprobe="ffprobe",
            info=info,
            deadline_s=time.monotonic() + LONG_READ_S,
        )


def test_a_frame_read_stopped_after_its_deadline_keeps_its_timeout_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(video_file, "start_frames", lambda *_: StoppedLateJob())
    monkeypatch.setattr(video_file, "start_audio", lambda *_, **__: UntilStoppedJob())
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: (9, 0))
    info = replace(INFO, codec="mjpeg", container="avi", audio_start_s=0.5, video_start_s=0.5)
    read = request(0.2, 0.8, fps=1.0, has_audio=True)
    deadline_s = time.monotonic() + EXPIRING_READ_S
    with pytest.raises(ProcessTimeoutError, match=f"to read; {INTRA_TIMEOUT_ADVICE}$"):
        read_video_file(
            Path("clip.avi"), read, "ffmpeg", ffprobe="ffprobe", info=info, deadline_s=deadline_s
        )
