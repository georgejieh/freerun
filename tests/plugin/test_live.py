"""Tests for the live tool handlers against a stand-in freerund client."""

import json
import threading
from pathlib import Path

import pytest
from freerun.plugin import window_target
from freerun.plugin.budget import Limits
from freerun.plugin.command import FreerunCommand
from freerun.plugin.consent import CONSENT_REQUIRED, NOT_MAIN_AGENT, Consent
from freerun.plugin.daemon import (
    DaemonClient,
    DaemonError,
    DaemonGone,
    DaemonNotRunning,
    DaemonRefused,
    DaemonRequestError,
    DaemonUnreachable,
)
from freerun.plugin.handlers import FileTools
from freerun.plugin.live import ENDED_NOTE, OWNER_LEFT_NOTE, START_NOTE, LiveTools
from freerun.plugin.live_errors import (
    ENDED_START_OTHER,
    ENDED_START_OWN,
    FULL_RESOLUTION,
    NOT_RECORDING_READ,
)
from freerun.plugin.results import JPEG_DATA_URL_PREFIX, LIVE_UNTRUSTED_NOTE
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from freerun.plugin.window_target import Window
from live_fakes import WAV, FakeClient, LocalTurn, approve, jpeg_b64, read_blob

CONVERSATION = "conversation-1"
SESSION = "session-1"
IDS = {"conversation_id": CONVERSATION, "session_id": SESSION}
METADATA = {
    "v": 1, "id": 1, "ok": True, "recording_id": "0123456789abcdef", "duration_us": 25_000_000,
    "span": {"start_us": 3_000_000, "end_us": 24_990_000}, "marks": [],
}  # fmt: skip
STATUS = {
    "v": 1, "id": 1, "ok": True, "recording": True, "state": "running",
    "recording_id": "0123456789abcdef", "duration_us": 25_000_000,
    "span": {"start_us": 3_000_000, "end_us": 24_990_000},
}  # fmt: skip
EVENTS = {
    "v": 1, "id": 1, "ok": True, "recording_id": "0123456789abcdef", "truncated": False,
    "events": [
        {"t_us": 1_100_000, "kind": "mark", "label": "go"},
        {"t_us": 1_200_000, "kind": "change", "end_us": 1_400_000, "peak_score": 0.62},
        {"t_us": 1_300_000, "kind": "audio_onset"},
    ],
}  # fmt: skip


class Fixture:
    """LiveTools on a stand-in client, with the consent and routes they use."""

    def __init__(self, client: FakeClient, settings: Settings, turn: LocalTurn) -> None:
        self.client = client
        self.consent = Consent(turn)
        self.routes = RouteTable()
        self.attached: list[Settings] = []

        def attach(given: Settings, **_: object) -> DaemonClient:
            self.attached.append(given)
            return client  # type: ignore[return-value]

        self.tools = LiveTools(settings, self.routes, Limits(), self.consent, attach=attach)

    def grant(self) -> None:
        approve(self.consent, CONVERSATION, SESSION)

    def codex(self) -> None:
        self.routes.on_pre_api_request(session_id=SESSION, provider="openai-codex")


def fixture_with(answers: dict[str, object], **settings: object) -> Fixture:
    answers = {"status": STATUS, "metadata": METADATA, "events": EVENTS, **answers}
    return Fixture(FakeClient(answers), Settings(**settings), LocalTurn())


@pytest.fixture
def live() -> Fixture:
    granted = fixture_with({"read": read_blob(), "watch": read_blob()})
    granted.grant()
    granted.codex()
    return granted


def error_of(result: object) -> dict[str, object]:
    assert isinstance(result, str), result
    return json.loads(result)


def header_of(envelope: object) -> str:
    assert isinstance(envelope, dict), envelope
    return envelope["content"][0]["text"]


CONTROL_TOOLS = ("start", "stop", "mark", "watch")
READING_TOOLS = ("read", "metadata", "status")


@pytest.mark.parametrize("tool", CONTROL_TOOLS + READING_TOOLS)
def test_every_live_tool_is_refused_without_approval(tool: str) -> None:
    refused = fixture_with({})
    result = error_of(getattr(refused.tools, tool)({}, **IDS))
    assert result == {"error": CONSENT_REQUIRED, "code": "consent_required"}
    assert refused.attached == []


