"""Tests for Windows job objects."""

import contextlib
import subprocess
import sys
import threading

import pytest

if sys.platform != "win32":
    pytest.skip("job objects are a Windows feature", allow_module_level=True)

from freerun.plugin import windows_job

CHILD_SLEEP_S = 20
EXIT_WAIT_S = 5.0
# How long a close may run while a terminate is inside its native call, when nothing stops it.
CLOSE_WINDOW_S = 0.5
STATUS_UNSUCCESSFUL = -0x3FFFFFFF
SLEEPER = [sys.executable, "-c", f"import time; time.sleep({CHILD_SLEEP_S})"]
PIPES = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}


def test_closing_a_job_kills_its_processes() -> None:
    child, job = windows_job.start_in_job(SLEEPER, **PIPES)
    try:
        job.close()
        child.wait(EXIT_WAIT_S)
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
        child.stderr.close()


def test_a_job_is_not_closed_while_it_is_being_terminated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = windows_job.Job()
    calls: list[str] = []
    is_terminating = threading.Event()
    real_terminate = windows_job._terminate_job
    real_close = windows_job._close_handle

    def paused_terminate(handle: int, exit_code: int) -> bool:
        calls.append("terminate starts")
        is_terminating.set()
        closer.join(CLOSE_WINDOW_S)
        calls.append("terminate ends")
        return real_terminate(handle, exit_code)

    def recording_close(handle: int) -> bool:
        calls.append("close")
        return real_close(handle)

    def close_during_terminate() -> None:
        if is_terminating.wait(EXIT_WAIT_S):
            job.close()

    monkeypatch.setattr(windows_job, "_terminate_job", paused_terminate)
    monkeypatch.setattr(windows_job, "_close_handle", recording_close)
    closer = threading.Thread(target=close_during_terminate)
    closer.start()
    with contextlib.suppress(OSError):
        job.terminate()
    closer.join(EXIT_WAIT_S)
    assert calls == ["terminate starts", "terminate ends", "close"]


def test_a_process_that_cannot_be_resumed_is_killed_and_its_pipes_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **options: object) -> subprocess.Popen[bytes]:
        started.append(real_popen(command, **options))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    monkeypatch.setattr(windows_job, "_resume_process", lambda _: STATUS_UNSUCCESSFUL)
    with pytest.raises(OSError, match="NtResumeProcess failed"):
        windows_job.start_in_job(SLEEPER, **PIPES)
    ((child,),) = [started]
    assert child.returncode is not None
    assert child.stdout.closed
    assert child.stderr.closed
