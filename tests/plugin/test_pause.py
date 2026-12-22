"""Tests for holding foreground computer_use actions while the user is active."""

import json

import pytest
from freerun.plugin.act import Acting
from freerun.plugin.budget import Limits
from freerun.plugin.consent import Consent
from freerun.plugin.daemon import DaemonGone, DaemonNotRunning, DaemonUnreachable, DaemonUnsupported
from freerun.plugin.live import LiveTools
from freerun.plugin.offers import ToolOffers
from freerun.plugin.pause import IDLE_MS, MAX_WAIT_S, POLL_S, ForegroundPause
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import FakeClient, LocalTurn, approve, read_blob
from ownership_fakes import OTHER, OWNER, Process, Recorder, started

CONVERSATION = "conversation-1"
SESSION = "session-1"
IDS = {"conversation_id": CONVERSATION, "session_id": SESSION}
FOREGROUND = {"action": "click", "coordinate": [10, 20], "delivery_mode": "foreground"}
BACKGROUND = {"action": "click", "coordinate": [10, 20], "delivery_mode": "background"}
WITH_COMPUTER_USE = {"tools": [{"name": "computer_use"}]}
CLICKED = '{"ok": true, "action": "click", "delivery_mode": "foreground"}'


class Clock:
    """A monotonic clock that only `sleep` moves."""

    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Fixture:
    """The pause on live tools whose stand-in freerund reports the idle times in `idle_ms`.

    Each `status` answers the next idle time; the last one repeats.
    """

    def __init__(self, idle_ms: list[int | None], *, recording: bool = True) -> None:
        self.idle_ms = idle_ms
        self.recording = recording
        self.recording_ids = ["ab"]
        self.client = FakeClient(
            {
                "status": self.status,
                "event": {"v": 1, "id": 1, "ok": True, "t_us": 1_000, "recording_id": "ab"},
                "events": {"v": 1, "id": 1, "ok": True, "events": [], "truncated": False},
                "read": read_blob(),
            }
        )
        self.consent = Consent(LocalTurn())
        # How each attach asked to start freerund; `attach_error` is raised in place of a client.
        self.attached: list[bool] = []
        self.attach_error: Exception | None = None
        self.live = LiveTools(
            Settings(), RouteTable(), Limits(), self.consent, attach=self.attach_to
        )
        self.clock = Clock()
        self.pause = ForegroundPause(
            self.live, self.consent, clock=self.clock, sleep=self.clock.sleep
        )

    def status(self, _: dict[str, object]) -> dict[str, object]:
        idle = self.idle_ms.pop(0) if len(self.idle_ms) > 1 else self.idle_ms[0]
        ids = self.recording_ids
        recording_id = ids.pop(0) if len(ids) > 1 else ids[0]
        answer: dict[str, object] = {"v": 1, "id": 1, "ok": True, "recording": self.recording}
        if self.recording:
            answer.update(state="running", recording_id=recording_id, duration_us=1_000)
        if idle is not None:
            answer["user_idle_ms"] = idle
        return answer

    def attach_to(self, _: Settings, *, may_start: bool = True) -> FakeClient:
        self.attached.append(may_start)
        if self.attach_error is not None:
            raise self.attach_error
        return self.client

    def attach(self) -> None:
        self.live.request("events", {}, 1.0)
        self.client.requests.clear()
        self.client.may_start.clear()
        self.attached.clear()

    def check(self, args: dict[str, object], **ids: str) -> object:
        return self.pause.on_pre_tool_call(tool_name="computer_use", args=args, **(ids or IDS))

    def paused(self) -> list[dict[str, object]]:
        return [args for op, args in self.client.requests if op == "event"]


def approved(idle_ms: list[int | None], *, recording: bool = True) -> Fixture:
    """The fixture in an approved conversation of a process attached to freerund."""
    fixture = Fixture(idle_ms, recording=recording)
    approve(fixture.consent, CONVERSATION, SESSION)
    fixture.attach()
    return fixture


