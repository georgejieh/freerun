"""The tool errors for what freerund answers or fails to answer, worded for the model."""

import json
import logging

from .consent import CONSENT_REQUIRED
from .daemon import (
    DaemonError,
    DaemonGone,
    DaemonNotRunning,
    DaemonRefused,
    DaemonRequestError,
    DaemonUnreachable,
    DaemonUnsupported,
    NotEncoded,
    NotSent,
)
from .live_result import in_seconds
from .settings import Settings

logger = logging.getLogger(__name__)

READ_OPS = frozenset({"read", "watch", "metadata"})
NOT_RECORDING = "No recording is running. Call freerun_start to start one."
NOT_RECORDING_READ = (
    "No recording is running. Call freerun_start to start one, or pass the absolute path of a "
    "video file as `source`."
)
FULL_RESOLUTION = (
    "A crop, or a size other than the stored frame size, needs the full-resolution tier, which "
    "this build does not keep. Read again without `crop` and `size`."
)
OTHER_OWNER_START = (
    "Another conversation is recording the screen. Two conversations should not use the screen "
    "at once: agents cannot act on one screen at the same time. Read that recording with "
    "freerun_read if you need to see it, or ask the user to stop it with /freerun stop or the "
    "stop hotkey first."
)
ENDED_START_OWN = (
    "This conversation's last recording has ended: capture stopped, and nothing is being "
    "recorded. It is kept for freerun_read until it is stopped. Call freerun_stop to end it, then "
    "freerun_start to record again."
)
ENDED_START_OTHER = (
    "Another conversation's recording has ended: capture stopped, and nothing is being recorded. "
    "It is kept for that conversation's reads until it is stopped, and freerun keeps one "
    "recording at a time. Ask the user to end it with /freerun stop, or wait until that "
    "conversation stops it."
)
RECORDING_ENDED = (
    "The recording has ended: {message}. Nothing is being recorded; it is kept for freerun_read "
    "until freerun_stop or /freerun stop. To record again, call freerun_stop, then freerun_start."
)
OTHER_OWNER_STOP = (
    "Another conversation started this recording, so only that conversation can stop it with "
    "freerun_stop. The user can stop it from anywhere with /freerun stop or the stop hotkey."
)
UNREACHABLE = (
    "freerun cannot use freerund: {reason}. It may be recording the screen, and freerun cannot "
    "tell. Tell the user to press freerun's stop hotkey (hotkey_stop, ctrl+alt+shift+x by "
    "default) to stop any recording it holds, or to close the Hermes process that started the "
    "recording, and that if neither stops it, ending freerund.exe in Task Manager stops the "
    "recording."
)
OUTCOME_UNKNOWN = {
    "start": (
        "freerun cannot tell whether the recording started: {cause}. freerun closed its "
        "connection to freerund, and freerund stops a recording when the connection that started "
        "it closes, unless freerund has stopped responding. Call freerun_start to try again; "
        "freerund may answer busy for a moment while it stops the recording. If freerund keeps "
        "failing, tell the user how to stop any recording: {stop}"
    ),
    "stop": (
        "freerun cannot tell whether the recording stopped: {cause}. freerund may have stopped it "
        "before the answer was lost. freerun closed its connection to freerund, and freerund "
        "stops a recording when the connection that started it closes, so a recording this "
        "Hermes process started stops unless freerund has stopped responding; closing the "
        "connection does not stop a recording another Hermes process started. Call "
        "freerun_status to see whether a recording still runs, and tell the user how to stop "
        "any recording: {stop}"
    ),
}
DEFAULT_STOP_HOTKEY = Settings().hotkey_stop
# The codes of a freerund that may be recording and cannot be used.
UNUSABLE_CODES = frozenset({"daemon_unreachable", "daemon_refused"})
OFF_WINDOWS = (
    "freerun records the screen on Windows only so far. Pass the absolute path of a video file as "
    "`source` to read a file."
)


class OutcomeUnknown(DaemonError):  # noqa: N818 (the name says what happened)
    """freerund gave no answer to a `start` or `stop`, so freerun closed the connection it went on.

    freerund stops the recording a connection started when that connection ends, so whatever
    the request did, no recording of this process outlives it.
    """

    def __init__(self, op: str, cause: DaemonError | TimeoutError) -> None:
        super().__init__(f"freerund did not answer `{op}`: {cause}")
        self.op = op
        self.cause = cause


def stop_advice(hotkey: str) -> str:
    """How a person stops any recording, given the stop hotkey the settings give, as a sentence.

    The stop hotkey acts in freerund itself, so it can stop a recording when no request
    reaches freerund. It does nothing while freerund is stalled, or when Windows did not
    register it, so the advice ends with what always works: ending freerund stops the
    recording.
    """
    if hotkey:
        return (
            f"press freerun's stop hotkey ({hotkey}); if the hotkey does nothing, end "
            "freerund.exe in Task Manager, which stops the recording."
        )
    return (
        "freerun's stop hotkey is off in the hotkey_stop setting, so end freerund.exe in Task "
        "Manager to stop it."
    )


