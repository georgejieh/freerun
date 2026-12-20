"""One approval per session before freerun watches and listens."""

import json
import os
import threading
from collections.abc import Callable, Mapping

try:
    from gateway.session_context import get_session_env as session_env
except ImportError:
    session_env = os.environ.get

RULE_KEY = "freerun"
AUDIO_SOURCES = ("app", "system", "mic")
SCREEN_AUDIO = frozenset({"system", "mic"})
TARGET_AUDIO = frozenset({"app"})
MAX_SESSIONS = 256
CRON_REFUSED = (
    "freerun does not record in scheduled jobs, because no one is there to approve it. "
    "Ask the user to start freerun from a chat."
)
CONSENT_REQUIRED = (
    "freerun has not been approved in this session. Call freerun_start yourself so the user "
    "is asked, or ask the user to type /freerun start."
)


def requested_audio(args: Mapping[str, object]) -> frozenset[str]:
    """The audio sources a start asks for: `audio_sources`, else the default for its target."""
    sources = args.get("audio_sources")
    if isinstance(sources, list):
        return frozenset(source for source in sources if source in AUDIO_SOURCES)
    target = args.get("target")
    if isinstance(target, str) and target.startswith(("window:", "app:")):
        return TARGET_AUDIO
    return SCREEN_AUDIO


def describe_target(target: object) -> str:
    """The target of a start in words, for the approval prompt."""
    if not isinstance(target, str) or target in {"", "screen"}:
        return "the whole screen"
    kind, _, name = target.partition(":")
    if kind == "monitor":
        return f"monitor {name}"
    if kind in {"window", "app"} and name:
        return f'the {kind} "{name}"'
    return target


def describe_audio(sources: frozenset[str]) -> str:
    """The audio sources in words, in a fixed order."""
    words = {"app": "the app's audio", "system": "system audio", "mic": "the microphone"}
    names = [words[source] for source in AUDIO_SOURCES if source in sources]
    if len(names) > 1:
        return f"{', '.join(names[:-1])} and {names[-1]}"
    return names[0] if names else ""


def prompt(target: object, sources: frozenset[str]) -> str:
    """The approval prompt for watching `target` and listening to `sources`."""
    what = f"watch {describe_target(target)}"
    if sources:
        what += f" and listen to {describe_audio(sources)}"
    return (
        f"Let freerun {what}? This covers recording, background listening and the companion "
        "for this session."
    )


def in_cron_session() -> bool:
    """True inside a Hermes scheduled job, where no person can answer a prompt."""
    value = session_env("HERMES_CRON_SESSION", "") or ""
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class Consent:
    """Which sessions approved freerun, and for which audio sources.

    `pre_tool_call` asks Hermes for approval on a session's first start, and on a start that adds
    an audio source the session has not approved. Hermes calls `on_tool_start` only for a call it
    allowed, so that is where the grant is recorded. A call that skips the hooks, such as one
    through `ctx.dispatch_tool`, finds no grant and is refused by `refusal`. Hermes calls hooks
    and tools from several threads, so every access holds the lock.
    """

    def __init__(self, is_cron: Callable[[], bool] = in_cron_session) -> None:
        self._is_cron = is_cron
        self._lock = threading.Lock()
        self._grants: dict[str, frozenset[str]] = {}
        self._pending: dict[str, tuple[str, frozenset[str]]] = {}

    def on_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        session_id: str = "",
        tool_call_id: str = "",
        **_: object,
    ) -> dict[str, str] | None:
        """Ask for approval when a start needs more than the session's grant.

        Any grant covers the companion, which listens to the session's recording; without one,
        the companion asks as a start of the whole screen would.
        """
        args = args or {}
        if not starts_capture(tool_name, args):
            return None
        if self._is_cron():
            return {"action": "block", "message": CRON_REFUSED}
        needed = requested_audio(args) if tool_name == "freerun_start" else frozenset()
        if self.covers(session_id, needed) or not session_id or not tool_call_id:
            return None
        sources = needed if tool_name == "freerun_start" else SCREEN_AUDIO
        with self._lock:
            self._pending[tool_call_id] = (session_id, sources)
            trim(self._pending)
        return {
            "action": "approve",
            "message": prompt(args.get("target"), sources),
            "rule_key": RULE_KEY,
        }

    def on_tool_start(self, *, tool_call_id: str = "", **_: object) -> None:
        """Record the grant of a call Hermes allowed after asking."""
        with self._lock:
            pending = self._pending.pop(tool_call_id, None)
        if pending is not None:
            self.grant(*pending)

    def on_post_tool_call(self, *, tool_call_id: str = "", **_: object) -> None:
        """Forget the request of a call that ended, including one the user denied."""
        with self._lock:
            self._pending.pop(tool_call_id, None)

    def on_session_end(self, *, session_id: str = "", **_: object) -> None:
        """Drop the grant of a session that was closed or reset."""
        with self._lock:
            self._grants.pop(session_id, None)

    def grant(self, session_id: str, sources: frozenset[str]) -> None:
        """Approve `session_id` for capture with `sources`; `/freerun start` calls this directly."""
        with self._lock:
            self._grants[session_id] = self._grants.pop(session_id, frozenset()) | sources
            trim(self._grants)

    def covers(self, session_id: str, sources: frozenset[str]) -> bool:
        """True when `session_id` approved capture with every source in `sources`."""
        with self._lock:
            granted = self._grants.get(session_id)
        return granted is not None and sources <= granted

    def refusal(self, session_id: str, sources: frozenset[str]) -> str | None:
        """The tool error for a capture the session has not approved, or None when it may start.

        Handlers call this before freerund opens anything, so no frame or sample exists before
        the grant.
        """
        if self._is_cron():
            return error("consent_required", CRON_REFUSED)
        if self.covers(session_id, sources):
            return None
        return error("consent_required", CONSENT_REQUIRED)


def starts_capture(tool_name: str, args: Mapping[str, object]) -> bool:
    """True for a call that opens a capture: `freerun_start`, or starting the companion."""
    if tool_name == "freerun_start":
        return True
    return tool_name == "freerun_companion" and args.get("op") == "start"


def trim(table: dict[str, object]) -> None:
    """Keep the `MAX_SESSIONS` most recent entries of `table`."""
    while len(table) > MAX_SESSIONS:
        del table[next(iter(table))]


def error(code: str, message: str) -> str:
    """A tool error with a code from the wire protocol's list."""
    return json.dumps({"error": message, "code": code})
