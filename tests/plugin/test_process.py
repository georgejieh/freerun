"""Tests for child processes started through a launcher."""

import sys
import time
from pathlib import Path

import pytest

from freerun.plugin import process

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="launchers are a Windows case")


def launcher(tmp_path: Path, ffmpeg: str) -> str:
    """A batch file that starts ffmpeg as its child, as package-manager shims do."""
    path = tmp_path / "ffmpeg_launcher.cmd"
    path.write_text(f'@"{ffmpeg}" %*\r\n', encoding="ascii")
    return str(path)


def test_output_limit_stops_a_program_behind_a_launcher(tmp_path: Path, ffmpeg: str) -> None:
    command = [
        launcher(tmp_path, ffmpeg),
        "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=20:size=320x240:rate=30",
        "-f", "rawvideo", "-",
    ]  # fmt: skip
    started = time.monotonic()
    with pytest.raises(ValueError, match="passed 1000 bytes"):
        process.run(command, limit_bytes=1000, timeout_s=20.0, label="test source")
    assert time.monotonic() - started < 10.0


def test_timeout_stops_a_program_behind_a_launcher(tmp_path: Path, ffmpeg: str) -> None:
    command = [
        launcher(tmp_path, ffmpeg),
        "-v", "error", "-re",
        "-f", "lavfi", "-i", "testsrc=duration=20:size=64x64:rate=30",
        "-f", "null", "-",
    ]  # fmt: skip
    started = time.monotonic()
    with pytest.raises(process.ProcessTimeoutError):
        process.run(command, limit_bytes=1_000_000, timeout_s=1.0, label="test source")
    assert time.monotonic() - started < 10.0
