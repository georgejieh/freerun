"""Which tools each session's latest model request offered.

`freerun_act_and_watch` runs computer_use only in a session whose model was offered it, so a
session where the user turned computer_use off cannot reach it through freerun, and the screen
search guard steers a search to a search tool only when the session's latest request offered
one. A request offers a tool directly, or through Hermes's Tool Search bridge when the catalog in
the `tool_search` description lists it. Hermes builds that catalog from the session's own
toolsets.

The latest request freerun could read for a session decides: a copy cut short leaves the earlier
answer. A catalog that summarizes a tool's group by a count, and a bridge without a catalog, are
not evidence: Hermes may still be able to call the tool then, but freerun does not treat these as
offering it, so act and watch refuses and the guard allows.
"""

import json
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

MAX_SESSIONS = 256
COMPUTER_USE = "computer_use"
TOOL_SEARCH = "tool_search"
TOOL_CALL = "tool_call"
# Anthropic's OAuth requests carry every tool under an `mcp__` prefix.
COMPUTER_USE_NAMES = frozenset({COMPUTER_USE, f"mcp__{COMPUTER_USE}"})
TOOL_SEARCH_NAMES = (TOOL_SEARCH, f"mcp__{TOOL_SEARCH}")
TOOL_CALL_NAMES = frozenset({TOOL_CALL, f"mcp__{TOOL_CALL}"})
NOT_OFFERED = (
    "computer_use is not enabled or not listed in this session, so freerun_act_and_watch "
    "cannot act."
)
# The catalog in the tool_search description starts with this line. Each tool is a
# `- name: first sentence` line, or `- name`; a group of several tools has a `<group> tools (n):`
# heading over those lines, or over one `a, b, c` line when only names fit. A group summarized
# as `<group> (n tools ...)` lists no names, and a bridge without the catalog lists none.
CATALOG_HEADER = "Deferred tool catalog (call schemas via `tool_describe`, invoke via `tool_call`):"
_NAME = r"[A-Za-z0-9_.-]+"
CATALOG_ENTRY = re.compile(rf"- ({_NAME})(?:: .*)?")
CATALOG_GROUP = re.compile(r".+ tools \(\d+\):")
CATALOG_NAMES = re.compile(rf"{_NAME}(?:, {_NAME})*")
# How the `pre_api_request` hook's copy marks a string it cut short.
CUT_SHORT = re.compile(r"\.\.\.\[truncated \d+ chars\]\Z")


def offered_tools(request: object) -> dict[str, str] | None:
    """The tools a model request offered, by name with their descriptions, or None.

    `request` is the provider kwargs, or the `pre_api_request` hook's `{"method", "body"}` copy
    of them. Tools are `{"function": {"name"}}` for chat completions, `{"name"}` for the
    Responses and Anthropic APIs, and `{"toolSpec": {"name"}}` under Bedrock's `toolConfig`. A
    request without tools offered none. The hook's copy is cut short past a size limit: a copy
    without its body, or a tool list with entries left out, does not say and gives None.
    """
    if not isinstance(request, Mapping):
        return None
    if "method" in request or "_truncated" in request:
        request = request.get("body")
        if not isinstance(request, Mapping):
            return None
    tools = request.get("tools")
    config = request.get("toolConfig")
    if tools is None and isinstance(config, Mapping):
        tools = config.get("tools")
    if tools is None:
        return {}
    if not isinstance(tools, list):
        return None
    offered: dict[str, str] = {}
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        if "_truncated_items" in tool:
            return None
        spec = tool_spec(tool)
        name = spec.get("name")
        if isinstance(name, str) and name:
            description = spec.get("description")
            offered[name] = description if isinstance(description, str) else ""
    return offered


def tool_names(request: object) -> frozenset[str] | None:
    """The tool names a model request offered, or None when the request does not say."""
    offered = offered_tools(request)
    return None if offered is None else frozenset(offered)


def tool_spec(tool: Mapping[str, object]) -> Mapping[str, object]:
    """The mapping that holds one tool definition's name and description, in any shape."""
    for key in ("function", "toolSpec"):
        inner = tool.get(key)
        if isinstance(inner, Mapping) and isinstance(inner.get("name"), str):
            return inner
    return tool


def catalog_names(description: str) -> frozenset[str]:
    """The tool names the catalog in a `tool_search` description lists, one by one.

    Prose before the catalog, a tool's description and a group summarized by its count name
    nothing; a description without the catalog lists no tool.
    """
    lines = description.splitlines()
    try:
        start = lines.index(CATALOG_HEADER) + 1
    except ValueError:
        return frozenset()
    names: set[str] = set()
    in_group = False
    for line in lines[start:]:
        if entry := CATALOG_ENTRY.fullmatch(line):
            names.add(entry[1])
        elif CATALOG_GROUP.fullmatch(line):
            in_group = True
        elif in_group and CATALOG_NAMES.fullmatch(line):
            names.update(line.split(", "))
        else:
            in_group = False
    return frozenset(names)


