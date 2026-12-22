"""Tests for who owns the live recording: starts, stops, reads and the end of a conversation."""

import json
import threading
from collections.abc import Callable

import pytest
from freerun.plugin import live, wire
from freerun.plugin.budget import Limits
from freerun.plugin.command import FreerunCommand
from freerun.plugin.consent import MAX_ENTRIES, Consent
from freerun.plugin.daemon import DaemonGone, DaemonRequestError
from freerun.plugin.live import SESSION_END_MESSAGE, SESSION_END_UNANSWERED, SHARED_NOTE, LiveTools
from freerun.plugin.live_errors import OTHER_OWNER_START, OTHER_OWNER_STOP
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
        return {"v": 1, "id": 1, "ok": True, "recording": True, "state": "running",
                "recording_id": self.recording_id, "target": "monitor 0", "owner": self.owner,
                "duration_us": 5_000_000, "span": {"start_us": 0, "end_us": 5_000_000}}  # fmt: skip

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


def test_the_conversation_that_starts_a_recording_owns_it_and_may_stop_it() -> None:
    process = started()
    assert process.client.args_of("start")["owner"] == "conversation-1"
    status = json.loads(process.tools.status({}, **OWNER))
    assert status["owner"] == "this conversation"
    assert json.loads(process.tools.stop({}, **OWNER)) == {"recording_id": "ab", "duration_s": 2.0}
    assert process.client.args_of("stop") == {"owner": "conversation-1", "recording_id": "ab"}
    assert process.client.may_start[-1] is False


def test_another_conversation_may_not_stop_it_with_the_tool() -> None:
    process = started()
    assert json.loads(process.tools.status({}, **OTHER))["owner"] == "another conversation"
    refused = json.loads(process.tools.stop({}, **OTHER))
    assert refused == {"error": OTHER_OWNER_STOP, "code": "not_owner"}
    assert process.recorder.recording


def test_a_subagent_of_the_owner_may_stop_it() -> None:
    turn = LocalTurn()
    process = Process(Recorder(), turn)
    process.approve(OWNER)
    process.tools.start({}, **OWNER)
    turn.delegated = True
    child = {"conversation_id": "conversation-1", "session_id": "child-session"}
    assert json.loads(process.tools.stop({}, **child))["recording_id"] == "ab"
    assert not process.recorder.recording


def test_the_command_stops_the_recording_from_any_conversation() -> None:
    recorder = Recorder()
    started(recorder)
    elsewhere = Process(recorder)
    assert elsewhere.run("stop", "session-9") == "freerun stopped recording after 2.0 s."
    assert elsewhere.client.args_of("stop") == {}
    assert elsewhere.attached == [False]
    assert not recorder.recording
    assert elsewhere.run("stop", "session-9") == "freerun is not recording."


def test_the_command_says_who_started_the_recording() -> None:
    process = started()
    assert "Started by this conversation." in process.run("status", "session-1")
    assert "Started by another conversation." in process.run("status", "session-2")


def test_a_start_from_another_conversation_is_refused_and_discouraged() -> None:
    process = started()
    refused = json.loads(process.tools.start({}, **OTHER))
    assert refused == {"error": OTHER_OWNER_START, "code": "not_owner"}
    assert "cannot act on one screen at the same time" in refused["error"]
    assert process.recorder.owner == "conversation-1"
    again = json.loads(process.tools.start({}, **OWNER))
    assert again["code"] == "busy"


def test_a_read_from_another_conversation_works_with_a_note() -> None:
    process = started()
    shared = process.tools.read({}, **OTHER)
    assert isinstance(shared, dict)
    assert SHARED_NOTE in shared["content"][0]["text"]
    own = process.tools.read({}, **OWNER)
    assert isinstance(own, dict)
    assert SHARED_NOTE not in own["content"][0]["text"]
    watched = process.tools.watch({"seconds": 1}, **OTHER)
    assert isinstance(watched, dict)
    assert SHARED_NOTE in watched["content"][0]["text"]


