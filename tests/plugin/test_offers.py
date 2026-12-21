"""Tests for noting which sessions' model requests offered computer_use."""

import json

import pytest
from freerun.plugin.offers import (
    MAX_SESSIONS,
    ToolOffers,
    catalog_names,
    computer_use_tool,
    tool_names,
)

SESSION = "session-1"
# The tool_search description Hermes builds, with the catalog of the session's deferred tools.
BRIDGE_PROSE = (
    "Search {count} additional tools that are loaded on demand. Send one keyword query per "
    "capability you need; returns matching tool names and descriptions. Then `tool_describe` "
    "loads schemas and `tool_call` invokes. Tools already in your tool list need no search."
)
LISTED = (
    "\n\nEvery tool listed below exists: never call it unavailable, and go straight to "
    "`tool_describe` when you see the exact name.\n\n"
    "Deferred tool catalog (call schemas via `tool_describe`, invoke via `tool_call`):\n"
)
FULL_CATALOG = (
    BRIDGE_PROSE.format(count=3)
    + LISTED
    + "- computer_use: Drive the desktop via cua-driver: screenshots, mouse, keyboard, scroll, "
    "drag.\n"
    "- session_search: Search or read past Hermes conversations (FTS5), or scroll inside one.\n"
    "- process_manage: Poll, wait on, send input to, or kill terminal(background=true) processes."
)
OTHERS_CATALOG = (
    BRIDGE_PROSE.format(count=2)
    + LISTED
    + "- session_search: Search or read past Hermes conversations (FTS5), or scroll inside one.\n"
    "- process_manage: Poll, wait on, send input to, or kill terminal(background=true) processes."
)
PROSE_CATALOG = (
    BRIDGE_PROSE.format(count=2)
    + " Use computer_use for the desktop."
    + LISTED
    + "- desktop_preview: Show a page, like computer_use does.\n"
    "desktop tools (2):\n"
    "- gui_tour: Tour the GUI: computer_use, then drag.\n"
    "- show_tip: Show a tip about computer_use, close_terminal."
)
NAMES_CATALOG = (
    BRIDGE_PROSE.format(count=4)
    + LISTED
    + "- session_search\ndesktop tools (3):\ncomputer_use, gui_tour, show_tip"
)
# Hermes separates a summarized group's count from the rest with a dash, U+2014.
SUMMARY_DASH = chr(0x2014)
SUMMARY_CATALOG = (
    BRIDGE_PROSE.format(count=40)
    + "\n\nThe servers below are connected and their tools ARE available through this bridge.\n\n"
    "Deferred tool catalog (call schemas via `tool_describe`, invoke via `tool_call`):\n"
    f"computer_use (1 tools {SUMMARY_DASH} names not listed; discover via `tool_search`)\n"
    f"github (39 tools {SUMMARY_DASH} names not listed; discover via `tool_search`)"
)


def bridge_request(search_description: str, *, prefix: str = "") -> dict[str, object]:
    """A chat completions request that offers the Tool Search bridge and terminal."""
    tools = [
        ("terminal", "Run a command."),
        ("tool_search", search_description),
        ("tool_describe", "Load the full JSON schemas for tools returned by `tool_search`."),
        ("tool_call", "Invoke deferred tools."),
    ]
    return {
        "model": "m",
        "messages": [],
        "tools": [
            {"type": "function", "function": {"name": prefix + name, "description": text}}
            for name, text in tools
        ],
    }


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


@pytest.mark.parametrize(
    ("description", "names"),
    [
        (FULL_CATALOG, {"computer_use", "session_search", "process_manage"}),
        (OTHERS_CATALOG, {"session_search", "process_manage"}),
        (PROSE_CATALOG, {"desktop_preview", "gui_tour", "show_tip"}),
        (NAMES_CATALOG, {"session_search", "computer_use", "gui_tour", "show_tip"}),
        (SUMMARY_CATALOG, set()),
        (BRIDGE_PROSE.format(count=3), set()),
    ],
    ids=["full", "others", "prose", "names only", "summary", "no catalog"],
)
def test_catalog_names_reads_only_the_listed_entries(description: str, names: set[str]) -> None:
    assert catalog_names(description) == names


