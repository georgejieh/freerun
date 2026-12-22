"""Tool handlers for the live recording: start, stop, status, mark, watch, and live reads.

The conversation that starts a recording owns it, and freerund keeps the owner, since several
Hermes processes share one daemon. Only the owner, or a subagent or fork of it, stops the
recording with `freerun_stop`; a person stops it from anywhere with `/freerun stop` or the stop
hotkey. Another approved conversation may read and watch it, with a note that two conversations
should not use the screen at once. When the owner's session ends, the recording stops.

freerund stops a recording when the connection that started it ends, as it does when the Hermes
process exits. So when freerund gives no answer to a `start` or `stop`, the plugin does not try
to work out what happened: it closes the connection the request went on, so freerund stops any
recording this process started once it sees the connection end, and drops the owner record with
it. The answer says only that, and how a person stops a recording: the stop hotkey, and, when
the hotkey does nothing, as while freerund has stopped responding, ending freerund.exe.
"""

import contextlib
import dataclasses
import json
import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from typing import cast

from .budget import Limits
from .consent import CONSENT_REQUIRED, Consent, refusal_error, remember
from .daemon import (
    Channel,
    DaemonClient,
    DaemonError,
    DaemonGone,
    DaemonNotRunning,
    DaemonRequestError,
    NotSent,
    NotSentGone,
    PendingRequest,
)
from .handlers import FileTools, error_result
from .live_errors import (
    ENDED_START_OTHER,
    ENDED_START_OWN,
    OutcomeUnknown,
    daemon_failure,
    stop_advice,
    tool_error,
)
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
from .ownership import Record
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
SHARED_NOTE = (
    "Another conversation started this recording. Do not use the screen from two conversations "
    "at once: agents cannot act on one screen at the same time."
)
INVALID_SETTING = (
    "freerun will not record: {reasons}. These settings narrow what freerun records, so it does "
    "not fall back to recording more. Ask the user to fix them in Hermes's plugin settings for "
    "freerun."
)
SESSION_END_MESSAGE = "freerun stopped the recording this conversation started."
SESSION_END_UNANSWERED = (
    "freerun cannot tell whether the recording this conversation started has stopped: freerund "
    "did not answer. freerun closed its connection to freerund, which stops the recording unless "
    "freerund has stopped responding. If the recording indicator stays on, {stop}"
)
ENDED_NOTE = (
    "This recording has ended: capture stopped, and nothing is being recorded. It is kept for "
    "freerun_read until freerun_stop or /freerun stop."
)
OWNER_LEFT_NOTE = (
    "The last recording stopped because the Hermes process that started it disconnected from "
    "freerund."
)
MARKS_NOTE = (
    "marks lists only the {listed} latest in time of {count} marks; read a range with "
    "freerun_read to see the marks in it on its timeline."
)
FAILURES = (DaemonError, TimeoutError)
# Ops whose answer names the recording freerund holds, or none: status says so with
# `recording_id`, and the others name the recording they used.
RECORDING_OPS = frozenset({"status", "mark", "event", "metadata", "events"})

logger = logging.getLogger(__name__)


def is_live(args: Mapping[str, object]) -> bool:
    """Whether a read or metadata call is about the live recording: no `source`, or `live`."""
    return args.get("source") in {None, "", "live"}


def text_or_none(value: object) -> str | None:
    """`value` when it is text, else None."""
    return value if isinstance(value, str) else None


def report(answer: object) -> dict[str, object]:
    """The fields of freerund's answer that describe the recording, with times in seconds."""
    if not isinstance(answer, dict):
        raise DaemonError("freerund answered with a blob where a control answer was expected")
    fields = {key: value for key, value in answer.items() if key not in ENVELOPE_FIELDS}
    return seconds_fields(fields)


