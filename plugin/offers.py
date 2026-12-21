"""Whether each session's latest model request offered computer_use.

`freerun_act_and_watch` runs computer_use only in a session whose model was offered it, so a
session where the user turned computer_use off cannot reach it through freerun.
"""

import json
import threading
from collections.abc import Callable, Mapping

MAX_SESSIONS = 256
COMPUTER_USE = "computer_use"
# Anthropic's OAuth requests carry every tool under an `mcp__` prefix.
COMPUTER_USE_NAMES = frozenset({COMPUTER_USE, f"mcp__{COMPUTER_USE}"})
NOT_OFFERED = "computer_use is not enabled in this session, so freerun_act_and_watch cannot act."


def tool_names(request: object) -> frozenset[str] | None:
    """The tool names a model request offered, or None when the request does not say.

    `request` is the provider kwargs, or the `pre_api_request` hook's `{"method", "body"}` copy
    of them. Tools are `{"function": {"name"}}` for chat completions, `{"name"}` for the
    Responses and Anthropic APIs, and `{"toolSpec": {"name"}}` under Bedrock's `toolConfig`. A
    request without tools offered none. The hook's copy is cut short past a size limit: a copy
    without its body, or a tool list with entries left out, does not say.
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
        return frozenset()
    if not isinstance(tools, list):
        return None
    names = set()
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        if "_truncated_items" in tool:
            return None
        names.add(tool_name(tool))
    names.discard("")
    return frozenset(names)


def tool_name(tool: Mapping[str, object]) -> str:
    """The name of one tool definition in any request shape, or `""`."""
    for key in ("function", "toolSpec"):
        inner = tool.get(key)
        if isinstance(inner, Mapping) and isinstance(inner.get("name"), str):
            return str(inner["name"])
    name = tool.get("name")
    return name if isinstance(name, str) else ""


class ToolOffers:
    """Whether the latest request of each session offered computer_use.

    The `pre_api_request` hook gets a copy of the request that Hermes cuts short past a size
    limit, so the `llm_execution` middleware, which sees the request as sent, records it too.
    A request that does not say leaves the session as it was. The table keeps the
    `MAX_SESSIONS` sessions with the most recent requests, and every access holds the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._offered: dict[str, bool] = {}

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
        """Note whether `request` offered computer_use to `session_id`, when it says."""
        names = tool_names(request)
        if not session_id or names is None:
            return
        with self._lock:
            self._offered.pop(session_id, None)
            self._offered[session_id] = not names.isdisjoint(COMPUTER_USE_NAMES)
            while len(self._offered) > MAX_SESSIONS:
                del self._offered[next(iter(self._offered))]

    def refusal(self, session_id: str) -> str | None:
        """The tool error when the session's latest request did not offer computer_use."""
        with self._lock:
            offered = self._offered.get(session_id, False)
        if offered:
            return None
        return json.dumps({"error": NOT_OFFERED, "code": "computer_use_disabled"})

    def _forget(self, session_id: str) -> None:
        """Drop `session_id`, if known."""
        if session_id:
            with self._lock:
                self._offered.pop(session_id, None)
