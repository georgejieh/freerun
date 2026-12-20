"""One approval per conversation and person before freerun watches and listens."""

import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

try:
    from gateway.session_context import get_session_env as session_env
except ImportError:
    session_env = os.environ.get

RULE_KEY = "freerun"
PROMPT = (
    "Let freerun watch your screen and windows and listen to app audio, system audio and the "
    "microphone? This one approval covers recording, background listening and the companion "
    "for this conversation."
)
YES = frozenset({"once", "session", "always"})
TRUE = frozenset({"1", "true", "yes", "on"})
LOCAL_SURFACES = frozenset({"", "cli", "tui", "desktop", "acp"})
UNATTENDED_SURFACES = frozenset({"webhook", "msgraph_webhook", "api_server"})
UNATTENDED_TURNS = frozenset({"process_notification", "delegation_result", "kanban_wake"})
MAX_ENTRIES = 256
UNATTENDED = (
    "freerun does not record when no one is there to approve it (scheduled jobs, webhooks, API "
    "sessions, turns Hermes started itself). Ask the user to start freerun from a chat."
)
NOT_MAIN_AGENT = (
    "freerun records only for the main agent of a conversation. Return to the main agent and "
    "start freerun there; a subagent may still read the recording."
)
UNKNOWN_SENDER = (
    "freerun cannot tell who sent this turn, because several people's messages are in it. "
    "Ask for freerun again in a message of your own."
)
CONSENT_REQUIRED = (
    "freerun has not been approved in this conversation. Call freerun_start yourself so the "
    "user is asked, or ask the user to type /freerun start."
)

Holder = tuple[str, str]


class Turn(Protocol):
    """What Hermes's plugin context says about the running turn; it answers under host isolation."""

    def turn_origin(self) -> str | None:
        """Which Hermes producer started the turn, or None for a person's turn."""

    def session_surface(self) -> str:
        """The client or messaging platform of the session."""

    def in_delegated_child(self) -> bool:
        """True in a `delegate_task` child."""

    def fork_origin(self) -> str:
        """The detached fork's label, or `""`."""

    def current_cron_execution(self) -> object:
        """The cron run executing now, or None."""


@dataclass(slots=True)
class Request:
    """A start waiting for Hermes's approval: who asked, and which prompts the user saw."""

    tool_name: str
    holder: Holder
    turn_id: str
    pattern_key: str
    saw_own: bool = False
    saw_other: bool = False


def rule_key(person: str) -> str:
    """Hermes's rule key for an approval: per person in a chat, so saved answers stay theirs."""
    return f"{RULE_KEY}:{person}" if person else RULE_KEY


def starts_capture(tool_name: str, args: Mapping[str, object]) -> bool:
    """True for a call that opens a capture: `freerun_start`, or starting the companion."""
    if tool_name == "freerun_start":
        return True
    return tool_name == "freerun_companion" and args.get("op") == "start"


def actor() -> str:
    """The id of the person whose message the running turn answers, `""` when unknown."""
    return str(session_env("HERMES_SESSION_ACTOR_ID", "") or "")


