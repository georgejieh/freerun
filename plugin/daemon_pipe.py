"""One connection to freerund: opening its pipe, waiting for messages, and the attach handshake.

The pipe is opened here rather than through `multiprocessing.connection.Client`, for two
reasons. `Client` retries for up to 20 seconds, longer than the plugin's reconnect budget, and it
lets the server impersonate the plugin's user. Opening the pipe with `SECURITY_SQOS_PRESENT |
SECURITY_IDENTIFICATION` lets a server that took the pipe's name learn who connected, and
nothing more. `_winapi` and the `PipeConnection` constructor are private CPython interfaces;
each new Python release is checked against them.

The handshake: freerund sends a fresh nonce; the plugin answers with its own nonce and
HMAC-SHA256(key, server nonce || client nonce); freerund answers HMAC-SHA256(key, client nonce
|| server nonce), which the plugin compares in constant time. Either side drops the connection
on a mismatch, so neither sends a request to a peer that does not hold the key in `daemon.json`.
"""

import contextlib
import hashlib
import hmac
import math
import secrets
import sys
import threading
import time
from collections.abc import Callable
from typing import Protocol

from . import wire

NONCE_BYTES = 32
PROOF_BYTES = 32
# The largest message freerund sends: a chunk header and 256 KiB of data.
MAX_MESSAGE_BYTES = wire.MAX_CHUNK_DATA_BYTES + wire.CHUNK_HEADER_BYTES
# ERROR_BROKEN_PIPE, ERROR_NO_DATA and ERROR_PIPE_NOT_CONNECTED: the other end has gone.
DISCONNECTED_ERRORS = frozenset({109, 232, 233})
_ERROR_FILE_NOT_FOUND = 2
_ERROR_SEM_TIMEOUT = 121
_ERROR_PIPE_BUSY = 231
_SECURITY_SQOS_PRESENT = 0x0010_0000
_SECURITY_IDENTIFICATION = 0x0001_0000


class DaemonError(Exception):
    """freerund could not be reached or used."""


class DaemonGone(DaemonError):  # noqa: N818 (the name says what happened)
    """The connection to freerund ended, or there was no daemon at the endpoint."""


class NotSent(DaemonError):  # noqa: N818 (the name says what happened)
    """freerun wrote no part of a request, so freerund never saw it."""


class NotSentGone(NotSent, DaemonGone):
    """The connection had ended or was closing before the request was written."""


class NotSentLate(NotSent, TimeoutError):  # noqa: N818 (the name says what happened)
    """The request's deadline passed before it could be written."""


class NotEncoded(NotSent):
    """The request breaks the wire format, so it could not be written."""


class DaemonRefused(DaemonError):  # noqa: N818 (the name says what happened)
    """The endpoint did not prove it holds the key, so nothing was sent to it."""


class Connection(Protocol):
    """The parts of `multiprocessing.connection.PipeConnection` the client uses."""

    def poll(self, timeout: float = 0.0) -> bool:
        """Whether a message can be read, waiting up to `timeout` seconds."""
        ...

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        """One whole message."""
        ...

    def send_bytes(self, buf: bytes) -> None:
        """Writes one whole message."""
        ...

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        """Writes one whole message by `deadline`, a `time.monotonic` time.

        Raises `TimeoutError` when the other end has not taken it by then; part of it may have
        been written, so the connection must be closed. Raises `NotSent` when nothing was
        written.
        """
        ...

    def close(self) -> None:
        """Ends a write in progress and closes the handle."""
        ...


def is_disconnect(error: BaseException) -> bool:
    """Whether `error` from a pipe call means the other end has gone."""
    if isinstance(error, EOFError | BrokenPipeError):
        return True
    return isinstance(error, OSError) and getattr(error, "winerror", None) in DISCONNECTED_ERRORS


def poll_until(
    connection: Connection, deadline: float, clock: Callable[[], float] = time.monotonic
) -> bool:
    """Whether a message is ready before `deadline`, a time on `clock`.

    `poll` waits in whole milliseconds and can return early or late, so the clock is read again
    after every poll: the wait continues until the deadline itself has passed, and a message
    seen only after it counts as late. A reader that polls again still finds that message.
    """
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        if connection.poll(remaining):
            return clock() <= deadline


