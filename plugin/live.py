"""Tool handlers for the live recording: start, stop, status, mark, watch, and live reads.

The conversation that starts a recording owns it, and freerund keeps the owner, since several
Hermes processes share one daemon. Only the owner, or a subagent or fork of it, stops the
recording with `freerun_stop`; a person stops it from anywhere with `/freerun stop` or the stop
hotkey. Another approved conversation may read and watch it, with a note that two conversations
should not use the screen at once. When the owner's session ends, the recording stops, and
freerund stops it when the connection that started it ends, as it does when the Hermes process
exits.
"""

import contextlib
import dataclasses
import json
import logging
import threading
from collections.abc import Callable, Iterator, Mapping

from .budget import Limits
from .consent import CONSENT_REQUIRED, Consent, refusal_error, remember
from .daemon import (
    DaemonClient,
    DaemonError,
    DaemonGone,
    DaemonNotRunning,
    DaemonRequestError,
    PendingRequest,
)
from .handlers import FileTools, error_result
from .live_errors import ENDED_START_OTHER, ENDED_START_OWN, daemon_failure, tool_error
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
        # Held by every change of the owner record: a start, a stop, the end of a session and
        # the release of the client. A conversation that ends while its start runs has its
        # recording stopped, one that has ended starts nothing, a stop's answer never clears a
        # later start's record, and a release never stops a recording a start just made. It is
        # held only once freerund is connected, so no download holds it.
        self._lifetime = threading.RLock()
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
        session_id = session_id or ""
        owner = self._consent.conversation_of(conversation_id or "", session_id)
        return self.start_recording(args, owner=owner, session=session_id)

    def start_recording(self, args: Mapping[str, object], *, owner: str, session: str = "") -> str:
        """`start` for `owner`, from `session`, once consent is settled: the tool result as JSON.

        freerund refuses it with `not_owner` while another owner's recording runs. While a privacy
        setting holds an invalid value, nothing starts. freerund is attached and connected first,
        which may download it, so the end of another session never waits for a download, and
        the start's time limit runs from then. Then, while no session of this process can end,
        the owner's grant is checked again and the start sent, so a start never outlives its
        conversation.
        """
        if self._settings.capture_refusals:
            reasons = "; ".join(self._settings.capture_refusals)
            return tool_error(INVALID_SETTING.format(reasons=reasons), "invalid_setting")
        try:
            fields = self._start_fields(args, owner)
        except ValueError as error:
            return error_result(str(error))
        try:
            with self._client_in_use(may_start=True) as client:
                client.connect(may_start=True)
                with self._lifetime:
                    if not self._consent.holds_grant(owner):
                        # The conversation ended while freerund was attached for it.
                        with self._lock:
                            self._release_due = True
                        return refusal_error(CONSENT_REQUIRED)
                    started = self._send_start(client, fields, owner, session)
        except DaemonRequestError as error:
            return self._start_refusal(error)
        except FAILURES as error:
            return daemon_failure(error, "start")
        return json.dumps({**started, "note": START_NOTE})

    def _send_start(
        self, client: DaemonClient, fields: dict[str, object], owner: str, session: str
    ) -> dict[str, object]:
        """Send `start` with the owner record reserved: the answer, with the record committed.

        A refusal rolls the record back. When the answer is lost, `status` says whether the
        recording started for `owner`: then the record is committed and the status returned.
        When `status` cannot say either, the record is committed owing a stop, which is sent
        once the start's request ends, and the start's failure is raised. The caller holds
        `_lifetime`.
        """
        self._ownership.reserve(owner, (owner, session))
        try:
            started = report(
                client.request("start", fields, timeout_s=START_TIMEOUT_S, may_start=False)
            )
        except DaemonRequestError:
            self._ownership.roll_back()
            raise
        except FAILURES as error:
            logger.debug("freerun asks freerund whether its start of %s ran: %s", owner, error)
            try:
                status = client.request("status", {}, timeout_s=CONTROL_TIMEOUT_S, may_start=False)
            except DaemonNotRunning:
                status = {"recording": False}
            except FAILURES:
                self._ownership.commit(None, is_owed_stop=True)
                raise error from None
            if isinstance(status, dict) and status.get("owner") == owner:
                self._ownership.commit(text_or_none(status.get("recording_id")))
                return report(status)
            self._ownership.roll_back()
            raise
        self._ownership.commit(text_or_none(started.get("recording_id")))
        return started

    def _start_fields(self, args: Mapping[str, object], owner: str) -> dict[str, object]:
        """The `start` request for `args` and `owner`. Raises ValueError for bad arguments.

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
            **({"owner": owner} if owner else {}),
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

        With an `owner`, freerund stops only a recording that owner started, by the owner id the
        owner record holds for it; None stops any, as a person may. The stop holds `_lifetime`,
        and its answer clears the owner record only when it names the record's recording. A stop
        never starts freerund.
        """
        try:
            with self._client_in_use() as client, self._lifetime:
                owner_id = (self._ownership.owner_id_for(owner) or owner) if owner else None
                fields = {"owner": owner_id} if owner_id else {}
                answer = client.request(
                    "stop", fields, timeout_s=CONTROL_TIMEOUT_S, may_start=False
                )
                stopped = report(answer)
                self._ownership.stopped(stopped.get("recording_id"), owner_id)
        except FAILURES as error:
            return daemon_failure(error, "stop")
        return json.dumps(stopped)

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
            status["owner"] = (
                "this conversation" if self._is_own(owner, conversation) else "another conversation"
            )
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

        Returns the line Hermes shows the user when a recording stopped. Hermes calls the hooks
        in the order they were registered, and this one comes before `Consent`'s, so it still
        finds the session's conversation; it ends the conversation in `Consent` itself.
        """
        return SESSION_END_MESSAGE if self._end_session(session_id) else None

    def on_session_reset(self, *, old_session_id: str = "", **_: object) -> None:
        """Stop the recording the conversation of the replaced session started, and release.

        A reset that names no replaced session leaves everything as it was.
        """
        self._end_session(old_session_id)

    def _end_session(self, session_id: str) -> bool:
        """Stop the recording of `session_id`'s conversation and release freerund when unused.

        Returns whether a recording stopped. The conversation's grant is dropped first, while no
        start runs, so a start that waited for this one starts nothing. When the owner record
        answers to the session or its conversation, it owes a stop by its exact owner id, sent
        now and again after later requests until freerund confirms the recording gone. Never
        starts freerund: it stops nothing while this process has not attached.
        """
        if not session_id:
            return False
        with self._lifetime:
            conversation = self._consent.end(session_id)
            self._ownership.end((session_id, conversation))
            stopped = self._stop_owed()
            self._release_unless_needed()
        return stopped

    def _stop_owed(self) -> bool:
        """Send the stop the owner record owes, if it owes one; whether a recording stopped.

        The record is cleared when freerund answers the stop, refuses it because the owner runs
        nothing, or `status` shows the recording gone. Otherwise it keeps owing the stop. The
        caller holds `_lifetime`.
        """
        owner_id = self._ownership.owed_stop()
        with self._lock:
            client = self._client
        if owner_id is None or client is None:
            return False
        try:
            answer = client.request(
                "stop", {"owner": owner_id}, timeout_s=CONTROL_TIMEOUT_S, may_start=False
            )
        except (DaemonRequestError, DaemonNotRunning):
            self._ownership.runs_nothing(owner_id)
            return False
        except FAILURES as error:
            self._settled_status(client)
            if self._ownership.owed_stop() == owner_id:
                logger.warning(
                    "freerun could not stop the recording of a conversation that ended; it "
                    "tries again after the next request: %s",
                    error,
                )
            return False
        if isinstance(answer, dict):
            self._ownership.stopped(answer.get("recording_id"), owner_id)
        return True

    def _settled_status(self, client: DaemonClient) -> dict[str, object] | None:
        """The `status` freerund answers; the owner record is cleared when it shows it gone.

        None when freerund cannot say. Without a running freerund nothing records.
        """
        try:
            status = client.request("status", {}, timeout_s=CONTROL_TIMEOUT_S, may_start=False)
        except DaemonNotRunning:
            status = {"recording": False}
        except FAILURES as error:
            logger.debug("freerund's status is unknown: %s", error)
            return None
        if not isinstance(status, dict):
            return None
        self._ownership.confirm(status)
        return status

    def _release_unless_needed(self) -> None:
        """Release freerund unless a request runs or this process owns the recording.

        freerund stops a recording when the connection that started it ends, so the client is
        kept while the owner record holds a recording `status` has not shown gone, while an
        approved conversation of this process owns the running recording, and whenever
        `status` cannot say. While a request runs, the release waits for the last one to end.
        The check and the release hold `_lifetime`, so no start runs between them.
        """
        with self._lifetime:
            with self._lock:
                client = self._client
                self._release_due = bool(self._users)
                if client is None or self._users:
                    return
            status = self._settled_status(client)
            if status is None or self._ownership.is_held():
                return
            owner = status.get("owner")
            is_owned_here = isinstance(owner, str) and self._consent.holds_grant(owner)
            if status.get("recording") is True and is_owned_here:
                return
            with self._lock:
                if self._users:
                    self._release_due = True
                    return
                if self._client is not client:
                    return
                self._client = None
            client.release()

    def _is_own(self, owner: str, conversation: str) -> bool:
        """Whether `owner`, as freerund reports it, is `conversation`."""
        return owner == conversation or owner == self._ownership.owner_id_for(conversation)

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
                is_owed = self._ownership.owed_stop() is not None
                is_due = (self._release_due or is_owed) and not self._users
            if is_due:
                with self._lifetime:
                    self._stop_owed()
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
        not running holds none, so nothing else starts or downloads it.
        """
        with self._client_in_use(may_start=may_start) as client:
            return client.request(op, fields, timeout_s=timeout_s, may_start=may_start)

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
        is_shared = read.owner is not None and not self._is_own(read.owner, reader)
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
                pending = client.submit(op, fields, timeout_s=timeout_s, may_start=False)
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
