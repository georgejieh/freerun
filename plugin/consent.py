"""One approval per conversation before freerun watches and listens."""

import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass

try:
    from gateway.session_context import get_session_env as session_env
except ImportError:
    session_env = os.environ.get

try:
    from hermes_cli.plugin_session import turn_origin
except ImportError:

    def turn_origin() -> str | None:
        """No gateway turn outside Hermes."""
        return None


RULE_KEY = "freerun"
PATTERN_KEY = f"plugin_rule:{RULE_KEY}"
PROMPT = (
    "Let freerun watch your screen and windows and listen to app audio, system audio and the "
    "microphone? This one approval covers recording, background listening and the companion "
    "for this conversation."
)
YES = frozenset({"once", "session", "always"})
UNATTENDED_PLATFORMS = frozenset({"webhook", "msgraph_webhook"})
UNATTENDED_TURNS = frozenset({"process_notification", "delegation_result", "kanban_wake"})
MAX_ENTRIES = 256
UNATTENDED = (
    "freerun does not record when no one is there to approve it (scheduled jobs, webhooks, "
    "turns Hermes started itself). Ask the user to start freerun from a chat."
)
CONSENT_REQUIRED = (
    "freerun has not been approved in this conversation. Call freerun_start yourself so the "
    "user is asked, or ask the user to type /freerun start."
)

Holder = tuple[str, str]


@dataclass(slots=True)
class Request:
    """A start waiting for Hermes's approval: who asked, and which prompts the user saw."""

    tool_name: str
    holder: Holder
    saw_own: bool = False
    saw_other: bool = False


def unattended() -> bool:
    """True when no person can answer a prompt: cron, a webhook, or a turn Hermes started."""
    if str(session_env("HERMES_CRON_SESSION", "") or "").strip().lower() in {"1", "true", "yes"}:
        return True
    if session_env("HERMES_SESSION_PLATFORM", "") in UNATTENDED_PLATFORMS:
        return True
    return turn_origin() in UNATTENDED_TURNS


def holder(conversation_id: str, session_id: str) -> Holder | None:
    """Who a grant belongs to: the conversation and the person in it, or None without an id.

    `conversation_id` survives the session id Hermes replaces when it compresses a conversation;
    the actor id keeps one person's approval from covering others in a shared chat.
    """
    conversation = conversation_id or session_id
    if not conversation:
        return None
    return conversation, str(session_env("HERMES_SESSION_ACTOR_ID", "") or "")


def starts_capture(tool_name: str, args: Mapping[str, object]) -> bool:
    """True for a call that opens a capture: `freerun_start`, or starting the companion."""
    if tool_name == "freerun_start":
        return True
    return tool_name == "freerun_companion" and args.get("op") == "start"


class Consent:
    """Which conversations approved freerun.

    `pre_tool_call` asks Hermes for approval on a conversation's first start. The grant is
    recorded in `on_tool_start`, which Hermes calls only for a call it allowed, unless the user
    was shown another plugin's prompt for that call and not freerun's. When Hermes's own settings
    approve without asking (YOLO, approvals off, a saved "always"), that setting stands for the
    user's answer. A call that skips the hooks, such as one through `ctx.dispatch_tool`, finds
    no grant and is refused by `refusal`. Hermes calls hooks and tools from several threads, so
    every access holds the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[Holder, None] = {}
        self._requests: dict[tuple[str, str], Request] = {}
        self._conversations: dict[str, str] = {}

    def on_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        session_id: str = "",
        conversation_id: str = "",
        tool_call_id: str = "",
        **_: object,
    ) -> dict[str, str] | None:
        """Ask for approval on a start in a conversation without a grant."""
        if not starts_capture(tool_name, args or {}):
            return None
        if unattended():
            return {"action": "block", "message": UNATTENDED}
        owner = holder(conversation_id, session_id)
        if owner is None or not tool_call_id:
            return None
        with self._lock:
            self._conversations[session_id] = owner[0]
            trim(self._conversations)
            if owner in self._grants:
                return None
            self._requests[session_id, tool_call_id] = Request(tool_name, owner)
            trim(self._requests)
        return {"action": "approve", "message": PROMPT, "rule_key": RULE_KEY}

    def on_pre_approval_request(
        self, *, pattern_key: str = "", session_id: str = "", tool_call_id: str = "", **_: object
    ) -> None:
        """Note whether the prompt shown for a pending start is freerun's own."""
        with self._lock:
            request = self._requests.get((session_id, tool_call_id))
            if request is None:
                return
            if pattern_key == PATTERN_KEY:
                request.saw_own = True
            else:
                request.saw_other = True

    def on_post_approval_response(
        self,
        *,
        pattern_key: str = "",
        choice: str = "",
        session_id: str = "",
        tool_call_id: str = "",
        **_: object,
    ) -> None:
        """Drop a pending start the user did not approve."""
        if pattern_key == PATTERN_KEY and choice not in YES:
            with self._lock:
                self._requests.pop((session_id, tool_call_id), None)

    def on_tool_start(
        self, *, tool_name: str = "", session_id: str = "", tool_call_id: str = "", **_: object
    ) -> None:
        """Record the grant of a start Hermes allowed."""
        with self._lock:
            request = self._requests.get((session_id, tool_call_id))
            if request is None or request.tool_name != tool_name:
                return
            del self._requests[session_id, tool_call_id]
            if request.saw_other and not request.saw_own:
                return
            self._grants.pop(request.holder, None)
            self._grants[request.holder] = None
            trim(self._grants)

    def on_post_tool_call(
        self, *, session_id: str = "", tool_call_id: str = "", **_: object
    ) -> None:
        """Forget the request of a call that ended, including one that was blocked."""
        with self._lock:
            self._requests.pop((session_id, tool_call_id), None)

    def on_session_end(
        self, *, session_id: str = "", old_session_id: str = "", **_: object
    ) -> None:
        """Drop the grants of a conversation whose session was closed or reset."""
        ended = old_session_id or session_id
        with self._lock:
            conversation = self._conversations.pop(ended, ended)
            for owner in [owner for owner in self._grants if owner[0] == conversation]:
                del self._grants[owner]
            for key in [key for key in self._requests if key[0] == ended]:
                del self._requests[key]

    def grant(self, conversation_id: str, session_id: str) -> None:
        """Approve the conversation for its current person; `/freerun start` calls this."""
        owner = holder(conversation_id, session_id)
        if owner is None:
            raise ValueError("a grant needs a conversation or session id")
        with self._lock:
            self._conversations[session_id] = owner[0]
            self._grants.pop(owner, None)
            self._grants[owner] = None
            trim(self._conversations)
            trim(self._grants)

    def refusal(self, conversation_id: str, session_id: str) -> str | None:
        """The tool error for a capture without approval, or None when it may start.

        Handlers call this before freerund opens anything, so no frame or sample exists before
        the grant.
        """
        if unattended():
            return refusal_error(UNATTENDED)
        owner = holder(conversation_id, session_id)
        with self._lock:
            if owner is not None and owner in self._grants:
                return None
        return refusal_error(CONSENT_REQUIRED)


def trim(table: dict[object, object]) -> None:
    """Keep the `MAX_ENTRIES` most recent entries of `table`."""
    while len(table) > MAX_ENTRIES:
        del table[next(iter(table))]


def refusal_error(message: str) -> str:
    """The `consent_required` tool error."""
    return json.dumps({"error": message, "code": "consent_required"})
