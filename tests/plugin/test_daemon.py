"""Tests for the freerund client, most against the debug build of the daemon.

Tests marked `native` run the binary `cargo build` writes to `native/target/debug`; they skip
when it is missing or the platform is not Windows, and fail when it is missing in CI on Windows.
Every daemon a test starts is stopped when the test ends.
"""

import base64
import contextlib
import json
import os
import secrets
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from multiprocessing.connection import Listener
from pathlib import Path

import pytest
from freerun.plugin import daemon, daemon_pipe, wire
from freerun.plugin.daemon import (
    DaemonClient,
    DaemonError,
    DaemonGone,
    DaemonInfo,
    DaemonNotRunning,
    DaemonRefused,
    DaemonRequestError,
    DaemonUnreachable,
    DaemonUnsupported,
)
from freerun.plugin.install_error import InstallError
from freerun.plugin.live_read import parse_read_blob, to_live_read
from freerun.plugin.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
WAIT_S = 10.0


def start_test_pattern(client: DaemonClient) -> None:
    """Starts a recording of the debug build's test pattern, with system audio."""
    started = client.request(
        "start", {"target": "test_pattern", "audio_sources": ["system"]}, timeout_s=WAIT_S
    )
    assert started["ok"] is True


class Daemons:
    """Starts daemons and clients for one test and stops all of them afterwards."""

    def __init__(self, settings: Settings, runtime_dir: Path) -> None:
        self.settings = settings
        self.runtime_dir = runtime_dir
        self.processes: list[subprocess.Popen[bytes]] = []
        self.clients: list[DaemonClient] = []

    def attach(self) -> DaemonClient:
        client = DaemonClient.attach(self.settings, runtime_dir=self.runtime_dir)
        self.clients.append(client)
        return client

    def serve(self, *arguments: str) -> subprocess.Popen[bytes]:
        """Runs `freerund serve` for the runtime folder; returns once it is ready or has exited."""
        command = [str(self.settings.daemon_path), "serve", "--runtime-dir", str(self.runtime_dir)]
        process = subprocess.Popen(
            [*command, *arguments], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        self.processes.append(process)
        assert process.stdout is not None
        process.stdout.readline()
        return process

    def info(self) -> DaemonInfo:
        info = DaemonInfo.read(self.runtime_dir)
        assert info is not None, "no daemon.json"
        return info

    def stop_all(self) -> None:
        for client in self.clients:
            client.release()
            self.processes.extend(client.spawned)
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait(WAIT_S)


@pytest.fixture
def daemons(native_settings: Settings, tmp_path: Path) -> Iterator[Daemons]:
    started = Daemons(native_settings, tmp_path / "runtime")
    yield started
    started.stop_all()


def raw_connection(info: DaemonInfo) -> daemon_pipe.Connection:
    return daemon_pipe.open_pipe(info.endpoint, time.monotonic() + WAIT_S)


def receive(connection: daemon_pipe.Connection) -> wire.Control | wire.Chunk:
    """The next message, which must come within `WAIT_S`."""
    assert daemon_pipe.poll_until(connection, time.monotonic() + WAIT_S), "nothing arrived"
    return wire.decode(connection.recv_bytes(daemon_pipe.MAX_MESSAGE_BYTES))


def answer(server_nonce_hex: str, key: bytes) -> bytes:
    """A correct handshake answer for `server_nonce_hex`."""
    server_nonce = bytes.fromhex(server_nonce_hex)
    client_nonce = secrets.token_bytes(32)
    proof = daemon_pipe.client_proof(key, server_nonce, client_nonce)
    fields = {"v": 1, "id": 0, "op": "answer", "nonce": client_nonce.hex(), "proof": proof.hex()}
    return wire.encode(wire.Control(fields))


def assert_dropped(connection: daemon_pipe.Connection) -> list[dict[str, object]]:
    """Reads until the daemon closes the connection; returns the control messages it sent."""
    controls = []
    with pytest.raises((EOFError, OSError)):
        while True:
            message = receive(connection)
            if isinstance(message, wire.Control):
                controls.append(message.fields)
    return controls


def authenticated(info: DaemonInfo) -> daemon_pipe.Connection:
    connection = raw_connection(info)
    daemon_pipe.handshake(connection, info.key, time.monotonic() + WAIT_S)
    return connection


def request_fields(message_id: int, op: str, **arguments: object) -> bytes:
    return wire.encode(wire.Control({"v": 1, "id": message_id, "op": op, **arguments}))


def test_daemon_info_reads_a_valid_file_and_tells_a_missing_one_from_a_broken_one(
    tmp_path: Path,
) -> None:
    info_file = tmp_path / "daemon.json"
    fields = {"pid": 7, "endpoint": r"\\.\pipe\freerun-x", "key": "ab" * 32, "protocol": 1}
    info_file.write_text(json.dumps(fields))
    assert DaemonInfo.read(tmp_path) == DaemonInfo(7, r"\\.\pipe\freerun-x", b"\xab" * 32)
    for broken in ("", "{}", "[]", '{"pid": 7}', json.dumps({**fields, "key": "ab"})):
        info_file.write_text(broken)
        with pytest.raises(DaemonUnreachable, match=r"daemon\.json"):
            DaemonInfo.read(tmp_path)
    info_file.unlink()
    assert DaemonInfo.read(tmp_path) is None


def test_attach_is_unsupported_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(DaemonUnsupported):
        DaemonClient.attach(Settings(), runtime_dir=Path("unused"))


@pytest.mark.skipif(sys.platform != "win32", reason="attach starts daemons on Windows only")
def test_attach_that_cannot_install_freerund_says_how_to_set_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_install(settings: Settings) -> Path:
        raise InstallError("download", "offline")

    monkeypatch.setattr(daemon, "ensure_daemon", no_install)
    with pytest.raises(InstallError, match="daemon_path"):
        DaemonClient.attach(Settings(), runtime_dir=tmp_path)


def test_a_request_that_may_not_start_freerund_never_installs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs: list[Settings] = []
    monkeypatch.setattr(daemon, "ensure_daemon", installs.append)
    client = DaemonClient(Settings(), tmp_path)
    with pytest.raises(DaemonError, match="not running"):
        client.request("status", timeout_s=1.0, may_start=False)
    assert installs == []


def test_cancel_never_starts_or_installs_freerund(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs: list[Settings] = []
    monkeypatch.setattr(daemon, "ensure_daemon", installs.append)
    client = DaemonClient(Settings(), tmp_path)
    with pytest.raises(DaemonError, match="not running"):
        client.cancel(7, timeout_s=1.0)
    assert installs == []
    assert client.spawned == []


@pytest.mark.native
def test_second_serve_exits_3_and_the_client_attaches_to_the_first(daemons: Daemons) -> None:
    client = daemons.attach()
    second = daemons.serve()
    assert second.wait(WAIT_S) == 3
    other = daemons.attach()
    assert other.daemon_pid == client.daemon_pid == daemons.info().pid


@pytest.mark.native
def test_daemon_stays_while_one_of_two_clients_remains_then_idles_out(daemons: Daemons) -> None:
    process = daemons.serve("--idle-s", "0.5")
    first = daemons.attach()
    second = daemons.attach()
    first.release()
    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(1.5)
    assert second.request("status", timeout_s=WAIT_S)["clients"] == 1
    second.release()
    assert process.wait(WAIT_S) == 0
    assert not (daemons.runtime_dir / "daemon.json").exists()


@pytest.mark.native
def test_daemon_with_no_client_exits_after_the_idle_time(daemons: Daemons) -> None:
    started = time.monotonic()
    process = daemons.serve("--idle-s", "0.5")
    assert process.wait(WAIT_S) == 0
    assert time.monotonic() - started >= 0.5
    assert not (daemons.runtime_dir / "daemon.json").exists()


@pytest.mark.native
def test_killed_daemon_gives_daemon_gone_and_the_next_request_respawns(daemons: Daemons) -> None:
    client = daemons.attach()
    first_pid = client.daemon_pid
    start_test_pattern(client)
    watch = client.submit("watch", {"seconds": 10, "fps": 1}, timeout_s=WAIT_S)
    client.spawned[0].kill()
    with pytest.raises(DaemonGone):
        watch.wait()
    status = client.request("status", timeout_s=WAIT_S)
    assert status["ok"] is True
    assert client.daemon_pid not in {None, first_pid}


@pytest.mark.native
def test_killed_daemon_mid_blob_gives_daemon_gone(daemons: Daemons) -> None:
    client = daemons.attach()
    blob = client.submit(
        "debug_blob", {"total_bytes": 4 * 1024 * 1024, "chunk_pause_ms": 100}, timeout_s=WAIT_S
    )
    # The daemon handles requests in order, so the blob is streaming once status answers.
    assert client.request("status", timeout_s=WAIT_S)["pending"] == 1
    client.spawned[0].kill()
    with pytest.raises(DaemonGone):
        blob.wait()


@pytest.mark.native
def test_status_answers_while_a_ten_second_watch_is_pending(daemons: Daemons) -> None:
    client = daemons.attach()
    start_test_pattern(client)
    watch = client.submit("watch", {"seconds": 10, "fps": 1}, timeout_s=15)
    started = time.monotonic()
    status = client.request("status", timeout_s=WAIT_S)
    assert time.monotonic() - started < 1.0
    assert status["pending"] == 1
    assert status["recording"] is True
    assert not watch.waiter.done.is_set()
    client.cancel(watch.id)
    watch.wait()


@pytest.mark.native
def test_cancel_ends_a_watch_with_a_partial_result(daemons: Daemons) -> None:
    client = daemons.attach()
    start_test_pattern(client)
    started = time.monotonic()
    watch = client.submit("watch", {"seconds": 10, "fps": 2}, timeout_s=15)
    time.sleep(0.6)
    assert client.cancel(watch.id) is True
    blob = watch.wait()
    assert time.monotonic() - started < 5.0
    assert isinstance(blob, wire.Blob)
    result = parse_read_blob(blob)
    assert result.cancelled
    assert result.ended_by == "cancelled"
    assert result.frames
    assert result.end_us - result.start_us < 5_000_000
    assert client.cancel(watch.id) is False


@pytest.mark.native
def test_recording_ops_need_a_recording_and_reads_return_frames(daemons: Daemons) -> None:
    client = daemons.attach()
    with pytest.raises(DaemonRequestError) as raised:
        client.request("read", {"start_us": 0, "fps": 1}, timeout_s=WAIT_S)
    assert raised.value.code == "not_recording"
    start_test_pattern(client)
    with pytest.raises(DaemonRequestError) as raised:
        client.request("read", {"since": "last_mark", "fps": 2}, timeout_s=WAIT_S)
    assert raised.value.code == "out_of_range"
    time.sleep(0.2)
    mark = client.request("mark", {"label": "go"}, timeout_s=WAIT_S)
    time.sleep(1.0)
    answer = client.request("read", {"since": "last_mark", "fps": 2}, timeout_s=WAIT_S)
    result = to_live_read(answer, "read")
    assert result.start_us == mark["t_us"]
    assert len(result.frames) >= 2
    assert all(base64.b64decode(frame.jpeg_b64)[:2] == b"\xff\xd8" for frame in result.frames)
    assert result.audio is not None
    assert client.request("stop", timeout_s=WAIT_S)["ok"] is True


@pytest.mark.native
def test_squatting_server_without_the_key_is_refused(daemons: Daemons) -> None:
    endpoint = rf"\\.\pipe\freerun-test-{secrets.token_hex(8)}"
    daemons.runtime_dir.mkdir(parents=True)
    info = {"pid": os.getpid(), "endpoint": endpoint, "key": secrets.token_hex(32)}
    (daemons.runtime_dir / "daemon.json").write_text(json.dumps(info))
    received: list[dict[str, object]] = []

    def squat(listener: Listener) -> None:
        with listener.accept() as connection:
            challenge = {"v": 1, "id": 0, "op": "challenge", "nonce": secrets.token_hex(32)}
            connection.send_bytes(json.dumps(challenge).encode())
            received.append(json.loads(connection.recv_bytes()))
            reply = {"v": 1, "id": 0, "ok": True, "proof": secrets.token_hex(32)}
            connection.send_bytes(json.dumps(reply).encode())
            with pytest.raises((EOFError, OSError)):
                while connection.poll(WAIT_S):
                    received.append(json.loads(connection.recv_bytes()))

    with Listener(endpoint, family="AF_PIPE") as listener:
        squatter = threading.Thread(target=squat, args=(listener,))
        squatter.start()
        with pytest.raises(DaemonRefused, match="does not hold the key"):
            daemons.attach()
        squatter.join(WAIT_S)
    assert [message["op"] for message in received] == ["answer"]


@pytest.mark.native
def test_client_with_a_wrong_hmac_is_dropped_before_any_request(daemons: Daemons) -> None:
    daemons.attach()
    connection = raw_connection(daemons.info())
    challenge = receive(connection)
    assert challenge.fields["op"] == "challenge"
    connection.send_bytes(answer(challenge.fields["nonce"], key=bytes(32)))
    connection.send_bytes(request_fields(1, "hello"))
    controls = assert_dropped(connection)
    assert [(fields["id"], fields["ok"]) for fields in controls] == [(0, False)]


@pytest.mark.native
def test_replayed_handshake_is_refused(daemons: Daemons) -> None:
    daemons.attach()
    info = daemons.info()
    first = raw_connection(info)
    recorded = answer(receive(first).fields["nonce"], info.key)
    first.send_bytes(recorded)
    assert receive(first).fields["ok"] is True
    first.close()
    second = raw_connection(info)
    receive(second)
    second.send_bytes(recorded)
    controls = assert_dropped(second)
    assert controls[0]["error"]["code"] == "bad_request"


@pytest.mark.native
def test_protocol_version_mismatch_restarts_the_daemon(daemons: Daemons) -> None:
    endpoint = rf"\\.\pipe\freerun-test-{secrets.token_hex(8)}"
    key = secrets.token_bytes(32)
    daemons.runtime_dir.mkdir(parents=True)
    info = {"pid": os.getpid(), "endpoint": endpoint, "key": key.hex()}
    (daemons.runtime_dir / "daemon.json").write_text(json.dumps(info))
    ops: list[str] = []

    def old_daemon(listener: Listener) -> None:
        with listener.accept() as connection:
            server_nonce = secrets.token_bytes(32)
            challenge = {"v": 1, "id": 0, "op": "challenge", "nonce": server_nonce.hex()}
            connection.send_bytes(json.dumps(challenge).encode())
            client_nonce = bytes.fromhex(json.loads(connection.recv_bytes())["nonce"])
            proof = daemon_pipe.server_proof(key, server_nonce, client_nonce)
            connection.send_bytes(
                json.dumps({"v": 1, "id": 0, "ok": True, "proof": proof.hex()}).encode()
            )
            while True:
                request = json.loads(connection.recv_bytes())
                ops.append(request["op"])
                reply = {"v": 1, "id": request["id"], "ok": True, "protocol": 99}
                connection.send_bytes(json.dumps(reply).encode())
                if request["op"] == "shutdown":
                    return

    with Listener(endpoint, family="AF_PIPE") as listener:
        old = threading.Thread(target=old_daemon, args=(listener,))
        old.start()
        client = daemons.attach()
        old.join(WAIT_S)
    assert ops == ["hello", "shutdown"]
    assert client.request("hello", timeout_s=WAIT_S)["protocol"] == 7
    assert client.daemon_pid != os.getpid()


def serve_old_protocol(listener: Listener, key: bytes, ops: list[str]) -> None:
    """One connection of a daemon that proves the key and answers every request as protocol 99."""
    with listener.accept() as connection:
        server_nonce = secrets.token_bytes(32)
        challenge = {"v": 1, "id": 0, "op": "challenge", "nonce": server_nonce.hex()}
        connection.send_bytes(json.dumps(challenge).encode())
        client_nonce = bytes.fromhex(json.loads(connection.recv_bytes())["nonce"])
        proof = daemon_pipe.server_proof(key, server_nonce, client_nonce)
        connection.send_bytes(
            json.dumps({"v": 1, "id": 0, "ok": True, "proof": proof.hex()}).encode()
        )
        with contextlib.suppress(EOFError, OSError):
            while True:
                request = json.loads(connection.recv_bytes())
                ops.append(request["op"])
                reply = {"v": 1, "id": request["id"], "ok": True, "protocol": 99}
                connection.send_bytes(json.dumps(reply).encode())


@pytest.mark.skipif(sys.platform != "win32", reason="freerund's pipe exists on Windows only")
def test_a_daemon_of_another_protocol_is_unreachable_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs: list[Settings] = []
    monkeypatch.setattr(daemon, "ensure_daemon", installs.append)
    endpoint = rf"\\.\pipe\freerun-test-{secrets.token_hex(8)}"
    key = secrets.token_bytes(32)
    info = {"pid": os.getpid(), "endpoint": endpoint, "key": key.hex()}
    (tmp_path / "daemon.json").write_text(json.dumps(info))
    ops: list[str] = []
    with Listener(endpoint, family="AF_PIPE") as listener:
        old = threading.Thread(target=serve_old_protocol, args=(listener, key, ops))
        old.start()
        client = DaemonClient(Settings(), tmp_path)
        with pytest.raises(DaemonUnreachable, match="protocol 99"):
            client.request("status", timeout_s=WAIT_S, may_start=False)
        old.join(WAIT_S)
    assert ops == ["hello"]
    assert installs == []
    assert client.spawned == []


def test_a_busy_pipe_is_unreachable_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(endpoint: str, deadline: float) -> daemon_pipe.Connection:
        raise TimeoutError(f"{endpoint} stayed busy")

    monkeypatch.setattr(daemon_pipe, "open_pipe", busy)
    monkeypatch.setattr(sys, "platform", "win32")
    info = {"pid": 1, "endpoint": r"\\.\pipe\freerun-busy", "key": "00" * 32}
    (tmp_path / "daemon.json").write_text(json.dumps(info))
    with pytest.raises(DaemonUnreachable, match="busy"):
        DaemonClient(Settings(), tmp_path).request("status", timeout_s=1.0, may_start=False)


def test_a_missing_pipe_means_no_daemon_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(endpoint: str, deadline: float) -> daemon_pipe.Connection:
        raise DaemonGone(f"no daemon listens on {endpoint}")

    monkeypatch.setattr(daemon_pipe, "open_pipe", missing)
    info = {"pid": 1, "endpoint": r"\\.\pipe\freerun-gone", "key": "00" * 32}
    (tmp_path / "daemon.json").write_text(json.dumps(info))
    with pytest.raises(DaemonNotRunning):
        DaemonClient(Settings(), tmp_path).request("status", timeout_s=1.0, may_start=False)


@pytest.mark.native
def test_500_rapid_connects_always_find_an_instance(daemons: Daemons) -> None:
    daemons.attach()
    info = daemons.info()
    for _ in range(500):
        connection = raw_connection(info)
        assert receive(connection).fields["op"] == "challenge"
        connection.close()


@pytest.mark.native
def test_oversize_control_message_closes_the_connection(daemons: Daemons) -> None:
    daemons.attach()
    connection = authenticated(daemons.info())
    padding = "x" * wire.MAX_CONTROL_BYTES
    oversize = json.dumps({"v": 1, "id": 1, "op": "hello", "padding": padding}).encode()
    try:
        connection.send_bytes(oversize)
    except OSError:
        return
    controls = assert_dropped(connection)
    assert [fields["error"]["code"] for fields in controls] == ["bad_request"]


@pytest.mark.native
def test_stop_latency_with_the_1_mib_out_buffer(daemons: Daemons) -> None:
    """Measures how long a 20 MiB blob takes to end after its cancel is sent."""
    daemons.attach()
    connection = authenticated(daemons.info())
    latencies_ms: list[float] = []
    chunks_after_cancel: list[int] = []
    for request_id in range(1, 21):
        connection.send_bytes(request_fields(request_id, "debug_blob", total_bytes=20 << 20))
        assert "total_bytes" in receive(connection).fields
        assert isinstance(receive(connection), wire.Chunk)
        started = time.perf_counter()
        connection.send_bytes(request_fields(1000 + request_id, "cancel", request_id=request_id))
        chunks = 0
        cancel_reply = None
        while True:
            message = receive(connection)
            if isinstance(message, wire.Chunk):
                chunks += 1
            elif message.fields.get("end") is True:
                assert message.fields["stopped"] is True
                break
            else:
                cancel_reply = message.fields
        latencies_ms.append((time.perf_counter() - started) * 1000)
        chunks_after_cancel.append(chunks)
        # The stop can take effect before the reply is queued, so the reply may follow.
        cancel_reply = cancel_reply or receive(connection).fields
        assert cancel_reply["found"] is True
    print(
        f"stop latency, 20 MiB blob in 256 KiB chunks, 1 MiB out buffer: "
        f"median {statistics.median(latencies_ms):.2f} ms, max {max(latencies_ms):.2f} ms, "
        f"chunks after the cancel median {statistics.median(chunks_after_cancel)}, "
        f"max {max(chunks_after_cancel)}"
    )
    assert statistics.median(latencies_ms) < 50


class Clock:
    """`time.monotonic` for the client, moved on by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def test_a_request_has_its_whole_time_once_a_slow_reconnect_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr(daemon.time, "monotonic", clock)
    sent: list[dict[str, object]] = []

    class Channel:
        is_gone = False

        def has_pending(self, request_id: int) -> bool:
            return False

        def send(
            self, request_id: int, fields: dict[str, object], waiter: object, deadline: float
        ) -> None:
            sent.append(fields)

    def reconnect_after_a_download(deadline: float, *, may_start: bool = True) -> Channel:
        clock.now += 25.0
        return Channel()

    client = DaemonClient(Settings(), tmp_path)
    monkeypatch.setattr(client, "_connect", reconnect_after_a_download)
    pending = client.submit("start", {}, timeout_s=20.0, may_start=True)
    assert pending.deadline == clock.now + 20.0
    assert [fields["op"] for fields in sent] == ["start"]


def test_connect_remakes_a_lost_connection_with_the_attach_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr(daemon.time, "monotonic", clock)
    budgets: list[tuple[float, bool]] = []

    def connect(deadline: float, *, may_start: bool = True) -> object:
        budgets.append((deadline - clock.now, may_start))
        return type("Channel", (), {"is_gone": False})()

    client = DaemonClient(Settings(), tmp_path)
    monkeypatch.setattr(client, "_connect", connect)
    client.connect(may_start=True)
    client.connect(may_start=True)
    assert budgets == [(daemon.ATTACH_BUDGET_S, True)]


class FakeChannel:
    """A connection whose requests the test sees; `close` ends it at once."""

    def __init__(self, *, is_gone: bool = False) -> None:
        self.is_gone = is_gone
        self.sent: list[str] = []

    def has_pending(self, request_id: int) -> bool:
        return False

    def send(
        self, request_id: int, fields: dict[str, object], waiter: object, deadline: float
    ) -> None:
        if self.is_gone:
            raise DaemonGone("the connection ended")
        self.sent.append(str(fields["op"]))

    def close(self) -> None:
        self.is_gone = True


def test_a_request_on_a_lost_connection_never_waits_for_a_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connecting, connected = threading.Event(), threading.Event()

    def connect_slowly(deadline: float, *, may_start: bool = True) -> FakeChannel:
        connecting.set()
        assert connected.wait(WAIT_S)
        return FakeChannel()

    client = DaemonClient(Settings(), tmp_path)
    lost = FakeChannel(is_gone=True)
    client._channel = lost  # type: ignore[assignment]
    monkeypatch.setattr(client, "_connect", connect_slowly)
    reconnecting = threading.Thread(target=client.connect, kwargs={"may_start": True})
    reconnecting.start()
    assert connecting.wait(WAIT_S)
    began = time.monotonic()
    with pytest.raises(DaemonGone):
        client.request("stop", {}, timeout_s=WAIT_S, may_start=False, connection=lost)
    client.close(lost)
    assert time.monotonic() - began < 1.0
    connected.set()
    reconnecting.join(WAIT_S)


def test_the_request_after_a_closed_connection_connects_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    channels: list[FakeChannel] = []

    def connect(deadline: float, *, may_start: bool = True) -> FakeChannel:
        channels.append(FakeChannel())
        return channels[-1]

    client = DaemonClient(Settings(), tmp_path)
    monkeypatch.setattr(client, "_connect", connect)
    first = client.connect(may_start=False)
    client.close(first)  # type: ignore[arg-type]
    client.submit("stop", {}, timeout_s=WAIT_S, may_start=False)
    assert channels == [first, channels[1]]
    assert (first.sent, channels[1].sent) == ([], ["stop"])


def test_two_requests_that_need_a_connection_make_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[FakeChannel] = []
    entered, go = threading.Event(), threading.Event()

    def connect(deadline: float, *, may_start: bool = True) -> FakeChannel:
        made.append(FakeChannel())
        entered.set()
        assert go.wait(WAIT_S)
        return made[-1]

    client = DaemonClient(Settings(), tmp_path)
    monkeypatch.setattr(client, "_connect", connect)
    results: list[object] = []
    threads = [
        threading.Thread(target=lambda: results.append(client.connect(may_start=False)))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    assert entered.wait(WAIT_S)
    time.sleep(0.3)
    go.set()
    for thread in threads:
        thread.join(WAIT_S)
    assert len(made) == 1
    assert results[0] is results[1]


def unusable_status(runtime_dir: Path) -> DaemonError:
    """What a `status` that may not start freerund raises for the daemon `runtime_dir` names."""
    with pytest.raises(DaemonError) as raised:
        DaemonClient(Settings(), runtime_dir).request("status", timeout_s=1.0, may_start=False)
    return raised.value


@pytest.mark.parametrize("text", ["{}", "not json", '{"pid": 7}'])
def test_a_malformed_daemon_json_is_unreachable_not_absent(tmp_path: Path, text: str) -> None:
    (tmp_path / "daemon.json").write_text(text)
    error = unusable_status(tmp_path)
    assert isinstance(error, DaemonUnreachable)
    assert "daemon.json" in error.reason


@pytest.mark.parametrize("endpoint", ["\\\\.\\pipe\\freerun\0x", "C:\\freerun", ""])
def test_a_daemon_json_whose_endpoint_is_no_pipe_name_is_unreachable(
    tmp_path: Path, endpoint: str
) -> None:
    info = {"pid": 7, "endpoint": endpoint, "key": "ab" * 32}
    (tmp_path / "daemon.json").write_text(json.dumps(info))
    error = unusable_status(tmp_path)
    assert isinstance(error, DaemonUnreachable)
    assert "daemon.json" in error.reason


def test_a_daemon_json_that_cannot_be_read_is_unreachable_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "daemon.json").write_text("{}")
    real_read_bytes = Path.read_bytes

    def refuse(path: Path) -> bytes:
        if path.name == "daemon.json":
            raise PermissionError(13, "Access is denied", str(path))
        return real_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    error = unusable_status(tmp_path)
    assert isinstance(error, DaemonUnreachable)
    assert "Access is denied" in error.reason


def write_info(runtime_dir: Path) -> None:
    info = {"pid": 1, "endpoint": r"\\.\pipe\freerun-unusable", "key": "00" * 32}
    (runtime_dir / "daemon.json").write_text(json.dumps(info))


def test_a_pipe_that_refuses_access_is_unreachable_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(endpoint: str, deadline: float) -> daemon_pipe.Connection:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(daemon_pipe, "open_pipe", refuse)
    write_info(tmp_path)
    error = unusable_status(tmp_path)
    assert isinstance(error, DaemonUnreachable)
    assert "Access is denied" in error.reason


class Silent:
    """A pipe connection whose other end accepted it and never sends anything."""

    def __init__(self) -> None:
        self.closed = False

    def poll(self, timeout: float = 0.0) -> bool:
        return False

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        raise AssertionError("nothing was sent")

    def send_bytes(self, buf: bytes) -> None:
        raise AssertionError("the plugin sends nothing before the challenge")

    def close(self) -> None:
        self.closed = True


def test_a_daemon_that_never_finishes_the_handshake_is_unreachable_not_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    silent = Silent()
    monkeypatch.setattr(daemon_pipe, "open_pipe", lambda endpoint, deadline: silent)
    monkeypatch.setattr(daemon, "HANDSHAKE_TIMEOUT_S", 0.05)
    write_info(tmp_path)
    error = unusable_status(tmp_path)
    assert isinstance(error, DaemonUnreachable)
    assert "in time" in error.reason
    assert silent.closed


def test_a_daemon_that_fails_the_handshake_proof_stays_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def wrong_key(connection: object, key: bytes, deadline: float) -> None:
        raise DaemonRefused("the endpoint does not hold the key in daemon.json")

    monkeypatch.setattr(daemon_pipe, "open_pipe", lambda endpoint, deadline: Silent())
    monkeypatch.setattr(daemon_pipe, "handshake", wrong_key)
    write_info(tmp_path)
    assert isinstance(unusable_status(tmp_path), DaemonRefused)