@pytest.mark.parametrize("tool", CONTROL_TOOLS + READING_TOOLS)
def test_the_approval_of_another_conversation_does_not_count(tool: str) -> None:
    other = fixture_with({"read": read_blob(), "watch": read_blob()})
    other.grant()
    result = getattr(other.tools, tool)({}, conversation_id="conversation-2", session_id="s2")
    assert error_of(result)["code"] == "consent_required"
    assert other.client.requests == []


@pytest.mark.parametrize("tool", CONTROL_TOOLS + READING_TOOLS)
def test_an_approved_conversation_reaches_freerund(live: Fixture, tool: str) -> None:
    getattr(live.tools, tool)({}, **IDS)
    assert live.client.requests


def test_a_grant_made_by_session_id_alone_moves_to_the_conversation(live: Fixture) -> None:
    granted = fixture_with({})
    approve(granted.consent, "", SESSION)
    granted.tools.stop({}, **IDS)
    assert granted.client.ops() == ["stop"]


def test_a_subagent_may_read_but_not_start() -> None:
    turn = LocalTurn()
    child = Fixture(FakeClient({"status": {"recording": False}}), Settings(), turn)
    child.grant()
    turn.delegated = True
    assert error_of(child.tools.start({}, **IDS))["error"] == NOT_MAIN_AGENT
    assert error_of(child.tools.status({}, **IDS)) == {"recording": False}


@pytest.mark.parametrize("tool", ["watch", "mark", "stop", "read"])
def test_a_subagent_of_an_approved_conversation_may_do_all_but_start(tool: str) -> None:
    turn = LocalTurn()
    child = fixture_with({"read": read_blob(), "watch": read_blob()})
    child.consent = Consent(turn)
    child.tools._consent = child.consent
    child.grant()
    turn.delegated = True
    result = getattr(child.tools, tool)({"seconds": 1, "label": "x"}, **IDS)
    assert "consent_required" not in str(result)
    assert NOT_MAIN_AGENT not in str(result)
    assert child.client.requests


@pytest.mark.parametrize("tool", ["status", "metadata", "read", "watch", "mark"])
def test_reading_tools_never_start_freerund(live: Fixture, tool: str) -> None:
    getattr(live.tools, tool)({"seconds": 1}, **IDS)
    assert live.client.may_start
    assert not any(live.client.may_start)


def test_status_without_freerund_says_nothing_records() -> None:
    def no_daemon(_: Settings, *, may_start: bool = True) -> DaemonClient:
        assert may_start is False
        raise DaemonNotRunning("freerund is not running")

    fixture = fixture_with({})
    fixture.grant()
    fixture.tools._attach = no_daemon
    assert json.loads(fixture.tools.status({}, **IDS)) == {"recording": False}


