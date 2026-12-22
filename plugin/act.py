"""Agent actions on the live recording's timeline.

`freerun_act_and_watch` runs one computer_use action and returns what the screen did from the
moment it started; a foreground action first waits while the user is active. An action goes on
the timeline only once it has run, at the time it began, and every request about it names the
recording it began on. The `post_tool_call` hook puts the computer_use actions the model runs
itself on the timeline as well, and the `pre_llm_call` hook tells the model the screen is being
recorded and to prefer a direct tool to the screen. Each action on the timeline carries its
delivery, and one delivered in the foreground adds a `cursor_taken` event.

freerun_act_and_watch does not check that computer_use's target is the recorded window. Its
inner call passes the task, session and conversation ids and a fresh call id, but not the turn
id, the API request id or the session's toolset lists, which handlers do not receive, so it
relies on the offer check for scoping. After a successful action the read can still fail; the
tool then returns the action's text with the error.
"""

import contextlib
import contextvars
import dataclasses
import json
import logging
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .consent import Consent, remember
from .daemon import DaemonError, DaemonRequestError
from .handlers import error_result
from .live import CONTROL_TIMEOUT_S, FAILURES, READ_TIMEOUT_S, LiveTools
from .live_errors import daemon_failure, tool_error
from .live_request import LiveRequest, frame_fields, optional_number
from .offers import TOOL_CALL, ToolOffers, not_offered
from .route import Route, RouteTable
from .settings import Settings

logger = logging.getLogger(__name__)

COMPUTER_USE = "computer_use"
# The computer_use actions that act on the screen; the others only look, list or wait.
ACTING_ACTIONS = (
    "click",
    "double_click",
    "right_click",
    "middle_click",
    "drag",
    "scroll",
    "type",
    "key",
    "set_value",
    "focus_app",
)
WATCH_KEYS = frozenset({"seconds", "fps", "max_frames", "skip_unchanged", "audio_sources"})
DELIVERY_MODES = frozenset({"background", "foreground"})
# The states of a recording that still captures; `ended` is held for reads only.
LIVE_STATES = frozenset({"running", "paused"})
# Hermes gives `ok` for a call that returned without an error; a missing status counts too.
OK_STATUS = frozenset({None, "", "ok"})
DEFAULT_SECONDS = 2.0
MIN_SECONDS = 0.5
MAX_SECONDS = 10.0
# The read goes on at least this long after computer_use returns, so the effect is in view.
SETTLE_US = 500_000
# Hooks run on the turn's path, so they give up on freerund sooner than tools do.
HOOK_TIMEOUT_S = 1.0
MAX_LABEL_CHARS = 200
RECORDING_CONTEXT = (
    "freerun is recording the screen for this conversation. Read what happened with "
    "freerun_read, or act with freerun_act_and_watch to see what an action does."
)
TOOLS_FIRST_CONTEXT = (
    "Use a direct tool (web search, files, terminal, the browser tool) when one does the job; "
    "use the screen only for what needs it."
)

NO_TOOL_PATH = (
    "freerun_act_and_watch needs Hermes's tool path (tools.calls), which did not import: "
)

# True while this thread runs the computer_use call freerun_act_and_watch made, so the
# post_tool_call hook does not put that call on the timeline a second time.
_dispatching: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "freerun_dispatching", default=False
)


def is_dispatching() -> bool:
    """Whether this thread runs the computer_use call `freerun_act_and_watch` made."""
    return _dispatching.get()


@dataclass(frozen=True, slots=True)
class Delivery:
    """How computer_use delivered an action's input.

    `mode` is `background` (to the target window, leaving the user's pointer and focus alone) or
    `foreground` (through the user's pointer and keyboard focus). `bring_to_front` says the
    target window was raised first, which only a foreground delivery does.
    """

    mode: str
    bring_to_front: bool

    @property
    def takes_cursor(self) -> bool:
        """Whether the input went through the user's pointer and focus."""
        return self.mode == "foreground"

    def fields(self) -> dict[str, object]:
        """The delivery as the `event` op takes it."""
        return {"delivery": self.mode, "bring_to_front": self.bring_to_front}


@dataclass(frozen=True, slots=True)
class Held:
    """Why a foreground action was not run: the message for the model and its error code."""

    message: str
    code: str