@pytest.mark.parametrize(
    ("request_", "tool"),
    [
        (CHAT, "computer_use"),
        (bridge_request(FULL_CATALOG), "tool_call"),
        (bridge_request(NAMES_CATALOG), "tool_call"),
        (bridge_request(FULL_CATALOG, prefix="mcp__"), "tool_call"),
        (bridge_request(OTHERS_CATALOG), ""),
        (bridge_request(PROSE_CATALOG), ""),
        (bridge_request(SUMMARY_CATALOG), ""),
        (bridge_request(BRIDGE_PROSE.format(count=3)), ""),
        ({"model": "m", "tools": bridge_request(FULL_CATALOG)["tools"][:2]}, ""),
        (WITHOUT, ""),
        ({"_truncated": True, "preview": ""}, None),
    ],
    ids=[
        "direct",
        "catalog lists it",
        "names-only catalog lists it",
        "anthropic oauth catalog",
        "catalog lists others",
        "prose mentions it",
        "summary",
        "no catalog",
        "no tool_call",
        "neither",
        "does not say",
    ],
)
def test_computer_use_tool_names_how_the_request_offered_it(
    request_: dict[str, object], tool: str | None
) -> None:
    assert computer_use_tool(request_) == tool


def test_the_catalog_lets_the_session_act_through_tool_call() -> None:
    offers = ToolOffers()
    offers.on_pre_api_request(
        session_id=SESSION, request={"method": "POST", "body": bridge_request(FULL_CATALOG)}
    )
    assert offers.refusal(SESSION) is None
    assert offers.tool_for(SESSION) == "tool_call"
    offers.record(SESSION, CHAT)
    assert offers.tool_for(SESSION) == "computer_use"


@pytest.mark.parametrize("catalog", [OTHERS_CATALOG, PROSE_CATALOG, SUMMARY_CATALOG])
def test_a_catalog_that_does_not_list_computer_use_is_refused(catalog: str) -> None:
    offers = ToolOffers()
    offers.record(SESSION, CHAT)
    offers.record(SESSION, bridge_request(catalog))
    assert offers.tool_for(SESSION) is None
    refusal = json.loads(offers.refusal(SESSION))
    assert refusal["code"] == "computer_use_disabled"
    assert "not enabled or not listed" in refusal["error"]


def cut_short(text: str, keep: int) -> dict[str, object]:
    """The hook's copy of a bridge request whose tool_search description kept `keep` chars."""
    cut = f"{text[:keep]}...[truncated {len(text) - keep} chars]"
    return {"method": "POST", "body": bridge_request(cut)}


def test_a_hook_copy_with_its_catalog_cut_short_says_only_what_it_lists() -> None:
    offers = ToolOffers()
    offers.record(SESSION, bridge_request(FULL_CATALOG))
    offers.on_pre_api_request(session_id=SESSION, request=cut_short(OTHERS_CATALOG, 300))
    assert offers.tool_for(SESSION) == "tool_call"
    offers.record(SESSION, WITHOUT)
    offers.on_pre_api_request(session_id=SESSION, request=cut_short(FULL_CATALOG, 300))
    assert offers.tool_for(SESSION) is None
    listed = FULL_CATALOG.index("- session_search")
    offers.on_pre_api_request(session_id=SESSION, request=cut_short(FULL_CATALOG, listed))
    assert offers.tool_for(SESSION) == "tool_call"


def test_offered_answers_for_any_tool_name_directly_or_through_the_catalog() -> None:
    offers = ToolOffers()
    assert offers.offered(SESSION, ["terminal", "web_search"]) == frozenset()
    offers.record(SESSION, CHAT)
    assert offers.offered(SESSION, ["terminal", "web_search"]) == {"terminal"}
    assert offers.tool_for(SESSION, "terminal") == "terminal"
    offers.record(SESSION, bridge_request(FULL_CATALOG))
    assert offers.offered(SESSION, ["session_search", "web_search", "terminal"]) == {
        "session_search",
        "terminal",
    }
    assert offers.tool_for(SESSION, "session_search") == "tool_call"
    assert offers.tool_for(SESSION, "web_search") is None


def test_a_name_with_the_oauth_prefix_counts_as_offered() -> None:
    offers = ToolOffers()
    offers.record(SESSION, {"tools": [{"name": "mcp__web_search"}]})
    assert offers.tool_for(SESSION, "web_search") == "web_search"
