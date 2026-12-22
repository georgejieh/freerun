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

The hook acts only in a conversation that approved freerun, only while this process is attached
to freerund and a recording runs or is paused, and only when freerund watches the user's input;
otherwise the call runs at once. It never starts freerund. Hermes ends a `pre_tool_call` hook
that runs longer than `plugins.hook_callback_timeout` (30 s by default) and blocks the call, so
`MAX_WAIT_S` stays well below that.
"""

import logging
import time
from collections.abc import Callable, Mapping

from .act import (
    ACTING_ACTIONS,
    COMPUTER_USE,
    HOOK_TIMEOUT_S,
    action_label,
    delivery_of,
    is_dispatching,
)
from .consent import Consent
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
        message = self.hold(args or {}, conversation_id or "", session_id or "")
        return None if message is None else {"action": "block", "message": message}

    def hold(self, args: Mapping[str, object], conversation_id: str, session_id: str) -> str | None:
        """Wait until the user is idle before the computer_use action `args` runs.

        Returns None when the action may run, or the message to return instead when the user
        was still active after `MAX_WAIT_S`. A recording that replaces the one the wait began in
        keeps the wait going, and the pause goes on the timeline of the recording that ends it.
        """
        if not takes_cursor(args) or not self._live.is_attached():
            return None
        if not self._consent.approved(conversation_id, session_id):
            return None
        first = self._idle()
        if first is None or first[0] >= IDLE_MS:
            return None
        recording_id = first[1]
        started = seen = self._clock()
        deadline = started + MAX_WAIT_S
        gave_up = True
        while (now := self._clock()) < deadline:
            self._sleep(min(POLL_S, deadline - now))
            idle = self._idle()
            if idle is None:
                return None
            if idle[1] != recording_id:
                recording_id, seen = idle[1], self._clock()
            if idle[0] >= IDLE_MS:
                gave_up = False
                break
        ended = self._clock()
        on_timeline_us = round((ended - seen) * 1_000_000)
        label = action_label(args)
        self._put_pause(recording_id, on_timeline_us, gave_up=gave_up, label=label)
        if not gave_up:
            return None
        return USER_ACTIVE.format(action=args.get("action"), seconds=ended - started)

    def _idle(self) -> tuple[int, str] | None:
        """How long the user has been idle and the recording that watches their input.

        None when no running or paused recording watches it.
        """
        try:
            status = self._live.request("status", {}, HOOK_TIMEOUT_S)
        except FAILURES:
            return None
        if not isinstance(status, dict) or status.get("recording") is not True:
            return None
        if status.get("state") not in {"running", "paused"}:
            return None
        idle_ms, recording_id = status.get("user_idle_ms"), status.get("recording_id")
        if not isinstance(idle_ms, int) or isinstance(idle_ms, bool):
            return None
        if not isinstance(recording_id, str) or not recording_id:
            return None
        return idle_ms, recording_id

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