def test_a_foreground_action_waits_until_the_user_is_idle_then_runs() -> None:
    fixture = approved([200, 300, 700, IDLE_MS + 50])
    assert fixture.check(FOREGROUND) is None
    assert fixture.clock.slept == [POLL_S] * 3
    [event] = fixture.paused()
    waited_us = round(3 * POLL_S * 1_000_000)
    assert event == {
        "kind": "agent_paused",
        "ago_us": waited_us,
        "duration_us": waited_us,
        "gave_up": False,
        "label": "computer_use click at (10, 20)",
        "recording_id": "ab",
    }
    assert set(fixture.client.may_start) == {False}


def test_a_wait_goes_on_against_a_recording_that_replaced_the_first() -> None:
    fixture = approved([200, 300, 700, IDLE_MS + 50])
    fixture.recording_ids = ["ab", "cd"]
    assert fixture.check(FOREGROUND) is None
    assert fixture.clock.slept == [POLL_S] * 3
    [event] = fixture.paused()
    assert event["recording_id"] == "cd"
    assert event["gave_up"] is False
    assert event["ago_us"] == event["duration_us"] == round(2 * POLL_S * 1_000_000)


def test_a_user_active_on_a_recording_that_replaced_the_first_blocks_at_the_first_cap() -> None:
    fixture = approved([200, 300, 0])
    fixture.recording_ids = ["ab", "cd"]
    directive = fixture.check(FOREGROUND)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"
    assert sum(fixture.clock.slept) == pytest.approx(MAX_WAIT_S)
    [event] = fixture.paused()
    assert event["recording_id"] == "cd"
    assert event["gave_up"] is True


def test_a_foreground_action_gives_up_at_the_cap_and_is_blocked() -> None:
    fixture = approved([0])
    directive = fixture.check(FOREGROUND)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"
    assert "using the keyboard or mouse" in directive["message"]
    assert "delivery_mode background" in directive["message"]
    assert sum(fixture.clock.slept) == pytest.approx(MAX_WAIT_S)
    assert max(fixture.clock.slept) <= POLL_S
    [event] = fixture.paused()
    assert event["gave_up"] is True
    assert event["duration_us"] == pytest.approx(MAX_WAIT_S * 1_000_000, abs=1)


def test_a_background_action_never_waits() -> None:
    fixture = approved([0])
    assert fixture.check(BACKGROUND) is None
    assert fixture.check({"action": "click", "coordinate": [1, 2]}) is None
    assert fixture.check({"action": "capture", "delivery_mode": "foreground"}) is None
    assert fixture.clock.slept == []
    assert fixture.client.requests == []


def test_a_focus_app_that_raises_its_window_waits_like_a_foreground_action() -> None:
    fixture = approved([0, IDLE_MS])
    assert fixture.check({"action": "focus_app", "app": "Notepad", "raise_window": True}) is None
    assert len(fixture.paused()) == 1


def test_an_idle_user_lets_the_action_run_at_once_without_an_event() -> None:
    fixture = approved([IDLE_MS])
    assert fixture.check(FOREGROUND) is None
    assert fixture.clock.slept == []
    assert fixture.paused() == []


@pytest.mark.parametrize("idle_ms", [[None], [0]])
def test_no_wait_without_a_recording_or_watched_input(idle_ms: list[int | None]) -> None:
    fixture = approved(idle_ms, recording=idle_ms != [0])
    assert fixture.check(FOREGROUND) is None
    assert fixture.clock.slept == []


def test_no_wait_in_a_conversation_without_approval() -> None:
    fixture = Fixture([0])
    approve(fixture.consent, CONVERSATION, SESSION)
    fixture.attach()
    other = {"conversation_id": "conversation-2", "session_id": "session-2"}
    assert fixture.check(FOREGROUND, **other) is None
    assert fixture.client.requests == []


