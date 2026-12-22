"""Tests for acting while freerun records: act and watch, the action hooks and their delivery."""

import json
import sys
from pathlib import Path

import pytest
from conftest import FakeContext
from freerun.plugin import daemon, routes_guard, schemas
from freerun.plugin.act import (
    NO_TOOL_PATH,
    RECORDING_CONTEXT,
    SETTLE_US,
    TOOLS_FIRST_CONTEXT,
    Acting,
    Delivery,
    action_label,
    action_payload,
    delivery_of,
)
from freerun.plugin.budget import Limits
from freerun.plugin.consent import Consent
from freerun.plugin.daemon import DaemonClient, DaemonError, DaemonRequestError
from freerun.plugin.live import LiveTools
from freerun.plugin.live_errors import NOT_RECORDING
from freerun.plugin.offers import NOT_OFFERED, ToolOffers
from freerun.plugin.registration import register
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import FakeClient, LocalTurn, approve, read_blob

CONVERSATION = "conversation-1"
SESSION = "session-1"
IDS = {"conversation_id": CONVERSATION, "session_id": SESSION, "task_id": "task-1"}
HOOK_IDS = {"conversation_id": CONVERSATION, "session_id": SESSION}
NOW_US = 5_000_000
RECORDING_ID = "0123456789abcdef"
EVENTS = {"v": 1, "id": 1, "ok": True, "recording_id": RECORDING_ID, "events": []}
STATUS = {
    "v": 1, "id": 1, "ok": True, "recording": True, "recording_id": RECORDING_ID,
    "state": "running", "duration_us": NOW_US,
}  # fmt: skip
CLICKED = json.dumps({"ok": True, "action": "click", "verdict": {"decision": "done"}})
DENIED = json.dumps({"error": "denied by user", "action": "click"})
WITH_COMPUTER_USE = {"tools": [{"type": "function", "function": {"name": "computer_use"}}]}
WITHOUT_COMPUTER_USE = {"tools": [{"type": "function", "function": {"name": "terminal"}}]}
CATALOG = (
    "Search 2 additional tools that are loaded on demand.\n\n"
    "Deferred tool catalog (call schemas via `tool_describe`, invoke via `tool_call`):\n"
)
THROUGH_TOOL_SEARCH = {
    "tools": [
        {"type": "function", "function": {"name": name, "description": description}}
        for name, description in (
            ("terminal", ""),
            ("tool_search", CATALOG + "- computer_use: Drive the desktop.\n- session_search"),
            ("tool_describe", ""),
            ("tool_call", ""),
        )
    ]
}


def event_answer(args: dict[str, object], now_us: int = NOW_US) -> dict[str, object]:
    """The answer to `event`: `t_us` as asked, or now less `ago_us`, or now."""
    t_us = args.get("t_us", now_us - int(args.get("ago_us", 0)))
    return {"v": 1, "id": 1, "ok": True, "recording_id": RECORDING_ID, **args, "t_us": t_us}


class Fixture:
    """Acting on a stand-in freerund client and a stand-in computer_use.

    The stand-in computer_use takes `action_us` of the recording clock.
    """

    def __init__(self, answers: dict[str, object] | None = None) -> None:
        self.now_us = NOW_US
        self.action_us = 0
        answers = {
            "event": lambda args: event_answer(args, self.now_us),
            "events": EVENTS,
            "status": STATUS,
            **(answers or {}),
        }
        self.client = FakeClient(answers)
        self.consent = Consent(LocalTurn())
        self.routes = RouteTable()
        self.routes.on_pre_api_request(session_id=SESSION, provider="openai-codex")
        self.live = LiveTools(
            Settings(), self.routes, Limits(), self.consent, attach=lambda *_, **__: self.client
        )
        self.offers = ToolOffers()
        self.offers.record(SESSION, WITH_COMPUTER_USE)
        self.computer_use_result: object = CLICKED
        self.dispatched: list[tuple[dict[str, object], dict[str, object], int]] = []
        self.tools: list[str] = []
        self.acting = Acting(
            Settings(), self.routes, self.live, self.consent, self.offers, call=self.dispatch
        )

    def dispatch(self, tool_name: str, args: dict[str, object], **kwargs: object) -> object:
        """Run the stand-in computer_use, called directly or through the tool_call bridge."""
        self.tools.append(tool_name)
        if tool_name == "tool_call":
            [call] = args["calls"]
            assert call["name"] == "computer_use"
            args = call["arguments"]
        else:
            assert tool_name == "computer_use"
        self.dispatched.append((args, kwargs, len(self.client.requests)))
        self.now_us += self.action_us
        return self.computer_use_result

    def grant(self) -> None:
        approve(self.consent, CONVERSATION, SESSION)

    def attach(self) -> None:
        self.live.request("status", {}, 1.0)
        self.client.requests.clear()

    def events(self) -> list[dict[str, object]]:
        return [args for op, args in self.client.requests if op == "event"]