def client_proof(key: bytes, server_nonce: bytes, client_nonce: bytes) -> bytes:
    """HMAC-SHA256(key, server nonce || client nonce), which the plugin sends."""
    return hmac.new(key, server_nonce + client_nonce, hashlib.sha256).digest()


def server_proof(key: bytes, server_nonce: bytes, client_nonce: bytes) -> bytes:
    """HMAC-SHA256(key, client nonce || server nonce), which freerund must send back."""
    return hmac.new(key, client_nonce + server_nonce, hashlib.sha256).digest()


def receive_control(connection: Connection, deadline: float) -> dict[str, object]:
    """The fields of the next message, which must be a control message, by `deadline`."""
    if not poll_until(connection, deadline):
        raise TimeoutError("freerund sent nothing in time")
    message = wire.decode(connection.recv_bytes(MAX_MESSAGE_BYTES))
    if not isinstance(message, wire.Control):
        raise wire.WireError("bad_control", "a chunk where a control message was due")
    return message.fields


def _hex_field(fields: dict[str, object], name: str, length: int) -> bytes:
    """Field `name` as `length` bytes written in hexadecimal; refuses anything else."""
    text = fields.get(name)
    try:
        value = bytes.fromhex(text) if isinstance(text, str) else b""
    except ValueError:
        value = b""
    if len(value) != length:
        raise DaemonRefused(f"the handshake's `{name}` is not {length} bytes of hex")
    return value


def handshake(connection: Connection, key: bytes, deadline: float) -> None:
    """Runs the plugin's side of the attach handshake; returns once freerund has proved itself.

    Raises `DaemonRefused` when the peer's messages or proof are wrong, `TimeoutError` when they
    are late, and `DaemonGone` when the connection ends first.
    """
    try:
        challenge = receive_control(connection, deadline)
        if challenge.get("op") != "challenge":
            raise DaemonRefused("the endpoint did not start the handshake")
        server_nonce = _hex_field(challenge, "nonce", NONCE_BYTES)
        client_nonce = secrets.token_bytes(NONCE_BYTES)
        answer = {
            "v": 1,
            "id": 0,
            "op": "answer",
            "nonce": client_nonce.hex(),
            "proof": client_proof(key, server_nonce, client_nonce).hex(),
        }
        connection.send_bytes(wire.encode(wire.Control(answer)))
        reply = receive_control(connection, deadline)
    except TimeoutError:
        raise TimeoutError("the endpoint did not finish the handshake in time") from None
    except wire.WireError as error:
        raise DaemonRefused(f"the endpoint broke the handshake: {error}") from None
    except (EOFError, OSError) as error:
        raise DaemonGone(f"the connection ended during the handshake: {error}") from None
    if reply.get("ok") is not True:
        raise DaemonRefused(f"freerund refused the handshake: {reply.get('error')}")
    proof = _hex_field(reply, "proof", PROOF_BYTES)
    if not hmac.compare_digest(proof, server_proof(key, server_nonce, client_nonce)):
        raise DaemonRefused("the endpoint does not hold the key in daemon.json")


def open_pipe(endpoint: str, deadline: float) -> Connection:
    """A message-mode connection to the pipe `endpoint`, opened by `deadline`.

    Raises `DaemonGone` when no pipe has that name and `TimeoutError` when every instance stayed
    busy until the deadline.
    """
    if sys.platform != "win32":
        raise DaemonError("freerund's pipe exists on Windows only")
    import _winapi  # noqa: PLC0415
    from multiprocessing.connection import PipeConnection  # noqa: PLC0415

    while True:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise TimeoutError(f"{endpoint} stayed busy")
        try:
            _winapi.WaitNamedPipe(endpoint, remaining_ms)
            handle = _winapi.CreateFile(
                endpoint,
                _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                0,
                _winapi.NULL,
                _winapi.OPEN_EXISTING,
                _winapi.FILE_FLAG_OVERLAPPED | _SECURITY_SQOS_PRESENT | _SECURITY_IDENTIFICATION,
                _winapi.NULL,
            )
        except OSError as error:
            if error.winerror == _ERROR_PIPE_BUSY:
                continue
            if error.winerror == _ERROR_FILE_NOT_FOUND:
                raise DaemonGone(f"no daemon listens on {endpoint}") from None
            if error.winerror == _ERROR_SEM_TIMEOUT:
                raise TimeoutError(f"{endpoint} stayed busy") from None
            raise
        try:
            _winapi.SetNamedPipeHandleState(handle, _winapi.PIPE_READMODE_MESSAGE, None, None)
        except OSError:
            _winapi.CloseHandle(handle)
            raise
        return Pipe(PipeConnection(handle))


