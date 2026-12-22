"""Read blobs as freerund writes them, and stand-ins for the freerund client and a local turn."""

import base64
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeAlias

from freerun.plugin import wire
from freerun.plugin.consent import Consent
from freerun.plugin.daemon import DaemonError, DaemonGone
from freerun.plugin.live_read import CONTENT_TYPE

WAV = base64.b64encode(b"RIFF....WAVEfmt " + bytes(64)).decode()

Answer: TypeAlias = (
    dict[str, object] | wire.Blob | DaemonError | Callable[[dict[str, object]], object]
)


def approve(consent: Consent, conversation_id: str, session_id: str) -> None:
    """Approve freerun in a conversation the way Hermes does: a start, its prompt, then the call."""
    ids = {"session_id": session_id, "conversation_id": conversation_id, "tool_call_id": "approve"}
    directive = consent.on_pre_tool_call(tool_name="freerun_start", args={}, **ids)
    assert directive is not None and directive["action"] == "approve", directive
    consent.on_tool_start(tool_name="freerun_start", **ids)
    consent.on_post_tool_call(tool_name="freerun_start", **ids)


def jpeg_b64(index: int, size: int = 32) -> str:
    """A stand-in base64 JPEG of about `size` bytes, different for each `index`."""
    return base64.b64encode(b"\xff\xd8" + index.to_bytes(4, "little") + bytes(size)).decode()


def read_blob(
    frame_times_us: Sequence[int] = (1_000_000, 1_500_000),
    *,
    start_us: int = 1_000_000,
    end_us: int = 2_000_000,
    has_audio: bool = True,
    jpeg_bytes: int = 32,
    **header: object,
) -> wire.Blob:
    """A read result with a frame at each of `frame_times_us`, and a clip unless `has_audio`.

    `header` adds or replaces header fields.
    """
    jpegs = [jpeg_b64(index, jpeg_bytes) for index in range(len(frame_times_us))]
    frames, offset = [], 0
    for index, (t_us, jpeg) in enumerate(zip(frame_times_us, jpegs, strict=True)):
        frames.append(
            {"t_us": t_us, "change_score": 0.5, "keyframe": index == 0, "offset": offset,
             "length": len(jpeg)}
        )  # fmt: skip
        offset += len(jpeg)
    audio = (
        {"offset": offset, "length": len(WAV), "start_us": start_us, "end_us": end_us}
        if has_audio
        else None
    )
    fields = {
        "recording_id": "0123456789abcdef", "start_us": start_us, "end_us": end_us, "fps": 2.0,
        "size": {"width": 768, "height": 432}, "frames": frames, "skipped": [], "audio": audio,
        "audio_onsets_us": [], "notes": [], "cancelled": False, **header,
    }  # fmt: skip
    payload = "".join(jpegs) + (WAV if has_audio else "")
    data = json.dumps(fields).encode() + b"\n" + payload.encode()
    return wire.Blob(id=1, content_type=CONTENT_TYPE, data=data, is_stopped=False)


class FakePending:
    """A sent request whose answer `wait` returns, once `release` is called when held."""

    def __init__(self, request_id: int, op: str, answer: object, *, is_held: bool) -> None:
        self.id = request_id
        self.op = op
        self.answer = answer
        self.released = threading.Event()
        if not is_held:
            self.released.set()

    def wait(self) -> object:
        assert self.released.wait(10), f"`{self.op}` was never released"
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class FakeConnection:
    """One connection of a `FakeClient`."""

    def __init__(self) -> None:
        self.is_gone = False


class FakeClient:
    """Answers each op from `answers` and records every request.

    A request whose op is in `held` waits until `cancel` names it. `connection` is the open
    connection; `using` is the one the request being answered went on. A connection that ends,
    by `close`, `release` or `lose_connection`, is passed to `on_end`, as freerund sees it end.
    """

    def __init__(self, answers: dict[str, Answer], held: frozenset[str] = frozenset()) -> None:
        self.answers = answers
        self.held = held
        self.requests: list[tuple[str, dict[str, object]]] = []
        self.pending: dict[int, FakePending] = {}
        self.cancelled: list[int] = []
        self.may_start: list[bool] = []
        self.submitted = threading.Event()
        self.released = False
        self.connection = FakeConnection()
        self.using = self.connection
        self.on_end: Callable[[FakeConnection], None] | None = None
        # Called by a reconnect, which holds `connecting` as a real one does, as a reconnect
        # that may download freerund; None connects at once.
        self.reconnect: Callable[[], None] | None = None
        self.connecting = threading.Lock()

    def connect(self, *, may_start: bool = True) -> FakeConnection:
        self.may_start.append(may_start)
        return self._live()

    def _live(self) -> FakeConnection:
        with self.connecting:
            if self.connection.is_gone:
                if self.reconnect is not None:
                    self.reconnect()
                self.connection = FakeConnection()
            return self.connection

    def lose_connection(self) -> None:
        """End the open connection, as when freerund exits."""
        self.close(self.connection)

    def close(self, connection: FakeConnection) -> None:
        if not connection.is_gone:
            connection.is_gone = True
            if self.on_end is not None:
                self.on_end(connection)

    def answer(
        self, op: str, args: dict[str, object], connection: FakeConnection | None = None
    ) -> object:
        self.requests.append((op, dict(args)))
        self.using = connection or self.connection
        answer = self.answers.get(op, {"v": 1, "id": 1, "ok": True})
        return answer(args) if callable(answer) else answer

    def request(
        self,
        op: str,
        args: dict[str, object] | None = None,
        *,
        timeout_s: float,
        may_start: bool = True,
        connection: FakeConnection | None = None,
    ) -> object:
        self.may_start.append(may_start)
        connection = connection or self._live()
        if connection.is_gone:
            raise DaemonGone("the connection to freerund ended")
        answer = self.answer(op, args or {}, connection)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def submit(
        self,
        op: str,
        args: dict[str, object] | None = None,
        *,
        timeout_s: float,
        may_start: bool = True,
    ) -> FakePending:
        self.may_start.append(may_start)
        pending = FakePending(
            len(self.requests) + 1, op, self.answer(op, args or {}), is_held=op in self.held
        )
        self.pending[pending.id] = pending
        self.submitted.set()
        return pending

    def cancel(self, request_id: int, *, timeout_s: float = 2.0) -> bool:
        self.cancelled.append(request_id)
        pending = self.pending.get(request_id)
        if pending is not None:
            pending.released.set()
        return pending is not None

    def release(self) -> None:
        self.released = True
        self.close(self.connection)

    def ops(self) -> list[str]:
        return [op for op, _ in self.requests]

    def args_of(self, op: str) -> dict[str, object]:
        return next(args for name, args in self.requests if name == op)


@dataclass
class LocalTurn:
    """A turn of a local CLI session, in the main agent unless `delegated`."""

    delegated: bool = False

    def session_surface(self) -> str:
        return "cli"

    def session_source(self) -> str:
        return "cli"

    def turn_origin(self) -> str | None:
        return None

    def in_delegated_child(self) -> bool:
        return self.delegated

    def fork_origin(self) -> str:
        return ""

    def current_cron_execution(self) -> object:
        return None