@pytest.mark.parametrize("tool", ["status", "stop", "metadata", "read", "mark", "watch"])
def test_a_freerund_that_cannot_be_used_is_never_called_not_recording(tool: str) -> None:
    def old_daemon(_: Settings, *, may_start: bool = True) -> DaemonClient:
        assert may_start is False
        raise DaemonUnreachable("it speaks protocol 2, and this plugin speaks 3")

    fixture = fixture_with({})
    fixture.grant()
    fixture.tools._attach = old_daemon
    result = error_of(getattr(fixture.tools, tool)({"seconds": 1}, **IDS))
    assert result["code"] == "daemon_unreachable"
    assert "protocol 2" in result["error"]
    assert "may be recording" in result["error"]
    assert "stop hotkey" in result["error"]
    assert "Tell the user" in result["error"]
    assert "close the Hermes process" in result["error"]
    assert "ending freerund.exe in Task Manager stops the recording" in result["error"]
    command = FreerunCommand(fixture.tools, fixture.consent)
    for words in ("stop", "status"):
        shown = command(words, session_id=SESSION, platform="cli")
        assert shown == (
            "freerun cannot use freerund: it speaks protocol 2, and this plugin speaks 3. It may "
            "be recording your screen, and freerun cannot tell. Press freerun's stop hotkey "
            "(hotkey_stop, ctrl+alt+shift+x by default) to stop any recording it holds. Closing "
            "the Hermes process that started the recording also stops it. If neither does, end "
            "freerund.exe in Task Manager, which stops the recording."
        )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (
            DaemonUnreachable("its daemon.json could not be read: access denied"),
            "daemon_unreachable",
        ),
        (DaemonRefused("the endpoint does not hold the key in daemon.json"), "daemon_refused"),
    ],
)
def test_a_freerund_that_may_be_recording_gives_stop_guidance(
    error: DaemonError, code: str
) -> None:
    def unusable(_: Settings, *, may_start: bool = True) -> DaemonClient:
        raise error

    fixture = fixture_with({})
    fixture.grant()
    fixture.tools._attach = unusable
    result = error_of(fixture.tools.stop({}, **IDS))
    assert result["code"] == code
    assert "may be recording" in result["error"]
    assert "stop hotkey" in result["error"]
    shown = FreerunCommand(fixture.tools, fixture.consent)(
        "stop", session_id=SESSION, platform="cli"
    )
    assert shown.startswith("freerun cannot use freerund: ")
    assert "Press freerun's stop hotkey" in shown


ENDED_STATUS = {
    "v": 1, "id": 1, "ok": True, "recording": True, "recording_id": "ab", "state": "ended",
    "reason": "target_closed", "duration_us": 4_000_000, "target": "window 0x10",
}  # fmt: skip


def test_status_of_an_ended_recording_says_nothing_records() -> None:
    fixture = fixture_with({"status": ENDED_STATUS})
    fixture.grant()
    status = json.loads(fixture.tools.status({}, **IDS))
    assert status["recording"] is False
    assert status["state"] == "ended"
    assert status["note"] == ENDED_NOTE
    shown = FreerunCommand(fixture.tools, fixture.consent)("status", session_id=SESSION,
                                                           platform="cli")  # fmt: skip
    assert "is recording" not in shown
    assert "ended after 4.0 s (target_closed)" in shown
    assert "/freerun stop" in shown


def test_status_says_when_the_process_that_started_the_recording_disconnected() -> None:
    left = {"v": 1, "id": 1, "ok": True, "recording": False, "owner_left": {"recording_id": "ab"}}
    fixture = fixture_with({"status": left})
    fixture.grant()
    status = json.loads(fixture.tools.status({}, **IDS))
    assert status["recording"] is False
    assert status["note"] == OWNER_LEFT_NOTE
    shown = FreerunCommand(fixture.tools, fixture.consent)("status", session_id=SESSION,
                                                           platform="cli")  # fmt: skip
    assert shown == f"freerun is not recording.\n{OWNER_LEFT_NOTE}"


@pytest.mark.parametrize(
    ("code", "message"), [("busy", ENDED_START_OWN), ("not_owner", ENDED_START_OTHER)]
)
def test_a_start_refused_for_an_ended_recording_says_it_ended(code: str, message: str) -> None:
    fixture = fixture_with(
        {"status": ENDED_STATUS, "start": DaemonRequestError(code, "recording ab has ended")}
    )
    fixture.grant()
    assert error_of(fixture.tools.start({}, **IDS)) == {"error": message, "code": code}


def test_a_mark_on_an_ended_recording_says_it_ended() -> None:
    refused = DaemonRequestError("recording_ended", "recording ab ended at 4000000 us")
    fixture = fixture_with({"mark": refused})
    fixture.grant()
    result = error_of(fixture.tools.mark({"label": "late"}, **IDS))
    assert result["code"] == "recording_ended"
    assert "ended at 4.00 s" in result["error"]
    assert "freerun_stop" in result["error"]


def test_a_watch_cut_short_by_the_end_of_the_recording_says_so() -> None:
    fixture = fixture_with({"watch": read_blob(ended_by="recording_ended")})
    fixture.grant()
    fixture.codex()
    header = header_of(fixture.tools.watch({"seconds": 5}, **IDS))
    assert "The watch ended early: the recording ended." in header
    assert "full time" not in header


