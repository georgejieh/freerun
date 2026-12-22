"""One approval per local conversation before freerun watches and listens."""

import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

try:
    from gateway.session_context import get_session_env as session_env
except ImportError:
    session_env = os.environ.get

RULE_KEY = "freerun"
PATTERN_KEY = f"plugin_rule:{RULE_KEY}"
PROMPT = (
    "Let freerun watch your screen and windows and listen to app audio, system audio and the "
    "microphone? This one approval covers recording, background listening and the companion "
    "for this conversation."
)
YES = frozenset({"once", "session", "always"})
TRUE = frozenset({"1", "true", "yes", "on"})
LOCAL_SURFACES = frozenset({"cli", "tui", "desktop", "acp"})
PERSON_SOURCES = frozenset({"cli", "tui", "gui", "acp", "oneshot"})
COMMAND_SURFACE = "local"
COMMAND_PLATFORMS = LOCAL_SURFACES | PERSON_SOURCES | {COMMAND_SURFACE}
MAX_ENTRIES = 256
NOT_HERE = (
    "freerun records only from a session a person opened on this computer (the CLI, TUI, "
    "desktop app or an editor), never from a messaging chat, API, scheduled job or a session "
    "Hermes started itself. Ask the user to start freerun from there."
)
NOT_MAIN_AGENT = (
    "freerun records only for the main agent of a conversation. Return to the main agent and "
    "start freerun there; a subagent may still read the recording."
)
OTHER_PROMPT = (
    "Another plugin's approval prompt was shown for this call instead of freerun's, so freerun "
    "is not approved. Do not retry on your own; ask the user whether to call freerun_start "
    "again."
)
CONSENT_REQUIRED = (
    "freerun has not been approved in this conversation. Call freerun_start yourself so the "
    "user is asked."
)
COMMAND_NOT_APPROVED = (
    "freerun is not approved in this conversation. Ask the agent to record your screen and "
    "approve freerun's prompt; /freerun works here after that."
)
START_FROM_CONVERSATION = (
    "/freerun start cannot approve recording: Hermes runs a slash command that /loop replays "
    "the same way as one you typed, so freerun cannot tell that a person asked. Start freerun "
    "from the conversation: ask the agent to record your screen and approve freerun's prompt. "
    "After that, /freerun start works in this conversation."
)


class Turn(Protocol):
    """What Hermes's plugin context says about the running turn; it answers under host isolation."""

    def session_surface(self) -> str:
        """The client or messaging platform of the session."""

    def session_source(self) -> str:
        """The label the session was created with; Hermes's own sessions carry their own label."""

    def turn_origin(self) -> str | None:
        """The Hermes producer of the running turn, such as a process notification, or None."""

    def in_delegated_child(self) -> bool:
        """True in a `delegate_task` child."""

    def fork_origin(self) -> str:
        """The detached fork's label, or `""`."""

    def current_cron_execution(self) -> object:
        """The cron run executing now, or None."""


@dataclass(slots=True)
class Request:
    """A start waiting for Hermes's approval, and which prompts the user saw for it."""

    tool_name: str
    conversation: str
    turn_id: str
    saw_own: bool = False
    saw_other: bool = False


def starts_capture(tool_name: str, args: Mapping[str, object]) -> bool:
    """True for a call that opens a capture: `freerun_start`, or starting the companion."""
    if tool_name == "freerun_start":
        return True
    return tool_name == "freerun_companion" and args.get("op") == "start"


