"""ffmpeg and ffprobe child processes with a deadline, an output ceiling and one cleanup path."""

import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

if sys.platform == "win32":
    from .windows_job import Job, start_in_job

logger = logging.getLogger(__name__)

PIPE_CHUNK_BYTES = 64 * 1024
STDERR_CEILING_BYTES = 8 * 1024 * 1024
CLEANUP_WAIT_S = 5.0
IS_MACOS = sys.platform == "darwin"
# Lines ffmpeg can write at the verbose log level as it exits, after the line that says why it
# failed: statistics of its inputs, outputs and I/O, and its exit code. A line may start with log
# names.
EXIT_LOG_LINE = re.compile(
    r"(?:\[[^\]]* @ (?:0x)?[0-9a-fA-F]+\] )*\s*(?:"
    r"Exiting with exit code -?\d+$"
    r"|Statistics: \d+ bytes (?:read|written)"
    r"|(?:Input|Output) file #\d+ \("
    r"|(?:Input|Output) stream #\d+:\d+ \(\w+\): \d+ "
    r"|Total: \d+ packets \(\d+ bytes\) (?:de)?muxed)"
)


class ProcessTimeoutError(ValueError):
    """A child process ran past its deadline and was stopped."""


class ProcessFailedError(ValueError):
    """A child process exited with an error; `stderr` holds what it wrote there."""

    def __init__(self, message: str, stderr: str) -> None:
        super().__init__(message)
        self.stderr = stderr


class ChildProcess:
    """A child process whose stdout is read up to a byte limit and whose stderr is kept.

    The process runs in its own job object on Windows and its own session on other systems, so
    that the processes it starts, such as the program a launcher runs, are stopped with it. On
    Windows a process that cannot be put in a job is killed before it runs, with ValueError.
    `close` is the one cleanup path, bounded by `CLEANUP_WAIT_S`: it stops the process tree,
    waits for it, joins the reader threads and closes the pipes. `finish` waits for the process
    up to a deadline and calls it; calling it again does nothing, so callers also call it in a
    `finally` block, and another thread may call it while one waits in `finish`. A reader thread
    that cannot start stops the process and raises ValueError.
    """

    def __init__(self, command: list[str], *, limit_bytes: int, label: str) -> None:
        self._program = Path(command[0]).stem
        self._limit_bytes = limit_bytes
        self._label = label
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._is_over_limit = False
        self._is_closed = False
        self._close_lock = threading.Lock()
        self._stderr_changed = threading.Condition()
        self._has_stderr_ended = False
        self._process, self._job = _start(command)
        self._started_s = time.monotonic()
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
        except (OSError, ValueError):
            return

    def _read_stderr(self) -> None:
        """Collect stderr up to its ceiling and discard the rest; wake `wait_for_stderr`."""
        pipe = self._process.stderr
        try:
            while chunk := pipe.read1(PIPE_CHUNK_BYTES):
                if len(self._stderr) < STDERR_CEILING_BYTES:
                    with self._stderr_changed:
                        self._stderr += chunk
                        self._stderr_changed.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._stderr_changed:
                self._has_stderr_ended = True
                self._stderr_changed.notify_all()

    def wait_for_stderr(self, pattern: re.Pattern[str], deadline_s: float) -> str | None:
        """Wait until stderr holds a match of `pattern` followed by more text; return stderr then.

        `pattern` matches from the start of a line. Returns None when stderr ends without such a
        match. The text after the match shows that the match is not cut off by the end of a
        chunk. Stops the process and raises ProcessTimeoutError past `deadline_s`, a
        `time.monotonic` time.
        """
        searched = 0
        with self._stderr_changed:
            while True:
                # Lines that ended before the last search need no second search.
                line_start = 1 + max(
                    self._stderr.rfind(b"\n", 0, searched), self._stderr.rfind(b"\r", 0, searched)
                )
                text = bytes(self._stderr[line_start:]).decode("utf-8", errors="replace")
                match = pattern.search(text)
                if match is not None and match.end() < len(text):
                    return bytes(self._stderr).decode("utf-8", errors="replace")
                if self._has_stderr_ended:
                    return None
                searched = len(self._stderr)
                remaining_s = deadline_s - time.monotonic()
                if remaining_s <= 0:
                    break
                self._stderr_changed.wait(remaining_s)
        self.close()
        raise self._timeout_error()

    def finish(self, deadline_s: float) -> tuple[bytes, str]:
        """Wait for the process until `deadline_s`, a `time.monotonic` time; return its output.

        Returns stdout and stderr. Raises ProcessTimeoutError past the deadline,
        ProcessFailedError on a non-zero exit code, with the last line of stderr that is not an
        `EXIT_LOG_LINE` as the reason, and ValueError when the output passes its limit.
        """
        try:
            for thread in self._threads:
                thread.join(max(0.0, deadline_s - time.monotonic()))
            if any(thread.is_alive() for thread in self._threads):
                raise self._timeout_error()
            try:
                self._process.wait(max(0.0, deadline_s - time.monotonic()))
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
            lines = [
                line for line in text.splitlines() if line.strip() and not EXIT_LOG_LINE.match(line)
            ]
            reason = lines[-1] if lines else f"exit code {self._process.returncode}"
            raise ProcessFailedError(f"{self._label} could not be read: {reason}", text)
        return bytes(self._stdout), text

    def close(self) -> None:
        """Stop the process tree, wait for it, join the readers and close the pipes.

        A reader still blocked after `CLEANUP_WAIT_S` is left to finish on its own, with its pipe
        open, because closing a pipe waits for the thread that reads it.
        """
        with self._close_lock:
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
        if self._job is not None:
            self._job.close()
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
            _kill_tree(self._process, self._job)
        except OSError as error:
            logger.warning("stopping %s on %s failed: %s", self._program, self._label, error)
            if self._job is not None:
                self._job.close()
        try:
            self._process.kill()
        except OSError as error:
            logger.warning("killing %s on %s failed: %s", self._program, self._label, error)

    def _timeout_error(self) -> ProcessTimeoutError:
        elapsed_s = time.monotonic() - self._started_s
        return ProcessTimeoutError(
            f"{self._program} took longer than {elapsed_s:.3g} s on {self._label}"
        )