class LiveTools:
    """The live tools, and `freerun_read` and `freerun_metadata` when no video file is named.

    Each handler takes the conversation and session ids Hermes passes to tool handlers and asks
    `Consent` before freerund does anything: `refusal` for a start, which only the main agent of
    a conversation may make, and `read_refusal` for everything else, which a subagent or fork of
    the conversation may do too. A call that names a video file goes to `FileTools`. Handlers
    never raise. The client of freerund is attached on first use, through `attach` or else
    `DaemonClient.attach`, and released when a session ends and nothing in this process needs
    it. Only a start may start freerund. Reads and watches still pending when the user stops
    the turn are cancelled, so they end with what they hold.
    """

    def __init__(
        self,
        settings: Settings,
        routes: RouteTable,
        limits: Limits,
        consent: Consent,
        attach: Callable[..., DaemonClient] | None = None,
    ) -> None:
        self._settings = settings
        self._routes = routes
        self._limits = dataclasses.replace(
            limits, max_frames=min(limits.max_frames, settings.max_frames_per_read)
        )
        self._consent = consent
        self._ownership = consent.ownership
        self._files = FileTools(settings, routes, limits)
        self._attach = attach
        self._lock = threading.Lock()
        # Held while a start, a stop or the end of a session sends its request and changes the
        # owner record, so they never overlap: a conversation that ends while its start runs
        # has its recording stopped, one that has ended starts nothing, and a connection closed
        # for one request's lost answer never takes another's recording unseen. It is taken
        # only once the connection is open, and its requests never reconnect, so it never waits
        # for a reconnect or a download.
        self._lifetime = threading.Lock()
        # Held while the client is attached, which may download freerund, without `_lock`.
        self._attaching = threading.Lock()
        self._client: DaemonClient | None = None
        # Requests running on `_client`; it is released only when none runs.
        self._users = 0
        # A release that waited for the requests running then; the last of them runs it.
        self._release_due = False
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
        """Start recording `target` with the audio sources asked for or set in the settings.

        The conversation becomes the recording's owner.
        """
        refused = self._consent.refusal(conversation_id or "", session_id or "")
        if refused is not None:
            return refused
        return self.start_recording(
            args, conversation_id=conversation_id or "", session_id=session_id or ""
        )

    def start_recording(
        self, args: Mapping[str, object], *, conversation_id: str = "", session_id: str = ""
    ) -> str:
        """`start` once consent is settled: the tool result as JSON.

        The conversation the ids belong to becomes the owner. freerund refuses the start with
        `not_owner` while another owner's recording runs. While a privacy setting holds an
        invalid value, nothing starts. freerund is attached and connected first, which may
        download it, so the end of another session never waits for a download, and the start's
        time limit runs from then. Then, while no session of this process can end, the
        conversation's grant is checked again with its owner record reserved, and the start
        sent, so a start never outlives its conversation.
        """
        if self._settings.capture_refusals:
            reasons = "; ".join(self._settings.capture_refusals)
            return tool_error(INVALID_SETTING.format(reasons=reasons), "invalid_setting")
        try:
            fields = self._start_fields(args)
        except ValueError as error:
            return error_result(str(error))
        try:
            with self._client_in_use(may_start=True) as client:
                connection = client.connect(may_start=True)
                with self._lifetime:
                    owner = self._consent.reserve_start(conversation_id, session_id)
                    if owner is None:
                        # The conversation ended while freerund was attached for it.
                        with self._lock:
                            self._release_due = True
                        return refusal_error(CONSENT_REQUIRED)
                    started = self._send_start(client, connection, {**fields, "owner": owner})
        except DaemonRequestError as error:
            return self._start_refusal(error)
        except FAILURES as error:
            return daemon_failure(error, "start", hotkey=self.stop_hotkey)
        return json.dumps({**started, "note": START_NOTE})

    def _send_start(
        self, client: DaemonClient, connection: Channel, fields: dict[str, object]
    ) -> dict[str, object]:
        """Send `start` on `connection` with the owner record reserved: the answer.

        The answer commits the record; a refusal or no answer at all rolls it back. Any other
        exit before the record is committed, such as an interrupt just after the answer, closes
        `connection` too, so a recording it started never runs without a record. The caller
        holds `_lifetime`.
        """
        try:
            started = self._send(client, connection, "start", fields, START_TIMEOUT_S)
            self._ownership.commit(text_or_none(started.get("recording_id")), connection)
        except (DaemonRequestError, NotSent):
            self._ownership.roll_back()
            raise
        except BaseException:
            client.close(connection)
            self._ownership.roll_back()
            raise
        return started

    def _send(
        self,
        client: DaemonClient,
        connection: Channel,
        op: str,
        fields: dict[str, object],
        timeout_s: float,
    ) -> dict[str, object]:
        """The answer to `op`, a `start` or `stop`, sent on `connection` and nowhere else.

        When freerund gives no answer, `connection` is closed and `OutcomeUnknown` raised:
        freerund stops the recording a connection started once it sees the connection end, so
        whatever the request did, no recording of this process outlives it while freerund
        responds, and the owner record of a recording on it goes with it. Any other exit before
        an answer, such as an interrupt, closes the connection too and is raised again. Only a
        request known never to have been sent, `NotSent`, leaves it open, since freerund never
        saw it. A request never reconnects, so it never waits for a reconnect.
        """
        if connection.is_gone:
            raise NotSentGone("the connection to freerund ended")
        try:
            answer = client.request(
                op, fields, timeout_s=timeout_s, may_start=False, connection=connection
            )
            return report(answer)
        except (DaemonRequestError, NotSent):
            raise
        except FAILURES as error:
            client.close(connection)
            raise OutcomeUnknown(op, error) from None
        except BaseException:
            client.close(connection)
            raise

    def _start_fields(self, args: Mapping[str, object]) -> dict[str, object]:
        """The `start` request for `args`, without its owner. Raises ValueError for bad arguments.

        An argument left out takes its default: the screen, and the audio sources the settings
        give. An explicit null is refused, so it never stands for a default that records more.
        """
        nulls = sorted(name for name, value in args.items() if value is None)
        if nulls:
            names = ", ".join(nulls)
            raise ValueError(f"{names} must not be null; leave an argument out to take its default")
        target, is_window = resolve_target(args.get("target", "screen"))
        sources = audio_sources(args.get("audio_sources"))
        if sources is None:
            sources = list(
                self._settings.window_audio_sources
                if is_window
                else self._settings.screen_audio_sources
            )
        return {
            "target": target,
            "audio_sources": sources,
            "fps": min(self._settings.capture_fps, MAX_CAPTURE_FPS),
            **start_controls(self._settings),
        }

    def _start_refusal(self, error: DaemonRequestError) -> str:
        """The tool error for a start freerund refused, worded for a recording that has ended.

        freerund keeps an ended recording for reads until it is stopped, and refuses a start
        meanwhile: `busy` when the start's own conversation owns it, `not_owner` otherwise.
        """
        if error.code in {"busy", "not_owner"}:
            try:
                status = self.request("status", {}, CONTROL_TIMEOUT_S)
            except FAILURES:
                status = None
            if isinstance(status, dict) and status.get("state") == "ended":
                message = ENDED_START_OWN if error.code == "busy" else ENDED_START_OTHER
                return tool_error(message, error.code)
        return daemon_failure(error, "start")

    def stop(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Stop the running recording, when this conversation started it.

        A subagent or fork shares its parent's conversation, so it may stop the parent's
        recording.
        """
        conversation_id, session_id = conversation_id or "", session_id or ""
        refused = self._consent.read_refusal(conversation_id, session_id)
        if refused is not None:
            return refused
        owner = self._consent.conversation_of(conversation_id, session_id)
        return self.stop_recording(owner=owner)

    def stop_recording(self, *, owner: str | None) -> str:
        """`stop` once consent is settled: the tool result as JSON.

        With an `owner`, freerund stops only a recording that owner started; None stops any, as
        a person may. When the owner record answers to `owner`, the stop names the record's
        owner id and recording, and freerund refuses it with `recording_changed` once another
        recording runs: the record is then dropped, and the stop is sent again by `owner`, for
        a later recording of the same conversation. The stop holds `_lifetime`, and any answer
        to it drops the owner record, since no recording runs after it. A stop never starts
        freerund.
        """
        try:
            with self._client_in_use() as client:
                connection = client.connect(may_start=False)
                with self._lifetime:
                    stopped = self._stop_by(client, connection, owner)
        except FAILURES as error:
            return daemon_failure(error, "stop", hotkey=self.stop_hotkey)
        return json.dumps(stopped)

    def _stop_by(
        self, client: DaemonClient, connection: Channel, owner: str | None
    ) -> dict[str, object]:
        """`stop_recording`'s request and answer; the caller holds `_lifetime`."""
        held = self._ownership.held()
        record = self._ownership.record_for(owner) if owner else None
        fields = owner_stop(record) if record is not None else {}
        if record is None and owner:
            fields = {"owner": owner}
        try:
            stopped = self._send(client, connection, "stop", fields, CONTROL_TIMEOUT_S)
        except DaemonRequestError as error:
            self._observe_refusal(held, error, fields)
            if error.code != "recording_changed" or record is None or not owner:
                raise
            stopped = self._send(client, connection, "stop", {"owner": owner}, CONTROL_TIMEOUT_S)
        self._observe(held, None)
        return stopped

    def status(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> str:
        """Whether a recording runs, and its target, state, encoder and audio sources.

        `owner` says whether this conversation or another one started the recording.
        `cursor_taken` counts the foreground actions on the recording that took the user's
        cursor. `cursor_taken_in_session` counts those of this session in the current
        recording, kept in this process: it resets with a new recording or a Hermes restart.
        Both count successful actions classified as foreground, not observed pointer movement.
        The indicator, hotkeys, `user_idle_ms` and excluded apps come from freerund as they are.
        """
        conversation_id, session_id = conversation_id or "", session_id or ""
        refused = self._consent.read_refusal(conversation_id, session_id)
        if refused is not None:
            return refused
        conversation = self._consent.conversation_of(conversation_id, session_id)
        return self.recording_status(session_id, conversation)

    def recording_status(self, session_id: str, conversation: str) -> str:
        """`status` for `conversation` once consent is settled: the tool result as JSON.

        Without a running freerund nothing records, and none is started to say so. A recording
        whose capture has ended is reported as not recording, with a note that it is still kept
        for reads. A note also says when the last recording stopped because the process that
        started it disconnected.
        """
        try:
            status = report(self.request("status", {}, CONTROL_TIMEOUT_S))
        except DaemonNotRunning:
            return json.dumps({"recording": False})
        except FAILURES as error:
            return daemon_failure(error, "status")
        owner = status.pop("owner", None)
        if isinstance(owner, str):
            is_own = self._is_own(owner, conversation, status.get("recording_id"))
            status["owner"] = "this conversation" if is_own else "another conversation"
        if status.get("recording") is True:
            with self._lock:
                recording_id, count = self._cursor_taken.get(session_id, ("", 0))
            same = recording_id == status.get("recording_id")
            status["cursor_taken_in_session"] = count if same else 0
        if status.get("state") == "ended":
            status["recording"] = False
            status["note"] = ENDED_NOTE
        elif isinstance(status.get("owner_left"), dict):
            status["note"] = OWNER_LEFT_NOTE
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
        refused = self._consent.read_refusal(conversation_id or "", session_id or "")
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
        refused = self._consent.read_refusal(conversation_id or "", session_id)
        if refused is not None:
            return refused
        try:
            request = parse_watch(args, self._settings, self._routes.route_for(session_id))
        except ValueError as error:
            return error_result(str(error))
        timeout_s = float(request.fields["seconds"]) + WATCH_EXTRA_S
        reader = self._consent.conversation_of(conversation_id or "", session_id)
        return self.read_result("watch", request, session_id, timeout_s, reader=reader)

    def read(
        self,
        args: dict[str, object],
        *,
        conversation_id: str = "",
        session_id: str = "",
        **_: object,
    ) -> dict[str, object] | str:
        """Frames and audio of a range of the live recording, or of the video file in `source`."""
        session_id, conversation_id = session_id or "", conversation_id or ""
        if not is_live(args):
            return self._files.read(args, session_id=session_id)
        refused = self._consent.read_refusal(conversation_id, session_id)
        if refused is not None:
            return refused
        try:
            request = parse_live_read(args, self._settings, self._routes.route_for(session_id))
        except ValueError as error:
            return error_result(str(error))
        try:
            request = pinned(request, self.request("status", {}, CONTROL_TIMEOUT_S))
        except FAILURES as error:
            return daemon_failure(error, "read")
        reader = self._consent.conversation_of(conversation_id, session_id)
        return self.read_result("read", request, session_id, READ_TIMEOUT_S, reader=reader)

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
            with self._client_in_use():
                described = report(self.request("metadata", {}, CONTROL_TIMEOUT_S))
                recording_id = described.get("recording_id")
                held = recording_id if isinstance(recording_id, str) else ""
                events, notes = self._events(0, None, held)
        except FAILURES as error:
            return daemon_failure(error, "metadata")
        marks, mark_count = described.get("marks"), described.get("mark_count")
        if isinstance(marks, list) and isinstance(mark_count, int) and mark_count > len(marks):
            described["note"] = MARKS_NOTE.format(listed=len(marks), count=mark_count)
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

    def on_session_finalize(self, *, session_id: str = "", **_: object) -> str | None:
        """Stop the recording the closed session's conversation started, and release freerund.

        Returns the line Hermes shows the user when a recording stopped, or when freerund did not
        answer the stop. Hermes calls the hooks in the order they were registered, and this one
        comes before `Consent`'s, so it still finds the session's conversation; it ends the
        conversation in `Consent` itself.
        """
        return self._end_session(session_id)

    def on_session_reset(self, *, old_session_id: str = "", **_: object) -> None:
        """Stop the recording the conversation of the replaced session started, and release.

        A reset that names no replaced session leaves everything as it was.
        """
        self._end_session(old_session_id)

    def _end_session(self, session_id: str) -> str | None:
        """Stop the recording of `session_id`'s conversation and release freerund when unused.

        Returns the line for the user: a recording stopped, or freerund did not answer. The
        conversation's grant is dropped first, while no start runs, so a start that waited for
        this one starts nothing. When the owner record answers to the session or its
        conversation, it is dropped and its recording stopped by its exact owner id and
        recording id, on the connection that started it, so a later recording of the same owner
        keeps running. When freerund gives no answer, that connection is closed, which stops the
        recording while freerund responds. Never starts freerund, and never waits for a
        reconnect: a recording whose connection has ended has stopped.
        """
        if not session_id:
            return None
        with self._lifetime:
            conversation = self._consent.end(session_id)
            record = self._ownership.take((session_id, conversation))
            with self._lock:
                client = self._client
            message = None
            if record is not None and record.connection is not None and client is not None:
                message = self._stop_ended(client, record)
        self._release_unless_needed()
        return message

    def _stop_ended(self, client: DaemonClient, record: Record) -> str | None:
        """Stop `record`'s recording on the connection that started it: the line for the user.

        A refusal means the recording is gone, so nothing is shown. A stop that was never sent
        closes the connection here, since that is what stops the recording now. The caller
        holds `_lifetime`.
        """
        connection = cast(Channel, record.connection)
        try:
            self._send(client, connection, "stop", owner_stop(record), CONTROL_TIMEOUT_S)
        except DaemonRequestError:
            return None
        except FAILURES as error:
            if isinstance(error, NotSent):
                client.close(connection)
            logger.warning(
                "freerund did not answer the stop of a conversation that ended, so freerun closed "
                "the connection: %s",
                error,
            )
            return SESSION_END_UNANSWERED.format(stop=stop_advice(self.stop_hotkey))
        return SESSION_END_MESSAGE

    def _release_unless_needed(self) -> None:
        """Release freerund unless a request runs or this process holds a recording.

        freerund stops a recording when the connection that started it ends, so the client is
        kept while the owner record holds one; every recording this process starts has a record
        until it stops. While a request runs, the release waits for the last one to end. A
        start counts as a request from before it connects, so a release never stops a recording
        a start is making.
        """
        with self._lock:
            client = self._client
            self._release_due = bool(self._users)
            if client is None or self._users or self._ownership.is_held():
                return
            self._client = None
        client.release()

    def _is_own(self, owner: str, conversation: str, recording_id: object) -> bool:
        """Whether `owner`, as freerund reports it for `recording_id`, is `conversation`.

        The owner record's own owner id counts only for the record's recording.
        """
        if owner == conversation:
            return True
        record = self._ownership.record_for(conversation)
        return record is not None and (record.owner_id, record.recording_id) == (
            owner,
            recording_id,
        )

    def _observe(self, held: Record | None, recording_id: object) -> None:
        """Drop `held` when an answer names no recording, or another one, than its own.

        `held` is the owner record when the request was sent. Once dropped, freerund is released
        when no request runs.
        """
        if self._ownership.observed(held, recording_id):
            with self._lock:
                self._release_due = True

    def _observe_refusal(
        self, held: Record | None, error: DaemonRequestError, fields: Mapping[str, object]
    ) -> None:
        """Drop `held` when `error` shows its recording is gone.

        `not_recording` means freerund holds no recording; `recording_changed` that the
        recording the request named is gone.
        """
        if error.code == "not_recording":
            self._observe(held, None)
        elif error.code == "recording_changed" and held is not None:
            named = fields.get("recording_id")
            if named is not None and named == held.recording_id:
                self._observe(held, None)

    @property
    def stop_hotkey(self) -> str:
        """The stop hotkey the settings give, or empty when it is off."""
        return self._settings.hotkey_stop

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

    @contextlib.contextmanager
    def in_use(self) -> Iterator[None]:
        """Keep this process's client of freerund attached while the caller runs.

        Attaches to a running freerund when none is attached, and never starts or downloads
        one: raises `DaemonNotRunning` when none runs. A release meanwhile waits until the caller
        is done, so its requests all go to the client it began with.
        """
        with self._client_in_use():
            yield

    @contextlib.contextmanager
    def _client_in_use(self, *, may_start: bool = False) -> Iterator[DaemonClient]:
        """The client of freerund, attached on first use and kept while the caller uses it.

        With `may_start` False a client is attached only to a running freerund.
        """
        with self._lock:
            client = self._client
            if client is not None:
                self._users += 1
        if client is None:
            client = self._attached(may_start=may_start)
        try:
            yield client
        finally:
            with self._lock:
                self._users -= 1
                is_due = self._release_due and not self._users
            if is_due:
                self._release_unless_needed()

    def _attached(self, *, may_start: bool) -> DaemonClient:
        """The client, attached now when none is, counted as in use by the caller.

        One attach runs at a time, without `_lock`, so a first-use download holds up nothing
        that only asks whether this process is attached.
        """
        with self._attaching:
            with self._lock:
                if self._client is not None:
                    self._users += 1
                    return self._client
            attach = self._attach or DaemonClient.attach
            client = attach(self._settings, may_start=may_start)
            with self._lock:
                self._client = client
                self._users += 1
            return client

    def request(
        self, op: str, fields: dict[str, object], timeout_s: float, *, may_start: bool = False
    ) -> object:
        """The answer freerund gives to `op`.

        With `may_start` False, the default, a client is attached or a lost connection remade
        only to a running freerund, and `DaemonNotRunning` is raised at once when there is none.
        Only a start passes True: every other op is about a recording, and a freerund that is
        not running holds none, so nothing else starts or downloads it. An answer that shows the
        owner record's recording is gone drops the record.
        """
        with self._client_in_use(may_start=may_start) as client:
            held = self._ownership.held()
            try:
                answer = client.request(op, fields, timeout_s=timeout_s, may_start=may_start)
            except DaemonRequestError as error:
                self._observe_refusal(held, error, fields)
                raise
            if isinstance(answer, dict) and op in RECORDING_OPS and named_recording(op, answer):
                self._observe(held, answer.get("recording_id"))
            return answer

    def read_result(
        self,
        op: str,
        request: LiveRequest,
        session_id: str,
        timeout_s: float,
        *,
        reader: str = "",
    ) -> dict[str, object] | str:
        """The tool result of a `read` or `watch`: its frames, clip and timeline, or the error.

        When `reader`, the conversation reading, did not start the recording, the result says
        so and discourages using the screen from two conversations at once.
        """
        try:
            # The client stays in use for the timeline too, so a release that waits for this
            # read runs once the whole result is in.
            with self._client_in_use():
                read = self._run(op, request.fields, session_id, timeout_s)
                events, timeline_notes = self._events(read.start_us, read.end_us, read.recording_id)
        except FAILURES as error:
            return daemon_failure(error, op)
        if not request.has_frames:
            read = dataclasses.replace(read, frames=())
        is_shared = read.owner is not None and not self._is_own(
            read.owner, reader, read.recording_id
        )
        shared = [SHARED_NOTE] if is_shared else []
        return live_envelope(
            read,
            events,
            title=f"freerun {op} of the live recording",
            notes=(*shared, *request.notes, *timeline_notes),
            limits=self._limits,
        )

    def _run(
        self, op: str, fields: dict[str, object], session_id: str, timeout_s: float
    ) -> LiveRead:
        """A `read` or `watch`, cancellable through `on_agent_loop_stopped` while it runs.

        A read, which changes nothing, is sent once more when the connection ends. It names the
        recording it began with, so the second try never returns another recording's media.
        """
        attempts = 2 if op == "read" else 1
        with self._client_in_use() as client:
            for attempt in range(1, attempts + 1):
                held = self._ownership.held()
                pending = client.submit(op, fields, timeout_s=timeout_s, may_start=False)
                with self._lock:
                    self._pending.setdefault(session_id, set()).add(pending)
                try:
                    read = to_live_read(pending.wait(), op)
                except DaemonRequestError as error:
                    self._observe_refusal(held, error, fields)
                    raise
                except DaemonGone:
                    if attempt == attempts:
                        raise
                else:
                    self._observe(held, read.recording_id)
                    return read
                finally:
                    with self._lock:
                        self._pending.get(session_id, set()).discard(pending)
                        if not self._pending.get(session_id, True):
                            del self._pending[session_id]
        raise DaemonGone("freerund closed the connection")

    def _events(
        self, start_us: int, end_us: int | None, recording_id: str
    ) -> tuple[tuple[TimelineEvent, ...], list[str]]:
        """The events from `start_us` to `end_us`, and a note when not all came.

        They are the events of recording `recording_id` when it is given: freerund answers
        `recording_changed` when another recording runs by then, so the events of one recording
        never come with the frames of another.
        """
        fields: dict[str, object] = {"start_us": start_us}
        if end_us is not None:
            # The range of `events` ends before `end_us`; one more includes an event at the end.
            fields["end_us"] = end_us + 1
        if recording_id:
            fields["recording_id"] = recording_id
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


def named_recording(op: str, answer: Mapping[str, object]) -> bool:
    """Whether `answer` to `op` says which recording freerund holds, if any.

    `status` always does: it has a `recording_id` exactly while freerund holds one. Every other
    op says so only with the `recording_id` of the recording it used.
    """
    if op == "status":
        return isinstance(answer.get("recording"), bool)
    return isinstance(answer.get("recording_id"), str)


def owner_stop(record: Record) -> dict[str, object]:
    """The `stop` of `record`'s recording: by its owner id, and its recording id when known.

    freerund refuses it with `recording_changed` when another recording runs, even one of the
    same owner, so an old record never stops a later recording.
    """
    fields: dict[str, object] = {"owner": record.owner_id}
    if record.recording_id is not None:
        fields["recording_id"] = record.recording_id
    return fields


def pinned(request: LiveRequest, status: object) -> LiveRequest:
    """`request` naming the recording `status` describes, with a start when it has none.

    freerund refuses a read that names a recording with `recording_changed` once another
    recording runs, so a read never returns media of a recording it did not begin with. A
    request without a start, neither `start_s` nor `since`, starts `DEFAULT_SPAN_US` before
    now, or where the replay buffer starts. `status` is used, not `metadata`, since its size
    does not grow with the recording's marks.
    """
    if not isinstance(status, dict):
        raise DaemonError("freerund answered `status` with a blob")
    recording_id = status.get("recording_id")
    if status.get("recording") is not True or not isinstance(recording_id, str):
        raise DaemonRequestError("not_recording", "no recording is running")
    fields = {**request.fields, "recording_id": recording_id}
    if request.needs_start:
        now_us = status.get("duration_us")
        span = status.get("span") if isinstance(status.get("span"), dict) else {}
        held_from_us = span.get("start_us", 0)
        if not isinstance(now_us, int) or not isinstance(held_from_us, int):
            raise DaemonError("freerund's `status` answer has no recording time")
        fields["start_us"] = max(held_from_us, now_us - DEFAULT_SPAN_US, 0)
    return dataclasses.replace(request, fields=fields, needs_start=False)