def test_a_process_that_has_not_attached_attaches_without_starting_freerund_and_waits() -> None:
    fixture = Fixture([0])
    approve(fixture.consent, CONVERSATION, SESSION)
    directive = fixture.check(FOREGROUND)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"
    assert sum(fixture.clock.slept) == pytest.approx(MAX_WAIT_S)
    assert fixture.attached == [False]
    assert set(fixture.client.may_start) == {False}


@pytest.mark.parametrize(
    "error", [DaemonNotRunning("freerund is not running"), DaemonUnsupported("Windows only")]
)
def test_no_wait_when_no_freerund_can_run(error: Exception) -> None:
    fixture = Fixture([0])
    approve(fixture.consent, CONVERSATION, SESSION)
    fixture.attach_error = error
    assert fixture.check(FOREGROUND) is None
    assert fixture.clock.slept == []
    assert fixture.attached == [False]


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("freerund did not answer `status` in time"),
        DaemonUnreachable("it speaks protocol 6"),
        DaemonGone("the connection to freerund ended"),
    ],
)
def test_a_freerund_that_cannot_say_whether_the_user_is_active_holds_the_action(
    error: Exception,
) -> None:
    fixture = approved([0])
    fixture.client.answers["status"] = error
    directive = fixture.check(FOREGROUND)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"
    assert "could not tell whether the user is using the keyboard or mouse" in directive["message"]
    assert str(error) in directive["message"]
    assert sum(fixture.clock.slept) == pytest.approx(MAX_WAIT_S)
    assert fixture.paused() == []


def test_a_status_that_fails_once_while_the_user_is_active_keeps_the_wait_going() -> None:
    fixture = approved([0, 0, IDLE_MS])
    answers = iter([fixture.status, TimeoutError("late"), fixture.status, fixture.status])

    def status(args: dict[str, object]) -> object:
        answer = next(answers)
        return answer(args) if callable(answer) else answer

    fixture.client.answers["status"] = status
    assert fixture.check(FOREGROUND) is None
    assert fixture.clock.slept == [POLL_S] * 3
    [event] = fixture.paused()
    assert event["gave_up"] is False


def test_a_slow_freerund_cannot_stretch_the_wait_past_its_cap() -> None:
    fixture = approved([0])
    asked = fixture.client.request
    timeouts: list[float] = []

    def slow(
        op: str,
        args: dict[str, object] | None = None,
        *,
        timeout_s: float,
        may_start: bool = True,
        connection: object = None,
    ) -> object:
        if op == "status":
            timeouts.append(timeout_s)
            fixture.clock.now += min(timeout_s, 1.0)
            if timeout_s < 1.0:
                raise TimeoutError("freerund did not answer in time")
        return asked(op, args, timeout_s=timeout_s, may_start=may_start, connection=connection)

    fixture.client.request = slow  # type: ignore[method-assign]
    blocked = fixture.check(FOREGROUND)
    assert isinstance(blocked, dict)
    assert blocked["action"] == "block"
    assert fixture.clock.now - 100.0 <= MAX_WAIT_S + 1e-9
    assert all(timeout_s > 0 for timeout_s in timeouts)


def test_a_status_without_a_recording_id_holds_the_action() -> None:
    fixture = approved([0])
    fixture.recording_ids = [""]
    directive = fixture.check(FOREGROUND)
    assert isinstance(directive, dict)
    assert "names no recording" in directive["message"]


def test_act_and_watch_waits_before_its_action_and_its_inner_call_is_not_held() -> None:
    fixture = approved([0, IDLE_MS])
    offers = ToolOffers()
    offers.record(SESSION, WITH_COMPUTER_USE)
    inner: list[object] = []

    def call(tool_name: str, args: dict[str, object], **_: object) -> str:
        inner.append(fixture.check(args))
        return CLICKED

    acting = Acting(
        Settings(), RouteTable(), fixture.live, fixture.consent, offers, call=call,
        hold=fixture.pause.hold,
    )  # fmt: skip
    acting.act_and_watch(dict(FOREGROUND), **IDS)
    assert inner == [None]
    kinds = [args["kind"] for args in fixture.paused()]
    assert kinds[:2] == ["agent_paused", "action_start"]


