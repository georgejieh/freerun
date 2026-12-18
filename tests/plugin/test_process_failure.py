"""Tests for the reason a failed child process gives, which skips ffmpeg's exit log."""

import sys
import time

import pytest
from freerun.plugin import process

DEADLINE_AFTER_S = 30.0


def failing(stderr: str) -> list[str]:
    """A command that writes `stderr` and exits with code 1."""
    return [sys.executable, "-c", f"import sys; sys.stderr.write({stderr!r}); sys.exit(1)"]


@pytest.mark.parametrize(
    "exit_log",
    [
        "",
        "[AVIOContext @ 000001a7461e4f40] Statistics: 32768 bytes read, 0 seeks\n",
        "[in#0/mov @ 0x1] Input file #0 (clip.mp4):\n"
        "[in#0/mov @ 0x1]   Input stream #0:0 (video): 9 packets read (99 bytes); \n"
        "[in#0/mov @ 0x1]   Total: 9 packets (99 bytes) demuxed\n",
    ],
    ids=["exit code", "I/O statistics", "input statistics"],
)
def test_a_failure_gives_the_error_that_precedes_ffmpegs_exit_log(exit_log: str) -> None:
    error = "Error opening input files: Invalid data found when processing input"
    stderr = f"{error}\n{exit_log}\nExiting with exit code -1094995529\n"
    deadline_s = time.monotonic() + DEADLINE_AFTER_S
    with pytest.raises(process.ProcessFailedError, match=f"could not be read: {error}$"):
        process.run(failing(stderr), limit_bytes=1000, deadline_s=deadline_s, label="test")


@pytest.mark.parametrize(
    "error",
    [
        "Output file #0 does not contain any stream",
        "Input stream #0:1 frame changed from rate:44100 fmt:s16 to rate:48000 fmt:fltp",
    ],
    ids=["names a file", "names a stream"],
)
def test_an_error_that_resembles_ffmpegs_statistics_is_kept_as_the_reason(error: str) -> None:
    command = failing(f"{error}\n\nExiting with exit code 1\n")
    deadline_s = time.monotonic() + DEADLINE_AFTER_S
    with pytest.raises(process.ProcessFailedError, match=f"could not be read: {error}$"):
        process.run(command, limit_bytes=1000, deadline_s=deadline_s, label="test")


def test_a_failure_that_wrote_only_its_exit_log_reports_the_exit_code() -> None:
    exit_log = (
        "[AVIOContext @ 000001a7461e4f40] Statistics: 32768 bytes read, 0 seeks\n"
        "\nExiting with exit code -22\n"
    )
    deadline_s = time.monotonic() + DEADLINE_AFTER_S
    with pytest.raises(process.ProcessFailedError, match=r"could not be read: exit code 1$"):
        process.run(failing(exit_log), limit_bytes=1000, deadline_s=deadline_s, label="test")