@dataclass(frozen=True, slots=True)
class ActRequest:
    """One `freerun_act_and_watch` call.

    `action` holds the computer_use arguments, `watch` the read that follows them without its
    range, and `duration_us` how long after the action's start the read goes on.
    """

    action: dict[str, object]
    watch: LiveRequest
    duration_us: int


def parse_act(args: Mapping[str, object], settings: Settings, route: Route) -> ActRequest:
    """The action and read the model's arguments ask for. Raises ValueError for bad arguments."""
    action = {key: value for key, value in args.items() if key not in WATCH_KEYS}
    if action.get("action") not in ACTING_ACTIONS:
        raise ValueError(
            f"action must be one of {', '.join(ACTING_ACTIONS)}; call computer_use itself to "
            "capture, list or wait, and freerun_watch to watch without acting"
        )
    seconds = optional_number(args, "seconds")
    seconds = DEFAULT_SECONDS if seconds is None else seconds
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise ValueError(f"seconds must be from {MIN_SECONDS:g} to {MAX_SECONDS:g}")
    watch = {key: value for key, value in args.items() if key in WATCH_KEYS}
    fields, has_frames, notes = frame_fields(watch, settings, route)
    return ActRequest(
        action=action,
        watch=LiveRequest(fields, needs_start=False, has_frames=has_frames, notes=tuple(notes)),
        duration_us=round(seconds * 1_000_000),
    )


def hermes_tool_call() -> Callable[..., object]:
    """Hermes's path for a model's tool call. Raises ImportError outside Hermes.

    The call runs every plugin's `pre_tool_call` hook and tool middleware, then `on_tool_start`
    and `post_tool_call`, as for a call the model made. The agent loop keeps `post_tool_call`
    for itself while freerun_act_and_watch runs, so it is turned back on for this call.
    """
    from tools.calls import handle_function_call, suppress_post_tool_call_hook  # noqa: PLC0415

    def call(tool_name: str, args: dict[str, object], **ids: object) -> object:
        with suppress_post_tool_call_hook(suppressed=False):
            return handle_function_call(tool_name, args, **ids)

    return call


def tool_args(tool: str, action: Mapping[str, object]) -> dict[str, object]:
    """The arguments that run `action` through `tool`: computer_use, or the tool_call bridge.

    Through the bridge Hermes checks the arguments against computer_use's schema, then runs
    computer_use with every hook, as for a deferred call the model made.
    """
    if tool == TOOL_CALL:
        return {"calls": [{"name": COMPUTER_USE, "arguments": dict(action)}]}
    return dict(action)


def action_payload(result: object) -> dict[str, object] | None:
    """The fields of a computer_use result, or None when it holds none.

    They are the result's JSON text, or the action fields of a result that carries a capture.
    """
    if isinstance(result, Mapping):
        payload = result.get("action_result")
        return dict(payload) if isinstance(payload, Mapping) else None
    if not isinstance(result, str):
        return None
    try:
        parsed = json.loads(result)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def is_failure(payload: Mapping[str, object] | None) -> bool:
    """Whether a computer_use result says the action was refused, denied or failed."""
    if payload is None:
        return False
    return bool(payload.get("error")) or payload.get("ok") is False


def delivery_of(args: Mapping[str, object], payload: Mapping[str, object] | None) -> Delivery:
    """The delivery of a computer_use action, from its result and else from its arguments.

    The result echoes the `delivery_mode` the call asked for, and its `meta` says when the
    window was brought to the front. `focus_app` with `raise_window` raises the window and takes
    focus, so it counts as a foreground delivery that brought the window to the front.
    """
    payload = payload or {}
    mode = payload.get("delivery_mode")
    if mode not in DELIVERY_MODES:
        mode = args.get("delivery_mode")
    raises = args.get("action") == "focus_app" and args.get("raise_window") is True
    meta = payload.get("meta")
    focus = meta.get("foreground_focus") if isinstance(meta, Mapping) else None
    focused = isinstance(focus, Mapping) and focus.get("invoked") is True
    is_foreground = mode == "foreground" or raises
    brought = args.get("bring_to_front") is True or raises or focused
    return Delivery("foreground" if is_foreground else "background", brought and is_foreground)


def action_label(args: Mapping[str, object]) -> str:
    """A few words naming a computer_use action and its target, never the text it types."""
    action = str(args.get("action", ""))
    coordinate = args.get("coordinate")
    if args.get("element") is not None:
        target = f" element {args['element']}"
    elif isinstance(coordinate, list | tuple) and len(coordinate) == 2:
        target = f" at ({coordinate[0]}, {coordinate[1]})"
    elif action == "key" and args.get("keys"):
        target = f" {args['keys']}"
    elif action == "focus_app" and args.get("app"):
        target = f" {args['app']}"
    else:
        target = ""
    return f"{COMPUTER_USE} {action}{target}"[:MAX_LABEL_CHARS]