def test_start_may_start_freerund_before_it_sends_the_start(live: Fixture) -> None:
    live.tools.start({}, **IDS)
    assert live.client.may_start == [True, False]


def test_start_records_the_screen_with_the_screen_audio_by_default(live: Fixture) -> None:
    live.client.answers["start"] = {
        "v": 1, "id": 1, "ok": True, "recording_id": "ab", "target": "monitor 0 (1920x1080)",
        "size": {"width": 768, "height": 432}, "fps": 30, "audio_sources": ["system", "mic"],
        "started_unix_ms": 1_700_000_000_000,
    }  # fmt: skip
    result = json.loads(live.tools.start({}, **IDS))
    assert live.client.args_of("start") == {
        "target": "screen",
        "audio_sources": ["system", "mic"],
        "fps": 30,
        "hotkey_mark": "ctrl+alt+m",
        "hotkey_stop": "ctrl+alt+shift+x",
        "stop_on_double_esc": False,
        "excluded_apps": [],
        "owner": CONVERSATION,
    }
    assert result["target"] == "monitor 0 (1920x1080)"
    assert result["note"] == START_NOTE
    assert "v" not in result
    assert "ok" not in result


def test_an_explicit_null_target_is_refused_not_taken_for_the_screen(live: Fixture) -> None:
    result = json.loads(live.tools.start({"target": None}, **IDS))
    assert "error" in result
    assert "start" not in live.client.ops()


@pytest.mark.parametrize("name", ["target", "audio_sources", "something_else"])
def test_an_explicit_null_start_argument_is_refused_not_taken_for_its_default(
    live: Fixture, name: str
) -> None:
    result = json.loads(live.tools.start({name: None}, **IDS))
    assert name in result["error"]
    assert "start" not in live.client.ops()


def test_an_empty_audio_sources_list_starts_a_silent_recording(live: Fixture) -> None:
    live.tools.start({"audio_sources": []}, **IDS)
    assert live.client.args_of("start")["audio_sources"] == []


