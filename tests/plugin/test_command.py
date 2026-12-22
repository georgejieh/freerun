"""Tests for the `/freerun` slash command."""

import pytest
from freerun.plugin.budget import Limits
from freerun.plugin.command import USAGE, FreerunCommand
from freerun.plugin.consent import (
    COMMAND_NOT_APPROVED,
    CONSENT_REQUIRED,
    NOT_HERE,
    START_FROM_CONVERSATION,
    Consent,
)
from freerun.plugin.daemon import DaemonRequestError
from freerun.plugin.live import LiveTools
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import FakeClient, LocalTurn, approve

CONVERSATION = "conversation-1"
SESSION = "session-1"
OK = {"v": 1, "id": 1, "ok": True}
STATUS = {
    **OK, "recording": True, "recording_id": "ab", "target": "monitor 0 (1920x1080)",
    "state": "running", "duration_us": 12_500_000, "user_idle_ms": 2_400,
    "indicator": {"shown": True, "state": "recording", "capture_affinity": "exclude",
                  "visible_in_capture": False},
    "hotkeys": {"mark": {"keys": "ctrl+alt+m", "registered": True, "error": None},
                "stop": {"keys": "ctrl+alt+shift+x", "registered": False, "error": "in use"}},
    "stop_on_double_esc": True,
    "exclusions": {"apps": ["keepassxc.exe"], "applies": True, "windows": 1, "frames": 340,
                   "rescan_ms": 250},
}  # fmt: skip


@pytest.fixture(autouse=True)
def not_cron(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)


class Fixture:
    """`/freerun` on live tools with a stand-in freerund client."""

    def __init__(self, answers: dict[str, object] | None = None) -> None:
        self.client = FakeClient(answers or {})
        self.consent = Consent(LocalTurn())
        self.tools = LiveTools(
            Settings(), RouteTable(), Limits(), self.consent, attach=lambda *_, **__: self.client
        )
        self.command = FreerunCommand(self.tools, self.consent)

    def approve(self) -> None:
        approve(self.consent, CONVERSATION, SESSION)

    def run(self, text: str, platform: str = "cli") -> str:
        """The command as the classic CLI calls it, typed or replayed by /loop alike."""
        return self.command(
            text, source=None, session_id=SESSION, session_key=SESSION, platform=platform
        )


def test_start_without_approval_says_to_start_from_the_conversation_and_grants_nothing() -> None:
    fixture = Fixture()
    assert fixture.run("start") == START_FROM_CONVERSATION
    assert "/loop" in START_FROM_CONVERSATION
    assert fixture.client.requests == []
    assert CONSENT_REQUIRED in fixture.tools.start({}, session_id=SESSION)
    assert fixture.consent.command_refusal(SESSION, "cli") == COMMAND_NOT_APPROVED


@pytest.mark.parametrize("platform", ["cli", "tui", "desktop", "local"])
def test_a_typed_start_and_a_replayed_one_are_treated_alike(platform: str) -> None:
    typed, replayed = Fixture(), Fixture()
    assert typed.run("start", platform) == replayed.run("start", platform)
    assert typed.client.requests == replayed.client.requests == []


def test_start_after_approval_records_the_target_with_the_settings() -> None:
    fixture = Fixture({"start": {**OK, "recording_id": "ab", "target": "monitor 1 (800x600)"}})
    fixture.approve()
    assert fixture.run("start monitor:1") == "freerun is recording monitor 1 (800x600)."
    args = fixture.client.args_of("start")
    assert args["target"] == "monitor:1"
    assert args["hotkey_stop"] == "ctrl+alt+shift+x"
    assert args["excluded_apps"] == []


def test_start_shows_freeruns_refusal() -> None:
    fixture = Fixture({"start": DaemonRequestError("bad_request", "window 0x10 belongs to a.exe")})
    fixture.approve()
    reply = fixture.run("start window:0x10")
    assert reply.startswith("freerun: ")
    assert "belongs to a.exe" in reply


@pytest.mark.parametrize("text", ["mark", "mark here", "status", ""])
def test_other_subcommands_need_the_conversations_approval(text: str) -> None:
    fixture = Fixture()
    assert fixture.run(text) == COMMAND_NOT_APPROVED
    assert fixture.client.requests == []


@pytest.mark.parametrize("platform", ["telegram", "discord", "api_server", ""])
def test_a_command_from_a_messaging_chat_is_refused(platform: str) -> None:
    fixture = Fixture()
    fixture.approve()
    assert fixture.run("stop", platform) == NOT_HERE
    assert fixture.run("start", platform) == START_FROM_CONVERSATION
    assert fixture.client.requests == []


def test_an_unknown_subcommand_shows_the_usage() -> None:
    assert Fixture().run("pause") == USAGE


def test_stop_and_mark_say_what_they_did() -> None:
    fixture = Fixture(
        {
            "stop": {**OK, "recording_id": "ab", "duration_us": 61_250_000},
            "mark": {**OK, "recording_id": "ab", "t_us": 3_500_000, "label": "bug here"},
        }
    )
    fixture.approve()
    assert fixture.run("mark bug here") == 'freerun marked "bug here" at 3.50 s.'
    assert fixture.client.args_of("mark") == {"label": "bug here"}
    assert fixture.run("STOP") == "freerun stopped recording after 61.2 s."


def test_status_shows_the_indicator_hotkeys_input_and_exclusions() -> None:
    fixture = Fixture({"status": STATUS})
    fixture.approve()
    assert fixture.run("status").splitlines() == [
        "freerun is recording monitor 0 (1920x1080) (running, 12.5 s so far).",
        "Indicator: shown, and left out of captures.",
        "Hotkeys: mark ctrl+alt+m, stop ctrl+alt+shift+x (not registered: in use?), stop with "
        "Esc twice.",
        "Your last keyboard or mouse input: 2.4 s ago.",
        "Excluded apps: keepassxc.exe; 1 windows blacked out now, in 340 frames so far.",
    ]


def test_status_counts_the_excluded_apps_it_does_not_list() -> None:
    exclusions = {"apps": ["a.exe", "b.exe"], "app_count": 5, "applies": False}
    fixture = Fixture({"status": {**STATUS, "exclusions": exclusions}})
    fixture.approve()
    assert fixture.run("status").splitlines()[-1] == "Excluded apps: a.exe, b.exe and 3 more."


def test_status_after_a_hotkey_stop_says_the_user_stopped_it() -> None:
    fixture = Fixture(
        {"status": {**OK, "recording": False, "user_stop": {"recording_id": "ab",
                                                            "trigger": "hotkey"}}}
    )  # fmt: skip
    fixture.approve()
    assert fixture.run("status") == (
        "freerun is not recording.\nYou stopped the last recording with the stop hotkey."
    )


def test_status_names_an_indicator_visible_in_captures() -> None:
    indicator = {"shown": True, "capture_affinity": "monitor", "visible_in_capture": True}
    fixture = Fixture({"status": {**STATUS, "indicator": indicator, "hotkeys": {}}})
    fixture.approve()
    lines = fixture.run("status").splitlines()
    assert "visible in captures" in lines[1]
    assert lines[2] == "Hotkeys: stop with Esc twice."