class Handle(Connection, Protocol):
    """A connection over an OS handle, which `Pipe` writes to directly."""

    def fileno(self) -> int:
        """The pipe handle."""
        ...


class Pipe:
    """A client end of freerund's pipe whose writes end at a deadline.

    Reads go through the `PipeConnection` it wraps. `send_bytes_by` writes with an overlapped
    `WriteFile` and cancels the write when the deadline passes, since `PipeConnection` waits
    for a write without limit. A write is issued and published under the same lock `close`
    takes to mark the pipe closing, so `close` either sees the write and cancels it, or comes
    first and the write is refused. `close` then waits for a write in progress to finish before
    the handle is closed, so no write uses a closed handle.
    """

    def __init__(self, connection: Handle) -> None:
        self._connection = connection
        # Held while a write runs; `close` takes it before closing the handle.
        self._write_lock = threading.Lock()
        # Guards the fields below.
        self._lock = threading.Lock()
        self._writing: object | None = None
        self._is_closing = False

    def poll(self, timeout: float = 0.0) -> bool:
        """Whether a message can be read, waiting up to `timeout` seconds."""
        return self._connection.poll(timeout)

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        """One whole message."""
        return self._connection.recv_bytes(maxlength)

    def send_bytes(self, buf: bytes) -> None:
        """Writes one whole message, waiting as long as that takes."""
        with self._write_lock:
            self._connection.send_bytes(buf)

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        """Writes one whole message by `deadline`; see `Connection.send_bytes_by`.

        Raises `NotSentGone` when the pipe is closing, before anything is written.
        """
        import _winapi  # noqa: PLC0415

        with self._write_lock:
            with self._lock:
                if self._is_closing:
                    raise NotSentGone("freerun closed the connection to freerund")
                handle = self._connection.fileno()
                overlapped, error = _winapi.WriteFile(handle, buf, overlapped=True)
                self._writing = overlapped
            try:
                if error == _winapi.ERROR_IO_PENDING:
                    wait_ms = max(0, math.ceil((deadline - time.monotonic()) * 1000))
                    if _winapi.WaitForSingleObject(overlapped.event, wait_ms) != (
                        _winapi.WAIT_OBJECT_0
                    ):
                        overlapped.cancel()
                written, error = overlapped.GetOverlappedResult(True)  # noqa: FBT003
            finally:
                with self._lock:
                    self._writing = None
        if error == _winapi.ERROR_OPERATION_ABORTED:
            raise TimeoutError("freerund did not take the message in time")
        if error != 0 or written != len(buf):
            raise BrokenPipeError(f"the pipe took {written} of {len(buf)} bytes")

    def close(self) -> None:
        """Refuses later writes, cancels a write in progress, and closes the handle once it ends.

        The handle is closed even when the cancel fails.
        """
        try:
            with self._lock:
                self._is_closing = True
                if self._writing is not None:
                    self._writing.cancel()  # type: ignore[attr-defined]
        finally:
            with self._write_lock:
                self._connection.close()


def call(connection: Connection, fields: dict[str, object], deadline: float) -> dict[str, object]:
    """Sends one request on a connection that has no reader thread yet and returns the reply."""
    try:
        connection.send_bytes(wire.encode(wire.Control(fields)))
        return receive_control(connection, deadline)
    except (EOFError, OSError) as error:
        if isinstance(error, TimeoutError):
            raise
        raise DaemonGone(f"the connection ended: {error}") from None


def retire(connection: Connection, request_key: str, deadline: float) -> None:
    """Asks a daemon of another protocol version to shut down and waits until it has gone."""
    shutdown = {"v": 1, "id": 0, "op": "shutdown", "request_key": request_key}
    with contextlib.suppress(DaemonGone, TimeoutError, wire.WireError):
        call(connection, shutdown, deadline)
    with contextlib.suppress(EOFError, OSError):
        while poll_until(connection, deadline):
            connection.recv_bytes(MAX_MESSAGE_BYTES)
