"""Tests for child processes, the processes they start, and their cleanup."""

import ctypes
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from freerun.plugin import process

if sys.platform == "win32":
    from freerun.plugin import windows_job

# The longest a run may take past its deadline: the kill, the reap and the reader joins.
CLEANUP_BOUND_S = 4.0
# A cleanup that does not wait out `CLEANUP_WAIT_S` for readers ends well within this.
PROMPT_CLEANUP_S = 2.0
CHILD_SLEEP_S = 20
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0
IS_HANDLE_INHERITED = False

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="launchers are a Windows case")
job_objects_only = pytest.mark.skipif(
    sys.platform != "win32", reason="job objects are a Windows feature"
)
process_groups_only = pytest.mark.skipif(
    sys.platform == "win32", reason="process groups stand in for jobs outside Windows"
)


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


def detached_launcher(tmp_path: Path) -> tuple[list[str], Path]:
    """A command that starts a sleeping child with its output sent nowhere, then exits.

    The launcher exits once the child has written its process id to the returned file.
    """
    pid_file = tmp_path / "child.pid"
    child = (
        f"import os, time; open({str(pid_file)!r} + '.tmp', 'w').write(str(os.getpid())); "
        f"os.replace({str(pid_file)!r} + '.tmp', {str(pid_file)!r}); time.sleep({CHILD_SLEEP_S})"
    )
    script = "\n".join(
        [
            "import os, subprocess, sys, time",
            f"subprocess.Popen([sys.executable, '-c', {child!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
            f"deadline = time.monotonic() + {CHILD_SLEEP_S}",
            f"while not os.path.exists({str(pid_file)!r}) and time.monotonic() < deadline:",
            "    time.sleep(0.01)",
        ]
    )
    return [sys.executable, "-c", script], pid_file


def record_children(monkeypatch: pytest.MonkeyPatch) -> list[tuple[subprocess.Popen, object]]:
    """Each process `process` starts from now on, with what stops the processes it starts."""
    started: list[tuple[subprocess.Popen, object]] = []
    real_start = process._start

    def recording_start(command: list[str]) -> tuple[subprocess.Popen, object]:
        child = real_start(command)
        started.append(child)
        return child

    monkeypatch.setattr(process, "_start", recording_start)
    return started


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
        process.run(
            command, limit_bytes=1000, deadline_s=time.monotonic() + 20.0, label="test source"
        )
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
        process.run(
            command, limit_bytes=1_000_000, deadline_s=time.monotonic() + 1.0, label="test source"
        )
    assert time.monotonic() - started < 10.0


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
    command = [sys.executable, "-c", f"import sys; sys.stderr.write({stderr!r}); sys.exit(1)"]
    with pytest.raises(process.ProcessFailedError, match=f"could not be read: {error}$"):
        process.run(command, limit_bytes=1000, deadline_s=time.monotonic() + 30.0, label="test")


def test_a_timeout_reports_how_long_the_process_ran() -> None:
    command = [sys.executable, "-c", f"import time; time.sleep({CHILD_SLEEP_S})"]
    timeout_s = 1.0
    with pytest.raises(process.ProcessTimeoutError) as raised:
        process.run(
            command, limit_bytes=1000, deadline_s=time.monotonic() + timeout_s, label="test"
        )
    elapsed_s = float(re.search(r"took longer than (\S+) s", str(raised.value))[1])
    assert timeout_s / 2 < elapsed_s < timeout_s + CLEANUP_BOUND_S


def test_timeout_stops_the_child_of_a_launcher_that_has_exited(tmp_path: Path) -> None:
    command, pid_file = exiting_launcher(tmp_path)
    timeout_s = 3.0
    started = time.monotonic()
    with pytest.raises(process.ProcessTimeoutError):
        process.run(
            command, limit_bytes=1000, deadline_s=time.monotonic() + timeout_s, label="test source"
        )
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
        process.run(
            command,
            limit_bytes=limit_bytes,
            deadline_s=time.monotonic() + timeout_s,
            label="test source",
        )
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
            process.run(
                command,
                limit_bytes=1000,
                deadline_s=time.monotonic() + timeout_s,
                label="test source",
            )
        assert time.monotonic() - started < timeout_s + CLEANUP_BOUND_S
        assert any("left its output pipes open" in r.getMessage() for r in caplog.records)
    finally:
        if sys.platform != "win32" and pid_file.exists():
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


def test_a_child_left_running_by_a_launcher_that_has_exited_is_stopped(tmp_path: Path) -> None:
    command, pid_file = detached_launcher(tmp_path)
    process.run(
        command, limit_bytes=1000, deadline_s=time.monotonic() + CHILD_SLEEP_S, label="test source"
    )
    assert has_exited(int(pid_file.read_text()), timeout_s=CLEANUP_BOUND_S)