def test_the_end_of_the_owners_session_stops_the_recording_and_releases_freerund() -> None:
    process = started()
    process.client.may_start.clear()
    message = process.tools.on_session_finalize(session_id="session-1")
    assert message == SESSION_END_MESSAGE
    assert not process.recorder.recording
    assert process.client.args_of("stop") == {"owner": "conversation-1", "recording_id": "ab"}
    assert process.client.released
    assert not process.tools.is_attached()
    assert all(may_start is False for may_start in process.client.may_start)


def test_a_reset_stops_the_recording_of_the_session_it_replaced() -> None:
    process = started()
    process.tools.on_session_reset(old_session_id="session-1", session_id="session-3")
    assert not process.recorder.recording
    assert process.client.released


def test_the_end_of_another_session_keeps_the_recording_and_the_client() -> None:
    process = started()
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert process.recorder.recording
    assert not process.client.released
    assert process.tools.is_attached()


def test_session_hooks_never_attach_to_freerund() -> None:
    process = Process(Recorder())
    process.approve(OWNER)
    assert process.tools.on_session_finalize(session_id="session-1") is None
    process.tools.on_session_reset(old_session_id="session-1")
    assert process.attached == []
    assert process.client.requests == []


def test_a_released_process_attaches_again_on_its_next_tool_call() -> None:
    process = started()
    process.tools.on_session_finalize(session_id="session-1")
    assert "error" not in json.loads(process.tools.start({}, **OTHER))
    assert process.attached == [True, True]
    assert process.recorder.owner == "conversation-2"


def end_session(process: Process, session_id: str) -> None:
    """Hermes's session hooks for the end of `session_id`, in the order freerun registers them."""
    process.tools.on_session_finalize(session_id=session_id)
    process.consent.on_session_finalize(session_id=session_id)


def test_a_start_that_meets_the_end_of_its_conversation_never_outlives_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = Process(Recorder())
    process.approve(OWNER)
    ending = threading.Thread(target=end_session, args=(process, OWNER["session_id"]))

    def resolve_while_the_session_ends(target: object) -> tuple[str, bool]:
        ending.start()
        ending.join(0.2)
        return str(target), False

    monkeypatch.setattr(live, "resolve_target", resolve_while_the_session_ends)
    process.tools.start({}, **OWNER)
    ending.join(5)
    assert not ending.is_alive()
    assert not process.recorder.recording
    assert not process.consent.approved("conversation-1", "")


def test_the_owner_is_found_after_many_other_sessions() -> None:
    process = started()
    for index in range(MAX_ENTRIES + 10):
        process.consent.conversation_of(f"conversation-x{index}", f"session-x{index}")
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_a_grant_moved_to_its_conversation_still_stops_the_recording_it_started() -> None:
    process = Process(Recorder())
    approve(process.consent, "", "session-1")
    assert "error" not in json.loads(process.tools.start({}, session_id="session-1"))
    assert process.recorder.owner == "session-1"
    status = json.loads(process.tools.status({}, **OWNER))
    assert status["owner"] == "this conversation"
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording
    assert process.client.released


def test_the_owner_may_stop_by_tool_after_its_grant_moved() -> None:
    process = Process(Recorder())
    approve(process.consent, "", "session-1")
    process.tools.start({}, session_id="session-1")
    assert json.loads(process.tools.stop({}, **OWNER))["recording_id"] == "ab"
    assert not process.recorder.recording


def test_the_owners_grant_outlives_every_later_grant() -> None:
    process = started()
    for index in range(MAX_ENTRIES + 10):
        approve(process.consent, f"conversation-x{index}", f"session-x{index}")
    assert process.consent.approved("conversation-1", "")
    assert "error" not in json.loads(process.tools.status({}, **OWNER))
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_a_release_put_off_by_an_open_request_runs_when_it_ends() -> None:
    process = started()
    process.client.held = frozenset({"watch"})
    watching = threading.Thread(target=process.tools.watch, args=({"seconds": 1},), kwargs=OTHER)
    watching.start()
    assert process.client.submitted.wait(5)
    end_session(process, "session-1")
    end_session(process, "session-2")
    assert not process.recorder.recording
    assert not process.client.released
    for pending in process.client.pending.values():
        pending.released.set()
    watching.join(5)
    assert process.client.released
    assert not process.tools.is_attached()