@pytest.fixture
def acting() -> Fixture:
    fixture = Fixture({"read": read_blob((4_100_000, 4_600_000), start_us=4_000_000)})
    fixture.grant()
    return fixture


def direct_call(fixture: Fixture, action_us: int = 250_000, **overrides: object) -> None:
    """The on_tool_start and post_tool_call hooks for a computer_use click the model ran itself.

    The click takes `action_us` of the recording clock.
    """
    call = {
        "tool_name": "computer_use",
        "args": {"action": "click", "element": 3},
        "tool_call_id": "call-9",
        **HOOK_IDS,
        **overrides,
    }
    fixture.acting.on_tool_start(**call)
    fixture.now_us += action_us
    fixture.client.answers["status"] = {**STATUS, "duration_us": fixture.now_us}
    finished = {"result": CLICKED, "duration_ms": action_us / 1_000, "status": "ok", **overrides}
    fixture.acting.on_post_tool_call(**{**call, **finished})


def test_act_and_watch_returns_the_result_and_frames_from_the_actions_start(
    acting: Fixture,
) -> None:
    result = acting.acting.act_and_watch({"action": "click", "element": 3, "fps": 4}, **IDS)
    assert isinstance(result, dict)
    first = result["content"][0]["text"]
    assert first.startswith(f"computer_use click element 3 returned: {CLICKED}")
    images = [part for part in result["content"] if part["type"] == "image_url"]
    assert len(images) == 2
    read = acting.client.args_of("read")
    assert (read["start_us"], read["end_us"], read["fps"]) == (NOW_US, NOW_US + 2_000_000, 4)
    [(args, kwargs, _)] = acting.dispatched
    assert args == {"action": "click", "element": 3}
    call_id = kwargs.pop("tool_call_id")
    assert isinstance(call_id, str)
    assert call_id.startswith("freerun-act-")
    assert kwargs == {**IDS, "user_task": None}


def test_capture_after_goes_to_computer_use_and_seconds_stays_with_the_watch(
    acting: Fixture,
) -> None:
    properties = schemas.ACT_AND_WATCH["parameters"]["properties"]
    assert properties["capture_after"]["type"] == "boolean"
    args = {"action": "click", "element": 3, "capture_after": True, "seconds": 1}
    result = acting.acting.act_and_watch(args, **IDS)
    assert isinstance(result, dict)
    [(forwarded, _, _)] = acting.dispatched
    assert forwarded == {"action": "click", "element": 3, "capture_after": True}


def test_the_frames_go_on_past_an_action_that_outlasts_the_seconds(acting: Fixture) -> None:
    acting.action_us = 3_000_000
    acting.acting.act_and_watch({"action": "click", "element": 3, "seconds": 1}, **IDS)
    read = acting.client.args_of("read")
    assert read["start_us"] == NOW_US
    assert read["end_us"] == NOW_US + 3_000_000 + SETTLE_US