def test_start_finds_a_window_by_title_and_records_its_app(
    live: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows = [Window(11, "Notes - Editor"), Window(22, "Godot Engine - Commons")]
    monkeypatch.setattr(window_target, "visible_windows", lambda: windows)
    live.tools.start({"target": "window:godot"}, **IDS)
    assert live.client.args_of("start")["target"] == "window:22"
    assert live.client.args_of("start")["audio_sources"] == ["app"]


def test_start_takes_the_audio_sources_asked_for_and_the_capture_rate_setting() -> None:
    granted = fixture_with({}, capture_fps=90, window_audio_sources=("system",))
    granted.grant()
    granted.tools.start({"target": "window:0x10", "audio_sources": []}, **IDS)
    args = granted.client.args_of("start")
    assert {key: args[key] for key in ("target", "audio_sources", "fps")} == {
        "target": "window:0x10",
        "audio_sources": [],
        "fps": 60,
    }


def test_start_passes_the_hotkeys_double_esc_and_excluded_apps_settings() -> None:
    granted = fixture_with(
        {},
        hotkey_mark="alt+shift+f9",
        hotkey_stop="",
        stop_on_double_esc=True,
        excluded_apps=("keepassxc.exe",),
    )
    granted.grant()
    granted.tools.start({}, **IDS)
    args = granted.client.args_of("start")
    assert args["hotkey_mark"] == "alt+shift+f9"
    assert args["hotkey_stop"] == ""
    assert args["stop_on_double_esc"] is True
    assert args["excluded_apps"] == ["keepassxc.exe"]


def test_excluded_apps_too_long_for_one_start_are_refused_before_freerund() -> None:
    wide = [f"{index:02}{chr(0x1D11E) * 249}.exe" for index in range(64)]
    refused = Fixture(FakeClient({}), Settings.from_mapping({"excluded_apps": wide}), LocalTurn())
    refused.grant()
    result = error_of(refused.tools.start({}, **IDS))
    assert result["code"] == "invalid_setting"
    assert refused.attached == []


def test_an_invalid_privacy_setting_keeps_every_start_from_reaching_freerund() -> None:
    refused = Fixture(
        FakeClient({}),
        Settings.from_mapping({"excluded_apps": ["1Password.exe", "a/b.exe"]}),
        LocalTurn(),
    )
    refused.grant()
    result = error_of(refused.tools.start({}, **IDS))
    assert result["code"] == "invalid_setting"
    assert "excluded_apps" in result["error"]
    assert "plugin settings" in result["error"]
    assert refused.attached == []


@pytest.mark.parametrize("target", [False, "", "  ", 0, [], None])
def test_start_refuses_a_target_that_is_not_one_before_freerund(
    live: Fixture, target: object
) -> None:
    args = {} if target is None else {"target": target}
    if target is None:
        live.tools.start(args, **IDS)
        assert live.client.args_of("start")["target"] == "screen"
        return
    assert "target must be" in error_of(live.tools.start(args, **IDS))["error"]
    assert live.client.requests == []


def test_start_refuses_unknown_audio_sources_before_freerund(live: Fixture) -> None:
    result = error_of(live.tools.start({"audio_sources": ["speakers"]}, **IDS))
    assert "audio_sources must be a list of app, system, mic" in result["error"]
    assert live.client.requests == []


def test_a_second_start_says_how_to_see_or_stop_the_running_one(live: Fixture) -> None:
    live.client.answers["start"] = DaemonRequestError("busy", "recording ab is running")
    result = error_of(live.tools.start({}, **IDS))
    assert result["code"] == "busy"
    assert "freerun_status" in result["error"]
    assert "freerun_stop" in result["error"]


def test_stop_and_status_report_times_in_seconds(live: Fixture) -> None:
    live.client.answers["stop"] = {"v": 1, "id": 2, "ok": True, "recording_id": "ab",
                                   "duration_us": 12_345_678}  # fmt: skip
    live.client.answers["status"] = {
        "v": 1, "id": 3, "ok": True, "clients": 2, "pending": 1, "reads": 0, "recording": True,
        "state": "paused", "reason": "minimised", "duration_us": 2_500_000,
    }  # fmt: skip
    assert json.loads(live.tools.stop({}, **IDS)) == {"recording_id": "ab", "duration_s": 12.346}
    status = json.loads(live.tools.status({}, **IDS))
    assert status == {
        "reads": 0,
        "recording": True,
        "state": "paused",
        "reason": "minimised",
        "duration_s": 2.5,
        "cursor_taken_in_session": 0,
    }


def test_mark_sends_its_label_and_answers_its_time_in_seconds(live: Fixture) -> None:
    live.client.answers["mark"] = {"v": 1, "id": 1, "ok": True, "t_us": 4_200_000,
                                   "label": "jump"}  # fmt: skip
    assert json.loads(live.tools.mark({"label": "jump"}, **IDS)) == {"t_s": 4.2, "label": "jump"}
    assert live.client.args_of("mark") == {"label": "jump"}
    assert "label must be text" in error_of(live.tools.mark({"label": "x" * 201}, **IDS))["error"]


def test_a_read_range_in_seconds_reaches_freerund_in_microseconds(live: Fixture) -> None:
    live.tools.read({"start_s": 1.25, "end_s": 3.5, "fps": 4}, **IDS)
    assert live.client.args_of("read") == {
        "start_us": 1_250_000,
        "end_us": 3_500_000,
        "fps": 4.0,
        "max_frames": 50,
        "skip_unchanged": True,
        "recording_id": "0123456789abcdef",
    }


def test_a_read_since_the_last_mark_sends_since(live: Fixture) -> None:
    live.tools.read({"since": "last_mark", "end_s": 9}, **IDS)
    args = live.client.args_of("read")
    assert (args["since"], args["end_us"]) == ("last_mark", 9_000_000)
    assert args["recording_id"] == "0123456789abcdef"
    assert "start_us" not in args


def test_a_read_sent_again_after_a_lost_connection_names_the_recording_it_began_with(
    live: Fixture,
) -> None:
    sent: list[dict[str, object]] = []

    def lost_then_another_recording(args: dict[str, object]) -> object:
        sent.append(args)
        if len(sent) == 1:
            return DaemonGone("freerund closed the connection")
        return DaemonRequestError("recording_changed", "another recording runs now")

    live.client.answers["read"] = lost_then_another_recording
    result = error_of(live.tools.read({"start_s": 1, "end_s": 2}, **IDS))
    assert result["code"] == "recording_changed"
    assert [args["recording_id"] for args in sent] == ["0123456789abcdef"] * 2


def test_a_read_without_a_range_takes_the_last_10_s(live: Fixture) -> None:
    live.tools.read({"source": "live"}, **IDS)
    assert live.client.ops()[:2] == ["status", "read"]
    assert live.client.args_of("read")["start_us"] == 15_000_000
    assert "end_us" not in live.client.args_of("read")


def test_a_read_without_a_range_reads_the_recording_its_start_came_from(live: Fixture) -> None:
    live.tools.read({}, **IDS)
    assert live.client.args_of("read")["recording_id"] == "0123456789abcdef"


@pytest.mark.parametrize("args", [{}, {"start_s": 1, "end_s": 2}, {"since": "last_mark"}])
def test_a_read_never_needs_the_recordings_metadata(live: Fixture, args: dict[str, object]) -> None:
    live.client.answers["metadata"] = DaemonRequestError(
        "internal", "the answer does not fit in one control message"
    )
    assert isinstance(live.tools.read(args, **IDS), dict)
    assert "metadata" not in live.client.ops()
    assert live.client.args_of("read")["recording_id"] == "0123456789abcdef"


def test_a_read_while_nothing_records_says_so(live: Fixture) -> None:
    live.client.answers["status"] = {"v": 1, "id": 1, "ok": True, "recording": False}
    refused = error_of(live.tools.read({"start_s": 1, "end_s": 2}, **IDS))
    assert refused["code"] == "not_recording"
    assert "read" not in live.client.ops()


def test_metadata_says_when_it_lists_only_the_latest_marks(live: Fixture) -> None:
    live.client.answers["metadata"] = {
        **METADATA, "marks": [{"t_us": 2_000_000, "label": "late"}], "mark_count": 40,
    }  # fmt: skip
    described = json.loads(live.tools.metadata({}, **IDS))
    assert described["mark_count"] == 40
    assert "only the 1 latest in time of 40 marks" in described["note"]


def test_a_timeline_of_another_recording_is_left_out_with_a_note(live: Fixture) -> None:
    live.client.answers["events"] = DaemonRequestError(
        "recording_changed", "recording 0123456789abcdef has ended; recording ab runs now"
    )
    header = header_of(live.tools.read({"start_s": 1, "end_s": 2}, **IDS))
    assert "The timeline could not be read: recording_changed" in header
    assert "Marks:" not in header


def test_a_read_of_a_recording_that_ended_says_the_recording_changed(live: Fixture) -> None:
    live.client.answers["read"] = DaemonRequestError(
        "recording_changed", "recording 0123456789abcdef has ended; recording ab runs now"
    )
    refused = error_of(live.tools.read({}, **IDS))
    assert refused["code"] == "recording_changed"
    assert refused["error"].startswith("The recording changed while freerun read it:")


def test_a_read_without_a_range_starts_no_earlier_than_the_replay_buffer(live: Fixture) -> None:
    live.client.answers["status"] = {**STATUS, "duration_us": 6_000_000}
    live.tools.read({}, **IDS)
    assert live.client.args_of("read")["start_us"] == 3_000_000


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"start_s": -1}, "0 or more seconds"),
        ({"start_s": 4, "end_s": 2}, "must be after start_s"),
        ({"since": "last_click"}, "since must be one of"),
        ({"since": "last_mark", "start_s": 1}, "start_s or since, not both"),
        ({"fps": 0}, "fps must be above 0"),
        ({"max_frames": 0}, "max_frames must be a whole number"),
        ({"skip_unchanged": "yes"}, "skip_unchanged must be true or false"),
        ({"modalities": []}, "modalities must be a list"),
    ],
)
def test_bad_read_arguments_are_refused_before_freerund(
    live: Fixture, args: dict[str, object], message: str
) -> None:
    assert message in error_of(live.tools.read(args, **IDS))["error"]
    assert live.client.requests == []


