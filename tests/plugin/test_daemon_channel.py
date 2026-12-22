"""Tests for one connection to freerund: closing it, and writes that end at their deadline."""

import json
import queue
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from freerun.plugin import daemon, daemon_pipe, wire
from freerun.plugin.budget import Limits
from freerun.plugin.consent import Consent
from freerun.plugin.daemon import (
    DaemonClient,
    DaemonGone,
    DaemonInfo,
    NotEncoded,
    NotSentGone,
    NotSentLate,
)
from freerun.plugin.live import LiveTools
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import LocalTurn, approve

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
        self._hung_up = False

    def poll(self, timeout: float = 0.0) -> bool:
        if self._hung_up:
            return True
        if self._held is None:
            try:
                self._held = self.replies.get(timeout=max(timeout, 0.0))
            except queue.Empty:
                return False
        return True

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        if self._hung_up or (self._held is None and not self.poll(1.0)):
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

    def hang_up(self) -> None:
        """Closes freerund's end: the reader's next read ends the connection."""
        self._hung_up = True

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
    stopping, errors = in_thread(
        lambda: client.request(
            "stop", {}, timeout_s=SHORT_S, may_start=False, connection=connection
        )
    )
    stopping.join(WAIT_S / 2)
    assert not stopping.is_alive(), "the write outlived its deadline"
    assert [type(error) for error in errors] == [TimeoutError]
    assert connection.is_gone
    assert pipe.closed.is_set()


class MidReceivePipe(HeldPipe):
    """A pipe whose reader is inside `recv_bytes` until the test lets the answer through."""

    def __init__(self) -> None:
        super().__init__()
        self.answers = False
        self.receiving = threading.Event()
        self.deliver = threading.Event()
        self.ids: list[object] = []

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        message = wire.decode(buf)
        assert isinstance(message, wire.Control)
        self.ids.append(message.fields["id"])
        self.replies.put(b"")

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        self.receiving.set()
        assert self.deliver.wait(WAIT_S)
        self._held = None
        answer = {"v": 1, "id": self.ids[0], "ok": True, "recording_id": "ab"}
        return wire.encode(wire.Control(answer))


def test_an_answer_being_received_when_close_begins_is_not_delivered(tmp_path: Path) -> None:
    pipe = MidReceivePipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    pending = client.submit("status", {}, timeout_s=WAIT_S, may_start=False)
    assert pipe.receiving.wait(WAIT_S)
    closing, _ = in_thread(lambda: client.close(connection))
    wait_until(lambda: connection.is_gone)
    pipe.deliver.set()
    closing.join(WAIT_S)
    assert not closing.is_alive()
    with pytest.raises(DaemonGone):
        pending.wait()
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


class FirstWriteStuckPipe(HeldPipe):
    """A pipe whose first write is not taken until its deadline; later writes go through."""

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        self.writes += 1
        if self.writes == 1:
            self.writing.set()
            time.sleep(max(0.0, deadline - time.monotonic()))
            raise TimeoutError("freerund did not take the message in time")
        super().send_bytes_by(buf, deadline)


def wait_until(condition: Callable[[], bool]) -> None:
    """Returns once `condition` holds; fails the test after `WAIT_S`."""
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.005)


def in_thread(target: Callable[[], object]) -> tuple[threading.Thread, list[BaseException]]:
    """`target` running on a thread of its own, and the error it raised, once it has."""
    errors: list[BaseException] = []

    def run() -> None:
        try:
            target()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def test_a_request_queued_behind_a_write_is_not_sent_once_the_connection_closes(
    tmp_path: Path,
) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    pipe.takes.clear()
    marking, _ = in_thread(lambda: client.request("mark", {}, timeout_s=WAIT_S, may_start=False))
    assert pipe.writing.wait(WAIT_S)
    stop = lambda: client.request("stop", {}, timeout_s=WAIT_S, connection=connection)  # noqa: E731
    stopping, stop_errors = in_thread(stop)
    wait_until(lambda: len(connection._waiters) == 2)
    time.sleep(SHORT_S)
    closing, _ = in_thread(lambda: client.close(connection))
    wait_until(lambda: connection.is_gone)
    pipe.takes.set()
    for thread in (marking, stopping, closing):
        thread.join(WAIT_S)
        assert not thread.is_alive()
    assert pipe.sent == ["mark"]
    assert len(stop_errors) == 1
    assert isinstance(stop_errors[0], NotSentGone)


