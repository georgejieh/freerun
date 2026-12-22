"""Tests for the pipe connection's pure parts: the handshake transcript and the deadline loop."""

import json
import sys

import pytest
from freerun.plugin import daemon_pipe, wire
from freerun.plugin.daemon_pipe import DaemonGone, DaemonRefused

KEY = bytes([7]) * 32
SERVER_NONCE = bytes([1]) * 32
CLIENT_NONCE = bytes([2]) * 32


def test_proofs_match_the_daemon_transcript() -> None:
    # The same values are checked in native/src/server/handshake.rs.
    assert daemon_pipe.client_proof(KEY, SERVER_NONCE, CLIENT_NONCE).hex() == (
        "34a5f5b64b22514a4f2252ab47c6fbf2cfbac249ce93bd4bc0ca87a93818ccb9"
    )
    assert daemon_pipe.server_proof(KEY, SERVER_NONCE, CLIENT_NONCE).hex() == (
        "6e7f3f18499a0b47337875f8b92ceb68f0383d83b784e7d40505403954ebf588"
    )


class ScriptedPolls:
    """A connection whose `poll` returns early and a clock that each poll moves forward."""

    def __init__(self, step_s: float, ready_after: int | None) -> None:
        self.now = 0.0
        self.step_s = step_s
        self.ready_after = ready_after
        self.timeouts: list[float] = []

    def clock(self) -> float:
        return self.now

    def poll(self, timeout: float = 0.0) -> bool:
        self.timeouts.append(timeout)
        self.now += self.step_s
        return self.ready_after is not None and len(self.timeouts) >= self.ready_after


def test_poll_until_polls_again_after_an_early_return() -> None:
    connection = ScriptedPolls(step_s=0.1, ready_after=3)
    assert daemon_pipe.poll_until(connection, deadline=1.0, clock=connection.clock)
    assert connection.timeouts == pytest.approx([1.0, 0.9, 0.8])


def test_poll_until_stops_at_the_deadline_after_a_late_poll() -> None:
    connection = ScriptedPolls(step_s=0.7, ready_after=None)
    assert not daemon_pipe.poll_until(connection, deadline=1.0, clock=connection.clock)
    assert connection.timeouts == pytest.approx([1.0, 0.3])


def test_poll_until_does_not_poll_past_the_deadline() -> None:
    connection = ScriptedPolls(step_s=0.1, ready_after=1)
    connection.now = 2.0
    assert not daemon_pipe.poll_until(connection, deadline=1.0, clock=connection.clock)
    assert connection.timeouts == []


def test_poll_until_refuses_a_message_it_saw_only_after_the_deadline() -> None:
    connection = ScriptedPolls(step_s=1.5, ready_after=1)
    assert not daemon_pipe.poll_until(connection, deadline=1.0, clock=connection.clock)
    assert connection.timeouts == [1.0]


class FakeDaemon:
    """The daemon's side of a handshake, played over an in-memory connection."""

    def __init__(self, key: bytes, *, proof_key: bytes | None = None) -> None:
        self.key = key
        self.proof_key = proof_key or key
        self.server_nonce = bytes([3]) * 32
        self.outbox: list[bytes] = [
            wire.encode(
                wire.Control({"v": 1, "id": 0, "op": "challenge", "nonce": self.server_nonce.hex()})
            )
        ]
        self.received: list[dict[str, object]] = []

    def poll(self, timeout: float = 0.0) -> bool:
        return bool(self.outbox)

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        if not self.outbox:
            raise EOFError
        return self.outbox.pop(0)

    def send_bytes(self, buf: bytes) -> None:
        answer = json.loads(buf)
        self.received.append(answer)
        client_nonce = bytes.fromhex(answer["nonce"])
        expected = daemon_pipe.client_proof(self.key, self.server_nonce, client_nonce)
        assert answer["proof"] == expected.hex()
        proof = daemon_pipe.server_proof(self.proof_key, self.server_nonce, client_nonce)
        reply = {"v": 1, "id": 0, "ok": True, "proof": proof.hex()}
        self.outbox.append(wire.encode(wire.Control(reply)))

    def close(self) -> None:
        self.outbox.clear()


def test_handshake_accepts_a_daemon_that_holds_the_key() -> None:
    fake = FakeDaemon(KEY)
    daemon_pipe.handshake(fake, KEY, deadline=float("inf"))
    assert fake.received[0]["op"] == "answer"
    assert len(bytes.fromhex(fake.received[0]["nonce"])) == 32


def test_handshake_refuses_a_daemon_whose_proof_is_wrong() -> None:
    fake = FakeDaemon(KEY, proof_key=bytes(32))
    with pytest.raises(DaemonRefused, match="does not hold the key"):
        daemon_pipe.handshake(fake, KEY, deadline=float("inf"))


def test_handshake_times_out_on_a_peer_that_sends_no_challenge() -> None:
    fake = FakeDaemon(KEY)
    fake.outbox.clear()
    with pytest.raises(TimeoutError, match="in time"):
        daemon_pipe.handshake(fake, KEY, deadline=0.0)


def test_handshake_refuses_a_challenge_with_a_short_nonce() -> None:
    fake = FakeDaemon(KEY)
    fake.outbox[0] = wire.encode(wire.Control({"v": 1, "id": 0, "op": "challenge", "nonce": "00"}))
    with pytest.raises(DaemonRefused, match="nonce"):
        daemon_pipe.handshake(fake, KEY, deadline=float("inf"))


def test_handshake_reports_a_closed_connection_as_gone() -> None:
    fake = FakeDaemon(KEY)

    def closed(buf: bytes) -> None:
        raise BrokenPipeError(232, "The pipe is being closed")

    fake.send_bytes = closed
    with pytest.raises(DaemonGone):
        daemon_pipe.handshake(fake, KEY, deadline=float("inf"))


def windows_error(code: int) -> OSError:
    """An OSError carrying Windows error `code`, as the pipe calls raise it."""
    if sys.platform == "win32":
        return OSError(None, "pipe error", None, code)
    error = OSError("pipe error")
    error.winerror = code
    return error


@pytest.mark.parametrize(
    ("error", "is_disconnect"),
    [
        (EOFError(), True),
        (BrokenPipeError(), True),
        (windows_error(233), True),
        (windows_error(232), True),
        (windows_error(109), True),
        (OSError("bad message length"), False),
        (ValueError(), False),
    ],
)
def test_disconnect_errors_are_recognised(error: BaseException, *, is_disconnect: bool) -> None:
    assert daemon_pipe.is_disconnect(error) is is_disconnect