def test_a_read_returns_the_header_frames_and_clip_untouched(live: Fixture) -> None:
    envelope = live.tools.read({"start_s": 1, "end_s": 2}, **IDS)
    content = envelope["content"]
    header = content[0]["text"]
    assert header.startswith("freerun read of the live recording: 1.00 to 2.00 s")
    assert "Frames at (s): 1.00, 1.50." in header
    assert "Marks: 'go' at 1.10 s." in header
    assert "Screen changes: 1.20 to 1.40 s (peak 0.62)." in header
    assert "Sounds start at: 1.30 s." in header
    assert header.endswith(LIVE_UNTRUSTED_NOTE)
    assert LIVE_UNTRUSTED_NOTE not in envelope["text_summary"]
    assert [part["text"] for part in content[1:5:2]] == ["t=1.00s", "t=1.50s"]
    urls = [part["image_url"]["url"] for part in content[2:6:2]]
    assert urls == [JPEG_DATA_URL_PREFIX + jpeg_b64(0), JPEG_DATA_URL_PREFIX + jpeg_b64(1)]
    assert content[-1] == {"type": "input_audio", "input_audio": {"data": WAV, "format": "wav"}}
    assert live.client.args_of("events") == {
        "start_us": 1_000_000,
        "end_us": 2_000_001,
        "recording_id": "0123456789abcdef",
    }