def test_a_status_that_fails_never_releases_the_owners_connection() -> None:
    process = started()
    process.recorder.status = lambda _: TimeoutError("freerund did not answer `status` in time")
    process.client.answers["status"] = process.recorder.status
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert not process.client.released
    assert process.recorder.recording


def test_the_end_of_a_session_never_waits_for_a_first_use_download() -> None:
    downloading = threading.Event()
    downloaded = threading.Event()
    recorder = Recorder()
    process = Process(recorder)
    process.approve(OWNER)
    process.approve(OTHER)

    def attach_after_a_download(_: Settings, *, may_start: bool = True) -> FakeClient:
        downloading.set()
        assert downloaded.wait(5)
        return process.client

    process.tools._attach = attach_after_a_download
    starting = threading.Thread(target=process.tools.start, args=({},), kwargs=OWNER)
    starting.start()
    assert downloading.wait(5)
    ending = threading.Thread(target=end_session, args=(process, "session-2"))
    ending.start()
    ending.join(1)
    assert not ending.is_alive()
    downloaded.set()
    starting.join(5)
    assert recorder.recording
    assert recorder.owner == "conversation-1"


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


def test_a_grant_that_moves_while_its_start_runs_still_stops_the_recording() -> None:
    process = Process(Recorder())
    approve(process.consent, "", "session-1")
    process.client.answers["start"] = meanwhile(process.start_answer, lambda: learn(process))
    assert "error" not in json.loads(process.tools.start({}, session_id="session-1"))
    assert process.recorder.owner == "session-1"
    child = {"conversation_id": "conversation-1", "session_id": "child-session"}
    assert json.loads(process.tools.status({}, **child))["owner"] == "this conversation"
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording
    assert process.client.released


def test_a_subagent_stops_a_recording_whose_grant_moved_while_it_started() -> None:
    process = Process(Recorder())
    approve(process.consent, "", "session-1")
    process.client.answers["start"] = meanwhile(process.start_answer, lambda: learn(process))
    process.tools.start({}, session_id="session-1")
    child = {"conversation_id": "conversation-1", "session_id": "child-session"}
    assert json.loads(process.tools.stop({}, **child))["recording_id"] == "ab"
    assert not process.recorder.recording


def test_grants_made_while_a_start_runs_never_evict_its_owner() -> None:
    process = Process(Recorder())
    process.approve(OWNER)

    def approve_many() -> None:
        for index in range(MAX_ENTRIES + 10):
            approve(process.consent, f"conversation-x{index}", f"session-x{index}")

    process.client.answers["start"] = meanwhile(process.start_answer, approve_many)
    assert "error" not in json.loads(process.tools.start({}, **OWNER))
    assert process.consent.approved("conversation-1", "")
    assert "error" not in json.loads(process.tools.status({}, **OWNER))
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_a_stop_answered_after_another_start_keeps_the_new_owner() -> None:
    process = started()
    approve(process.consent, "", "session-3")
    starting = threading.Thread(
        target=process.tools.start, args=({},), kwargs={"session_id": "session-3"}
    )
    process.client.answers["stop"] = meanwhile(
        process.recorder.stop, lambda: (starting.start(), starting.join(0.3))
    )
    assert process.run("stop", "session-9") == "freerun stopped recording after 2.0 s."
    starting.join(5)
    assert process.recorder.owner == "session-3"
    process.consent.conversation_of("conversation-3", "session-3")
    child = {"conversation_id": "conversation-3", "session_id": "child-session"}
    assert json.loads(process.tools.stop({}, **child))["recording_id"] == "cd"
    assert not process.recorder.recording