class ReadProcesses:
    """The child processes of one read; a process added after `close` is stopped at once.

    The frame read and the audio read add processes from two threads.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: list[ChildProcess] = []
        self._is_closed = False
        self._has_timed_out = False

    def add(self, process: ChildProcess) -> ChildProcess:
        """`process`, kept to be closed with the others; ValueError once they are closed."""
        with self._lock:
            is_closed = self._is_closed
            if not is_closed:
                self._processes.append(process)
        if is_closed:
            process.close()
            raise ValueError("the read has ended")
        return process

    @property
    def is_closed(self) -> bool:
        """Whether `close` has been called."""
        with self._lock:
            return self._is_closed

    @property
    def has_timed_out(self) -> bool:
        """Whether `close` was called because a process ran out of time."""
        with self._lock:
            return self._has_timed_out

    def close(self, *, has_timed_out: bool = False) -> None:
        """Stop every process added; `has_timed_out` records that one ran out of time."""
        with self._lock:
            self._is_closed = True
            self._has_timed_out = self._has_timed_out or has_timed_out
            processes = list(self._processes)
        for process in processes:
            process.close()


def run(
    command: list[str], *, limit_bytes: int, deadline_s: float, label: str
) -> tuple[bytes, str]:
    """Run `command` to completion by `deadline_s`, a `time.monotonic` time.

    Returns its stdout and stderr, or raises ValueError.
    """
    job = ChildProcess(command, limit_bytes=limit_bytes, label=label)
    return job.finish(deadline_s)


def _start(command: list[str]) -> "tuple[subprocess.Popen[bytes], Job | None]":
    """Start `command` with piped output, in a job object on Windows and a new session elsewhere.

    Returns the process and its job on Windows; elsewhere the job is None and the process group
    stands in for it.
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


def _kill_tree(process: subprocess.Popen[bytes], job: "Job | None") -> None:
    """Kill every process in `job`, or in the process group of `process` when it is None."""
    if job is not None:
        job.terminate()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        # macOS refuses to signal a group that holds no running process this one may signal, such
        # as a group whose processes have all exited and not been waited for. Once `process` has
        # exited, the refusal leaves nothing in its group that could be stopped.
        if not (IS_MACOS and process.poll() is not None):
            raise


def environment() -> dict[str, str]:
    """The environment a child runs with: the search path, and the system root on Windows."""
    variables = {"PATH": os.environ.get("PATH", "")}
    if "SYSTEMROOT" in os.environ:
        variables["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return variables