def test_act_and_watch_reads_the_clock_then_acts_then_puts_the_action_on_the_timeline(
    acting: Fixture,
) -> None:
    acting.action_us = 300_000
    acting.acting.act_and_watch({"action": "key", "keys": "ctrl+s", "seconds": 1}, **IDS)
    [(_, _, requests_before)] = acting.dispatched
    assert requests_before == 1
    assert acting.client.ops() == ["status", "event", "event", "read", "events"]
    start, end = acting.events()
    assert (start["kind"], end["kind"]) == ("action_start", "action_end")
    assert start["t_us"] == NOW_US
    assert "t_us" not in end
    assert start["label"] == end["label"] == "computer_use key ctrl+s"
    assert start["delivery"] == end["delivery"] == "background"


def test_every_request_of_an_action_names_the_recording_it_began_on(acting: Fixture) -> None:
    action = {"action": "click", "element": 2, "delivery_mode": "foreground"}
    acting.computer_use_result = json.dumps({"ok": True, "delivery_mode": "foreground"})
    acting.acting.act_and_watch(action, **IDS)
    named = [args for op, args in acting.client.requests if op != "status"]
    assert [args.get("recording_id") for args in named] == [RECORDING_ID] * len(named)


def test_an_action_whose_recording_ended_returns_its_result_with_the_change(
    acting: Fixture,
) -> None:
    acting.client.answers["event"] = DaemonRequestError(
        "recording_changed", f"recording {RECORDING_ID} has ended; recording ab runs now"
    )
    result = json.loads(acting.acting.act_and_watch({"action": "click", "element": 1}, **IDS))
    assert result["computer_use"] == CLICKED
    assert result["code"] == "recording_changed"
    assert "read" not in acting.client.ops()


def test_a_denied_action_returns_its_denial_and_no_frames(acting: Fixture) -> None:
    acting.computer_use_result = DENIED
    result = acting.acting.act_and_watch({"action": "click", "coordinate": [5, 6]}, **IDS)
    assert result == DENIED
    assert acting.client.ops() == ["status"]


def test_a_failed_action_returns_its_error_and_no_frames(acting: Fixture) -> None:
    acting.computer_use_result = json.dumps({"ok": False, "action": "type", "code": "x"})
    result = acting.acting.act_and_watch({"action": "type", "text": "secret"}, **IDS)
    assert result == acting.computer_use_result
    assert acting.client.ops() == ["status"]


def test_act_and_watch_without_a_recording_says_to_start_one(acting: Fixture) -> None:
    acting.client.answers["status"] = {"v": 1, "id": 1, "ok": True, "recording": False}
    result = json.loads(acting.acting.act_and_watch({"action": "click", "element": 1}, **IDS))
    assert result == {"error": NOT_RECORDING, "code": "not_recording"}
    assert "freerun_start" in result["error"]
    assert acting.dispatched == []


def test_act_and_watch_on_an_ended_recording_acts_on_nothing(acting: Fixture) -> None:
    acting.client.answers["status"] = {**STATUS, "state": "ended", "reason": "target_closed"}
    result = json.loads(acting.acting.act_and_watch({"action": "click", "element": 1}, **IDS))
    assert result["code"] == "recording_ended"
    assert "target_closed" in result["error"]
    assert "freerun_stop" in result["error"]
    assert acting.dispatched == []
    assert acting.client.ops() == ["status"]


def test_act_and_watch_needs_consent_before_anything_runs() -> None:
    fixture = Fixture()
    result = json.loads(fixture.acting.act_and_watch({"action": "click", "element": 1}, **IDS))
    assert result["code"] == "consent_required"
    assert fixture.client.requests == []
    assert fixture.dispatched == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"action": "capture"}, "action must be one of"),
        ({"action": "wait", "seconds": 1}, "action must be one of"),
        ({"action": "click", "seconds": 11}, "seconds must be from 0.5 to 10"),
        ({"action": "click", "fps": 0}, "fps must be above 0"),
    ],
)
def test_act_and_watch_refuses_bad_arguments_before_acting(
    acting: Fixture, args: dict[str, object], message: str
) -> None:
    result = json.loads(acting.acting.act_and_watch(args, **IDS))
    assert message in result["error"]
    assert acting.client.requests == []
    assert acting.dispatched == []