def test_a_session_that_ends_while_its_start_attaches_leaves_no_client_attached() -> None:
    attaching, attached = threading.Event(), threading.Event()
    process = Process(Recorder())
    process.approve(OWNER)

    def attach_slowly(_: Settings, *, may_start: bool = True) -> FakeClient:
        attaching.set()
        assert attached.wait(5)
        return process.client

    process.tools._attach = attach_slowly
    starting = threading.Thread(target=process.tools.start, args=({},), kwargs=OWNER)
    starting.start()
    assert attaching.wait(5)
    end_session(process, "session-1")
    attached.set()
    starting.join(5)
    assert not process.recorder.recording
    assert process.client.released
    assert not process.tools.is_attached()


def test_a_grant_moved_from_its_session_keeps_the_client_when_another_session_ends() -> None:
    process = Process(Recorder())
    approve(process.consent, "", "session-1")
    process.tools.start({}, session_id="session-1")
    process.consent.conversation_of("conversation-1", "session-1")
    process.approve(OTHER)
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert process.recorder.recording
    assert not process.client.released


def test_a_start_replaces_the_record_of_a_recording_the_user_stopped() -> None:
    process = started()
    process.recorder.recording, process.recorder.owner = False, None
    assert "error" not in json.loads(process.tools.start({}, **OTHER))
    before = len(process.client.requests)
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.recorder.recording
    assert "stop" not in process.client.ops()[before:]
    assert process.tools.on_session_finalize(session_id="session-2") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_a_refused_start_leaves_the_owner_record_alone() -> None:
    process = started()
    assert json.loads(process.tools.start({}, **OTHER))["code"] == "not_owner"
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert process.client.args_of("stop") == {"owner": "conversation-1", "recording_id": "ab"}
    assert not process.recorder.recording


def test_a_stop_by_tool_drops_the_record_and_the_client() -> None:
    process = started()
    assert json.loads(process.tools.stop({}, **OWNER))["recording_id"] == "ab"
    assert not process.tools._ownership.is_held()
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert process.client.released


def answered_late(answer: Callable[[dict[str, object]], object], error: BaseException) -> object:
    """`answer` as freerund acts on the request, then `error` as the plugin hears it."""

    def lost(args: dict[str, object]) -> object:
        answer(args)
        return error

    return lost


@pytest.mark.parametrize(
    "error",
    [TimeoutError("freerund did not answer `start` in time"), DaemonGone("the pipe broke")],
)
def test_a_start_whose_answer_is_lost_stops_what_it_started(error: Exception) -> None:
    process = Process(Recorder())
    process.approve(OWNER)
    process.client.answers["start"] = answered_late(process.start_answer, error)
    failed = json.loads(process.tools.start({}, **OWNER))
    assert failed["code"] == "outcome_unknown"
    assert "freerun closed its connection to freerund" in failed["error"]
    assert "freerun's stop hotkey (ctrl+alt+shift+x)" in failed["error"]
    assert not process.recorder.recording
    assert process.client.ops() == ["start"]
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.client.ops() == ["start"]
    assert process.client.released


def test_a_lost_refusal_of_the_owners_second_start_stops_its_recording() -> None:
    process = started()
    process.client.answers["start"] = answered_late(process.start_answer, TimeoutError("late"))
    failed = json.loads(process.tools.start({"audio_sources": []}, **OWNER))
    assert failed["code"] == "outcome_unknown"
    assert not process.recorder.recording
    assert "status" not in process.client.ops()
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.client.ops().count("stop") == 0


def test_a_lost_refusal_of_another_conversations_start_stops_this_processs_recording() -> None:
    process = started()
    process.client.answers["start"] = answered_late(process.start_answer, TimeoutError("late"))
    process.client.answers["status"] = TimeoutError("freerund did not answer `status` in time")
    assert json.loads(process.tools.start({}, **OTHER))["code"] == "outcome_unknown"
    assert not process.recorder.recording
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert process.client.released


def test_a_lost_answer_in_another_process_leaves_this_processs_recording() -> None:
    recorder = Recorder()
    owner = started(recorder)
    elsewhere = Process(recorder)
    elsewhere.approve(OTHER)
    lost = answered_late(elsewhere.start_answer, TimeoutError("late"))
    elsewhere.client.answers["start"] = lost
    assert json.loads(elsewhere.tools.start({}, **OTHER))["code"] == "outcome_unknown"
    assert recorder.recording
    assert recorder.owner == "conversation-1"
    assert owner.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not recorder.recording


