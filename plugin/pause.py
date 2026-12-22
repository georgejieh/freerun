"""Foreground computer_use actions wait while the user is using the keyboard and mouse.

computer_use delivers input in the background by default, to the target window without moving
the user's pointer or focus. With `delivery_mode` `foreground`, or a `focus_app` that raises its
window, it takes the pointer and focus, which fights a user who is typing or moving the mouse.
While a recording runs, freerund reports how long ago the user last used the keyboard or mouse
(`user_idle_ms`; input that software injected, such as computer_use's own, does not count).

The `pre_tool_call` hook holds such an action until the user has been idle for `IDLE_MS`,
checking every `POLL_S`, for at most `MAX_WAIT_S`. When the user is still active then, it blocks
the call with a message that tells the model so. Each wait goes on the timeline of the recording
it began in as `agent_paused`, from when it began, with how long it lasted and whether it gave
up. When another recording runs by then, the wait goes on against it under the same deadline,
and goes on its timeline only, from when the wait first saw it.
`freerun_act_and_watch` waits the same way before its action starts, and its inner computer_use
call is not held a second time.

The hook acts only in a conversation that approved freerun. It asks freerund whether a
recording runs whether or not this process has attached to it yet, since a recording another
process started watches the same user; it attaches only to a freerund that runs, and never
starts or downloads one. The call runs at once when no freerund runs, when no recording runs or
is paused, or when freerund does not watch the user's input. When freerund runs but cannot say,
the hook waits as for an active user and blocks the call at the cap with a message that says
why. Hermes ends a `pre_tool_call` hook that runs longer than `plugins.hook_callback_timeout`
(30 s by default) and blocks the call, so `MAX_WAIT_S` stays well below that.
"""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .act import (
    ACTING_ACTIONS,
    COMPUTER_USE,
    HOOK_TIMEOUT_S,
    Held,
    action_label,
    delivery_of,
    is_dispatching,
)
from .consent import Consent
from .daemon import DaemonError, DaemonNotRunning, DaemonUnsupported
from .live import FAILURES, LiveTools

logger = logging.getLogger(__name__)

IDLE_MS = 1_000
POLL_S = 0.1
MAX_WAIT_S = 10.0
USER_ACTIVE = (
    "freerun held this foreground computer_use {action} for {seconds:.0f} s because the user "
    "is using the keyboard or mouse, and they still are. Foreground delivery would take their "
    "pointer and focus. Use delivery_mode background, or try again later."
)
ACTIVITY_UNKNOWN = (
    "freerun held this foreground computer_use {action} for {seconds:.0f} s because it could "
    "not tell whether the user is using the keyboard or mouse: {error}. Foreground delivery "
    "would take their pointer and focus. Use delivery_mode background, or try again later."
)


@dataclass(frozen=True, slots=True)
class Idle:
    """How long the user has been idle, and the recording that watches their input."""

    idle_ms: int
    recording_id: str


def takes_cursor(args: Mapping[str, object]) -> bool:
    """Whether a computer_use call acts through the user's pointer and focus."""
    return args.get("action") in ACTING_ACTIONS and delivery_of(args, None).takes_cursor


class ForegroundPause:
    """Holds foreground computer_use actions while the user is active.

    `clock` and `sleep` are `time.monotonic` and `time.sleep` unless a test passes its own.
    """

    def __init__(
        self,
        live: LiveTools,
        consent: Consent,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._live = live
        self._consent = consent
        self._clock = clock
        self._sleep = sleep

    def on_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        session_id: str = "",
        conversation_id: str = "",
        **_: object,
    ) -> dict[str, str] | None:
        """Hold a foreground computer_use call while the user is active; block it at the cap.

        The call `freerun_act_and_watch` makes is left alone: it waited before it started.
        """
        if tool_name != COMPUTER_USE or is_dispatching():
            return None
        held = self.hold(args or {}, conversation_id or "", session_id or "")
        return None if held is None else {"action": "block", "message": held.message}

    def hold(
        self, args: Mapping[str, object], conversation_id: str, session_id: str
    ) -> Held | None:
        """Wait until the user is idle before the computer_use action `args` runs.

        Returns None when the action may run, or why it may not when the user was still active
        after `MAX_WAIT_S`, or freerund still could not say. A recording that replaces the one
        the wait began in keeps the wait going, and the pause goes on the timeline of the
        recording that ends it.
        """
        if not takes_cursor(args) or not self._consent.approved(conversation_id, session_id):
            return None
        started = seen = self._clock()
        deadline = started + MAX_WAIT_S
        recording_id = ""
        has_waited = False
        idle: Idle | None = None
        failure: Exception | None = None
        while (remaining := deadline - self._clock()) > 0:
            try:
                idle, failure = self._idle(min(HOOK_TIMEOUT_S, remaining)), None
            except FAILURES as error:
                idle, failure = None, error
            else:
                if idle is None:
                    return None
                if idle.recording_id != recording_id:
                    seen = self._clock() if recording_id else started
                    recording_id = idle.recording_id
                if idle.idle_ms >= IDLE_MS:
                    break
            now = self._clock()
            if now >= deadline:
                break
            self._sleep(min(POLL_S, deadline - now))
            has_waited = True
        ended = self._clock()
        gave_up = failure is not None or idle is None or idle.idle_ms < IDLE_MS
        if recording_id and (has_waited or gave_up):
            on_timeline_us = round((ended - seen) * 1_000_000)
            label = action_label(args)
            self._put_pause(recording_id, on_timeline_us, gave_up=gave_up, label=label)
        action, seconds = args.get("action"), ended - started
        if failure is not None:
            message = ACTIVITY_UNKNOWN.format(action=action, seconds=seconds, error=failure)
            return Held(message, "activity_unknown")
        if gave_up:
            return Held(USER_ACTIVE.format(action=action, seconds=seconds), "user_active")
        return None

    def _idle(self, timeout_s: float) -> Idle | None:
        """How long the user has been idle and the recording that watches their input.

        None when nothing needs a wait: no freerund runs, no recording runs or is paused, or
        freerund does not watch the user's input. Asks a freerund that runs, attaching to it
        when this process has not, and raises what that request raised when it cannot say.
        """
        try:
            status = self._live.request("status", {}, timeout_s)
        except (DaemonNotRunning, DaemonUnsupported):
            return None
        if not isinstance(status, dict):
            raise DaemonError("freerund answered `status` with a blob")
        if status.get("recording") is not True:
            return None
        if status.get("state") not in {"running", "paused"}:
            return None
        idle_ms, recording_id = status.get("user_idle_ms"), status.get("recording_id")
        if not isinstance(idle_ms, int) or isinstance(idle_ms, bool):
            return None
        if not isinstance(recording_id, str) or not recording_id:
            raise DaemonError("freerund's `status` names no recording")
        return Idle(idle_ms, recording_id)

    def _put_pause(self, recording_id: str, waited_us: int, *, gave_up: bool, label: str) -> None:
        """Put the wait on the timeline of `recording_id`, from when it began.

        A failure, such as another recording running by then, only loses the event.
        """
        fields = {
            "kind": "agent_paused",
            "ago_us": waited_us,
            "duration_us": waited_us,
            "gave_up": gave_up,
            "label": label,
            "recording_id": recording_id,
        }
        try:
            self._live.request("event", fields, HOOK_TIMEOUT_S)
        except FAILURES as error:
            logger.debug("freerun could not put the pause of %s on the timeline: %s", label, error)