def test_a_foreground_action_takes_the_cursor_and_status_counts_it(acting: Fixture) -> None:
    acting.computer_use_result = json.dumps(
        {"ok": True, "action": "click", "delivery_mode": "foreground"}
    )
    action = {"action": "click", "element": 2, "delivery_mode": "foreground"}
    acting.acting.act_and_watch(action, **IDS)
    start, end, taken = acting.events()
    assert start["delivery"] == end["delivery"] == "foreground"
    assert taken == {"kind": "cursor_taken", "label": "computer_use click element 2",
                     "t_us": NOW_US, "recording_id": RECORDING_ID}  # fmt: skip
    status = json.loads(acting.live.status({}, **HOOK_IDS))
    assert status["cursor_taken_in_session"] == 1
    other = json.loads(acting.live.status({}, conversation_id=CONVERSATION, session_id="s2"))
    assert other["cursor_taken_in_session"] == 0


def test_a_background_action_takes_no_cursor(acting: Fixture) -> None:
    acting.acting.act_and_watch({"action": "scroll", "direction": "down"}, **IDS)
    assert [event["kind"] for event in acting.events()] == ["action_start", "action_end"]
    assert json.loads(acting.live.status({}, **HOOK_IDS))["cursor_taken_in_session"] == 0


def test_a_direct_call_starts_its_action_when_it_started_on_its_recording(
    acting: Fixture,
) -> None:
    acting.attach()
    direct_call(acting)
    start, end = acting.events()
    assert start == {"kind": "action_start", "label": "computer_use click element 3",
                     "delivery": "background", "bring_to_front": False,
                     "recording_id": RECORDING_ID, "t_us": NOW_US}  # fmt: skip
    assert end == {"kind": "action_end", "label": "computer_use click element 3",
                   "delivery": "background", "bring_to_front": False,
                   "recording_id": RECORDING_ID}  # fmt: skip


def test_a_direct_foreground_call_adds_cursor_taken_at_its_start(acting: Fixture) -> None:
    acting.attach()
    args = {"action": "type", "text": "hi", "delivery_mode": "foreground"}
    direct_call(acting, action_us=400_000, args=args)
    kinds = [(event["kind"], event.get("t_us")) for event in acting.events()]
    assert kinds == [
        ("action_start", NOW_US),
        ("action_end", None),
        ("cursor_taken", NOW_US),
    ]


def test_a_direct_call_names_the_recording_it_started_on(acting: Fixture) -> None:
    acting.attach()
    acting.acting.on_tool_start(
        tool_name="computer_use", args={"action": "click", "element": 3},
        tool_call_id="call-9", **HOOK_IDS,
    )  # fmt: skip
    acting.client.answers["status"] = {**STATUS, "recording_id": "fedcba9876543210"}
    acting.client.answers["event"] = DaemonRequestError("recording_changed", "another runs")
    acting.acting.on_post_tool_call(
        tool_name="computer_use", args={"action": "click", "element": 3}, result=CLICKED,
        status="ok", tool_call_id="call-9", **HOOK_IDS,
    )  # fmt: skip
    [start] = acting.events()
    assert start["recording_id"] == RECORDING_ID


def test_direct_calls_without_a_call_id_are_left_out(acting: Fixture) -> None:
    acting.attach()
    click = {"tool_name": "computer_use", "args": {"action": "click", "element": 3}, **HOOK_IDS}
    acting.acting.on_tool_start(**click, tool_call_id="")
    acting.acting.on_tool_start(**click)
    acting.acting.on_post_tool_call(**click, result=CLICKED, status="ok", tool_call_id="")
    acting.acting.on_post_tool_call(**click, result=CLICKED, status="ok")
    assert acting.client.requests == []


