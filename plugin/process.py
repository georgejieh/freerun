"""ffmpeg and ffprobe child processes with a deadline, an output ceiling and one cleanup path."""

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

PIPE_CHUNK_BYTES = 64 * 1024
STDERR_CEILING_BYTES = 8 * 1024 * 1024
CLEANUP_WAIT_S = 5.0
TASKKILL = str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe"))


class ProcessTimeoutError(ValueError):
    """A child process ran past its deadline and was stopped."""


class ChildProcess:
    """A child process whose stdout is read up to a byte limit and whose stderr is kept.

    `close` is the one cleanup path: it kills the process if it still runs, waits for it for a
    bounded time, joins the reader threads and closes the pipes. `finish` calls it; calling it
    again does nothing, so callers also call it in a `finally` block.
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
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment(),
        )
        self._deadline_s = time.monotonic() + timeout_s
        self._threads = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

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
        """Wait for the process and return its stdout and stderr; raise ValueError on failure."""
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
            raise ValueError(f"{self._label} could not be read: {reason}")
        return bytes(self._stdout), text

    def close(self) -> None:
        """Stop the process if it runs, wait for it, join the readers and close the pipes."""
        if self._is_closed:
            return
        self._is_closed = True
        if self._process.poll() is None:
            self._kill()
        try:
            self._process.wait(CLEANUP_WAIT_S)
        except subprocess.TimeoutExpired:
            logger.warning("%s on %s did not exit after kill", self._program, self._label)
        for thread in self._threads:
            thread.join(CLEANUP_WAIT_S)
        self._process.stdout.close()
        self._process.stderr.close()

    def _kill(self) -> None:
        """Kill the process and, on Windows, its children.

        A launcher such as a package manager's shim starts the real program as a child that holds
        the pipes, so killing only the launcher would leave the pipes open.
        """
        if sys.platform == "win32":
            subprocess.run(
                [TASKKILL, "/T", "/F", "/PID", str(self._process.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=CLEANUP_WAIT_S,
                env=environment(),
                check=False,
            )
        if self._process.poll() is None:
            self._process.kill()

    def _timeout_error(self) -> ProcessTimeoutError:
        return ProcessTimeoutError(
            f"{self._program} took longer than {self._timeout_s:g} s on {self._label}"
        )


def run(command: list[str], *, limit_bytes: int, timeout_s: float, label: str) -> tuple[bytes, str]:
    """Run `command` to completion; return its stdout and stderr, or raise ValueError."""
    return ChildProcess(command, limit_bytes=limit_bytes, timeout_s=timeout_s, label=label).finish()


def environment() -> dict[str, str]:
    """The environment a child runs with: the search path, and the system root on Windows."""
    variables = {"PATH": os.environ.get("PATH", "")}
    if "SYSTEMROOT" in os.environ:
        variables["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return variables
