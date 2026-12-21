"""Starting `freerund serve` detached from the Hermes process, and waiting until it is ready.

The daemon outlives the Hermes process that starts it, because every Hermes process of the user
shares it. It gets a minimal environment, so nothing in Hermes's environment reaches it, and its
working folder is the runtime folder. It prints one line, `ready`, once `daemon.json` is in
place; a second `serve` that finds another daemon holding the runtime folder exits with code 3.
"""

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import TypeAlias

from .daemon_pipe import DaemonError

LOCK_HELD_EXIT_CODE = 3
READY_LINE = b"ready"
# Variables Windows programs need to find the system and a temporary folder.
ENVIRONMENT_KEYS = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "LOCALAPPDATA")
# How long a serve that closed its output without `ready` has to exit.
EXIT_WAIT_S = 2.0
# Pause after a serve found the lock held, so the daemon holding it can write daemon.json.
LOCK_HELD_PAUSE_S = 0.05

SpawnedDaemon: TypeAlias = subprocess.Popen[bytes]


def minimal_environment() -> dict[str, str]:
    """The environment the daemon starts with: the `ENVIRONMENT_KEYS` that are set."""
    return {key: os.environ[key] for key in ENVIRONMENT_KEYS if key in os.environ}


def _start(command: list[str], runtime_dir: Path) -> SpawnedDaemon:
    """Starts `command` with no console, in its own process group, outside Hermes's job."""
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    def start(creation_flags: int) -> SpawnedDaemon:
        return subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=minimal_environment(),
            cwd=runtime_dir,
            creationflags=creation_flags,
            close_fds=True,
        )

    try:
        return start(flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except PermissionError:
        # The job the caller runs in does not allow breakaway; the daemon then ends with it.
        return start(flags)


def _first_line(process: SpawnedDaemon, deadline: float) -> bytes | None:
    """The first line `process` prints, without its newline.

    Empty when the process closed its output first, and None when nothing came by `deadline`.
    """
    lines: list[bytes] = []
    stdout = process.stdout
    if stdout is None:
        return b""
    reader = threading.Thread(
        target=lambda: lines.append(stdout.readline(64)), name="freerun-spawn", daemon=True
    )
    reader.start()
    reader.join(max(0.0, deadline - time.monotonic()))
    if reader.is_alive():
        return None
    stdout.close()
    return lines[0].strip() if lines else b""


def _exit_code(process: SpawnedDaemon) -> int | None:
    """The exit code of `process` once it exits within `EXIT_WAIT_S`, else None."""
    try:
        return process.wait(timeout=EXIT_WAIT_S)
    except subprocess.TimeoutExpired:
        return None


def spawn_daemon(
    daemon_path: str | None, runtime_dir: Path, deadline: float, attempt: int
) -> SpawnedDaemon:
    """Starts `freerund serve` for `runtime_dir` and waits by `deadline` until it is ready.

    Returns the process, also when it exited because another daemon holds the runtime folder;
    the caller then attaches to that daemon. `attempt` (from 1) lengthens the pause after such
    an exit. Raises `DaemonError` when no binary is configured or the daemon fails to start.
    """
    if not daemon_path:
        raise DaemonError("no freerund binary is configured; set the daemon_path setting")
    runtime_dir.mkdir(parents=True, exist_ok=True)
    command = [daemon_path, "serve", "--runtime-dir", str(runtime_dir)]
    try:
        process = _start(command, runtime_dir)
    except OSError as error:
        raise DaemonError(f"freerund could not start: {error}") from None
    line = _first_line(process, deadline)
    if line == READY_LINE:
        return process
    code = None if line is None else _exit_code(process)
    if code is None:
        process.kill()
        process.wait()
        raise DaemonError("freerund did not become ready in time")
    if code == LOCK_HELD_EXIT_CODE:
        time.sleep(LOCK_HELD_PAUSE_S * attempt)
        return process
    raise DaemonError(f"freerund serve exited with code {code}")