def test_a_direct_call_whose_start_was_not_noted_is_left_out(acting: Fixture) -> None:
    acting.attach()
    acting.acting.on_post_tool_call(
        tool_name="computer_use", args={"action": "click", "element": 3}, result=CLICKED,
        duration_ms=250, status="ok", tool_call_id="call-9", **HOOK_IDS,
    )  # fmt: skip
    assert acting.client.requests == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"tool_name": "terminal"},
        {"args": {"action": "capture"}},
        {"result": DENIED},
        {"status": "blocked"},
        {"session_id": "other", "conversation_id": "other"},
    ],
)
def test_direct_calls_that_did_not_act_with_consent_add_no_events(
    acting: Fixture, overrides: dict[str, object]
) -> None:
    acting.attach()
    direct_call(acting, **overrides)
    assert acting.events() == []


def test_direct_calls_never_start_freerund(acting: Fixture) -> None:
    direct_call(acting)
    assert acting.client.requests == []
    assert not acting.live.is_attached()


def test_a_direct_call_on_a_stopped_recording_is_left_out_quietly(acting: Fixture) -> None:
    acting.attach()
    acting.client.answers["event"] = DaemonRequestError("not_recording", "no recording")
    direct_call(acting)
    assert acting.client.ops() == ["status", "event"]


def test_a_direct_call_while_nothing_records_is_left_out_quietly(acting: Fixture) -> None:
    acting.attach()
    acting.client.answers["status"] = {"v": 1, "id": 1, "ok": True, "recording": False}
    acting.acting.on_tool_start(
        tool_name="computer_use", args={"action": "click", "element": 3},
        tool_call_id="call-9", **HOOK_IDS,
    )  # fmt: skip
    acting.acting.on_post_tool_call(
        tool_name="computer_use", args={"action": "click", "element": 3}, result=CLICKED,
        status="ok", tool_call_id="call-9", **HOOK_IDS,
    )  # fmt: skip
    assert acting.client.ops() == ["status"]


