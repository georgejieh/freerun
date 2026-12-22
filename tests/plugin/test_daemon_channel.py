"""Tests for one connection to freerund: closing it, and writes that end at their deadline."""

import queue
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from freerun.plugin import daemon, daemon_pipe, wire
from freerun.plugin.daemon import DaemonClient, DaemonGone, DaemonInfo
from freerun.plugin.settings import Settings

WAIT_S = 5.0
# A deadline far shorter than `WAIT_S`, so a request that waits for something else is seen.
SHORT_S = 0.2


class HeldPipe:
    """freerund's end of a connection, held by the test.

    Each request is answered with `ok` unless `answers` is false; the test then puts answers in
    `replies` itself. A write waits while `takes` is clear, as one does when freerund stops
    reading, until its deadline.
    """

    def __init__(self) -> None:
        self.replies: queue.Queue[bytes] = queue.Queue()
        self.sent: list[str] = []
        self.answers = True
        self.takes = threading.Event()
        self.takes.set()
        self.writing = threading.Event()
        self.closed = threading.Event()
        self._held: bytes | None = None

    def poll(self, timeout: float = 0.0) -> bool:
        if self._held is None:
            try:
                self._held = self.replies.get(timeout=max(timeout, 0.0))
            except queue.Empty:
                return False
        return True

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        if self._held is None and not self.poll(1.0):
            raise EOFError
        message, self._held = self._held, None
        assert message is not None
        return message

    def send_bytes(self, buf: bytes) -> None:
        self.send_bytes_by(buf, time.monotonic() + WAIT_S)

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        self.writing.set()
        if not self.takes.wait(max(0.0, deadline - time.monotonic())):
            raise TimeoutError("freerund did not take the message in time")
        fields = wire.decode(buf)
        assert isinstance(fields, wire.Control)
        self.sent.append(str(fields.fields["op"]))
        if self.answers:
            self.answer(fields.fields["id"], {"ok": True})

    def answer(self, request_id: object, fields: dict[str, object]) -> None:
        self.reply(wire.Control({"v": 1, "id": request_id, **fields}))

    def reply(self, message: wire.Control | wire.Chunk) -> None:
        self.replies.put(wire.encode(message))

    def close(self) -> None:
        self.closed.set()


def client_on(pipe: HeldPipe, tmp_path: Path) -> DaemonClient:
    client = DaemonClient(Settings(), tmp_path)
    client._channel = daemon.Channel(pipe, DaemonInfo(pid=1, endpoint="fake", key=bytes(32)))
    return client


def test_close_returns_once_the_pipe_handle_is_closed(tmp_path: Path) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    client.close(connection)
    assert pipe.closed.is_set()
    assert connection.is_gone


def control_after_close(pipe: HeldPipe, request_id: int) -> None:
    pipe.answer(request_id, {"ok": True, "recording_id": "ab"})


def blob_trailer_after_close(pipe: HeldPipe, request_id: int) -> None:
    pipe.reply(wire.Control({"v": 1, "id": request_id, "end": True, "bytes_sent": 2,
                             "stopped": False}))  # fmt: skip


@pytest.mark.parametrize("late", [control_after_close, blob_trailer_after_close])
def test_a_closed_connection_delivers_no_answer_that_arrives_later(
    tmp_path: Path, late: Callable[[HeldPipe, int], None]
) -> None:
    pipe = HeldPipe()
    pipe.answers = False
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    pending = client.submit("watch", {"seconds": 5}, timeout_s=WAIT_S, may_start=False)
    if late is blob_trailer_after_close:
        header = {"ok": True, "total_bytes": 2, "chunks": 1, "content_type": "application/json"}
        pipe.answer(pending.id, header)
        pipe.reply(wire.Chunk(pending.id, 0, b"{}"))
        time.sleep(SHORT_S)
    client.close(connection)
    late(pipe, pending.id)
    time.sleep(SHORT_S)
    with pytest.raises(DaemonGone):
        pending.wait()


def test_a_write_freerund_does_not_take_ends_at_the_deadline_and_closes_the_connection(
    tmp_path: Path,
) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    pipe.takes.clear()
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        client.request("stop", {}, timeout_s=SHORT_S, may_start=False, connection=connection)
    assert time.monotonic() - began < WAIT_S / 2
    assert connection.is_gone
    assert pipe.closed.is_set()


def test_a_request_waits_for_another_requests_write_no_longer_than_its_deadline(
    tmp_path: Path,
) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    client.connect(may_start=False)
    pipe.takes.clear()
    writing = threading.Thread(
        target=lambda: client.request("mark", {}, timeout_s=WAIT_S, may_start=False)
    )
    writing.start()
    assert pipe.writing.wait(WAIT_S)
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        client.request("status", {}, timeout_s=SHORT_S, may_start=False)
    assert time.monotonic() - began < WAIT_S / 2
    pipe.takes.set()
    writing.join(WAIT_S)
    assert pipe.sent == ["mark"]


@pytest.fixture
def unread_pipe() -> Iterator[str]:
    """The name of a pipe whose server end never reads, with a 4 KiB buffer."""
    if sys.platform != "win32":
        pytest.skip("named pipes are tested on Windows")
    import _winapi  # noqa: PLC0415

    name = rf"\\.\pipe\freerun-test-{secrets.token_hex(8)}"
    server = _winapi.CreateNamedPipe(
        name,
        _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED,
        _winapi.PIPE_TYPE_MESSAGE | _winapi.PIPE_READMODE_MESSAGE | _winapi.PIPE_WAIT,
        1,
        4096,
        4096,
        0,
        _winapi.NULL,
    )
    yield name
    _winapi.CloseHandle(server)


def test_a_pipe_write_that_is_not_read_ends_at_its_deadline(unread_pipe: str) -> None:
    pipe = daemon_pipe.open_pipe(unread_pipe, time.monotonic() + WAIT_S)
    try:
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            pipe.send_bytes_by(bytes(1 << 20), began + SHORT_S)
        assert time.monotonic() - began < WAIT_S / 2
    finally:
        pipe.close()


def test_closing_a_pipe_ends_a_write_in_progress(unread_pipe: str) -> None:
    pipe = daemon_pipe.open_pipe(unread_pipe, time.monotonic() + WAIT_S)
    errors: list[BaseException] = []

    def write() -> None:
        try:
            pipe.send_bytes_by(bytes(1 << 20), time.monotonic() + 60.0)
        except (TimeoutError, OSError) as error:
            errors.append(error)

    writing = threading.Thread(target=write)
    writing.start()
    time.sleep(SHORT_S)
    began = time.monotonic()
    pipe.close()
    writing.join(WAIT_S)
    assert not writing.is_alive()
    assert time.monotonic() - began < WAIT_S / 2
    assert len(errors) == 1
