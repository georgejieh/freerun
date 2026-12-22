"""The plugin's client for freerund: finding or starting the daemon and sending it requests.

One daemon serves every Hermes process of the signed-in user. Its runtime folder holds
`daemon.json` (its pid, pipe name and key, readable by the user only) and `daemon.lock`. A
client reads `daemon.json`, connects and runs the handshake. When no daemon answers, it starts
`freerund serve` detached, with a minimal environment, and waits for it. When the daemon speaks
another protocol version, the client asks it to shut down and starts its own build.

Requests share one connection. One lock serialises sends, and one reader thread routes every
response to its waiter by id, so `status` and `cancel` never wait behind a watch or a blob. When
the connection ends, every waiter gets `DaemonGone`; the next request reconnects within
`RECONNECT_BUDGET_S`, and `request` repeats an idempotent op once on the new connection. A
connection is made without the lock that requests on an open connection take, so they never
wait for a reconnect, and a request may name the connection it must go on.
"""

import contextlib
import itertools
import json
import logging
import os
import secrets
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import daemon_pipe, wire
from .daemon_pipe import (
    Connection,
    DaemonError,
    DaemonGone,
    DaemonRefused,
    NotEncoded,
    NotSent,
    NotSentGone,
    NotSentLate,
)
from .daemon_spawn import SpawnedDaemon, spawn_daemon
from .install import ensure_daemon
from .settings import Settings

logger = logging.getLogger(__name__)

__all__ = [
    "Channel",
    "DaemonClient",
    "DaemonError",
    "DaemonGone",
    "DaemonNotRunning",
    "DaemonRefused",
    "DaemonRequestError",
    "DaemonUnreachable",
    "DaemonUnsupported",
    "NotEncoded",
    "NotSent",
    "NotSentGone",
    "NotSentLate",
    "PendingRequest",
]

PROTOCOL_VERSION = 7
IDEMPOTENT_OPS = frozenset({"hello", "status", "metadata", "read", "events"})
# Non-idempotent ops that carry a `request_key` the daemon deduplicates.
DEDUPLICATED_OPS = frozenset({"start", "stop", "mark", "event", "watch", "overlay", "shutdown"})
CANCELLABLE_OPS = frozenset({"read", "watch"})
INFO_FILE = "daemon.json"
PIPE_PREFIX = "\\\\.\\pipe\\"
RECONNECT_BUDGET_S = 2.0
ATTACH_BUDGET_S = 10.0
HANDSHAKE_TIMEOUT_S = 2.0
SPAWN_ATTEMPTS = 3
# How often the reader thread wakes to see whether the connection is closing.
READER_WAKE_S = 0.05
# How long `Channel.close` waits for the reader to close the pipe handle.
CLOSE_WAIT_S = 2.0
# How long a `cancel` or `release` may take to be written.
SEND_BUDGET_S = 2.0


class DaemonUnsupported(DaemonError):  # noqa: N818 (the name says what happened)
    """freerund cannot run on this platform yet."""


class DaemonNotRunning(DaemonError):  # noqa: N818 (the name says what happened)
    """No freerund runs, and the caller asked not to start one.

    Raised only when `daemon.json` is missing or no pipe has the name it gives, so no recording
    can be running.
    """


class DaemonUnreachable(DaemonError):  # noqa: N818 (the name says what happened)
    """A freerund may run that this client cannot use, and the caller asked not to replace it.

    `daemon.json` could not be read or describes no daemon, its pipe could not be opened or
    stayed busy, the daemon speaks another protocol version, or it did not finish the attach in
    time. It may be recording; `reason` says what went wrong.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"freerun cannot use freerund: {reason}")
        self.reason = reason


class DaemonRequestError(DaemonError):
    """freerund answered a request with an error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class DaemonInfo:
    """What `daemon.json` says about the running daemon."""

    pid: int
    endpoint: str
    key: bytes

    @classmethod
    def read(cls, runtime_dir: Path) -> "DaemonInfo | None":
        """The info in `runtime_dir`, or None when the file is missing, so no daemon runs.

        Raises `DaemonUnreachable` when the file cannot be read or describes no daemon, since a
        daemon may still run there.
        """
        path = runtime_dir / INFO_FILE
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise DaemonUnreachable(f"its {INFO_FILE} could not be read: {error}") from None
        malformed = DaemonUnreachable(f"its {INFO_FILE} does not describe a daemon")
        try:
            fields = json.loads(data)
        except ValueError:
            raise malformed from None
        if not isinstance(fields, dict):
            raise malformed
        pid, endpoint, key = (fields.get(name) for name in ("pid", "endpoint", "key"))
        if not (type(pid) is int and is_pipe_name(endpoint) and isinstance(key, str)):
            raise malformed
        try:
            key_bytes = bytes.fromhex(key)
        except ValueError:
            raise malformed from None
        if len(key_bytes) != 32:
            raise malformed
        return cls(pid, endpoint, key_bytes)


