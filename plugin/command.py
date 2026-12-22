"""The `/freerun` slash command: start, stop, mark or check the live recording by hand.

Every subcommand needs a local session. All but `stop` also need the conversation's grant, as
the tools do. The command never grants: Hermes runs a command that `/loop` replays exactly as one
a person typed, so a command cannot show that a person asked. `/freerun start` therefore works
only after the user approved freerun in the conversation, and the conversation owns the
recording it starts. `/freerun stop` stops the recording whichever conversation started it, as
the stop hotkey does, and never starts freerund.
"""

import json

from .consent import START_FROM_CONVERSATION, Consent
from .live import OWNER_LEFT_NOTE, LiveTools
from .live_errors import UNUSABLE_CODES, stop_advice

NAME = "freerun"
DESCRIPTION = "Start, stop, mark or check freerun's recording of your screen"
ARGS_HINT = "start [screen|monitor:<n>|window:<title>] | stop | mark [label] | status"
USAGE = f"Usage: /freerun {ARGS_HINT}"
UNUSABLE = (
    "freerun cannot use freerund: {reason}. It may be recording your screen, and freerun cannot "
    "tell. Press freerun's stop hotkey (hotkey_stop, ctrl+alt+shift+x by default) to stop any "
    "recording it holds. Closing the Hermes process that started the recording also stops it. "
    "If neither does, end freerund.exe in Task Manager, which stops the recording."
)
NO_ANSWER = {
    "start": (
        "freerun cannot tell whether the recording started: freerund did not answer. freerun "
        "closed its connection to freerund, which stops the recording unless freerund has stopped "
        "responding. Check with /freerun status. If a recording still runs, {stop}"
    ),
    "stop": (
        "freerun cannot tell whether the recording stopped: freerund did not answer, and it may "
        "have stopped the recording before the answer was lost. freerun closed its connection to "
        "freerund, which stops a recording this Hermes process started unless freerund has "
        "stopped responding; it does not stop a recording another process started. Check with "
        "/freerun status. If a recording still runs, {stop}"
    ),
}


class FreerunCommand:
    """The `/freerun` handler Hermes calls with the text after the command."""

    def __init__(self, tools: LiveTools, consent: Consent) -> None:
        self._tools = tools
        self._consent = consent

    def __call__(
        self,
        raw_args: str = "",
        *,
        session_id: str = "",
        session_key: str = "",
        platform: str = "",
        **_: object,
    ) -> str:
        """Run `/freerun <raw_args>` and return what to show the user."""
        words = (raw_args or "").strip().split(None, 1)
        subcommand = words[0].lower() if words else "status"
        rest = words[1].strip() if len(words) > 1 else ""
        if subcommand not in {"start", "stop", "mark", "status"}:
            return USAGE
        session = session_id or session_key or ""
        refused = self._consent.command_refusal(
            session, platform or "", needs_grant=subcommand != "stop"
        )
        if refused is not None:
            return START_FROM_CONVERSATION if subcommand == "start" else refused
        conversation = self._consent.conversation_of("", session)
        match subcommand:
            case "start":
                target = {"target": rest or "screen"}
                result = self._tools.start_recording(target, session_id=session)
                return started_text(result, self._tools.stop_hotkey)
            case "stop":
                result = self._tools.stop_recording(owner=None)
                return stopped_text(result, self._tools.stop_hotkey)
            case "mark":
                return marked_text(self._tools.put_mark(rest))
            case _:
                return status_text(self._tools.recording_status(session, conversation))


def parsed(result: str) -> dict[str, object]:
    """A tool result's JSON object, or an error object for anything else."""
    try:
        value = json.loads(result)
    except ValueError:
        return {"error": result}
    return value if isinstance(value, dict) else {"error": result}


def error_text(answer: dict[str, object]) -> str | None:
    """The error of a tool result, as a line for the user, or None.

    A freerund that may be recording and cannot be used is described to the user directly, with
    how to stop it.
    """
    error = answer.get("error")
    if error is None:
        return None
    if answer.get("code") in UNUSABLE_CODES:
        return UNUSABLE.format(reason=answer.get("reason", error))
    return f"freerun: {error}"


def no_answer_text(answer: dict[str, object], op: str, hotkey: str) -> str | None:
    """What `/freerun` shows when freerund did not answer `op`, a start or stop, or None.

    freerun then cannot tell what happened, so the user reads what freerun did and how to stop
    a recording that still runs.
    """
    if answer.get("code") != "outcome_unknown":
        return None
    return NO_ANSWER[op].format(stop=stop_advice(hotkey))


def started_text(result: str, hotkey: str = "") -> str:
    """What `/freerun start` shows; `hotkey` is the stop hotkey the settings give."""
    answer = parsed(result)
    return (
        no_answer_text(answer, "start", hotkey)
        or error_text(answer)
        or f"freerun is recording {answer.get('target', 'the screen')}."
    )


