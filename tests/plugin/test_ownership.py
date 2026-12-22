"""Tests for who owns the live recording: starts, stops, reads and the end of a conversation."""

import json
import threading

import pytest
from freerun.plugin import live
from freerun.plugin.budget import Limits
from freerun.plugin.command import FreerunCommand
from freerun.plugin.consent import MAX_ENTRIES, Consent
from freerun.plugin.daemon import DaemonRequestError
from freerun.plugin.live import SESSION_END_MESSAGE, SHARED_NOTE, LiveTools
from freerun.plugin.live_errors import OTHER_OWNER_START, OTHER_OWNER_STOP
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import FakeClient, LocalTurn, approve, read_blob

OWNER = {"conversation_id": "conversation-1", "session_id": "session-1"}
OTHER = {"conversation_id": "conversation-2", "session_id": "session-2"}
EVENTS = {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "truncated": False, "events": []}
METADATA = {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "duration_us": 5_000_000,
            "span": {"start_us": 0, "end_us": 5_000_000}}  # fmt: skip


class Recorder:
    """freerund's one recording and its owner, as `start`, `stop`, `status` and reads see it."""

    def __init__(self) -> None:
        self.owner: str | None = None
        self.recording = False

    def start(self, args: dict[str, object]) -> object:
        if self.recording:
            if args.get("owner") is not None and args["owner"] != self.owner:
                return DaemonRequestError("not_owner", "recording ab was started by another owner")
            return DaemonRequestError("busy", "recording ab is running")
        self.recording, self.owner = True, args.get("owner")  # type: ignore[assignment]
        return {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "target": "monitor 0"}

    def stop(self, args: dict[str, object]) -> object:
        if not self.recording:
            return DaemonRequestError("not_recording", "no recording is running")
        if args.get("owner") is not None and args["owner"] != self.owner:
            return DaemonRequestError("not_owner", "recording ab was started by another owner")
        self.recording, self.owner = False, None
        return {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "duration_us": 2_000_000}

    def status(self, _: dict[str, object]) -> object:
        if not self.recording:
            return {"v": 1, "id": 1, "ok": True, "recording": False}
        return {"v": 1, "id": 1, "ok": True, "recording": True, "state": "running",
                "target": "monitor 0", "owner": self.owner}  # fmt: skip

    def read(self, _: dict[str, object]) -> object:
        return read_blob(owner=self.owner)


class Process:
    """One Hermes process: live tools and `/freerun` on a client of the shared recorder."""

    def __init__(self, recorder: Recorder, turn: LocalTurn | None = None) -> None:
        self.recorder = recorder
        self.client = FakeClient(
            {
                "start": recorder.start,
                "stop": recorder.stop,
                "status": recorder.status,
                "read": recorder.read,
                "watch": recorder.read,
                "events": EVENTS,
                "metadata": METADATA,
            }
        )
        self.consent = Consent(turn or LocalTurn())
        self.attached: list[bool] = []

        def attach(_: Settings, *, may_start: bool = True) -> FakeClient:
            self.attached.append(may_start)
            return self.client

        self.tools = LiveTools(Settings(), RouteTable(), Limits(), self.consent, attach=attach)
        self.command = FreerunCommand(self.tools, self.consent)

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
    assert process.client.args_of("stop") == {"owner": "conversation-1"}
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
    assert process.client.args_of("stop") == {"owner": "conversation-1"}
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
    assert not process.consent.holds_grant("conversation-1")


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
    assert process.consent.holds_grant("conversation-1")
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


def test_a_start_during_a_release_check_keeps_its_recording() -> None:
    process = started()
    process.tools.on_session_finalize(session_id="session-1")
    process.client.released = False
    assert "error" not in json.loads(process.tools.start({}, **OTHER))
    approve(process.consent, "conversation-1", "session-1")
    starting = threading.Thread(target=process.tools.start, args=({},), kwargs=OWNER)
    checked = threading.Event()
    real_status = process.recorder.status

    def status_while_a_start_begins(args: dict[str, object]) -> object:
        answer = real_status(args)
        if not checked.is_set():
            checked.set()
            starting.start()
            starting.join(0.3)
        return answer

    process.client.answers["status"] = status_while_a_start_begins
    assert process.tools.on_session_finalize(session_id="session-2") == SESSION_END_MESSAGE
    starting.join(5)
    assert checked.is_set()
    assert process.recorder.recording
    assert process.recorder.owner == "conversation-1"
    assert not process.client.released
    assert process.tools.is_attached()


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