class Consent:
    """Which people approved freerun in which conversations.

    `pre_tool_call` asks Hermes for approval on a person's first start in a conversation. The
    grant is recorded in `on_tool_start`, which Hermes calls only for a call it allowed, unless
    the user was shown another plugin's prompt for that call and not freerun's. When Hermes's
    own settings approve without asking (YOLO, approvals off, a saved answer), that setting
    stands for the user's answer. A grant belongs to the person whose message asked; Hermes
    decides who may answer the prompt. A call that skips the hooks, such as one through
    `ctx.dispatch_tool`, finds no grant and is refused by `refusal`. Hermes calls hooks and
    tools from several threads, so every access holds the lock.
    """

    def __init__(self, turn: Turn) -> None:
        self._turn = turn
        self._lock = threading.Lock()
        self._grants: dict[Holder, None] = {}
        self._requests: dict[tuple[str, str], Request] = {}
        self._conversations: dict[str, str] = {}

    def blocker(self) -> str | None:
        """Why no capture may start in the running turn, whatever was approved, or None."""
        cron = str(session_env("HERMES_CRON_SESSION", "") or "").strip().lower() in TRUE
        if cron or self._turn.current_cron_execution() is not None:
            return UNATTENDED
        surface = self._turn.session_surface()
        if surface in UNATTENDED_SURFACES or self._turn.turn_origin() in UNATTENDED_TURNS:
            return UNATTENDED
        if self._turn.in_delegated_child() or self._turn.fork_origin():
            return NOT_MAIN_AGENT
        if surface not in LOCAL_SURFACES and not actor():
            return UNKNOWN_SENDER
        return None

    def holder(self, conversation_id: str, session_id: str) -> Holder | None:
        """The conversation and person a grant in the running turn belongs to, or None.

        `conversation_id` survives the session id Hermes replaces when it compresses a
        conversation; a session id alone is mapped to its conversation when that is known.
        """
        with self._lock:
            conversation = conversation_id or self._conversations.get(session_id, session_id)
        if not conversation:
            return None
        return conversation, actor()

    def on_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        session_id: str = "",
        conversation_id: str = "",
        tool_call_id: str = "",
        **ids: object,
    ) -> dict[str, str] | None:
        """Ask for approval on a start by a person without a grant in this conversation."""
        if not starts_capture(tool_name, args or {}):
            return None
        blocked = self.blocker()
        if blocked is not None:
            return {"action": "block", "message": blocked}
        owner = self.holder(conversation_id, session_id)
        if owner is None or not tool_call_id:
            return None
        key = rule_key(owner[1])
        with self._lock:
            self._remember(session_id, owner[0])
            if owner in self._grants:
                return None
            request = Request(tool_name, owner, str(ids.get("turn_id") or ""), f"plugin_rule:{key}")
            self._requests[session_id, tool_call_id] = request
            trim(self._requests)
        return {"action": "approve", "message": PROMPT, "rule_key": key}

    def on_pre_approval_request(
        self, *, pattern_key: str = "", turn_id: str = "", tool_call_id: str = "", **ids: object
    ) -> None:
        """Note whether the prompt shown for a pending start is freerun's own."""
        with self._lock:
            request = self._find(turn_id, tool_call_id, str(ids.get("session_id") or ""))
            if request is None:
                return
            if pattern_key == request.pattern_key:
                request.saw_own = True
            else:
                request.saw_other = True

    def on_post_approval_response(
        self,
        *,
        pattern_key: str = "",
        choice: str = "",
        turn_id: str = "",
        tool_call_id: str = "",
        **ids: object,
    ) -> None:
        """Drop a pending start the user did not approve."""
        if choice in YES:
            return
        with self._lock:
            request = self._find(turn_id, tool_call_id, str(ids.get("session_id") or ""))
            if request is None or pattern_key != request.pattern_key:
                return
            for key in [key for key, value in self._requests.items() if value is request]:
                del self._requests[key]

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

    def on_post_compaction(
        self, *, session_id: str = "", old_session_id: str = "", **_: object
    ) -> None:
        """Carry a conversation from the session id compression replaced to the new one."""
        if not session_id or not old_session_id:
            return
        with self._lock:
            self._remember(session_id, self._conversations.get(old_session_id, old_session_id))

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
        """Approve the conversation for the running turn's person; `/freerun start` calls this."""
        blocked = self.blocker()
        if blocked is not None:
            raise ValueError(blocked)
        owner = self.holder(conversation_id, session_id)
        if owner is None:
            raise ValueError("a grant needs a conversation or session id")
        with self._lock:
            self._remember(session_id, owner[0])
            self._grants.pop(owner, None)
            self._grants[owner] = None
            trim(self._grants)

    def refusal(self, conversation_id: str, session_id: str) -> str | None:
        """The tool error for a capture without approval, or None when it may start.

        Handlers call this before freerund opens anything, so no frame or sample exists before
        the grant.
        """
        blocked = self.blocker()
        if blocked is not None:
            return refusal_error(blocked)
        owner = self.holder(conversation_id, session_id)
        with self._lock:
            if owner is not None and owner in self._grants:
                return None
        return refusal_error(CONSENT_REQUIRED)

    def _remember(self, session_id: str, conversation: str) -> None:
        """Map `session_id` to its conversation; the caller holds the lock."""
        if session_id:
            self._conversations.pop(session_id, None)
            self._conversations[session_id] = conversation
            trim(self._conversations)

    def _find(self, turn_id: str, tool_call_id: str, session_id: str) -> Request | None:
        """The pending start an approval hook is about; the caller holds the lock."""
        if session_id:
            return self._requests.get((session_id, tool_call_id))
        if not turn_id:
            return None
        for (_, call_id), request in self._requests.items():
            if call_id == tool_call_id and request.turn_id == turn_id:
                return request
        return None


def trim(table: dict[object, object]) -> None:
    """Keep the `MAX_ENTRIES` most recent entries of `table`."""
    while len(table) > MAX_ENTRIES:
        del table[next(iter(table))]


def refusal_error(message: str) -> str:
    """The `consent_required` tool error."""
    return json.dumps({"error": message, "code": "consent_required"})