def is_pipe_name(endpoint: object) -> bool:
    """Whether `endpoint` names a local pipe, as `daemon.json` must, and nothing else."""
    return (
        isinstance(endpoint, str)
        and endpoint.lower().startswith(PIPE_PREFIX)
        and len(endpoint) > len(PIPE_PREFIX)
        and "\0" not in endpoint
    )


def default_runtime_dir() -> Path:
    """The per-user runtime folder: `freerun` in `%LOCALAPPDATA%` on Windows."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "freerun"


class _Waiter:
    """Where the reader thread leaves one response."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: dict[str, object] | wire.Blob | None = None
        self.error: DaemonError | None = None


class Channel:
    """One authenticated connection: the send lock, the waiters by id and the reader thread.

    freerund stops the recording a connection started when that connection ends. `close`
    returns only once the pipe handle is closed, so nothing uses a closed connection after it.
    """

    def __init__(self, connection: Connection, info: DaemonInfo) -> None:
        self.info = info
        self._connection = connection
        self._send_lock = threading.Lock()
        # Guards the fields below; a response is delivered under it, so a connection that is
        # closing delivers nothing more.
        self._lock = threading.Lock()
        self._waiters: dict[int, _Waiter] = {}
        self._gone: DaemonGone | None = None
        self._is_closing = False
        self._reader = threading.Thread(
            target=self._read_loop, name="freerun-daemon-reader", daemon=True
        )
        self._reader.start()

    @property
    def is_gone(self) -> bool:
        """Whether the connection has ended or is closing; no request is sent on it then."""
        return self._gone is not None or self._is_closing

    def has_pending(self, request_id: int) -> bool:
        """Whether request `request_id` is waiting for its response."""
        with self._lock:
            return request_id in self._waiters

    def send(
        self, request_id: int, fields: dict[str, object], waiter: _Waiter | None, deadline: float
    ) -> None:
        """Sends a request by `deadline`, registering `waiter` for its response first.

        Raises `NotSent` when nothing was written, so freerund never saw the request: it could
        not be encoded, the connection had ended or was closing, or the deadline passed first,
        as when another request's write held the connection. Raises `TimeoutError` when freerund
        did not take the request by the deadline, and `DaemonGone` when the write failed; the
        request may then be partly written, so the connection is closed, and retired before
        any other request is written.
        """
        op = fields.get("op")
        try:
            message = wire.encode(wire.Control(fields))
        except wire.WireError as error:
            raise NotEncoded(f"freerun could not encode `{op}`: {error}") from None
        with self._lock:
            self._check_open()
            if waiter is not None:
                self._waiters[request_id] = waiter
        try:
            failure = self._write(message, deadline, op)
        except NotSent:
            self.forget(request_id)
            raise
        if failure is not None:
            self.forget(request_id)
            self.close()
            raise failure

    def _write(
        self, message: bytes, deadline: float, op: object
    ) -> DaemonGone | TimeoutError | None:
        """Writes `message` under the send lock: None once it is written.

        Raises `NotSent` when it wrote nothing. When the write failed or was not taken in time,
        retires the connection before releasing the lock, so no request is written after one
        that may be partly written, and returns the error for the caller to raise.
        """
        if not self._send_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise NotSentLate(
                f"freerun could not send `{op}` in time: another request held the connection"
            )
        try:
            with self._lock:
                self._check_open()
            if time.monotonic() >= deadline:
                raise NotSentLate(f"freerun could not send `{op}` before its deadline")
            try:
                self._connection.send_bytes_by(message, deadline)
            except NotSent:
                raise
            except TimeoutError:
                failure: DaemonGone | TimeoutError = TimeoutError(
                    f"freerund did not take `{op}` in time"
                )
            except (EOFError, OSError) as error:
                failure = DaemonGone(f"the connection to freerund ended: {error}")
            else:
                return None
            with self._lock:
                if self._gone is not None:
                    failure = DaemonGone(str(self._gone))
                elif self._is_closing:
                    failure = DaemonGone("freerun closed the connection to freerund")
            self._retire(DaemonGone("freerun closed the connection to freerund"), is_closing=True)
            return failure
        finally:
            self._send_lock.release()

    def _check_open(self) -> None:
        """Raises `NotSentGone` once the connection has ended or is closing; holds `_lock`."""
        if self._gone is not None:
            raise NotSentGone(str(self._gone))
        if self._is_closing:
            raise NotSentGone("freerun closed the connection to freerund")

    def forget(self, request_id: int) -> None:
        """Stops waiting for request `request_id`; a late response is dropped."""
        with self._lock:
            self._waiters.pop(request_id, None)

    def close(self) -> None:
        """Takes no more requests, fails the pending ones and closes the pipe handle.

        Returns once the reader has closed the handle: it wakes within `READER_WAKE_S`. The
        waiters still pending get `DaemonGone` at once, and no response is delivered after.
        """
        self._retire(DaemonGone("freerun closed the connection to freerund"), is_closing=True)
        if threading.current_thread() is self._reader:
            return
        self._reader.join(CLOSE_WAIT_S)
        if self._reader.is_alive():
            logger.warning("freerun: the reader of a closed connection did not stop; closing it")
            with contextlib.suppress(OSError):
                self._connection.close()

    def _retire(self, gone: DaemonGone, *, is_closing: bool) -> bool:
        """Ends the connection for requests: `gone` for every waiter and every later send.

        Returns whether this call ended it.
        """
        with self._lock:
            if self._gone is not None:
                return False
            self._is_closing = self._is_closing or is_closing
            self._gone = gone
            waiters, self._waiters = self._waiters, {}
            for waiter in waiters.values():
                waiter.error = gone
                waiter.done.set()
        return True

    def _read_loop(self) -> None:
        assembler = wire.BlobAssembler()
        gone = DaemonGone("freerund closed the connection")
        try:
            while not self._is_closing:
                if not daemon_pipe.poll_until(self._connection, time.monotonic() + READER_WAKE_S):
                    continue
                raw = self._connection.recv_bytes(daemon_pipe.MAX_MESSAGE_BYTES)
                output = assembler.feed(wire.decode(raw))
                if output is not None:
                    self._deliver(output)
        except wire.WireError as error:
            gone = DaemonGone(f"freerund broke the wire format: {error}")
        except (EOFError, OSError) as error:
            if not daemon_pipe.is_disconnect(error):
                gone = DaemonGone(f"the connection to freerund failed: {error}")
        finally:
            self._end(gone)

    def _deliver(self, output: wire.Control | wire.Blob | wire.BlobError) -> None:
        with self._lock:
            waiter = self._waiters.pop(output.id, None)
            if waiter is None:
                return
            if isinstance(output, wire.BlobError):
                waiter.error = DaemonRequestError(output.code, output.message)
            elif isinstance(output, wire.Blob):
                waiter.result = output
            elif output.fields.get("ok") is True:
                waiter.result = output.fields
            else:
                error = output.fields.get("error")
                fields = error if isinstance(error, dict) else {}
                waiter.error = DaemonRequestError(
                    str(fields.get("code", "internal")), str(fields.get("message", ""))
                )
            waiter.done.set()

    def _end(self, gone: DaemonGone) -> None:
        if self._retire(gone, is_closing=False):
            logger.warning(
                "freerun: %s; freerund stops a recording this process started on the connection",
                gone,
            )
        with contextlib.suppress(OSError):
            self._connection.close()


