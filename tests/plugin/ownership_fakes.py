"""A stand-in freerund recorder shared by Hermes processes, and helpers for ownership tests."""

import json
from collections.abc import Callable

from freerun.plugin.budget import Limits
from freerun.plugin.command import FreerunCommand
from freerun.plugin.consent import Consent
from freerun.plugin.daemon import DaemonRequestError
from freerun.plugin.live import LiveTools
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import FakeClient, FakeConnection, LocalTurn, approve, read_blob

OWNER = {"conversation_id": "conversation-1", "session_id": "session-1"}
OTHER = {"conversation_id": "conversation-2", "session_id": "session-2"}
EVENTS = {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "truncated": False, "events": []}
METADATA = {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "duration_us": 5_000_000,
            "span": {"start_us": 0, "end_us": 5_000_000}}  # fmt: skip


class Recorder:
    """freerund's one recording and its owner, as `start`, `stop`, `status` and reads see it.

    The recording stops when the connection that started it ends.
    """

    def __init__(self) -> None:
        self.owner: str | None = None
        self.recording = False
        self.recording_id = ""
        self.connection: FakeConnection | None = None
        self.ids = iter(["ab", "cd", "ef", "gh"])
        self.user_stop: dict[str, object] | None = None
        # What `status` reports as `user_idle_ms`, when freerund watches the user's input.
        self.user_idle_ms: int | None = None

    def start(self, args: dict[str, object], connection: FakeConnection | None) -> object:
        if self.recording:
            if args.get("owner") is not None and args["owner"] != self.owner:
                return DaemonRequestError("not_owner", "recording ab was started by another owner")
            return DaemonRequestError("busy", "recording ab is running")
        self.recording, self.owner = True, args.get("owner")  # type: ignore[assignment]
        self.recording_id, self.connection = next(self.ids), connection
        self.user_stop = None
        return {"v": 1, "id": 1, "ok": True, "recording_id": self.recording_id,
                "target": "monitor 0"}  # fmt: skip

    def connection_ended(self, connection: FakeConnection) -> None:
        if self.recording and self.connection is connection:
            self.recording, self.owner = False, None

    def stop_by_user(self, trigger: str = "hotkey") -> None:
        """The stop hotkey or two Esc presses, which stop the recording inside freerund."""
        self.recording, self.owner = False, None
        self.user_stop = {"recording_id": self.recording_id, "trigger": trigger}

    def stop(self, args: dict[str, object]) -> object:
        if not self.recording:
            return DaemonRequestError("not_recording", "no recording is running")
        named = args.get("recording_id")
        if named is not None and named != self.recording_id:
            return DaemonRequestError("recording_changed", f"recording {named} has ended")
        if args.get("owner") is not None and args["owner"] != self.owner:
            return DaemonRequestError("not_owner", "recording ab was started by another owner")
        self.recording, self.owner = False, None
        return {"v": 1, "id": 1, "ok": True, "recording_id": self.recording_id,
                "duration_us": 2_000_000}  # fmt: skip

    def status(self, _: dict[str, object]) -> object:
        if not self.recording:
            stopped = {} if self.user_stop is None else {"user_stop": self.user_stop}
            return {"v": 1, "id": 1, "ok": True, "recording": False, **stopped}
        idle = {} if self.user_idle_ms is None else {"user_idle_ms": self.user_idle_ms}
        return {"v": 1, "id": 1, "ok": True, "recording": True, "state": "running",
                "recording_id": self.recording_id, "target": "monitor 0", "owner": self.owner,
                "duration_us": 5_000_000, "span": {"start_us": 0, "end_us": 5_000_000},
                **idle}  # fmt: skip

    def read(self, _: dict[str, object]) -> object:
        return read_blob(owner=self.owner, recording_id=self.recording_id)

    def mark(self, args: dict[str, object]) -> object:
        if not self.recording:
            return DaemonRequestError("not_recording", "no recording is running")
        return {"v": 1, "id": 1, "ok": True, "recording_id": self.recording_id, "t_us": 1_000,
                "label": args.get("label")}  # fmt: skip


class Process:
    """One Hermes process: live tools and `/freerun` on a client of the shared recorder."""

    def __init__(
        self, recorder: Recorder, turn: LocalTurn | None = None, settings: Settings | None = None
    ) -> None:
        self.recorder = recorder
        self.client = FakeClient(
            {
                "start": self.start_answer,
                "stop": recorder.stop,
                "status": recorder.status,
                "read": recorder.read,
                "watch": recorder.read,
                "mark": recorder.mark,
                "events": EVENTS,
                "metadata": METADATA,
            }
        )
        self.client.on_end = recorder.connection_ended
        self.consent = Consent(turn or LocalTurn())
        self.attached: list[bool] = []

        def attach(_: Settings, *, may_start: bool = True) -> FakeClient:
            self.attached.append(may_start)
            return self.client

        self.tools = LiveTools(
            settings or Settings(), RouteTable(), Limits(), self.consent, attach=attach
        )
        self.command = FreerunCommand(self.tools, self.consent)

    def start_answer(self, args: dict[str, object]) -> object:
        """The answer freerund gives a start this process sent."""
        return self.recorder.start(args, self.client.using)

    def approve(self, ids: dict[str, str]) -> None:
        approve(self.consent, ids["conversation_id"], ids["session_id"])

    def run(self, text: str, session_id: str) -> str:
        return self.command(text, session_id=session_id, session_key=session_id, platform="cli")


def started(recorder: Recorder | None = None) -> Process:
    """A process whose first conversation started a recording; the second is approved too."""
    process = Process(recorder or Recorder())
    process.approve(OWNER)
    process.approve(OTHER)
    assert "error" not in json.loads(process.tools.start({}, **OWNER))
    return process


def end_session(process: Process, session_id: str) -> None:
    """Hermes's session hooks for the end of `session_id`, in the order freerun registers them."""
    process.tools.on_session_finalize(session_id=session_id)
    process.consent.on_session_finalize(session_id=session_id)


def meanwhile(
    recorder_op: Callable[[dict[str, object]], object], then: Callable[[], None]
) -> Callable[[dict[str, object]], object]:
    """`recorder_op` that runs `then` after freerund acted on it and before the plugin hears it."""
    calls: list[None] = []

    def op(args: dict[str, object]) -> object:
        answer = recorder_op(args)
        if not calls:
            calls.append(None)
            then()
        return answer

    return op


def learn(process: Process) -> None:
    """Hermes passes conversation-1's id with session-1, so the session's grant moves to it."""
    process.consent.conversation_of("conversation-1", "session-1")


def answered_late(answer: Callable[[dict[str, object]], object], error: BaseException) -> object:
    """`answer` as freerund acts on the request, then `error` as the plugin hears it."""

    def lost(args: dict[str, object]) -> object:
        answer(args)
        return error

    return lost