def registered(fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    """The client of freerun registered on `fake_ctx`, approved and offered computer_use."""
    client = FakeClient({"event": event_answer, "events": EVENTS, "status": STATUS,
                         "read": read_blob((4_100_000,), start_us=4_000_000)})  # fmt: skip
    monkeypatch.setattr(DaemonClient, "attach", lambda settings, **_: client)
    register(fake_ctx)
    fake_ctx.callable_tools["computer_use"] = lambda args, **ids: CLICKED
    hook_ids = {**HOOK_IDS, "tool_call_id": "call-1"}
    fake_ctx.call_hook("pre_tool_call", tool_name="freerun_start", args={}, **hook_ids)
    fake_ctx.call_hook("on_tool_start", tool_name="freerun_start", **hook_ids)
    fake_ctx.call_hook("pre_api_request", session_id=SESSION,
                       request={"method": "POST", "body": WITH_COMPUTER_USE})  # fmt: skip
    return client


def test_computer_use_runs_through_hermess_tool_path_and_goes_on_the_timeline_once(
    fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = registered(fake_ctx, monkeypatch)
    act = fake_ctx.tools["freerun_act_and_watch"]["handler"]
    result = act({"action": "click", "element": 1}, **IDS, user_task="open the file")
    assert isinstance(result, dict), result
    kinds = [args["kind"] for op, args in client.requests if op == "event"]
    assert kinds == ["action_start", "action_end"]
    [(name, args, ids)] = fake_ctx.called
    assert (name, args) == ("computer_use", {"action": "click", "element": 1})
    assert ids["session_id"] == SESSION
    assert ids["conversation_id"] == CONVERSATION
    assert ids["task_id"] == "task-1"
    assert ids["user_task"] == "open the file"
    assert str(ids["tool_call_id"]).startswith("freerun-act-")
    assert fake_ctx.approvals == []


def test_a_block_from_another_plugin_reaches_the_model_and_reads_no_frames(
    fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = registered(fake_ctx, monkeypatch)

    def guard(*, tool_name: str = "", **_: object) -> dict[str, str] | None:
        if tool_name == "computer_use":
            return {"action": "block", "message": "clicks are off today"}
        return None

    fake_ctx.register_hook("pre_tool_call", guard)
    ran: list[object] = []
    fake_ctx.callable_tools["computer_use"] = lambda args, **ids: ran.append(args) or CLICKED
    act = fake_ctx.tools["freerun_act_and_watch"]["handler"]
    result = act({"action": "click", "element": 1}, **IDS)
    assert json.loads(result) == {"error": "clicks are off today"}
    assert ran == []
    assert [op for op, _ in client.requests] == ["status"]


ADDRESS_BAR_PAGE = json.dumps({
    "mode": "ax", "app": "Google Chrome", "window_title": "New Tab - Google Chrome",
    "elements": [{"index": 1, "role": "Edit", "label": "Address and search bar"}],
})  # fmt: skip


def in_the_address_bar(
    fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeClient, list[dict[str, object]]]:
    """The registered plugin with web_search offered, after a click in Chrome's address bar.

    Returns the client and the list of actions the screen search guard evaluated.
    """
    client = registered(fake_ctx, monkeypatch)
    fake_ctx.call_hook("pre_api_request", session_id=SESSION, request={
        "method": "POST", "body": {"tools": [{"name": "computer_use"}, {"name": "web_search"}]},
    })  # fmt: skip
    fake_ctx.callable_tools["computer_use"] = lambda args, **ids: (
        ADDRESS_BAR_PAGE if args["action"] == "capture" else CLICKED
    )
    fake_ctx.handle_function_call("computer_use", {"action": "capture"}, **IDS)
    fake_ctx.handle_function_call("computer_use", {"action": "click", "element": 1}, **IDS)
    fake_ctx.callable_tools["freerun_act_and_watch"] = fake_ctx.tools["freerun_act_and_watch"][
        "handler"
    ]
    evaluated: list[dict[str, object]] = []
    check = routes_guard.screen_search

    def counted(args: dict[str, object], screen: routes_guard.Screen) -> object:
        evaluated.append(dict(args))
        return check(args, screen)

    monkeypatch.setattr(routes_guard, "screen_search", counted)
    fake_ctx.called.clear()
    client.requests.clear()
    return client, evaluated


def test_a_screen_search_through_act_and_watch_is_a_failed_action_with_no_frames(
    fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, evaluated = in_the_address_bar(fake_ctx, monkeypatch)
    search = {"action": "type", "text": "weather in paris"}
    result = fake_ctx.handle_function_call("freerun_act_and_watch", search, **IDS)
    message = json.loads(result)["error"]
    assert "web_search tool" in message
    assert evaluated == [search]
    assert [name for name, _, _ in fake_ctx.called] == ["freerun_act_and_watch", "computer_use"]
    assert client.ops() == ["status"]


def test_an_allowed_action_through_act_and_watch_is_evaluated_once_and_runs(
    fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, evaluated = in_the_address_bar(fake_ctx, monkeypatch)
    url = {"action": "type", "text": "example.com"}
    result = fake_ctx.handle_function_call("freerun_act_and_watch", url, **IDS)
    assert isinstance(result, dict), result
    assert evaluated == [url]
    assert "read" in client.ops()


def test_without_hermess_tool_path_act_and_watch_says_so_before_acting(
    fake_ctx: FakeContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = registered(fake_ctx, monkeypatch)
    monkeypatch.setitem(sys.modules, "tools.calls", None)
    act = fake_ctx.tools["freerun_act_and_watch"]["handler"]
    result = json.loads(act({"action": "click", "element": 1}, **IDS))
    assert result["error"].startswith(NO_TOOL_PATH)
    assert client.requests == []


@pytest.mark.parametrize(
    "requests",
    [[], [WITHOUT_COMPUTER_USE], [WITH_COMPUTER_USE, WITHOUT_COMPUTER_USE], [{"model": "m"}]],
    ids=["no request", "not offered", "no longer offered", "no tools"],
)
def test_act_and_watch_refuses_unless_the_latest_request_offered_computer_use(
    requests: list[dict[str, object]],
) -> None:
    fixture = Fixture()
    fixture.grant()
    fixture.offers.on_session_finalize(session_id=SESSION)
    for request in requests:
        fixture.offers.record(SESSION, request)
    result = json.loads(fixture.acting.act_and_watch({"action": "click", "element": 1}, **IDS))
    assert result == {"error": NOT_OFFERED, "code": "computer_use_disabled"}
    assert fixture.client.requests == []
    assert fixture.dispatched == []


def test_act_and_watch_acts_once_the_latest_request_offers_computer_use(acting: Fixture) -> None:
    acting.offers.record(SESSION, WITHOUT_COMPUTER_USE)
    acting.offers.record(SESSION, WITH_COMPUTER_USE)
    result = acting.acting.act_and_watch({"action": "click", "element": 1}, **IDS)
    assert isinstance(result, dict)
    assert len(acting.dispatched) == 1
    assert acting.tools == ["computer_use"]


def test_act_and_watch_calls_computer_use_through_tool_call_when_only_the_catalog_lists_it(
    acting: Fixture,
) -> None:
    acting.offers.record(SESSION, THROUGH_TOOL_SEARCH)
    result = acting.acting.act_and_watch({"action": "click", "element": 1}, **IDS)
    assert isinstance(result, dict)
    assert acting.tools == ["tool_call"]
    assert acting.dispatched[0][0] == {"action": "click", "element": 1}


def test_the_context_shows_only_while_a_recording_runs(acting: Fixture) -> None:
    assert acting.acting.on_pre_llm_call(session_id=SESSION) is None
    acting.attach()
    context = f"{RECORDING_CONTEXT}\n{TOOLS_FIRST_CONTEXT}"
    assert acting.acting.on_pre_llm_call(session_id=SESSION) == {"context": context}
    assert acting.acting.on_pre_llm_call(session_id="other") is None
    acting.client.answers["status"] = {**STATUS, "state": "paused"}
    assert acting.acting.on_pre_llm_call(session_id=SESSION) == {"context": context}
    acting.client.answers["status"] = {**STATUS, "state": "stopped"}
    assert acting.acting.on_pre_llm_call(session_id=SESSION) is None
    acting.client.answers["status"] = {"v": 1, "id": 1, "ok": True, "recording": False}
    assert acting.acting.on_pre_llm_call(session_id=SESSION) is None


def test_a_pending_watch_keeps_the_tools_first_line_without_a_recording(
    acting: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    acting.attach()
    acting.client.answers["status"] = {"v": 1, "id": 1, "ok": True, "recording": False}
    monkeypatch.setattr(acting.live, "has_pending", lambda session_id: session_id == SESSION)
    assert acting.acting.on_pre_llm_call(session_id=SESSION) == {"context": TOOLS_FIRST_CONTEXT}


def test_the_context_never_starts_freerund() -> None:
    fixture = Fixture()
    fixture.grant()
    assert fixture.acting.on_pre_llm_call(session_id=SESSION) is None
    assert not fixture.live.is_attached()
    assert fixture.client.requests == []


class GoneDaemon:
    """Acting on a real client whose daemon is gone, with installing and starting one recorded."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.spawned: list[int] = []
        self.installed: list[int] = []
        self.client = DaemonClient(Settings(), tmp_path)

        def spawn(*_: object) -> object:
            self.spawned.append(1)
            raise DaemonError("no daemon in this test")

        def install(_: Settings) -> Path:
            self.installed.append(1)
            return tmp_path / "freerund.exe"

        monkeypatch.setattr(daemon, "spawn_daemon", spawn)
        monkeypatch.setattr(daemon, "ensure_daemon", install)
        self.consent = Consent(LocalTurn())
        approve(self.consent, CONVERSATION, SESSION)
        self.routes = RouteTable()
        self.live = LiveTools(
            Settings(), self.routes, Limits(), self.consent, attach=lambda *_, **__: self.client
        )
        self.live._client = self.client
        offers = ToolOffers()
        offers.record(SESSION, WITH_COMPUTER_USE)
        self.acting = Acting(Settings(), self.routes, self.live, self.consent, offers)


@pytest.fixture
def gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GoneDaemon:
    return GoneDaemon(tmp_path, monkeypatch)


def test_the_context_never_restarts_freerund_after_it_exited(gone: GoneDaemon) -> None:
    assert gone.live.is_attached()
    assert gone.acting.on_pre_llm_call(session_id=SESSION) is None
    assert gone.spawned == gone.installed == []


def test_a_direct_call_never_restarts_freerund_after_it_exited(gone: GoneDaemon) -> None:
    gone.acting.on_tool_start(
        tool_name="computer_use", args={"action": "click", "element": 3}, **HOOK_IDS
    )
    gone.acting.on_post_tool_call(
        tool_name="computer_use",
        args={"action": "click", "element": 3},
        result=CLICKED,
        duration_ms=250,
        status="ok",
        **HOOK_IDS,
    )
    assert gone.spawned == gone.installed == []


def test_only_a_start_request_starts_freerund(gone: GoneDaemon) -> None:
    with pytest.raises(DaemonError):
        gone.live.request("status", {}, 1.0)
    assert gone.spawned == gone.installed == []
    with pytest.raises(DaemonError):
        gone.live.request("start", {}, 1.0, may_start=True)
    assert gone.spawned == gone.installed == [1]


def test_acting_never_starts_freerund(gone: GoneDaemon) -> None:
    gone.acting._call = lambda *_, **__: CLICKED
    result = json.loads(gone.acting.act_and_watch({"action": "click", "element": 3}, **IDS))
    assert gone.spawned == gone.installed == []
    assert result["error"] == "No recording is running. Call freerun_start to start one."


def test_the_context_line_needs_consent() -> None:
    fixture = Fixture()
    fixture.attach()
    assert fixture.acting.on_pre_llm_call(session_id=SESSION) is None


@pytest.mark.parametrize(
    ("args", "payload", "delivery"),
    [
        ({"action": "click"}, {"ok": True}, Delivery("background", bring_to_front=False)),
        ({"action": "click", "delivery_mode": "foreground"}, None,
         Delivery("foreground", bring_to_front=False)),
        ({"action": "click"}, {"ok": True, "delivery_mode": "foreground"},
         Delivery("foreground", bring_to_front=False)),
        ({"action": "key", "delivery_mode": "foreground", "bring_to_front": True}, {"ok": True},
         Delivery("foreground", bring_to_front=True)),
        ({"action": "key", "delivery_mode": "foreground"},
         {"ok": True, "meta": {"foreground_focus": {"invoked": True}}},
         Delivery("foreground", bring_to_front=True)),
        ({"action": "focus_app", "app": "Notepad", "raise_window": True}, {"ok": True},
         Delivery("foreground", bring_to_front=True)),
        ({"action": "click", "bring_to_front": True}, {"ok": True},
         Delivery("background", bring_to_front=False)),
    ],
)  # fmt: skip
def test_delivery_is_named_from_the_result_and_the_arguments(
    args: dict[str, object], payload: dict[str, object] | None, delivery: Delivery
) -> None:
    assert delivery_of(args, payload) == delivery
    assert delivery.takes_cursor == (delivery.mode == "foreground")


def test_the_payload_of_a_result_with_a_capture_is_its_action_result() -> None:
    result = {"_multimodal": True, "content": [], "action_result": {"ok": True, "action": "key"}}
    assert action_payload(result) == {"ok": True, "action": "key"}
    assert action_payload("not json") is None


def test_labels_name_the_target_but_never_typed_text() -> None:
    assert action_label({"action": "type", "text": "password"}) == "computer_use type"
    assert (
        action_label({"action": "focus_app", "app": "Notepad"}) == "computer_use focus_app Notepad"
    )
    assert action_label({"action": "drag", "from_element": 1}) == "computer_use drag"