class PendingRequest:
    """A request that has been sent; `wait` returns its response."""

    def __init__(
        self, client: "DaemonClient", channel: Channel, op: str, request_id: int, deadline: float
    ) -> None:
        self.op = op
        self.id = request_id
        self._client = client
        self._channel = channel
        # The `time.monotonic` time at which `wait` gives up.
        self.deadline = deadline
        self.waiter = _Waiter()

    def wait(self) -> dict[str, object] | wire.Blob:
        """The response fields, or the blob for a blob response.

        Raises `DaemonRequestError` for an error response, `DaemonGone` when the connection
        ended first and `TimeoutError` at the deadline, after asking freerund to cancel a read
        or watch.
        """
        if not self.waiter.done.wait(max(0.0, self.deadline - time.monotonic())):
            self._channel.forget(self.id)
            if self.op in CANCELLABLE_OPS:
                with contextlib.suppress(DaemonError, TimeoutError):
                    self._client.send_cancel(self._channel, self.id)
            raise TimeoutError(f"freerund did not answer `{self.op}` in time")
        if self.waiter.error is not None:
            raise self.waiter.error
        if self.waiter.result is None:
            raise DaemonGone("no response")
        return self.waiter.result


class DaemonClient:
    """A client of the user's freerund, which it starts when none is running."""

    def __init__(self, settings: Settings, runtime_dir: Path) -> None:
        self._settings = settings
        self._runtime_dir = runtime_dir
        self._token = secrets.token_hex(8)
        self._keys = itertools.count(1)
        self._ids = itertools.count(1)
        # Guards the fields below; never held while a connection is made.
        self._lock = threading.Lock()
        # Held while a connection is made, which may download and start freerund.
        self._connecting = threading.Lock()
        self._channel: Channel | None = None
        self._is_released = False
        self.spawned: list[SpawnedDaemon] = []

    @classmethod
    def attach(
        cls, settings: Settings, *, runtime_dir: Path | None = None, may_start: bool = True
    ) -> "DaemonClient":
        """A client attached to the running daemon, or to one it starts.

        `runtime_dir` defaults to the per-user runtime folder. With `may_start` False it
        attaches only to a running daemon of this protocol, and raises `DaemonNotRunning` when
        there is none. Raises `DaemonUnsupported` off Windows, `DaemonRefused` when the endpoint
        in `daemon.json` fails the handshake, and `DaemonError` when no daemon could be started.
        """
        if sys.platform != "win32":
            raise DaemonUnsupported("freerund runs on Windows only for now")
        client = cls(settings, runtime_dir or default_runtime_dir())
        client.connect(may_start=may_start)
        return client

    @property
    def daemon_pid(self) -> int | None:
        """The process id of the daemon this client is connected to, if it is connected."""
        channel = self._channel
        return None if channel is None or channel.is_gone else channel.info.pid

    def submit(
        self,
        op: str,
        args: Mapping[str, object] | None = None,
        *,
        timeout_s: float,
        may_start: bool = True,
        connection: Channel | None = None,
    ) -> PendingRequest:
        """Sends request `op` with `args` and returns it pending, reconnecting first if needed.

        With `may_start` False a lost connection is only remade to a daemon that is still
        running; otherwise `DaemonError` is raised at once and no daemon is started or retired.
        `timeout_s` runs from when the connection is ready. With `connection`, the request goes
        on it or nowhere: `DaemonGone` is raised at once when it has ended.
        """
        channel = self._live_channel(may_start=may_start) if connection is None else connection
        deadline = time.monotonic() + timeout_s
        request_id = self._next_id(channel)
        fields: dict[str, object] = {**(args or {}), "v": 1, "id": request_id, "op": op}
        if op in DEDUPLICATED_OPS:
            fields["request_key"] = f"{self._token}-{next(self._keys)}"
        pending = PendingRequest(self, channel, op, request_id, deadline)
        channel.send(request_id, fields, pending.waiter, deadline)
        return pending

    def request(
        self,
        op: str,
        args: Mapping[str, object] | None = None,
        *,
        timeout_s: float,
        may_start: bool = True,
        connection: Channel | None = None,
    ) -> dict[str, object] | wire.Blob:
        """The response to `op`. An idempotent op is sent once more if the connection ends.

        `may_start` and `connection` are as for `submit`; with `connection` nothing is sent
        again.
        """
        deadline = time.monotonic() + timeout_s
        try:
            pending = self.submit(
                op, args, timeout_s=timeout_s, may_start=may_start, connection=connection
            )
            deadline = pending.deadline
            return pending.wait()
        except DaemonGone:
            if op not in IDEMPOTENT_OPS or connection is not None:
                raise
        remaining = max(0.0, deadline - time.monotonic())
        return self.submit(op, args, timeout_s=remaining, may_start=may_start).wait()

    def cancel(self, request_id: int, *, timeout_s: float = 2.0) -> bool:
        """Ends pending request `request_id` early; returns whether it was still pending.

        Never starts or installs a daemon: a request of a daemon that is gone has ended already.
        """
        result = self.request(
            "cancel", {"request_id": request_id}, timeout_s=timeout_s, may_start=False
        )
        return isinstance(result, dict) and result.get("found") is True

    def send_cancel(self, channel: Channel, request_id: int) -> None:
        """Sends `cancel` for `request_id` on `channel` without waiting for the answer."""
        cancel_id = self._next_id(channel)
        fields: dict[str, object] = {"v": 1, "id": cancel_id, "op": "cancel"}
        deadline = time.monotonic() + SEND_BUDGET_S
        channel.send(cancel_id, {**fields, "request_id": request_id}, None, deadline)

    def release(self) -> None:
        """Tells the daemon this client is done and closes the connection."""
        with self._lock:
            channel, self._channel = self._channel, None
            self._is_released = True
        if channel is None or channel.is_gone:
            return
        request_id = self._next_id(channel)
        deadline = time.monotonic() + RECONNECT_BUDGET_S
        pending = PendingRequest(self, channel, "release", request_id, deadline)
        try:
            fields: dict[str, object] = {"v": 1, "id": request_id, "op": "release"}
            channel.send(request_id, fields, pending.waiter, deadline)
            pending.wait()
        except (DaemonError, TimeoutError) as error:
            logger.debug("freerund release: %s", error)
        finally:
            channel.close()

    def _next_id(self, channel: Channel) -> int:
        """A request id from 1 to 4294967295 that no pending request on `channel` uses."""
        with self._lock:
            while True:
                request_id = next(self._ids) % (wire.MAX_ID + 1)
                if request_id != 0 and not channel.has_pending(request_id):
                    return request_id

    def connect(self, *, may_start: bool = True) -> Channel:
        """The open connection, remaking a lost one within `ATTACH_BUDGET_S`.

        `may_start` is as for `submit`; with it, a daemon is started, and downloaded first when
        needed, if none runs.
        """
        return self._live_channel(may_start=may_start, budget_s=ATTACH_BUDGET_S)

    def close(self, connection: Channel) -> None:
        """Closes `connection`, so freerund stops the recording it started.

        Requests still pending on it get `DaemonGone`, and the next request connects again.
        """
        with self._lock:
            if self._channel is connection:
                self._channel = None
        connection.close()

    def _live_channel(
        self, *, may_start: bool = True, budget_s: float = RECONNECT_BUDGET_S
    ) -> Channel:
        """The current connection, or a new one made within `budget_s`.

        One connection is made at a time, under `_connecting` and without `_lock`. Only a
        request that needs a connection waits for it, since none is open meanwhile.
        """
        with self._connecting:
            with self._lock:
                channel = self._open_channel()
            if channel is not None:
                return channel
            channel = self._connect(time.monotonic() + budget_s, may_start=may_start)
            with self._lock:
                if not self._is_released:
                    self._channel = channel
                    return channel
            channel.close()
            raise DaemonError("this client has released freerund")

    def _open_channel(self) -> Channel | None:
        """The current connection while it is open; the caller holds `_lock`."""
        if self._is_released:
            raise DaemonError("this client has released freerund")
        channel = self._channel
        return None if channel is None or channel.is_gone else channel

    def _connect(self, deadline: float, *, may_start: bool = True) -> Channel:
        """A connection to a daemon of this protocol version, starting one when needed.

        With `may_start` False it connects only to a running daemon that `daemon.json`
        describes and that speaks this protocol; it never starts or retires one, and never
        downloads freerund. Time spent downloading it before a start extends `deadline`. Raises
        `DaemonUnreachable` when a daemon may run that it cannot use, `DaemonRefused` when one
        fails the handshake, and `DaemonNotRunning` when none runs and it may not start one.
        """
        retired: set[str] = set()
        spawns = 0
        daemon_path: Path | None = None
        unusable = None
        while True:
            try:
                info, problem = DaemonInfo.read(self._runtime_dir), None
            except DaemonUnreachable as error:
                info, problem = None, error.reason
            if info is not None and info.endpoint not in retired:
                channel, problem = self._open(info, deadline, retired, may_retire=may_start)
                if channel is not None:
                    return channel
            unusable = problem or unusable
            if not may_start:
                if problem is not None:
                    raise DaemonUnreachable(problem)
                raise DaemonNotRunning(f"freerund is not running in {self._runtime_dir}")
            if spawns >= SPAWN_ATTEMPTS or time.monotonic() >= deadline:
                if unusable is not None:
                    raise DaemonUnreachable(unusable)
                raise DaemonError(f"freerund did not start in {self._runtime_dir}")
            if daemon_path is None:
                started = time.monotonic()
                daemon_path = ensure_daemon(self._settings)
                deadline += time.monotonic() - started
            spawns += 1
            self.spawned.append(spawn_daemon(daemon_path, self._runtime_dir, deadline, spawns))

    def _open(
        self, info: DaemonInfo, deadline: float, retired: set[str], *, may_retire: bool = True
    ) -> tuple[Channel | None, str | None]:
        """A channel to the daemon `info` describes, or None and why it could not be used.

        The reason is None when no pipe has the name `info` gives, so no daemon runs there, and
        after a daemon of another protocol version was retired. Otherwise it says why the daemon
        that runs there could not be used: it may still be recording. A daemon of another
        protocol version is retired only when `may_retire` is true.
        """
        try:
            connection = daemon_pipe.open_pipe(info.endpoint, deadline)
        except DaemonGone:
            return None, None
        except TimeoutError:
            return None, "its pipe stayed busy"
        except OSError as error:
            return None, f"its pipe could not be opened: {error}"
        try:
            return self._attach_to(connection, info, deadline, retired, may_retire=may_retire)
        except BaseException:
            connection.close()
            raise

    def _attach_to(
        self,
        connection: Connection,
        info: DaemonInfo,
        deadline: float,
        retired: set[str],
        *,
        may_retire: bool,
    ) -> tuple[Channel | None, str | None]:
        """`_open` once the pipe is open: the handshake and `hello` on `connection`.

        Closes `connection` unless it returns a channel on it. A handshake that fails its proof
        raises `DaemonRefused`.
        """
        problem = None
        try:
            handshake_deadline = min(deadline, time.monotonic() + HANDSHAKE_TIMEOUT_S)
            daemon_pipe.handshake(connection, info.key, handshake_deadline)
            hello = daemon_pipe.call(connection, {"v": 1, "id": 0, "op": "hello"}, deadline)
            if hello.get("protocol") == PROTOCOL_VERSION:
                return Channel(connection, info), None
            problem = (
                f"it speaks protocol {hello.get('protocol')!r}, and this plugin speaks "
                f"{PROTOCOL_VERSION}"
            )
            if may_retire:
                logger.info("freerund speaks protocol %r; restarting it", hello.get("protocol"))
                retired.add(info.endpoint)
                daemon_pipe.retire(connection, f"{self._token}-retire", deadline)
                problem = None
        except TimeoutError:
            problem = "it did not answer in time"
        except DaemonGone as error:
            problem = f"it ended the connection: {error}"
        except wire.WireError as error:
            problem = f"it broke the wire format: {error}"
        connection.close()
        return None, problem