@pytest.mark.parametrize("failing_start", [1, 2], ids=["first reader", "second reader"])
def test_a_reader_that_cannot_start_stops_the_process(
    monkeypatch: pytest.MonkeyPatch, failing_start: int
) -> None:
    children = record_children(monkeypatch)
    real_start = threading.Thread.start
    start_count = 0

    def start(thread: threading.Thread) -> None:
        nonlocal start_count
        start_count += 1
        if start_count == failing_start:
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    command = [sys.executable, "-c", f"import time; time.sleep({CHILD_SLEEP_S})"]
    with pytest.raises(ValueError, match="can't start new thread"):
        process.run(
            command,
            limit_bytes=1000,
            deadline_s=time.monotonic() + CHILD_SLEEP_S,
            label="test source",
        )
    ((child, tree),) = children
    assert child.returncode is not None
    assert child.stdout.closed
    assert child.stderr.closed
    if sys.platform == "win32":
        with pytest.raises(OSError, match="the job is closed"):
            tree.assign(0)


@job_objects_only
def test_the_job_is_closed_when_the_run_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    children = record_children(monkeypatch)
    process.run(
        [sys.executable, "-c", "pass"],
        limit_bytes=1000,
        deadline_s=time.monotonic() + 20.0,
        label="test",
    )
    ((_, job),) = children
    with pytest.raises(OSError, match="the job is closed"):
        job.assign(0)


@job_objects_only
def test_a_job_that_cannot_be_terminated_is_closed_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(windows_job, "_terminate_job", lambda *_: False)
    children = record_children(monkeypatch)
    command, pid_file = exiting_launcher(tmp_path)
    timeout_s = 3.0
    started = time.monotonic()
    with caplog.at_level(logging.WARNING), pytest.raises(process.ProcessTimeoutError):
        process.run(
            command, limit_bytes=1000, deadline_s=time.monotonic() + timeout_s, label="test source"
        )
    assert time.monotonic() - started < timeout_s + PROMPT_CLEANUP_S
    assert any("stopping" in record.getMessage() for record in caplog.records)
    assert has_exited(int(pid_file.read_text()), timeout_s=CLEANUP_BOUND_S)
    ((child, _),) = children
    assert child.stdout.closed
    assert child.stderr.closed


@job_objects_only
def test_a_process_that_cannot_be_put_in_a_job_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def failing_assign(*_: object) -> None:
        raise OSError("assignment refused")

    monkeypatch.setattr(windows_job.Job, "assign", failing_assign)
    marker = tmp_path / "ran"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    with pytest.raises(ValueError, match="could not contain python in a Windows job"):
        process.run(
            command,
            limit_bytes=1000,
            deadline_s=time.monotonic() + CHILD_SLEEP_S,
            label="test source",
        )
    assert not marker.exists()


def wait_until_exited_unreaped(pid: int) -> None:
    """Wait for process `pid` to exit, and leave it unreaped, so its group holds only it."""
    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)


@process_groups_only
def test_closing_a_process_that_exited_unreaped_logs_no_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    children = record_children(monkeypatch)
    job = process.ChildProcess([sys.executable, "-c", "pass"], limit_bytes=1000, label="test")
    ((child, _),) = children
    wait_until_exited_unreaped(child.pid)
    with caplog.at_level(logging.WARNING):
        job.close()
    assert child.returncode == 0
    assert not caplog.records


@process_groups_only
@pytest.mark.parametrize("state", ["exited", "running"])
def test_a_refused_group_kill_on_macos_counts_as_done_once_the_process_exited(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, state: str
) -> None:
    def refusing_killpg(*_: object) -> None:
        raise PermissionError("operation not permitted")

    children = record_children(monkeypatch)
    has_exited = state == "exited"
    script = "pass" if has_exited else f"import time; time.sleep({CHILD_SLEEP_S})"
    job = process.ChildProcess([sys.executable, "-c", script], limit_bytes=1000, label="test")
    ((child, _),) = children
    if has_exited:
        wait_until_exited_unreaped(child.pid)
    monkeypatch.setattr(process, "IS_MACOS", True)
    monkeypatch.setattr(process.os, "killpg", refusing_killpg)
    with caplog.at_level(logging.WARNING):
        job.close()
    is_logged = any("operation not permitted" in r.getMessage() for r in caplog.records)
    assert is_logged != has_exited


class StubProcess:
    """A child process that records whether it was closed."""

    def __init__(self) -> None:
        self.is_closed = False

    def close(self) -> None:
        self.is_closed = True


def test_a_process_added_after_the_read_ends_is_stopped() -> None:
    processes = process.ReadProcesses()
    processes.close()
    late = StubProcess()
    with pytest.raises(ValueError, match="the read has ended"):
        processes.add(late)
    assert late.is_closed
