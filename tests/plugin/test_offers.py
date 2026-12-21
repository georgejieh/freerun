"""Tests for noting which sessions' model requests offered computer_use."""

import json

import pytest
from freerun.plugin.offers import MAX_SESSIONS, ToolOffers, tool_names

SESSION = "session-1"
CHAT = {
    "model": "m",
    "messages": [],
    "tools": [
        {"type": "function", "function": {"name": "terminal", "parameters": {}}},
        {"type": "function", "function": {"name": "computer_use", "parameters": {}}},
    ],
}
RESPONSES = {
    "model": "m",
    "instructions": "",
    "input": [],
    "tools": [{"type": "function", "name": "computer_use", "parameters": {}, "strict": False}],
}
ANTHROPIC = {
    "model": "m",
    "messages": [],
    "tools": [{"name": "computer_use", "description": "", "input_schema": {}}],
}
ANTHROPIC_OAUTH = {"model": "m", "tools": [{"name": "mcp__computer_use", "input_schema": {}}]}
BEDROCK = {"modelId": "m", "toolConfig": {"tools": [{"toolSpec": {"name": "computer_use"}}]}}
WITHOUT = {"model": "m", "tools": [{"type": "function", "function": {"name": "terminal"}}]}


@pytest.mark.parametrize(
    ("request_", "names"),
    [
        (CHAT, {"terminal", "computer_use"}),
        (RESPONSES, {"computer_use"}),
        (ANTHROPIC, {"computer_use"}),
        (ANTHROPIC_OAUTH, {"mcp__computer_use"}),
        (BEDROCK, {"computer_use"}),
        ({"method": "POST", "body": CHAT}, {"terminal", "computer_use"}),
        ({"model": "m", "input": []}, set()),
    ],
    ids=["chat", "responses", "anthropic", "anthropic oauth", "bedrock", "hook copy", "none"],
)
def test_tool_names_reads_every_request_shape(request_: dict[str, object], names: set[str]) -> None:
    assert tool_names(request_) == names


@pytest.mark.parametrize(
    "request_",
    [
        None,
        {"_truncated": True, "original_type": "dict", "preview": '{"method": "POST"'},
        {"method": "POST", "body": "cut"},
        {"model": "m", "tools": [{"name": "terminal"}, {"_truncated_items": 3}]},
        {"model": "m", "tools": "cut"},
    ],
    ids=["missing", "cut short", "body not a dict", "tools cut short", "tools not a list"],
)
def test_tool_names_of_a_request_that_does_not_say_is_none(request_: object) -> None:
    assert tool_names(request_) is None


@pytest.mark.parametrize("request_", [CHAT, RESPONSES, ANTHROPIC, ANTHROPIC_OAUTH, BEDROCK])
def test_a_request_offering_computer_use_lets_the_session_act(request_: dict[str, object]) -> None:
    offers = ToolOffers()
    offers.on_pre_api_request(session_id=SESSION, request={"method": "POST", "body": request_})
    assert offers.refusal(SESSION) is None
    assert offers.refusal("other") is not None


def test_a_session_without_computer_use_is_refused() -> None:
    offers = ToolOffers()
    assert json.loads(offers.refusal(SESSION))["code"] == "computer_use_disabled"
    offers.record(SESSION, WITHOUT)
    assert json.loads(offers.refusal(SESSION))["code"] == "computer_use_disabled"


def test_a_request_that_does_not_say_leaves_the_session_as_it_was() -> None:
    offers = ToolOffers()
    offers.record(SESSION, CHAT)
    offers.on_pre_api_request(session_id=SESSION, request={"_truncated": True, "preview": ""})
    assert offers.refusal(SESSION) is None
    offers.record(SESSION, WITHOUT)
    offers.on_pre_api_request(session_id=SESSION, request={"_truncated": True, "preview": ""})
    assert offers.refusal(SESSION) is not None


def test_the_middleware_records_the_request_and_sends_it_unchanged() -> None:
    offers = ToolOffers()
    sent: list[object] = []

    def next_call(payload: object = None) -> str:
        sent.append(payload)
        return "response"

    answer = offers.on_llm_execution(request=CHAT, next_call=next_call, session_id=SESSION)
    assert answer == "response"
    assert sent == [None]
    assert offers.refusal(SESSION) is None


def test_finalize_and_reset_forget_the_session() -> None:
    offers = ToolOffers()
    offers.record(SESSION, CHAT)
    offers.on_session_finalize(session_id=SESSION)
    assert offers.refusal(SESSION) is not None
    offers.record(SESSION, CHAT)
    offers.on_session_reset(old_session_id=SESSION)
    assert offers.refusal(SESSION) is not None


def test_the_table_keeps_the_most_recent_sessions() -> None:
    offers = ToolOffers()
    for index in range(MAX_SESSIONS + 1):
        offers.record(f"s{index}", CHAT)
    assert offers.refusal("s0") is not None
    assert offers.refusal("s1") is None
    assert offers.refusal(f"s{MAX_SESSIONS}") is None