@dataclass(frozen=True, slots=True)
class Offer:
    """The tools one request offered: by name, and through the Tool Search catalog.

    `catalog` is empty unless the request offered both `tool_search` and `tool_call`.
    """

    direct: frozenset[str]
    catalog: frozenset[str]

    def tool_for(self, name: str) -> str | None:
        """The tool that reaches `name`: `name` itself, `tool_call`, or None when not offered.

        A name carries an `mcp__` prefix in Anthropic's OAuth requests; either form counts.
        """
        names = {name, f"mcp__{name}"}
        if not names.isdisjoint(self.direct):
            return name
        if not names.isdisjoint(self.catalog):
            return TOOL_CALL
        return None


def request_offer(request: object) -> Offer | None:
    """The tools a request offered, or None when it does not say.

    It does not say when `offered_tools` gives None, or for a hook copy whose catalog was cut
    short before it listed computer_use, so that copy leaves the earlier answer.
    """
    offered = offered_tools(request)
    if offered is None:
        return None
    search = next((offered[name] for name in TOOL_SEARCH_NAMES if name in offered), None)
    catalog: frozenset[str] = frozenset()
    if search is not None and not TOOL_CALL_NAMES.isdisjoint(offered):
        catalog = catalog_names(search)
        unlisted = COMPUTER_USE_NAMES.isdisjoint(offered) and COMPUTER_USE_NAMES.isdisjoint(catalog)
        if unlisted and CUT_SHORT.search(search):
            return None
    return Offer(frozenset(offered), catalog)


def computer_use_tool(request: object) -> str | None:
    """The tool through which a request offered computer_use, `""` when it did not, or None.

    `computer_use` when the request offered it directly, `tool_call` when it offered the Tool
    Search bridge and the catalog lists computer_use. None when the request does not say,
    including a hook copy whose catalog was cut short before it listed computer_use.
    """
    offer = request_offer(request)
    if offer is None:
        return None
    return offer.tool_for(COMPUTER_USE) or ""


def not_offered() -> str:
    """The tool error for a session whose latest request did not offer computer_use."""
    return json.dumps({"error": NOT_OFFERED, "code": "computer_use_disabled"})


class ToolOffers:
    """Which tools the latest request of each session offered.

    The `pre_api_request` hook gets a copy of the request that Hermes cuts short past a size
    limit, so the `llm_execution` middleware, which sees the request as sent, records it too.
    A request that does not say leaves the session as it was. The table keeps the
    `MAX_SESSIONS` sessions with the most recent requests, and every access holds the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._offered: dict[str, Offer] = {}

    def on_pre_api_request(
        self, *, session_id: str = "", request: object = None, **_: object
    ) -> None:
        """Record what the hook's copy of a request offered, when it says."""
        self.record(session_id, request)

    def on_llm_execution(
        self,
        *,
        request: object = None,
        next_call: Callable[..., object],
        session_id: str = "",
        **_: object,
    ) -> object:
        """Record what a request offered, then send it unchanged."""
        self.record(session_id, request)
        return next_call()

    def on_session_finalize(self, *, session_id: str = "", **_: object) -> None:
        """Forget a closed session."""
        self._forget(session_id)

    def on_session_reset(self, *, old_session_id: str = "", **_: object) -> None:
        """Forget the session a reset replaced."""
        self._forget(old_session_id)

    def record(self, session_id: str, request: object) -> None:
        """Note which tools `request` offered to `session_id`, when it says."""
        offer = request_offer(request)
        if not session_id or offer is None:
            return
        with self._lock:
            self._offered.pop(session_id, None)
            self._offered[session_id] = offer
            while len(self._offered) > MAX_SESSIONS:
                del self._offered[next(iter(self._offered))]

    def tool_for(self, session_id: str, name: str = COMPUTER_USE) -> str | None:
        """The tool that reaches `name` in the session, or None when it was not offered.

        `name` itself, or the `tool_call` bridge when the latest request offered `name` only
        through the Tool Search catalog.
        """
        with self._lock:
            offer = self._offered.get(session_id)
        return None if offer is None else offer.tool_for(name)

    def offered(self, session_id: str, names: Iterable[str]) -> frozenset[str]:
        """Those of `names` the session's latest request offered, directly or by the catalog."""
        return frozenset(name for name in names if self.tool_for(session_id, name))

    def refusal(self, session_id: str) -> str | None:
        """The tool error when the session's latest request did not offer computer_use."""
        return None if self.tool_for(session_id) else not_offered()

    def _forget(self, session_id: str) -> None:
        """Drop `session_id`, if known."""
        if session_id:
            with self._lock:
                self._offered.pop(session_id, None)