def test_a_route_without_audio_asks_for_no_clip_and_says_so() -> None:
    frames_only = fixture_with({"read": read_blob(has_audio=False)})
    frames_only.grant()
    frames_only.routes.on_pre_api_request(session_id=SESSION, provider="anthropic")
    header = header_of(frames_only.tools.read({"start_s": 1}, **IDS))
    assert frames_only.client.args_of("read")["audio_sources"] == []
    assert "audio left out: the current model takes no audio in tool results" in header


def test_an_audio_only_read_drops_the_frame_freerund_returns(live: Fixture) -> None:
    envelope = live.tools.read({"start_s": 1, "modalities": ["audio"]}, **IDS)
    assert live.client.args_of("read")["max_frames"] == 1
    assert [part["type"] for part in envelope["content"]] == ["text", "input_audio"]


def test_freerund_notes_and_skipped_spans_are_given_in_seconds(live: Fixture) -> None:
    live.client.answers["read"] = read_blob(
        notes=["the replay buffer starts at 1000000 us, after the start of the range"],
        skipped=[{"start_us": 1_250_000, "end_us": 1_400_000, "frames": 2}],
    )
    header = header_of(live.tools.read({"start_s": 0.5}, **IDS))
    assert "the replay buffer starts at 1.00 s, after the start of the range" in header
    assert "1.25 to 1.40 s (2)" in header


def test_a_cancelled_read_returns_what_it_holds(live: Fixture) -> None:
    live.client.answers["read"] = read_blob(cancelled=True)
    envelope = live.tools.read({"start_s": 1}, **IDS)
    assert "This read was cancelled; it holds what was read before the cancel." in header_of(
        envelope
    )
    assert len(envelope["content"]) == 6


@pytest.mark.parametrize(
    ("code", "args", "expected"),
    [
        ("not_recording", {}, NOT_RECORDING_READ),
        ("unsupported", {"crop": [0, 0, 0.5, 0.5]}, FULL_RESOLUTION),
        ("cancelled", {}, "The read was cancelled before it returned anything."),
    ],
)
def test_read_errors_tell_the_model_what_to_do(
    live: Fixture, code: str, args: dict[str, object], expected: str
) -> None:
    live.client.answers["read"] = DaemonRequestError(code, "freerund's words")
    assert error_of(live.tools.read({"start_s": 1, **args}, **IDS)) == {
        "error": expected,
        "code": code,
    }


def test_a_crop_and_size_are_passed_on_for_freerund_to_judge(live: Fixture) -> None:
    live.tools.read({"start_s": 1, "crop": [0, 0, 0.5, 0.5], "size": 768}, **IDS)
    args = live.client.args_of("read")
    assert (args["crop"], args["size"]) == ([0, 0, 0.5, 0.5], 768)


