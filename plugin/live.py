"""Tool handlers for the live recording: start, stop, status, mark, watch, and live reads."""

import contextlib
import dataclasses
import json
import threading
from collections.abc import Callable, Mapping

from .budget import Limits
from .consent import Consent, remember
from .daemon import DaemonClient, DaemonError, DaemonGone, PendingRequest
from .handlers import FileTools, error_result
from .live_errors import daemon_failure
from .live_read import LiveRead, to_live_read
from .live_request import (
    DEFAULT_SPAN_US,
    LiveRequest,
    audio_sources,
    parse_live_read,
    parse_watch,
    start_controls,
)
from .live_result import live_envelope, seconds_fields
from .route import RouteTable
from .settings import Settings
from .timeline import TimelineEvent, parse_events, timeline_lines
from .window_target import resolve_target

MAX_CAPTURE_FPS = 60
MAX_LABEL_CHARS = 200
CONTROL_TIMEOUT_S = 5.0
START_TIMEOUT_S = 20.0
# A read waits at most 30 s for a future end and 2 s past it, then decodes.
READ_TIMEOUT_S = 50.0
# A watch also decodes after it has watched for its `seconds`.
WATCH_EXTRA_S = 20.0
# Fields of every answer that say nothing about the recording.
ENVELOPE_FIELDS = frozenset({"v", "id", "ok", "clients", "pending"})
START_NOTE = (
    "Times are seconds from the start of this recording. Read it with freerun_read without a "
    "source, watch what happens next with freerun_watch, and end it with freerun_stop."
)
FAILURES = (DaemonError, TimeoutError)


def is_live(args: Mapping[str, object]) -> bool:
    """Whether a read or metadata call is about the live recording: no `source`, or `live`."""
    return args.get("source") in {None, "", "live"}


def report(answer: object) -> dict[str, object]:
    """The fields of freerund's answer that describe the recording, with times in seconds."""
    if not isinstance(answer, dict):
        raise DaemonError("freerund answered with a blob where a control answer was expected")
    fields = {key: value for key, value in answer.items() if key not in ENVELOPE_FIELDS}
    return seconds_fields(fields)


