"""Tests for child processes, the processes they start, and their cleanup."""

import ctypes
import logging
import os
import signal
import sys
import time
from pathlib import Path

import pytest
from freerun.plugin import process

# The longest a run may take past its deadline: the kill, the reap and the reader joins.
CLEANUP_BOUND_S = 4.0
CHILD_SLEEP_S = 20
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0
IS_HANDLE_INHERITED = False

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="launchers are a Windows case")


def launcher(tmp_path: Path, ffmpeg: str) -> str:
    """A batch file that starts ffmpeg as its child, as package-manager shims do."""
    path = tmp_path / "ffmpeg_launcher.cmd"
    path.write_text(f'@"{ffmpeg}" %*\r\n', encoding="ascii")
    return str(path)


def exiting_launcher(tmp_path: Path) -> tuple[list[str], Path]:
    """A command that starts a sleeping child holding its output pipes, then exits at once.

    The child writes its process id to the returned file.
    """
    pid_file = tmp_path / "child.pid"
    child = (
        f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
        f"time.sleep({CHILD_SLEEP_S})"
    )
    script = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}], stdout=sys.stdout, stderr=sys.stderr)"
    )
    return [sys.executable, "-c", script], pid_file


def has_exited(pid: int, timeout_s: float) -> bool:
    """Whether the process `pid` has exited, or exits within `timeout_s`."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(SYNCHRONIZE, IS_HANDLE_INHERITED, pid)
        if not handle:
            return True
        try:
            wait = kernel32.WaitForSingleObject(ctypes.c_void_p(handle), round(timeout_s * 1000))
            return wait == WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    deadline_s = time.monotonic() + timeout_s
    while time.monotonic() < deadline_s:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@windows_only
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


@windows_only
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


def test_timeout_stops_the_child_of_a_launcher_that_has_exited(tmp_path: Path) -> None:
    command, pid_file = exiting_launcher(tmp_path)
    timeout_s = 3.0
    started = time.monotonic()
    with pytest.raises(process.ProcessTimeoutError):
        process.run(command, limit_bytes=1000, timeout_s=timeout_s, label="test source")
    assert time.monotonic() - started < timeout_s + CLEANUP_BOUND_S
    assert has_exited(int(pid_file.read_text()), timeout_s=CLEANUP_BOUND_S)


@pytest.mark.parametrize("limit_bytes", [1_000_000, 10], ids=["timeout", "output limit"])
def test_a_failing_tree_kill_is_logged_and_the_process_still_stopped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, limit_bytes: int
) -> None:
    def failing_kill(*_: object) -> None:
        raise OSError("access denied")

    monkeypatch.setattr(process, "_kill_tree", failing_kill)
    command = [sys.executable, "-c", "import time; print('x' * 100, flush=True); time.sleep(30)"]
    timeout_s = 3.0
    started = time.monotonic()
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        process.run(command, limit_bytes=limit_bytes, timeout_s=timeout_s, label="test source")
    assert time.monotonic() - started < timeout_s + CLEANUP_BOUND_S
    assert any("access denied" in record.getMessage() for record in caplog.records)


def test_close_returns_while_a_child_keeps_the_pipes_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(process, "_kill_tree", lambda *_: None)
    monkeypatch.setattr(process, "CLEANUP_WAIT_S", 0.5)
    command, pid_file = exiting_launcher(tmp_path)
    timeout_s = 3.0
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING), pytest.raises(process.ProcessTimeoutError):
            process.run(command, limit_bytes=1000, timeout_s=timeout_s, label="test source")
        assert time.monotonic() - started < timeout_s + CLEANUP_BOUND_S
        assert any("left its output pipes open" in r.getMessage() for r in caplog.records)
    finally:
        if sys.platform != "win32" and pid_file.exists():
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