def test_a_write_that_fails_retires_the_connection_before_the_next_request_is_written(
    tmp_path: Path,
) -> None:
    pipe = FirstWriteStuckPipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    close = connection.close

    def close_once_stop_had_its_chance() -> None:
        time.sleep(SHORT_S)
        close()

    connection.close = close_once_stop_had_its_chance  # type: ignore[method-assign]
    stop = lambda: client.request("stop", {}, timeout_s=WAIT_S, connection=connection)  # noqa: E731
    marking, mark_errors = in_thread(
        lambda: client.request("mark", {}, timeout_s=SHORT_S, connection=connection)
    )
    assert pipe.writing.wait(WAIT_S)
    stopping, stop_errors = in_thread(stop)
    for thread in (marking, stopping):
        thread.join(WAIT_S)
        assert not thread.is_alive()
    assert pipe.sent == []
    assert [type(error) for error in mark_errors] == [TimeoutError]
    assert len(stop_errors) == 1
    assert isinstance(stop_errors[0], NotSentGone)
    assert connection.is_gone


def test_a_request_whose_deadline_has_passed_sends_nothing(tmp_path: Path) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    with pytest.raises(NotSentLate):
        client.request("stop", {}, timeout_s=0.0, connection=connection)
    assert pipe.sent == []
    assert not connection.is_gone
    assert client.request("stop", {}, timeout_s=WAIT_S, connection=connection) == {
        "v": 1,
        "id": 2,
        "ok": True,
    }


@pytest.mark.parametrize("label", ["\ud800", "x" * (wire.MAX_CONTROL_BYTES + 1)])
def test_a_request_that_cannot_be_encoded_sends_nothing_and_keeps_the_connection(
    tmp_path: Path, label: str
) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    with pytest.raises(NotEncoded):
        client.request("mark", {"label": label}, timeout_s=WAIT_S, connection=connection)
    assert pipe.sent == []
    assert not connection.is_gone


class CancelledByCloseErrors(HeldPipe):
    """A pipe whose write ends only when the pipe is closed, as a cancelled write does."""

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        self.writing.set()
        assert self.closed.wait(WAIT_S)
        raise TimeoutError("freerund did not take the message in time")


def test_a_write_cut_short_because_freerund_hung_up_says_the_connection_ended(
    tmp_path: Path,
) -> None:
    pipe = CancelledByCloseErrors()
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    marking, errors = in_thread(
        lambda: client.request("mark", {}, timeout_s=WAIT_S, connection=connection)
    )
    assert pipe.writing.wait(WAIT_S)
    pipe.hang_up()
    marking.join(WAIT_S)
    assert not marking.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], DaemonGone)
    assert "freerund closed the connection" in str(errors[0])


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


def test_a_close_while_a_write_is_being_issued_cancels_it(
    unread_pipe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _winapi  # noqa: PLC0415

    write_file = _winapi.WriteFile
    issued, publish = threading.Event(), threading.Event()

    def write_then_wait(*args: object, **kwargs: object) -> object:
        result = write_file(*args, **kwargs)
        issued.set()
        assert publish.wait(WAIT_S)
        return result

    monkeypatch.setattr(_winapi, "WriteFile", write_then_wait)
    pipe = daemon_pipe.open_pipe(unread_pipe, time.monotonic() + WAIT_S)
    writing, errors = in_thread(lambda: pipe.send_bytes_by(bytes(1 << 20), time.monotonic() + 60.0))
    assert issued.wait(WAIT_S)
    began = time.monotonic()
    closing, _ = in_thread(pipe.close)
    time.sleep(SHORT_S)
    publish.set()
    closing.join(WAIT_S)
    writing.join(WAIT_S)
    assert not closing.is_alive()
    assert not writing.is_alive()
    assert time.monotonic() - began < WAIT_S / 2
    assert [type(error) for error in errors] == [TimeoutError]


def test_a_pipe_that_is_closing_refuses_a_write_unsent(unread_pipe: str) -> None:
    pipe = daemon_pipe.open_pipe(unread_pipe, time.monotonic() + WAIT_S)
    pipe.close()
    with pytest.raises(NotSentGone):
        pipe.send_bytes_by(b"{}", time.monotonic() + WAIT_S)


@pytest.mark.parametrize("target", ["monitor:\ud800", "monitor:" + "1" * wire.MAX_CONTROL_BYTES])
def test_a_start_that_cannot_be_encoded_keeps_the_recording_and_the_connection(
    tmp_path: Path, target: str
) -> None:
    pipe = HeldPipe()
    client = client_on(pipe, tmp_path)
    consent = Consent(LocalTurn())
    approve(consent, "conversation-1", "session-1")
    tools = LiveTools(Settings(), RouteTable(), Limits(), consent, attach=lambda *_, **__: client)
    ids = {"conversation_id": "conversation-1", "session_id": "session-1"}
    assert "error" not in json.loads(tools.start({}, **ids))
    failed = json.loads(tools.start({"target": target}, **ids))
    assert failed["code"] == "bad_request"
    assert "could not encode `start`" in failed["error"]
    assert pipe.sent == ["start"]
    assert not pipe.closed.is_set()
    assert tools._ownership.is_held()
    assert tools._ownership.answers_to("conversation-1")