def test_a_session_end_whose_stop_gets_no_answer_closes_the_connection() -> None:
    process = started()
    process.client.answers["stop"] = TimeoutError("freerund did not answer `stop` in time")
    process.client.answers["status"] = TimeoutError("freerund did not answer `status` in time")
    message = process.tools.on_session_finalize(session_id="session-1")
    assert message == SESSION_END_UNANSWERED.format(
        stop="freerun's stop hotkey (ctrl+alt+shift+x) stops it."
    )
    assert not process.recorder.recording
    assert process.client.ops() == ["start", "stop"]
    assert process.client.released


def test_no_answer_is_undone_by_a_cleanup_after_a_session_end_lost_its_stop() -> None:
    process = started()
    answers = dict(process.client.answers)
    process.client.answers.update(stop=TimeoutError("late"), status=TimeoutError("late"))
    process.tools.on_session_finalize(session_id="session-1")
    process.client.answers.update(answers)
    status = json.loads(process.tools.status({}, **OTHER))
    assert status["recording"] is process.recorder.recording
    assert "error" not in json.loads(process.tools.start({}, **OTHER))
    before = len(process.client.requests)
    assert json.loads(process.tools.status({}, **OTHER))["recording"] is True
    assert "error" not in json.loads(process.tools.mark({"label": "here"}, **OTHER))
    assert process.recorder.recording
    assert "stop" not in process.client.ops()[before:]


def test_a_grant_that_moves_before_the_start_is_reserved_still_owns_its_recording() -> None:
    process = Process(Recorder())
    approve(process.consent, "", "session-1")
    connect = process.client.connect

    def connect_while_the_grant_moves(*, may_start: bool = True) -> FakeConnection:
        learn(process)
        return connect(may_start=may_start)

    process.client.connect = connect_while_the_grant_moves  # type: ignore[method-assign]
    assert "error" not in json.loads(process.tools.start({}, session_id="session-1"))
    assert process.recorder.owner == "conversation-1"
    child = {"conversation_id": "conversation-1", "session_id": "child-session"}
    assert json.loads(process.tools.status({}, **child))["owner"] == "this conversation"
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def slow_reconnect(process: Process) -> tuple[threading.Event, threading.Event]:
    """Make `process`'s next connection a slow one: set while it runs, and set to let it end."""
    connecting, connected = threading.Event(), threading.Event()

    def download() -> None:
        connecting.set()
        assert connected.wait(5)

    process.client.reconnect = download
    process.client.lose_connection()
    return connecting, connected


def test_the_owners_session_end_never_waits_for_another_starts_reconnect() -> None:
    process = started()
    connecting, connected = slow_reconnect(process)
    assert not process.recorder.recording
    starting = threading.Thread(target=process.tools.start, args=({},), kwargs=OTHER)
    starting.start()
    assert connecting.wait(5)
    ending = threading.Thread(target=end_session, args=(process, "session-1"))
    ending.start()
    ending.join(2)
    assert not ending.is_alive()
    connected.set()
    starting.join(5)
    assert process.recorder.owner == "conversation-2"


def test_a_start_that_connects_while_another_session_ends_keeps_the_client() -> None:
    process = started()
    process.tools.stop({}, **OWNER)
    assert process.client.released
    process.client.released = False
    connecting, connected = slow_reconnect(process)
    starting = threading.Thread(target=process.tools.start, args=({},), kwargs=OWNER)
    starting.start()
    assert connecting.wait(5)
    ending = threading.Thread(target=end_session, args=(process, "session-2"))
    ending.start()
    ending.join(2)
    assert not ending.is_alive()
    assert not process.client.released
    connected.set()
    starting.join(5)
    assert process.recorder.recording
    assert process.tools.is_attached()