class Consent:
    """Which local conversations approved freerun.

    `pre_tool_call` asks Hermes for approval on a conversation's first start. The grant is
    recorded in `on_tool_start`, which Hermes calls only for a call it allowed, unless the user
    was shown another plugin's prompt for that call and not freerun's. When Hermes's own
    settings approve without asking (YOLO, approvals off, a saved answer), that setting stands
    for the user's answer. A call that skips the hooks, such as one through `ctx.dispatch_tool`,
    finds no grant and is refused by `refusal`. Hermes calls hooks and tools from several
    threads, so every access holds the lock.

    It also keeps the owner of this process's recording: the conversation that started it and
    the exact owner id freerund accepted. The id stays the same for the recording's life, while
    the conversation follows a grant that moves from a session id to a conversation id, and the
    owner's grant is never dropped to make room for others.
    """

    def __init__(self, turn: Turn) -> None:
        self._turn = turn
        self._lock = threading.Lock()
        self._grants: dict[str, None] = {}
        self._other_prompt: dict[str, None] = {}
        self._requests: dict[tuple[str, str], Request] = {}
        self._conversations: dict[str, str] = {}
        # The conversation that owns this process's recording, and the owner id freerund holds.
        self._owner: tuple[str, str] | None = None

    def blocker(self) -> str | None:
        """Why no capture may start in the running turn, whatever was approved, or None."""
        if self.not_local():
            return NOT_HERE
        if self._turn.in_delegated_child() or self._turn.fork_origin():
            return NOT_MAIN_AGENT
        return None

    def not_local(self) -> bool:
        """True unless the running turn is in a local session a person opened and typed into.

        Hermes binds no launch policy for a messaging chat or a `/bg` task sent from one, so an
        empty surface or label is refused like any other.
        """
        if self._cron():
            return True
        if self._turn.session_surface() not in LOCAL_SURFACES:
            return True
        if self._turn.session_source() not in PERSON_SOURCES:
            return True
        return self._turn.turn_origin() is not None

    def _cron(self) -> bool:
        """True in a scheduled job."""
        marker = str(session_env("HERMES_CRON_SESSION", "") or "").strip().lower()
        return marker in TRUE or self._turn.current_cron_execution() is not None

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
        """Ask for approval on a start in a conversation without a grant."""
        if not starts_capture(tool_name, args or {}):
            return None
        blocked = self.blocker()
        if blocked is not None:
            return {"action": "block", "message": blocked}
        with self._lock:
            conversation = self._conversation(conversation_id, session_id)
            if not conversation or not tool_call_id or conversation in self._grants:
                return None
            turn_id = str(ids.get("turn_id") or "")
            request = Request(tool_name, conversation, turn_id)
            remember(self._requests, (session_id, tool_call_id), request)
        return {"action": "approve", "message": PROMPT, "rule_key": RULE_KEY}

    def on_pre_approval_request(
        self, *, pattern_key: str = "", turn_id: str = "", tool_call_id: str = "", **ids: object
    ) -> None:
        """Note whether the prompt shown for a pending start is freerun's own."""
        with self._lock:
            request = self._find(turn_id, tool_call_id, str(ids.get("session_id") or ""))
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
        turn_id: str = "",
        tool_call_id: str = "",
        **ids: object,
    ) -> None:
        """Drop a pending start the user did not approve."""
        if choice in YES or pattern_key != PATTERN_KEY:
            return
        with self._lock:
            request = self._find(turn_id, tool_call_id, str(ids.get("session_id") or ""))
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
                remember(self._other_prompt, request.conversation)
                return
            self._other_prompt.pop(request.conversation, None)
            remember(self._grants, request.conversation, keep=self._is_owner)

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
            conversation = self._conversations.get(old_session_id, old_session_id)
            remember(self._conversations, session_id, conversation, keep=self._holds_granted)

    def on_session_finalize(self, *, session_id: str = "", **_: object) -> None:
        """Drop the grant of a conversation whose session was closed."""
        self.end(session_id)

    def on_session_reset(self, *, old_session_id: str = "", **_: object) -> None:
        """Drop the grant of the session a reset replaced.

        A reset that names no replaced session, such as the TUI rebuilding its agent, leaves the
        conversation as it was.
        """
        self.end(old_session_id)

    def command_refusal(
        self, session_id: str, platform: str, *, needs_grant: bool = True
    ) -> str | None:
        """Why `/freerun` may not act for the session it ran in, or None.

        A command runs outside any turn, so Hermes binds no launch label for it, and the
        session's surface is `local` or empty for a local session. The command is taken as local
        when the platform Hermes passes to command handlers is a local client's, and, when
        `needs_grant`, the session must hold the grant the tools need. A command never grants:
        Hermes runs a command that `/loop` replays exactly as one a person typed.
        """
        if self._cron() or platform not in COMMAND_PLATFORMS:
            return NOT_HERE
        surface = self._turn.session_surface()
        if surface and surface not in COMMAND_PLATFORMS:
            return NOT_HERE
        if not needs_grant:
            return None
        with self._lock:
            if session_id and self._conversation("", session_id) in self._grants:
                return None
        return COMMAND_NOT_APPROVED

    def refusal(self, conversation_id: str, session_id: str) -> str | None:
        """The tool error for a capture without approval, or None when it may start.

        Handlers call this before freerund opens anything, so no frame or sample exists before
        the grant.
        """
        blocked = self.blocker()
        if blocked is not None:
            return refusal_error(blocked)
        with self._lock:
            conversation = self._conversation(conversation_id, session_id)
            if conversation in self._grants:
                return None
            if conversation in self._other_prompt:
                return refusal_error(OTHER_PROMPT)
        return refusal_error(CONSENT_REQUIRED)

    def read_refusal(self, conversation_id: str, session_id: str) -> str | None:
        """The tool error for using live capture other than starting it, or None when allowed.

        Reading, watching, marking, acting and stopping need the same local session and approval
        as starting, but a subagent or fork of the conversation may do them.
        """
        if self.not_local():
            return refusal_error(NOT_HERE)
        with self._lock:
            if self._conversation(conversation_id, session_id) in self._grants:
                return None
        return refusal_error(CONSENT_REQUIRED)

    def conversation_of(self, conversation_id: str, session_id: str) -> str:
        """The conversation the ids belong to: the key grants, and recordings' owners, use.

        A delegated child or fork reports its parent's conversation id, so it shares the key.
        """
        with self._lock:
            return self._conversation(conversation_id, session_id)

    def approved(self, conversation_id: str, session_id: str) -> bool:
        """Whether the conversation the ids belong to holds a grant."""
        with self._lock:
            return self._conversation(conversation_id, session_id) in self._grants

    def holds_grant(self, conversation: str) -> bool:
        """Whether `conversation`, a key `conversation_of` gave, holds a grant."""
        with self._lock:
            return conversation in self._grants

    def _conversation(self, conversation_id: str, session_id: str) -> str:
        """The conversation of the ids, learning it for `session_id`; the caller holds the lock.

        A grant made with a session id alone, before its conversation id was known, moves to the
        conversation.
        """
        if not conversation_id:
            return self._conversations.get(session_id, session_id)
        if session_id:
            known = self._conversations.get(session_id, session_id)
            if known != conversation_id and known in self._grants:
                del self._grants[known]
                if self._owner is not None and self._owner[0] == known:
                    self._owner = (conversation_id, self._owner[1])
                remember(self._grants, conversation_id, keep=self._is_owner)
            remember(self._conversations, session_id, conversation_id, keep=self._holds_granted)
        return conversation_id

    def _holds_granted(self, _: object, conversation: object) -> bool:
        """Whether a session's `conversation` holds a grant; the caller holds the lock.

        A session's conversation is kept while it holds a grant, however many other sessions
        come later, so the end of an owner's session still finds the owner.
        """
        return conversation in self._grants

    def _is_owner(self, conversation: object, _: object) -> bool:
        """Whether `conversation` owns this process's recording; the caller holds the lock."""
        return self._owner is not None and self._owner[0] == conversation

    def own(self, conversation: str) -> None:
        """Note that `conversation` started this process's recording under its own name.

        freerund holds that name as the owner id until the recording ends, so it is kept even
        when the conversation's grant later moves to another key.
        """
        with self._lock:
            self._owner = (conversation, conversation)

    def owner_id(self, conversation: str) -> str | None:
        """The owner id freerund holds when `conversation` owns this process's recording."""
        with self._lock:
            if self._owner is not None and self._owner[0] == conversation:
                return self._owner[1]
            return None

    def is_owner_id(self, owner_id: str) -> bool:
        """Whether `owner_id` is the id under which this process's recording was started."""
        with self._lock:
            return self._owner is not None and self._owner[1] == owner_id

    def disown(self, conversation: str | None = None) -> str | None:
        """Forget the owner of this process's recording: `conversation`'s, or any when None.

        Returns the owner id freerund held, or None when `conversation` owned nothing.
        """
        with self._lock:
            if self._owner is None or conversation not in {None, self._owner[0]}:
                return None
            owner_id = self._owner[1]
            self._owner = None
            return owner_id

    def end(self, session_id: str) -> str:
        """Forget `session_id`, and drop the grant and pending starts of its conversation.

        Returns the conversation, which is `session_id` itself when none was known. Ending the
        same session again finds nothing left to drop.
        """
        if not session_id:
            return ""
        with self._lock:
            conversation = self._conversations.pop(session_id, session_id)
            self._grants.pop(conversation, None)
            self._other_prompt.pop(conversation, None)
            for key in [key for key in self._requests if key[0] == session_id]:
                del self._requests[key]
        return conversation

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


def remember(
    table: dict[object, object],
    key: object,
    value: object = None,
    *,
    keep: Callable[[object, object], bool] | None = None,
) -> None:
    """Set `key` as the newest entry of `table`, keeping the `MAX_ENTRIES` newest.

    An entry for whose key and value `keep` is true is never dropped, so the table may hold
    more.
    """
    table.pop(key, None)
    table[key] = value
    excess = len(table) - MAX_ENTRIES
    if excess <= 0:
        return
    droppable = [name for name, held in table.items() if keep is None or not keep(name, held)]
    for name in droppable[:excess]:
        del table[name]


def refusal_error(message: str) -> str:
    """The `consent_required` tool error."""
    return json.dumps({"error": message, "code": "consent_required"})