def action_text(result: object) -> str:
    """The text of a computer_use result, without the image of a capture it carries."""
    if isinstance(result, Mapping):
        payload = result.get("action_result")
        if isinstance(payload, Mapping):
            return json.dumps(payload)
        return str(result.get("text_summary", ""))
    return str(result)


class Acting:
    """`freerun_act_and_watch`, and the hooks that keep the model's actions on the timeline.

    `call` runs a tool as the model's own calls run, `hermes_tool_call` when None. `hold` waits
    before an action while the user is active and returns why the action may not run when they
    stayed active, or None to go on; no wait without it. The hooks never start or restart
    freerund: they do nothing until this process has attached to it, and they ask it only when
    it is running.
    """

    def __init__(  # noqa: PLR0913
        self,
        settings: Settings,
        routes: RouteTable,
        live: LiveTools,
        consent: Consent,
        offers: ToolOffers,
        *,
        call: Callable[..., object] | None = None,
        hold: Callable[[Mapping[str, object], str, str], Held | None] | None = None,
    ) -> None:
        self._settings = settings
        self._routes = routes
        self._live = live
        self._consent = consent
        self._offers = offers
        self._call = call
        self._hold = hold
        self._lock = threading.Lock()
        # Per (session id, tool call id): the recording and its clock when a computer_use action
        # the model runs itself started.
        self._started: dict[tuple[str, str], dict[str, object]] = {}

    def on_tool_start(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        session_id: str = "",
        tool_call_id: str = "",
        conversation_id: str = "",
        **_: object,
    ) -> None:
        """Note the recording and its clock as a computer_use action the model runs starts.

        Hermes calls it once the call is allowed, just before the tool runs. `on_post_tool_call`
        puts the action on the timeline of that recording, from that time. A call without a tool
        call id is left out, since nothing tells its end from that of another such call.
        """
        if not tool_call_id:
            return
        if not self._is_own_action(tool_name, args or {}, conversation_id, session_id):
            return
        try:
            start = self._now(HOOK_TIMEOUT_S)
        except FAILURES as error:
            logger.debug("freerun will not put this computer_use call on a timeline: %s", error)
            return
        with self._lock:
            remember(self._started, (session_id or "", tool_call_id), start)

    def _is_own_action(
        self, tool_name: str, args: Mapping[str, object], conversation_id: str, session_id: str
    ) -> bool:
        """Whether a call is a computer_use action the model runs itself that freerun notes.

        Left out: the call freerun_act_and_watch made, one that only looks, lists or waits, and
        any call while this process has not attached to freerund or the conversation has not
        approved freerun.
        """
        if tool_name != COMPUTER_USE or _dispatching.get():
            return False
        if args.get("action") not in ACTING_ACTIONS or not self._live.is_attached():
            return False
        return self._consent.read_refusal(conversation_id or "", session_id or "") is None

    def act_and_watch(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        task_id: str = "",
        user_task: str | None = None,
        **_: object,
    ) -> dict[str, object] | str:
        """Run one computer_use action and return its result and what the screen did after.

        computer_use runs through Hermes's tool path, and only in a session whose latest model
        request offered it, through the `tool_call` bridge when only the Tool Search catalog
        listed it. The frames cover the action's start to `seconds` after it, and at least
        `SETTLE_US` after computer_use returned. An action another plugin blocked, or that
        computer_use refused, was denied or failed, returns its result alone. When the action
        succeeded but the read or the timeline report fails, the result is the action's text
        with the error. `coordinate` is in the target window's screenshot pixels, not the
        virtual-desktop pixels of the frame mapping; `seconds` is the watch length, not
        computer_use's wait.
        """
        session_id = session_id or ""
        refused = self._consent.read_refusal(conversation_id or "", session_id)
        if refused is not None:
            return refused
        tool = self._offers.tool_for(session_id)
        if tool is None:
            return not_offered()
        try:
            request = parse_act(args, self._settings, self._routes.route_for(session_id))
        except ValueError as error:
            return error_result(str(error))
        try:
            call = self._call or hermes_tool_call()
        except ImportError as error:
            return error_result(f"{NO_TOOL_PATH}{error}")
        ids = {
            "task_id": task_id or None,
            "session_id": session_id or None,
            "conversation_id": conversation_id or None,
            "user_task": user_task,
        }
        return self._act(request, call, tool, ids)

    def _act(
        self,
        request: ActRequest,
        call: Callable[..., object],
        tool: str,
        ids: Mapping[str, object],
    ) -> dict[str, object] | str:
        """Run the action through `tool` with the caller's `ids`, once the user is idle.

        The client of freerund stays in use from the check of the user's activity through the
        action, attached first to a running freerund when this process has not attached. The
        recording's clock is read before the call, and the action goes on the timeline at that
        time once it has run; the read of what followed is returned.
        """
        session_id = str(ids["session_id"] or "")
        conversation_id = str(ids["conversation_id"] or "")
        with contextlib.ExitStack() as in_use:
            try:
                in_use.enter_context(self._live.in_use())
                held = (
                    None
                    if self._hold is None
                    else self._hold(request.action, conversation_id, session_id)
                )
                if held is not None:
                    return tool_error(held.message, held.code)
                start = self._now(CONTROL_TIMEOUT_S)
            except FAILURES as error:
                return daemon_failure(error, "act")
            token = _dispatching.set(True)
            try:
                result = call(
                    tool,
                    tool_args(tool, request.action),
                    tool_call_id=f"freerun-act-{uuid.uuid4().hex}",
                    **ids,
                )
            finally:
                _dispatching.reset(token)
        reader = self._consent.conversation_of(conversation_id, session_id)
        return self._watch_after(request, start, result, session_id, reader)

    def _watch_after(
        self,
        request: ActRequest,
        start: Mapping[str, object],
        result: object,
        session_id: str,
        reader: str,
    ) -> dict[str, object] | str:
        """The tool result once computer_use returned `result` for the action begun at `start`.

        `start` holds the recording's id and its time when the action began. An action that was
        refused, denied or failed returns its result and leaves the timeline alone. Otherwise its
        start and end go on the timeline, then the read of what followed is returned.
        """
        label = action_label(request.action)
        payload = action_payload(result)
        delivery = delivery_of(request.action, payload)
        if is_failure(payload):
            return result
        recording = {"recording_id": start["recording_id"]}
        try:
            fields = {**delivery.fields(), **recording}
            self._event("action_start", label, {**fields, "t_us": start["t_us"]}, CONTROL_TIMEOUT_S)
            end = self._event("action_end", label, fields, CONTROL_TIMEOUT_S)
            if delivery.takes_cursor:
                self._take_cursor(session_id, start, label, CONTROL_TIMEOUT_S)
        except FAILURES as error:
            return with_action_error(result, daemon_failure(error, "act"))
        start_us, end_us = int(start["t_us"]), int(end["t_us"])
        fields = {
            **request.watch.fields,
            **recording,
            "start_us": start_us,
            "end_us": max(start_us + request.duration_us, end_us + SETTLE_US),
        }
        watch = dataclasses.replace(request.watch, fields=fields)
        read = self._live.read_result("read", watch, session_id, READ_TIMEOUT_S, reader=reader)
        if isinstance(read, str):
            return with_action_error(result, read)
        return with_action(read, result, label)

    def on_post_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        result: object = None,
        **call: object,
    ) -> None:
        """Put a computer_use action the model ran itself on the timeline of its recording.

        The action started when `on_tool_start` noted it, on the recording that ran then, and
        ended when this hook runs. `call` holds the session, conversation and tool call ids and
        the call's `status`. Left out, besides what `on_tool_start` leaves out: an action that
        was refused, denied or failed, and one `on_tool_start` did not note, since the recording
        it ran in is not known. When another recording runs by then, freerund refuses the events.
        """
        args = args or {}
        session_id = str(call.get("session_id") or "")
        conversation_id = str(call.get("conversation_id") or "")
        tool_call_id = str(call.get("tool_call_id") or "")
        if not tool_call_id:
            return
        with self._lock:
            noted = self._started.pop((session_id, tool_call_id), None)
        if noted is None or call.get("status") not in OK_STATUS:
            return
        if not self._is_own_action(tool_name, args, conversation_id, session_id):
            return
        payload = action_payload(result)
        if is_failure(payload):
            return
        delivery = delivery_of(args, payload)
        label = action_label(args)
        fields = {**delivery.fields(), "recording_id": noted["recording_id"]}
        try:
            started = {**fields, "t_us": noted["t_us"]}
            start = self._event("action_start", label, started, HOOK_TIMEOUT_S)
            self._event("action_end", label, fields, HOOK_TIMEOUT_S)
            if delivery.takes_cursor:
                self._take_cursor(session_id, start, label, HOOK_TIMEOUT_S)
        except FAILURES as error:
            logger.debug("freerun could not put %s on the timeline: %s", label, error)

    def on_pre_llm_call(self, *, session_id: str = "", **_: object) -> dict[str, str] | None:
        """The turn's context while freerun is active for the session, else None.

        freerun is active while a recording runs or is paused and the session's conversation
        approved it, or while a watch of the session is pending. The context says the screen is
        being recorded when it is, and always to prefer a direct tool to the screen.
        """
        session_id = session_id or ""
        if self._consent.read_refusal("", session_id) is not None:
            return None
        if not self._live.is_attached():
            return None
        lines = [RECORDING_CONTEXT] if self._is_recording() else []
        if not lines and not self._live.has_pending(session_id):
            return None
        return {"context": "\n".join([*lines, TOOLS_FIRST_CONTEXT])}

    def _is_recording(self) -> bool:
        """Whether freerund reports a running or paused recording; False when it cannot say."""
        try:
            status = self._live.request("status", {}, HOOK_TIMEOUT_S)
        except FAILURES:
            return False
        if not isinstance(status, dict) or status.get("recording") is not True:
            return False
        return status.get("state") in LIVE_STATES

    def _now(self, timeout_s: float) -> dict[str, object]:
        """The running recording's id and its clock now, as `recording_id` and `t_us`.

        A recording that has ended and is only held for reads is refused, so no action runs
        while nothing records it.
        """
        status = self._live.request("status", {}, timeout_s)
        if not isinstance(status, dict) or status.get("recording") is not True:
            raise DaemonRequestError("not_recording", "no recording is running")
        if status.get("state") not in LIVE_STATES:
            reason = status.get("reason")
            why = f"capture ended ({reason})" if isinstance(reason, str) else "capture ended"
            raise DaemonRequestError("recording_ended", why)
        recording_id, now_us = status.get("recording_id"), status.get("duration_us")
        if not isinstance(recording_id, str) or not isinstance(now_us, int):
            raise DaemonError(f"freerund's status gives no recording time: {status!r}")
        return {"recording_id": recording_id, "t_us": now_us}

    def _event(
        self,
        kind: str,
        label: str,
        fields: Mapping[str, object],
        timeout_s: float,
    ) -> dict[str, object]:
        """The answer freerund gives to adding a `kind` event with `label` and `fields`."""
        answer = self._live.request("event", {"kind": kind, "label": label, **fields}, timeout_s)
        if not isinstance(answer, dict) or not isinstance(answer.get("t_us"), int):
            raise DaemonError(f"freerund answered `event` without a time: {answer!r}")
        return answer

    def _take_cursor(
        self,
        session_id: str,
        start: Mapping[str, object],
        label: str,
        timeout_s: float,
    ) -> None:
        """Add `cursor_taken` at the action's start and count it for the session.

        It names the recording the action's start went on, when `start` gives it.
        """
        fields = {"t_us": start["t_us"]}
        if isinstance(start.get("recording_id"), str):
            fields["recording_id"] = start["recording_id"]
        self._event("cursor_taken", label, fields, timeout_s)
        self._live.count_cursor_taken(session_id, str(start.get("recording_id", "")))


def with_action(read: dict[str, object], result: object, label: str) -> dict[str, object]:
    """`read` with the computer_use result in a text part before its header."""
    line = f"{label} returned: {action_text(result)}"
    if isinstance(result, Mapping):
        line += "\nIts follow-up capture is left out; the frames below show the screen."
    line += "\nThe frames below run from the action's start."
    content = read.get("content")
    parts = content if isinstance(content, list) else []
    return {
        **read,
        "content": [{"type": "text", "text": line}, *parts],
        "text_summary": f"{line}\n{read.get('text_summary', '')}",
    }


def with_action_error(result: object, error: str) -> str:
    """The computer_use result with the error that kept freerun from reading what followed."""
    try:
        failure = json.loads(error)
    except ValueError:
        failure = {"error": error}
    return json.dumps({"computer_use": action_text(result), **failure})