def test_an_interrupt_after_a_start_was_sent_closes_the_connection_and_is_raised_again() -> None:
    process = Process(Recorder())
    process.approve(OWNER)
    process.client.answers["start"] = answered_late(process.start_answer, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        process.tools.start({}, **OWNER)
    assert not process.recorder.recording
    assert not process.tools._ownership.is_held()


def test_an_interrupt_after_a_stop_was_sent_closes_the_connection_and_is_raised_again() -> None:
    process = started()
    process.client.answers["stop"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        process.tools.stop({}, **OWNER)
    assert not process.recorder.recording
    assert process.client.connection.is_gone


def test_a_start_that_could_not_be_encoded_leaves_the_connection_open() -> None:
    process = started()
    process.client.answers["start"] = wire.WireError("control_too_large", "70000 bytes")
    with pytest.raises(wire.WireError):
        process.tools._send(
            process.client, process.client.connection, "start", {}, live.START_TIMEOUT_S
        )
    assert process.recorder.recording
    assert not process.client.connection.is_gone


def test_a_stop_by_the_command_that_gets_no_answer_tells_the_user_how_to_stop() -> None:
    process = started()
    process.client.answers["stop"] = TimeoutError("freerund did not answer `stop` in time")
    shown = process.run("stop", "session-9")
    assert shown.startswith("freerun cannot tell whether the recording stopped")
    assert "freerun's stop hotkey (ctrl+alt+shift+x)" in shown
    assert "/freerun status" in shown
    assert "freerun_" not in shown


def test_a_start_by_the_command_that_gets_no_answer_tells_the_user_how_to_stop() -> None:
    process = Process(Recorder())
    process.approve(OWNER)
    process.client.answers["start"] = answered_late(process.start_answer, TimeoutError("late"))
    shown = process.run("start", "session-1")
    assert shown.startswith("freerun cannot tell whether the recording started")
    assert "freerun's stop hotkey (ctrl+alt+shift+x)" in shown
    assert "freerun_" not in shown


@pytest.mark.parametrize("trigger", ["hotkey", "double_esc"])
def test_a_recording_the_user_stopped_drops_its_record_once_freerund_says_so(trigger: str) -> None:
    process = started()
    process.recorder.stop_by_user(trigger)
    assert json.loads(process.tools.status({}, **OTHER))["recording"] is False
    assert not process.tools._ownership.is_held()
    assert process.client.released
    before = len(process.client.requests)
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.client.requests[before:] == []


def test_a_refused_owner_stop_drops_the_record_of_a_recording_the_user_stopped() -> None:
    process = started()
    process.recorder.stop_by_user()
    assert json.loads(process.tools.stop({}, **OWNER))["code"] == "not_recording"
    assert not process.tools._ownership.is_held()
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert process.client.released


def test_a_recording_another_process_stopped_drops_its_record_once_freerund_says_so() -> None:
    recorder = Recorder()
    process = started(recorder)
    elsewhere = Process(recorder)
    assert elsewhere.run("stop", "session-9") == "freerun stopped recording after 2.0 s."
    assert json.loads(process.tools.mark({"label": "here"}, **OTHER))["code"] == "not_recording"
    assert not process.tools._ownership.is_held()
    assert process.tools.on_session_finalize(session_id="session-2") is None
    assert process.client.released


def test_an_old_record_never_stops_the_same_conversations_recording_in_another_process() -> None:
    recorder = Recorder()
    first = started(recorder)
    recorder.stop_by_user()
    resumed = Process(recorder)
    resumed.approve(OWNER)
    assert "error" not in json.loads(resumed.tools.start({}, **OWNER))
    assert first.tools.on_session_finalize(session_id="session-1") is None
    assert recorder.recording
    assert recorder.recording_id == "cd"
    assert first.client.args_of("stop") == {"owner": "conversation-1", "recording_id": "ab"}
    assert resumed.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not recorder.recording


@pytest.mark.parametrize("has_seen_status", [True, False])
def test_the_owner_stops_its_later_recording_after_its_grant_moved_and_another_process_stopped(
    *, has_seen_status: bool
) -> None:
    recorder = Recorder()
    process = Process(recorder)
    approve(process.consent, "", "session-1")
    process.approve(OTHER)
    process.tools.start({}, session_id="session-1")
    learn(process)
    assert Process(recorder).run("stop", "session-9") == "freerun stopped recording after 2.0 s."
    if has_seen_status:
        assert json.loads(process.tools.status({}, **OTHER))["recording"] is False
    resumed = Process(recorder)
    resumed.approve(OWNER)
    assert "error" not in json.loads(resumed.tools.start({}, **OWNER))
    assert json.loads(process.tools.status({}, **OWNER))["owner"] == "this conversation"
    assert json.loads(process.tools.stop({}, **OWNER))["recording_id"] == "cd"
    assert not recorder.recording


def test_a_session_that_ends_while_its_start_is_answered_has_the_recording_stopped() -> None:
    process = Process(Recorder())
    process.approve(OWNER)
    ending = threading.Thread(target=end_session, args=(process, "session-1"))
    process.client.answers["start"] = meanwhile(
        process.start_answer, lambda: (ending.start(), ending.join(0.3))
    )
    process.tools.start({}, **OWNER)
    ending.join(5)
    assert not ending.is_alive()
    assert not process.recorder.recording
    assert not process.tools._ownership.is_held()
    assert process.client.released


def test_the_owners_session_end_during_the_commands_stop_sends_no_second_stop() -> None:
    process = started()
    results: list[object] = []
    ending = threading.Thread(
        target=lambda: results.append(process.tools.on_session_finalize(session_id="session-1"))
    )
    process.client.answers["stop"] = meanwhile(
        process.recorder.stop, lambda: (ending.start(), ending.join(0.3))
    )
    assert process.run("stop", "session-9") == "freerun stopped recording after 2.0 s."
    ending.join(5)
    assert not ending.is_alive()
    assert results == [None]
    assert process.client.ops().count("stop") == 1


def test_a_start_sent_while_the_owner_stops_by_tool_waits_for_the_stop() -> None:
    process = started()
    results: list[str] = []
    starting = threading.Thread(target=lambda: results.append(process.tools.start({}, **OTHER)))
    process.client.answers["stop"] = meanwhile(
        process.recorder.stop, lambda: (starting.start(), starting.join(0.3))
    )
    assert json.loads(process.tools.stop({}, **OWNER))["recording_id"] == "ab"
    starting.join(5)
    assert "error" not in json.loads(results[0])
    assert process.recorder.owner == "conversation-2"
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.recorder.recording
    assert process.tools.on_session_finalize(session_id="session-2") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_a_session_compacted_after_its_start_still_stops_the_recording_when_it_ends() -> None:
    process = started()
    process.consent.on_post_compaction(session_id="session-1b", old_session_id="session-1")
    assert process.tools.on_session_finalize(session_id="session-1b") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_the_tools_session_hook_drops_the_grant_itself() -> None:
    process = started()
    process.tools.on_session_finalize(session_id="session-1")
    assert not process.consent.approved("conversation-1", "")


def test_the_owner_is_found_when_the_consent_table_forgot_the_session_first() -> None:
    process = started()
    process.consent.on_session_finalize(session_id="session-1")
    assert process.tools.on_session_finalize(session_id="session-1") == SESSION_END_MESSAGE
    assert not process.recorder.recording


def test_a_session_end_after_the_user_stopped_the_recording_shows_no_line() -> None:
    process = started()
    process.recorder.stop_by_user()
    assert process.tools.on_session_finalize(session_id="session-1") is None
    assert process.client.ops().count("stop") == 1


def test_with_the_stop_hotkey_off_the_advice_names_another_way_to_stop() -> None:
    process = Process(Recorder(), settings=Settings.from_mapping({"hotkey_stop": ""}))
    process.approve(OWNER)
    process.client.answers["start"] = answered_late(process.start_answer, TimeoutError("late"))
    shown = process.run("start", "session-1")
    assert "stop hotkey is off" in shown
    assert "end freerund.exe in Task Manager" in shown
    assert not process.recorder.recording