def test_an_out_of_range_error_gives_its_times_in_seconds(live: Fixture) -> None:
    message = "the range ends at 500000 us, before the replay buffer, which starts at 3000000 us"
    live.client.answers["read"] = DaemonRequestError("out_of_range", message)
    error = error_of(live.tools.read({"start_s": 0, "end_s": 0.5}, **IDS))["error"]
    assert error.startswith(
        "the range ends at 0.50 s, before the replay buffer, which starts at 3.00 s."
    )
    assert "freerun_metadata" in error


def test_a_timeline_that_cannot_be_read_leaves_the_read_whole(live: Fixture) -> None:
    live.client.answers["events"] = DaemonRequestError("internal", "lost")
    envelope = live.tools.read({"start_s": 1}, **IDS)
    assert "The timeline could not be read: internal: lost" in header_of(envelope)
    assert len(envelope["content"]) == 6


def test_watch_sends_seconds_and_until_event_and_says_how_it_ended(live: Fixture) -> None:
    live.client.answers["watch"] = read_blob(ended_by="change")
    envelope = live.tools.watch({"seconds": 2.5, "until_event": True}, **IDS)
    args = live.client.args_of("watch")
    assert (args["seconds"], args["until_event"], args["skip_unchanged"]) == (2.5, True, True)
    header = header_of(envelope)
    assert header.startswith("freerun watch of the live recording")
    assert "The watch ended 1 s after the screen changed." in header


@pytest.mark.parametrize("seconds", [0.4, 31, "5"])
def test_watch_refuses_a_length_outside_its_range(live: Fixture, seconds: object) -> None:
    assert "seconds must" in error_of(live.tools.watch({"seconds": seconds}, **IDS))["error"]


def test_stopping_the_turn_cancels_the_session_watch_with_its_partial_result() -> None:
    answers = {"watch": read_blob(cancelled=True, ended_by="cancelled")}
    stopped = Fixture(FakeClient(answers, held=frozenset({"watch"})), Settings(), LocalTurn())
    stopped.grant()
    results: list[object] = []
    watcher = threading.Thread(
        target=lambda: results.append(stopped.tools.watch({"seconds": 30}, **IDS))
    )
    watcher.start()
    assert stopped.client.submitted.wait(5), "the watch was never sent"
    stopped.tools.on_agent_loop_stopped(session_key="another-session")
    assert stopped.client.cancelled == []
    stopped.tools.on_agent_loop_stopped(session_key=SESSION, reason="user_stop")
    watcher.join(5)
    assert not watcher.is_alive()
    assert stopped.client.cancelled == [1]
    assert "The watch was cancelled." in header_of(results[0])


def test_live_metadata_reports_seconds_and_the_timeline(live: Fixture) -> None:
    report = json.loads(live.tools.metadata({}, **IDS))
    assert report["source"] == "live"
    assert report["duration_s"] == 25.0
    assert report["span"] == {"start_s": 3.0, "end_s": 24.99}
    assert "Marks: 'go' at 1.10 s." in report["timeline"]
    assert live.client.args_of("events") == {"start_us": 0, "recording_id": "0123456789abcdef"}


def test_a_video_file_path_goes_to_the_file_tools_without_consent(tmp_path: Path) -> None:
    files = fixture_with({})
    missing = str(tmp_path / "none.mp4")
    file_tools = FileTools(Settings(), RouteTable(), Limits())
    for tool in ("read", "metadata"):
        expected = getattr(file_tools, tool)({"source": missing})
        assert getattr(files.tools, tool)({"source": missing}, **IDS) == expected
    assert files.attached == []


@pytest.mark.media
def test_a_video_file_read_is_the_file_tools_read(media: dict[str, Path]) -> None:
    files = fixture_with({})
    args = {"source": str(media["count.mp4"]), "start_s": 2.0, "end_s": 3.0, "fps": 2}
    expected = FileTools(Settings(), RouteTable(), Limits()).read(args, session_id=SESSION)
    assert files.tools.read(args, **IDS) == expected
