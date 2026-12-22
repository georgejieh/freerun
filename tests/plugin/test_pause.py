"""Tests for holding foreground computer_use actions while the user is active."""

import pytest
from freerun.plugin.act import Acting
from freerun.plugin.budget import Limits
from freerun.plugin.consent import Consent
from freerun.plugin.live import LiveTools
from freerun.plugin.offers import ToolOffers
from freerun.plugin.pause import IDLE_MS, MAX_WAIT_S, POLL_S, ForegroundPause
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import FakeClient, LocalTurn, approve, read_blob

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
        self.live = LiveTools(
            Settings(), RouteTable(), Limits(), self.consent, attach=lambda *_, **__: self.client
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

    def attach(self) -> None:
        self.live.request("events", {}, 1.0)
        self.client.requests.clear()
        self.client.may_start.clear()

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


def test_no_wait_and_no_attach_before_this_process_attached() -> None:
    fixture = Fixture([0])
    approve(fixture.consent, CONVERSATION, SESSION)
    assert fixture.check(FOREGROUND) is None
    assert not fixture.live.is_attached()
    assert fixture.client.requests == []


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