def tool_error(message: str, code: str, **fields: object) -> str:
    """A tool error the model can read and act on, with freerund's error code."""
    return json.dumps({"error": message, "code": code, **fields})


def daemon_failure(
    error: DaemonError | TimeoutError, op: str, *, hotkey: str = DEFAULT_STOP_HOTKEY
) -> str:
    """The tool error for `error`, met while running freerund's `op`.

    For a freerund that may be recording and cannot be used, `reason` says why, for `/freerun`.
    `hotkey` is the stop hotkey the settings give, named when freerun cannot tell whether a
    start or stop took effect.
    """
    if isinstance(error, DaemonRequestError):
        return tool_error(request_error_message(error, op), error.code)
    if isinstance(error, OutcomeUnknown):
        logger.warning("freerun %s: %s", op, error)
        message = OUTCOME_UNKNOWN[error.op].format(cause=error.cause, stop=stop_advice(hotkey))
        return tool_error(message, "outcome_unknown")
    if isinstance(error, NotSent):
        return tool_error(*not_sent_message(error, op))
    message, code = failure_message(error, op)
    reason = unusable_reason(error)
    return tool_error(message, code, **({} if reason is None else {"reason": reason}))


def unusable_reason(error: DaemonError | TimeoutError) -> str | None:
    """Why a freerund that may be recording cannot be used, or None for another failure.

    A daemon that fails the attach handshake is told apart from one that cannot be reached.
    """
    if isinstance(error, DaemonUnreachable):
        return error.reason
    if isinstance(error, DaemonRefused):
        return f"it failed the attach handshake: {error}"
    return None


def failure_message(error: DaemonError | TimeoutError, op: str) -> tuple[str, str]:
    """What the model reads, and the code, for `error` other than an error answer."""
    if isinstance(error, DaemonNotRunning):
        return NOT_RECORDING_READ if op in READ_OPS else NOT_RECORDING, "not_recording"
    reason = unusable_reason(error)
    if reason is not None:
        logger.warning("freerun %s: %s", op, error)
        code = "daemon_refused" if isinstance(error, DaemonRefused) else "daemon_unreachable"
        return UNREACHABLE.format(reason=reason), code
    if isinstance(error, DaemonUnsupported):
        return OFF_WINDOWS, "unsupported"
    if isinstance(error, TimeoutError):
        return f"freerund did not answer `{op}` in time; try again.", "timeout"
    logger.warning("freerun %s failed: %s", op, error)
    if isinstance(error, DaemonGone):
        return f"{error}; try again.", "daemon_gone"
    return str(error), "daemon_failed"


def not_sent_message(error: NotSent, op: str) -> tuple[str, str]:
    """What the model reads, and the code, for `op` when freerun sent none of it."""
    if isinstance(error, NotEncoded):
        return f"{error}. Change the arguments that cannot be sent.", "bad_request"
    code = "daemon_gone" if isinstance(error, DaemonGone) else "timeout"
    return f"{error}. freerund never received `{op}`; try again.", code


def request_error_message(error: DaemonRequestError, op: str) -> str:
    """What the model reads for freerund's error answer to `op`."""
    message = in_seconds(error.message)
    if error.code == "not_recording":
        return NOT_RECORDING_READ if op in READ_OPS else NOT_RECORDING
    if error.code == "not_owner":
        return OTHER_OWNER_START if op == "start" else OTHER_OWNER_STOP
    if error.code == "unsupported" and op in {"read", "watch"}:
        return FULL_RESOLUTION
    if error.code == "busy" and op == "start":
        return (
            f"freerun cannot start a recording: {message}. Call freerun_status to see the "
            "recording, or freerun_stop to end it before starting another."
        )
    templates = {
        "busy": "freerund is busy: {message}. Try again when the running read or watch ends.",
        "out_of_range": (
            "{message}. Call freerun_metadata to see which seconds the replay buffer holds."
        ),
        "cancelled": "The {op} was cancelled before it returned anything.",
        "capture_failed": "Capture could not start: {message}",
        "recording_changed": (
            "The recording changed while freerun {verb} it: {message}. Call freerun_status to see "
            "the recording that runs now."
        ),
        "consent_required": CONSENT_REQUIRED,
        "recording_ended": RECORDING_ENDED,
    }
    verb = "read" if op in READ_OPS else "used"
    return templates.get(error.code, "{message}").format(message=message, op=op, verb=verb)