def test_act_and_watch_returns_the_block_without_acting_when_the_user_stays_active() -> None:
    fixture = approved([0])
    offers = ToolOffers()
    offers.record(SESSION, WITH_COMPUTER_USE)
    calls: list[str] = []
    acting = Acting(
        Settings(), RouteTable(), fixture.live, fixture.consent, offers,
        call=lambda tool_name, args, **_: calls.append(tool_name), hold=fixture.pause.hold,
    )  # fmt: skip
    result = acting.act_and_watch(dict(FOREGROUND), **IDS)
    assert isinstance(result, str)
    assert '"code": "user_active"' in result
    assert calls == []
    assert [args["kind"] for args in fixture.paused()] == ["agent_paused"]


def test_act_and_watch_returns_why_when_freerund_cannot_say_whether_the_user_is_active() -> None:
    fixture = approved([0])
    fixture.client.answers["status"] = TimeoutError("freerund did not answer `status` in time")
    offers = ToolOffers()
    offers.record(SESSION, WITH_COMPUTER_USE)
    calls: list[str] = []
    acting = Acting(
        Settings(), RouteTable(), fixture.live, fixture.consent, offers,
        call=lambda tool_name, args, **_: calls.append(tool_name), hold=fixture.pause.hold,
    )  # fmt: skip
    result = acting.act_and_watch(dict(FOREGROUND), **IDS)
    assert isinstance(result, str)
    assert '"code": "activity_unknown"' in result
    assert calls == []


def test_a_process_whose_stale_record_was_dropped_still_holds_a_foreground_action() -> None:
    recorder = Recorder()
    recorder.user_idle_ms = 0
    first = started(recorder)
    recorder.stop_by_user()
    second = Process(recorder)
    second.approve(OTHER)
    assert "error" not in json.loads(second.tools.start({}, **OTHER))
    status = json.loads(first.tools.status({}, **OWNER))
    assert status["recording_id"] == "cd"
    assert status["user_idle_ms"] == 0
    assert not first.tools.is_attached()
    clock = Clock()
    pause = ForegroundPause(first.tools, first.consent, clock=clock, sleep=clock.sleep)
    offers = ToolOffers()
    offers.record(OWNER["session_id"], WITH_COMPUTER_USE)
    calls: list[str] = []
    acting = Acting(
        Settings(), RouteTable(), first.tools, first.consent, offers,
        call=lambda tool_name, args, **_: calls.append(tool_name), hold=pause.hold,
    )  # fmt: skip
    result = acting.act_and_watch(dict(FOREGROUND), **OWNER)
    assert isinstance(result, str)
    assert '"code": "user_active"' in result
    assert calls == []
    assert sum(clock.slept) == pytest.approx(MAX_WAIT_S)
    directive = pause.on_pre_tool_call(tool_name="computer_use", args=FOREGROUND, **OWNER)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"
    assert first.attached == [True, False]
    assert recorder.recording


def test_act_and_watch_keeps_the_client_from_the_activity_check_through_the_action() -> None:
    recorder = Recorder()
    recorder.user_idle_ms = IDLE_MS
    first = started(recorder)
    recorder.stop_by_user()
    second = Process(recorder)
    second.approve(OTHER)
    assert "error" not in json.loads(second.tools.start({}, **OTHER))
    clock = Clock()
    pause = ForegroundPause(first.tools, first.consent, clock=clock, sleep=clock.sleep)
    offers = ToolOffers()
    offers.record(OWNER["session_id"], WITH_COMPUTER_USE)
    released_at_action: list[bool] = []

    def call(tool_name: str, args: dict[str, object], **_: object) -> str:
        released_at_action.append(first.client.released)
        return CLICKED

    acting = Acting(
        Settings(), RouteTable(), first.tools, first.consent, offers, call=call, hold=pause.hold
    )
    acting.act_and_watch(dict(FOREGROUND), **OWNER)
    assert released_at_action == [False]
    assert not first.tools._ownership.is_held()
    assert first.client.released