def stopped_text(result: str, hotkey: str = "") -> str:
    """What `/freerun stop` shows; `hotkey` is the stop hotkey the settings give."""
    answer = parsed(result)
    if answer.get("code") == "not_recording":
        return "freerun is not recording."
    failed = no_answer_text(answer, "stop", hotkey) or error_text(answer)
    if failed is not None:
        return failed
    duration = answer.get("duration_s")
    length = f" after {duration:.1f} s" if isinstance(duration, int | float) else ""
    return f"freerun stopped recording{length}."


def marked_text(result: str) -> str:
    """What `/freerun mark` shows."""
    answer = parsed(result)
    failed = error_text(answer)
    if failed is not None:
        return failed
    at = answer.get("t_s")
    when = f" at {at:.2f} s" if isinstance(at, int | float) else ""
    label = f' "{answer["label"]}"' if answer.get("label") else ""
    return f"freerun marked{label}{when}."


def status_text(result: str) -> str:
    """What `/freerun status` shows: the recording, indicator, hotkeys, input and exclusions."""
    answer = parsed(result)
    failed = error_text(answer)
    if failed is not None:
        return failed
    if answer.get("state") == "ended":
        return ended_text(answer)
    if answer.get("recording") is not True:
        lines = ["freerun is not recording."]
        stop = answer.get("user_stop")
        if isinstance(stop, dict):
            how = "the stop hotkey" if stop.get("trigger") == "hotkey" else "two Esc presses"
            lines.append(f"You stopped the last recording with {how}.")
        if isinstance(answer.get("owner_left"), dict):
            lines.append(OWNER_LEFT_NOTE)
        return "\n".join(lines)
    duration = answer.get("duration_s")
    length = f", {duration:.1f} s so far" if isinstance(duration, int | float) else ""
    lines = [f"freerun is recording {answer.get('target')} ({answer.get('state')}{length})."]
    if isinstance(answer.get("owner"), str):
        lines.append(f"Started by {answer['owner']}.")
    lines.extend(
        line
        for line in (
            indicator_line(answer.get("indicator")),
            hotkeys_line(answer.get("hotkeys"), answer.get("stop_on_double_esc")),
            idle_line(answer.get("user_idle_ms"), answer.get("input_error")),
            exclusions_line(answer.get("exclusions")),
        )
        if line
    )
    return "\n".join(lines)


def ended_text(answer: dict[str, object]) -> str:
    """What `/freerun status` shows for a recording whose capture has ended."""
    duration = answer.get("duration_s")
    length = f" after {duration:.1f} s" if isinstance(duration, int | float) else ""
    reason = answer.get("reason")
    why = f" ({reason})" if isinstance(reason, str) else ""
    return (
        f"freerun is not recording: its recording of {answer.get('target')} ended{length}{why}. "
        "It is kept for reads until /freerun stop."
    )


def indicator_line(indicator: object) -> str:
    """The indicator's state in words."""
    if not isinstance(indicator, dict):
        return ""
    if indicator.get("shown") is not True:
        reason = f": {indicator['error']}" if indicator.get("error") else ""
        return f"Indicator: not shown{reason}."
    if indicator.get("visible_in_capture") is True:
        return "Indicator: shown, and visible in captures, since Windows refused to leave it out."
    return "Indicator: shown, and left out of captures."


def hotkeys_line(hotkeys: object, double_esc: object) -> str:
    """The hotkeys and whether each could be registered, in words."""
    parts = []
    if isinstance(hotkeys, dict):
        for action in ("mark", "stop"):
            entry = hotkeys.get(action)
            if not isinstance(entry, dict):
                continue
            state = "" if entry.get("registered") is True else " (not registered: in use?)"
            parts.append(f"{action} {entry.get('keys')}{state}")
    if double_esc is True:
        parts.append("stop with Esc twice")
    return f"Hotkeys: {', '.join(parts)}." if parts else "Hotkeys: none."


def idle_line(idle_ms: object, input_error: object) -> str:
    """How long the user has been away from the keyboard and mouse, in words."""
    if isinstance(idle_ms, int) and not isinstance(idle_ms, bool):
        return f"Your last keyboard or mouse input: {idle_ms / 1000:.1f} s ago."
    if input_error:
        return f"Keyboard and mouse are not watched: {input_error}."
    return ""


def exclusions_line(exclusions: object) -> str:
    """The excluded apps and what was blacked out, in words.

    freerund lists the first apps within a size limit and counts them all in `app_count`.
    """
    if not isinstance(exclusions, dict) or not isinstance(exclusions.get("apps"), list):
        return ""
    listed = exclusions["apps"]
    if not listed:
        return ""
    apps = ", ".join(str(app) for app in listed)
    count = exclusions.get("app_count")
    if isinstance(count, int) and count > len(listed):
        apps += f" and {count - len(listed)} more"
    if exclusions.get("applies") is not True:
        return f"Excluded apps: {apps}."
    return (
        f"Excluded apps: {apps}; {exclusions.get('windows', 0)} windows blacked out now, in "
        f"{exclusions.get('frames', 0)} frames so far."
    )