class LiveTools:
    """The live tools, and `freerun_read` and `freerun_metadata` when no video file is named.

    Each handler takes the conversation and session ids Hermes passes to tool handlers and asks
    `Consent` before freerund does anything: `refusal` for what starts or changes a recording,
    `read_refusal` for what reads it. A call that names a video file goes to `FileTools`.
    Handlers never raise. The client of freerund is attached on first use, through `attach` or
    else `DaemonClient.attach`. Reads and watches still pending when the user stops the turn are
    cancelled, so they end with what they hold.
    """

    def __init__(
        self,
        settings: Settings,
        routes: RouteTable,
        limits: Limits,
        consent: Consent,
        attach: Callable[[Settings], DaemonClient] | None = None,
    ) -> None:
        self._settings = settings
        self._routes = routes
        self._limits = dataclasses.replace(
            limits, max_frames=min(limits.max_frames, settings.max_frames_per_read)
        )
        self._consent = consent
        self._files = FileTools(settings, routes, limits)
        self._attach = attach
        self._lock = threading.Lock()
        self._client: DaemonClient | None = None
        self._pending: dict[str, set[PendingRequest]] = {}
        # Per session: the recording its foreground actions took the cursor in, and how often.
        self._cursor_taken: dict[str, tuple[str, int]] = {}

    def start(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Start recording `target` with the audio sources asked for or set in the settings."""
        refused = self._consent.refusal(conversation_id or "", session_id or "")
        if refused is not None:
            return refused
        return self.start_recording(args)

    def start_recording(self, args: Mapping[str, object]) -> str:
        """`start` once consent is settled: the tool result as JSON."""
        try:
            target, is_window = resolve_target(args.get("target") or "screen")
            sources = audio_sources(args.get("audio_sources"))
            if sources is None:
                sources = list(
                    self._settings.window_audio_sources
                    if is_window
                    else self._settings.screen_audio_sources
                )
        except ValueError as error:
            return error_result(str(error))
        fields = {
            "target": target,
            "audio_sources": sources,
            "fps": min(self._settings.capture_fps, MAX_CAPTURE_FPS),
            **start_controls(self._settings),
        }
        try:
            started = report(self.request("start", fields, START_TIMEOUT_S))
        except FAILURES as error:
            return daemon_failure(error, "start")
        return json.dumps({**started, "note": START_NOTE})

    def stop(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Stop the running recording."""
        refused = self._consent.refusal(conversation_id or "", session_id or "")
        if refused is not None:
            return refused
        return self.stop_recording()

    def stop_recording(self) -> str:
        """`stop` once consent is settled: the tool result as JSON."""
        try:
            return json.dumps(report(self.request("stop", {}, CONTROL_TIMEOUT_S)))
        except FAILURES as error:
            return daemon_failure(error, "stop")

    def status(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Whether a recording runs, and its target, state, encoder and audio sources.

        `cursor_taken` counts the foreground actions on the recording that took the user's
        cursor. `cursor_taken_in_session` counts those of this session in the current
        recording, kept in this process: it resets with a new recording or a Hermes restart.
        Both count successful actions classified as foreground, not observed pointer movement.
        The indicator, hotkeys, `user_idle_ms` and excluded apps come from freerund as they are.
        """
        session_id = session_id or ""
        refused = self._consent.read_refusal(conversation_id or "", session_id)
        if refused is not None:
            return refused
        return self.recording_status(session_id)

    def recording_status(self, session_id: str) -> str:
        """`status` once consent is settled: the tool result as JSON."""
        try:
            status = report(self.request("status", {}, CONTROL_TIMEOUT_S))
        except FAILURES as error:
            return daemon_failure(error, "status")
        if status.get("recording") is True:
            with self._lock:
                recording_id, count = self._cursor_taken.get(session_id, ("", 0))
            same = recording_id == status.get("recording_id")
            status["cursor_taken_in_session"] = count if same else 0
        return json.dumps(status)

    def mark(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Put a mark with `label` on the recording's timeline now."""
        refused = self._consent.refusal(conversation_id or "", session_id or "")
        if refused is not None:
            return refused
        return self.put_mark(args.get("label", ""))

    def put_mark(self, label: object) -> str:
        """`mark` once consent is settled: the tool result as JSON."""
        if not isinstance(label, str) or len(label) > MAX_LABEL_CHARS:
            return error_result(f"label must be text of at most {MAX_LABEL_CHARS} characters")
        try:
            return json.dumps(report(self.request("mark", {"label": label}, CONTROL_TIMEOUT_S)))
        except FAILURES as error:
            return daemon_failure(error, "mark")

    def watch(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> dict[str, object] | str:
        """Frames and audio of what happens from now, for `seconds` or until a change or sound."""
        session_id = session_id or ""
        refused = self._consent.refusal(conversation_id or "", session_id)
        if refused is not None:
            return refused
        try:
            request = parse_watch(args, self._settings, self._routes.route_for(session_id))
        except ValueError as error:
            return error_result(str(error))
        timeout_s = float(request.fields["seconds"]) + WATCH_EXTRA_S
        return self.read_result("watch", request, session_id, timeout_s)

    def read(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> dict[str, object] | str:
        """Frames and audio of a range of the live recording, or of the video file in `source`."""
        session_id = session_id or ""
        if not is_live(args):
            return self._files.read(args, session_id=session_id)
        refused = self._consent.read_refusal(conversation_id or "", session_id)
        if refused is not None:
            return refused
        try:
            request = parse_live_read(args, self._settings, self._routes.route_for(session_id))
        except ValueError as error:
            return error_result(str(error))
        if request.needs_start:
            try:
                metadata = self.request("metadata", {}, CONTROL_TIMEOUT_S)
                request = with_default_start(request, metadata)
            except FAILURES as error:
                return daemon_failure(error, "read")
        return self.read_result("read", request, session_id, READ_TIMEOUT_S)

    def metadata(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Describe the live recording, or the video file in `source`."""
        if not is_live(args):
            return self._files.metadata(args)
        refused = self._consent.read_refusal(conversation_id or "", session_id or "")
        if refused is not None:
            return refused
        try:
            described = report(self.request("metadata", {}, CONTROL_TIMEOUT_S))
        except FAILURES as error:
            return daemon_failure(error, "metadata")
        events, notes = self._events(0, None)
        return json.dumps(
            {"source": "live", **described, "timeline": [*notes, *timeline_lines(events)]}
        )

    def on_agent_loop_stopped(self, *, session_key: str = "", **_: object) -> None:
        """Cancel the reads and watches of the session the user stopped.

        On the TUI and desktop app the session key is the session id tool handlers receive.
        """
        with self._lock:
            pending = self._pending.pop(session_key, set())
            client = self._client
        for request in pending:
            with contextlib.suppress(*FAILURES):
                if client is not None:
                    client.cancel(request.id)

    def is_attached(self) -> bool:
        """Whether this process has attached to freerund; hooks check it so they never start one."""
        with self._lock:
            return self._client is not None

    def has_pending(self, session_id: str) -> bool:
        """Whether a read or watch of `session_id` is waiting on freerund."""
        with self._lock:
            return bool(self._pending.get(session_id))

    def count_cursor_taken(self, session_id: str, recording_id: str) -> None:
        """Count a foreground action of `session_id` that took the cursor in `recording_id`."""
        with self._lock:
            held, count = self._cursor_taken.get(session_id, (recording_id, 0))
            count = count + 1 if held == recording_id else 1
            remember(self._cursor_taken, session_id, (recording_id, count))

    def _client_attached(self) -> DaemonClient:
        """The client of freerund, attached on first use."""
        with self._lock:
            if self._client is None:
                attach = self._attach or DaemonClient.attach
                self._client = attach(self._settings)
            return self._client

    def request(
        self, op: str, fields: dict[str, object], timeout_s: float, *, may_start: bool = True
    ) -> object:
        """The answer freerund gives to `op`.

        With `may_start` False a lost connection is remade only to a running freerund, and
        `DaemonError` is raised at once when there is none; hooks use that so they never start it.
        """
        return self._client_attached().request(op, fields, timeout_s=timeout_s, may_start=may_start)

    def read_result(
        self, op: str, request: LiveRequest, session_id: str, timeout_s: float
    ) -> dict[str, object] | str:
        """The tool result of a `read` or `watch`: its frames, clip and timeline, or the error."""
        try:
            read = self._run(op, request.fields, session_id, timeout_s)
        except FAILURES as error:
            return daemon_failure(error, op)
        if not request.has_frames:
            read = dataclasses.replace(read, frames=())
        events, timeline_notes = self._events(read.start_us, read.end_us)
        return live_envelope(
            read,
            events,
            title=f"freerun {op} of the live recording",
            notes=(*request.notes, *timeline_notes),
            limits=self._limits,
        )

    def _run(
        self, op: str, fields: dict[str, object], session_id: str, timeout_s: float
    ) -> LiveRead:
        """A `read` or `watch`, cancellable through `on_agent_loop_stopped` while it runs.

        A read, which changes nothing, is sent once more when the connection ends.
        """
        client = self._client_attached()
        attempts = 2 if op == "read" else 1
        for attempt in range(1, attempts + 1):
            pending = client.submit(op, fields, timeout_s=timeout_s)
            with self._lock:
                self._pending.setdefault(session_id, set()).add(pending)
            try:
                return to_live_read(pending.wait(), op)
            except DaemonGone:
                if attempt == attempts:
                    raise
            finally:
                with self._lock:
                    self._pending.get(session_id, set()).discard(pending)
                    if not self._pending.get(session_id, True):
                        del self._pending[session_id]
        raise DaemonGone("freerund closed the connection")

    def _events(
        self, start_us: int, end_us: int | None
    ) -> tuple[tuple[TimelineEvent, ...], list[str]]:
        """The timeline's events from `start_us` to `end_us`, and a note when not all came."""
        fields: dict[str, object] = {"start_us": start_us}
        if end_us is not None:
            # The range of `events` ends before `end_us`; one more includes an event at the end.
            fields["end_us"] = end_us + 1
        try:
            answer = self.request("events", fields, CONTROL_TIMEOUT_S)
            if not isinstance(answer, dict):
                raise DaemonError("freerund answered `events` with a blob")
            events = parse_events(answer)
        except (*FAILURES, ValueError) as error:
            return (), [f"The timeline could not be read: {error}"]
        if answer.get("truncated") is True and events:
            last_s = events[-1].t_us / 1_000_000
            return events, [f"The timeline below lists the events up to {last_s:.2f} s only."]
        return events, []


def with_default_start(request: LiveRequest, metadata: object) -> LiveRequest:
    """`request` starting `DEFAULT_SPAN_US` before now, or where the replay buffer starts."""
    if not isinstance(metadata, dict):
        raise DaemonError("freerund answered `metadata` with a blob")
    now_us = metadata.get("duration_us")
    span = metadata.get("span") if isinstance(metadata.get("span"), dict) else {}
    held_from_us = span.get("start_us", 0)
    if not isinstance(now_us, int) or not isinstance(held_from_us, int):
        raise DaemonError("freerund's `metadata` answer has no recording time")
    start_us = max(held_from_us, now_us - DEFAULT_SPAN_US, 0)
    fields = {**request.fields, "start_us": start_us}
    return dataclasses.replace(request, fields=fields, needs_start=False)
