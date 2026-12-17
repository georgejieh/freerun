"""ffmpeg and ffprobe child processes with a deadline, an output ceiling and one cleanup path."""

import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

if sys.platform == "win32":
    from .windows_job import Job, ProcessTree, start_in_job

logger = logging.getLogger(__name__)

PIPE_CHUNK_BYTES = 64 * 1024
STDERR_CEILING_BYTES = 8 * 1024 * 1024
CLEANUP_WAIT_S = 5.0
# What ffmpeg writes when its input seek fails. It goes on reading and can exit with code 0.
SEEK_FAILED_MESSAGE = "could not seek to position"


class ProcessTimeoutError(ValueError):
    """A child process ran past its deadline and was stopped."""


class ProcessFailedError(ValueError):
    """A child process exited with an error; `stderr` holds what it wrote there."""

    def __init__(self, message: str, stderr: str) -> None:
        super().__init__(message)
        self.stderr = stderr


class SeekFailedError(ValueError):
    """ffmpeg could not seek to the input position it was given, so its output misses the range."""


def check_seek(stderr: str) -> None:
    """Raise SeekFailedError when ffmpeg's `stderr` says an input seek failed."""
    if SEEK_FAILED_MESSAGE in stderr:
        lines = [line for line in stderr.splitlines() if SEEK_FAILED_MESSAGE in line]
        raise SeekFailedError(f"ffmpeg {lines[0].split('] ', 1)[-1]}")


class ChildProcess:
    """A child process whose stdout is read up to a byte limit and whose stderr is kept.

    The process runs in its own job object on Windows and its own session on other systems, so
    that the processes it starts, such as the program a launcher runs, are stopped with it.
    `close` is the one cleanup path, bounded by `CLEANUP_WAIT_S`: it stops the process tree,
    waits for it, joins the reader threads and closes the pipes. `finish` calls it; calling it
    again does nothing, so callers also call it in a `finally` block. A reader thread that
    cannot start stops the process and raises ValueError.
    """

    def __init__(
        self, command: list[str], *, limit_bytes: int, timeout_s: float, label: str
    ) -> None:
        self._program = Path(command[0]).stem
        self._limit_bytes = limit_bytes
        self._timeout_s = timeout_s
        self._label = label
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._is_over_limit = False
        self._is_closed = False
        self._process, self._tree = _start(command)
        self._deadline_s = time.monotonic() + timeout_s
        self._threads: list[threading.Thread] = []
        try:
            for read in (self._read_stdout, self._read_stderr):
                thread = threading.Thread(target=read, daemon=True)
                thread.start()
                self._threads.append(thread)
        except RuntimeError as error:
            self.close()
            raise ValueError(
                f"{label} could not be read: no thread could read {self._program}: {error}"
            ) from error

    def _read_stdout(self) -> None:
        """Collect stdout; kill the process when it passes the byte limit."""
        pipe = self._process.stdout
        try:
            while chunk := pipe.read1(PIPE_CHUNK_BYTES):
                self._stdout += chunk
                if len(self._stdout) > self._limit_bytes:
                    self._is_over_limit = True
                    self._kill()
                    return
        except OSError, ValueError:
            return

    def _read_stderr(self) -> None:
        """Collect stderr up to its ceiling and discard the rest."""
        pipe = self._process.stderr
        try:
            while chunk := pipe.read1(PIPE_CHUNK_BYTES):
                if len(self._stderr) < STDERR_CEILING_BYTES:
                    self._stderr += chunk
        except OSError, ValueError:
            return

    def finish(self) -> tuple[bytes, str]:
        """Wait for the process and return its stdout and stderr.

        Raises ProcessTimeoutError past the deadline, ProcessFailedError on a non-zero exit code,
        and ValueError when the output passes its limit.
        """
        try:
            for thread in self._threads:
                thread.join(max(0.0, self._deadline_s - time.monotonic()))
            if any(thread.is_alive() for thread in self._threads):
                raise self._timeout_error()
            try:
                self._process.wait(max(0.0, self._deadline_s - time.monotonic()))
            except subprocess.TimeoutExpired as error:
                raise self._timeout_error() from error
        finally:
            self.close()
        text = bytes(self._stderr).decode("utf-8", errors="replace")
        if self._is_over_limit:
            raise ValueError(
                f"{self._program} output for {self._label} passed {self._limit_bytes} bytes"
            )
        if self._process.returncode != 0:
            lines = [line for line in text.splitlines() if line.strip()]
            reason = lines[-1] if lines else f"exit code {self._process.returncode}"
            raise ProcessFailedError(f"{self._label} could not be read: {reason}", text)
        return bytes(self._stdout), text

    def close(self) -> None:
        """Stop the process tree, wait for it, join the readers and close the pipes.

        A reader still blocked after `CLEANUP_WAIT_S` is left to finish on its own, with its pipe
        open, because closing a pipe waits for the thread that reads it.
        """
        if self._is_closed:
            return
        self._is_closed = True
        deadline_s = time.monotonic() + CLEANUP_WAIT_S
        # Even after the process exits, processes it started can keep running.
        self._kill()
        try:
            self._process.wait(max(0.0, deadline_s - time.monotonic()))
        except subprocess.TimeoutExpired:
            logger.warning("%s on %s did not exit after kill", self._program, self._label)
        for thread in self._threads:
            thread.join(max(0.0, deadline_s - time.monotonic()))
        is_reading = any(thread.is_alive() for thread in self._threads)
        if self._tree is not None:
            self._tree.close()
        if is_reading:
            logger.warning("%s on %s left its output pipes open", self._program, self._label)
            return
        self._process.stdout.close()
        self._process.stderr.close()

    def _kill(self) -> None:
        """Kill the process and every process it started; log a failure and never raise.

        When a job cannot be terminated, its handle is closed, which kills what is in it.
        """
        try:
            _kill_tree(self._process, self._tree)
        except OSError as error:
            logger.warning("stopping %s on %s failed: %s", self._program, self._label, error)
            if self._tree is not None:
                self._tree.close()
        try:
            self._process.kill()
        except OSError as error:
            logger.warning("killing %s on %s failed: %s", self._program, self._label, error)

    def _timeout_error(self) -> ProcessTimeoutError:
        return ProcessTimeoutError(
            f"{self._program} took longer than {self._timeout_s:g} s on {self._label}"
        )


def run(command: list[str], *, limit_bytes: int, timeout_s: float, label: str) -> tuple[bytes, str]:
    """Run `command` to completion; return its stdout and stderr, or raise ValueError."""
    return ChildProcess(command, limit_bytes=limit_bytes, timeout_s=timeout_s, label=label).finish()


def _start(command: list[str]) -> tuple[subprocess.Popen[bytes], Job | ProcessTree | None]:
    """Start `command` with piped output, in a job object on Windows and a new session elsewhere.

    Returns the process and what stops the processes it starts: a job, or a `ProcessTree` when
    no job could be set up, on Windows; None elsewhere, where its process group is used.
    """
    options = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": environment(),
    }
    if sys.platform == "win32":
        return start_in_job(command, **options)
    return subprocess.Popen(command, start_new_session=True, **options), None


def _kill_tree(process: subprocess.Popen[bytes], tree: Job | ProcessTree | None) -> None:
    """Kill every process in `tree`, or in the process group of `process` when it is None."""
    if tree is not None:
        tree.terminate()
    elif sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def environment() -> dict[str, str]:
    """The environment a child runs with: the search path, and the system root on Windows."""
    variables = {"PATH": os.environ.get("PATH", "")}
    if "SYSTEMROOT" in os.environ:
        variables["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return variables
