"""Tests of the live tools against the debug build of freerund and its test pattern.

Every test is marked `native`: it skips off Windows and without the build, and fails without
the build in CI. The test pattern changes colour every second, and its audio holds a tone in odd
seconds.
"""

import base64
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from freerun.plugin.act import Acting
from freerun.plugin.budget import Limits
from freerun.plugin.consent import Consent
from freerun.plugin.daemon import DaemonClient
from freerun.plugin.live import LiveTools
from freerun.plugin.live_errors import NOT_RECORDING_READ
from freerun.plugin.offers import ToolOffers
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings
from live_fakes import LocalTurn, approve

pytestmark = pytest.mark.native

CONVERSATION = "conversation-1"
SESSION = "session-1"
IDS = {"conversation_id": CONVERSATION, "session_id": SESSION}
WAIT_S = 10.0
START = {"target": "test_pattern", "audio_sources": ["system"]}


@pytest.fixture
def tools(native_settings: Settings, tmp_path: Path) -> Iterator[LiveTools]:
    """Live tools on a daemon of their own, approved for `IDS` on the Codex route."""
    clients: list[DaemonClient] = []

    def attach(settings: Settings, *, may_start: bool = True) -> DaemonClient:
        client = DaemonClient.attach(
            settings, runtime_dir=tmp_path / "runtime", may_start=may_start
        )
        clients.append(client)
        return client

    consent = Consent(LocalTurn())
    approve(consent, CONVERSATION, SESSION)
    routes = RouteTable()
    routes.on_pre_api_request(session_id=SESSION, provider="openai-codex")
    yield LiveTools(native_settings, routes, Limits(), consent, attach=attach)
    for client in clients:
        client.release()
        for process in client.spawned:
            if process.poll() is None:
                process.kill()
            process.wait(WAIT_S)


def status(tools: LiveTools) -> dict[str, object]:
    return json.loads(tools.status({}, **IDS))


def wait_for_recording(tools: LiveTools, *, until_s: float, reads: int | None = None) -> float:
    """Waits until the recording is `until_s` long, and runs `reads` reads if given."""
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        now = status(tools)
        if now["duration_s"] >= until_s and reads in {None, now["reads"]}:
            return float(now["duration_s"])
        time.sleep(0.02)
    pytest.fail(f"the recording never reached {until_s} s with {reads} reads running")


def header_of(envelope: object) -> str:
    assert isinstance(envelope, dict), envelope
    return envelope["content"][0]["text"]


def images_of(envelope: dict[str, object]) -> list[bytes]:
    urls = [part["image_url"]["url"] for part in envelope["content"] if "image_url" in part]
    return [base64.b64decode(url.partition(",")[2]) for url in urls]


def test_start_mark_read_watch_and_stop_through_the_tools(tools: LiveTools) -> None:
    started = json.loads(tools.start(START, **IDS))
    assert started["audio_sources"] == ["system"]
    assert started["size"] == {"width": 768, "height": 432}
    assert json.loads(tools.start(START, **IDS))["code"] == "busy"
    wait_for_recording(tools, until_s=0.5)
    mark = json.loads(tools.mark({"label": "go"}, **IDS))
    assert mark["label"] == "go"
    wait_for_recording(tools, until_s=mark["t_s"] + 1.2)

    since_mark = tools.read({"since": "last_mark", "skip_unchanged": False}, **IDS)
    header = header_of(since_mark)
    assert "Marks: 'go' at" in header
    assert len(images_of(since_mark)) >= 2
    assert all(jpeg.startswith(b"\xff\xd8") for jpeg in images_of(since_mark))
    clip = since_mark["content"][-1]["input_audio"]["data"]
    assert base64.b64decode(clip)[:4] == b"RIFF"

    # One decimal, so the header's two decimals show the end exactly.
    end_s = round(float(status(tools)["duration_s"]) + 1.0, 1)
    asked = time.monotonic()
    ahead = tools.read({"start_s": end_s - 1.5, "end_s": end_s}, **IDS)
    assert time.monotonic() - asked >= 0.8
    assert f"to {end_s:.2f} s from the recording's start" in header_of(ahead)

    watched = tools.watch({"seconds": 1, "skip_unchanged": False}, **IDS)
    assert "The watch ran for its full time." in header_of(watched)
    assert images_of(watched)
    until = tools.watch({"seconds": 10, "until_event": True}, **IDS)
    assert "The watch ended 1 s after" in header_of(until)

    described = json.loads(tools.metadata({}, **IDS))
    assert described["source"] == "live"
    assert any(line.startswith("Marks: 'go'") for line in described["timeline"])

    stopped = json.loads(tools.stop({}, **IDS))
    assert stopped["duration_s"] > mark["t_s"]
    assert json.loads(tools.read({}, **IDS))["error"] == NOT_RECORDING_READ
    assert status(tools)["recording"] is False


def test_stopping_the_turn_ends_a_watch_promptly_with_its_partial_result(
    tools: LiveTools,
) -> None:
    json.loads(tools.start(START, **IDS))
    results: list[object] = []
    watcher = threading.Thread(
        target=lambda: results.append(tools.watch({"seconds": 10, "skip_unchanged": False}, **IDS))
    )
    watcher.start()
    watching_s = wait_for_recording(tools, until_s=0.0, reads=1)
    wait_for_recording(tools, until_s=watching_s + 0.6)
    stopped = time.monotonic()
    tools.on_agent_loop_stopped(session_key=SESSION, reason="user_stop")
    watcher.join(WAIT_S)
    assert not watcher.is_alive()
    assert time.monotonic() - stopped < 2.0
    header = header_of(results[0])
    assert "The watch was cancelled." in header
    assert images_of(results[0])
    json.loads(tools.stop({}, **IDS))


def test_act_and_watch_and_a_direct_call_put_actions_on_the_timeline(
    tools: LiveTools, native_settings: Settings
) -> None:
    clicked = json.dumps({"ok": True, "action": "click", "delivery_mode": "foreground"})

    def computer_use(tool_name: str, args: dict[str, object], **_: object) -> str:
        time.sleep(0.2)
        return clicked

    consent = tools._consent
    offers = ToolOffers()
    offers.record(SESSION, {"tools": [{"name": "computer_use"}]})
    acting = Acting(native_settings, tools._routes, tools, consent, offers, call=computer_use)
    json.loads(tools.start(START, **IDS))
    wait_for_recording(tools, until_s=0.5)
    action = {"action": "click", "element": 1, "delivery_mode": "foreground", "seconds": 1}
    result = acting.act_and_watch({**action, "skip_unchanged": False}, **IDS)
    assert isinstance(result, dict), result
    assert result["content"][0]["text"].startswith(
        f"computer_use click element 1 returned: {clicked}"
    )
    header = result["content"][1]["text"]
    assert "Agent actions: started at" in header
    assert "(computer_use click element 1, foreground)" in header
    assert "Foreground input took the user's cursor and focus at" in header
    assert "the frames show the monitor at (-1536, 0), 1536x864" in header
    assert "Screen x = -1536 + (frame x - 0) * 2" in header
    assert len(images_of(result)) >= 2

    key = {"tool_name": "computer_use", "args": {"action": "key", "keys": "ctrl+s"}}
    acting.on_tool_start(**key, tool_call_id="call-1", **IDS)
    time.sleep(0.3)
    acting.on_post_tool_call(
        **key, result=clicked, duration_ms=300, status="ok", tool_call_id="call-1", **IDS
    )
    since = tools.read({"since": "last_action", "fps": 2}, **IDS)
    assert "started at" in header_of(since) and "computer_use key ctrl+s" in header_of(since)
    counted = status(tools)
    assert counted["cursor_taken"] == 2
    assert counted["cursor_taken_in_session"] == 2
    assert acting.on_pre_llm_call(session_id=SESSION) is not None
    json.loads(tools.stop({}, **IDS))
    assert acting.on_pre_llm_call(session_id=SESSION) is None


def test_the_recording_stops_when_the_process_that_started_it_lets_go(
    tools: LiveTools, native_settings: Settings, tmp_path: Path
) -> None:
    json.loads(tools.start(START, **IDS))
    # A second Hermes process on the same freerund, approved in a conversation of its own.
    other_client = DaemonClient.attach(native_settings, runtime_dir=tmp_path / "runtime")
    other_ids = {"conversation_id": "conversation-2", "session_id": "session-2"}
    other_consent = Consent(LocalTurn())
    approve(other_consent, other_ids["conversation_id"], other_ids["session_id"])
    other = LiveTools(
        native_settings, RouteTable(), Limits(), other_consent, attach=lambda *_, **__: other_client
    )
    try:
        assert json.loads(other.status({}, **other_ids))["owner"] == "another conversation"
        # The owner's process switches to another session without a hook, as the classic CLI's
        # /resume does, then exits: Hermes finalizes the session it switched to.
        tools._consent.on_session_finalize(session_id="session-9")
        assert tools.on_session_finalize(session_id="session-9") is None
        assert json.loads(other.status({}, **other_ids))["recording"] is True
        tools._client.release()
        deadline = time.monotonic() + WAIT_S
        while json.loads(other.status({}, **other_ids))["recording"] is not False:
            assert time.monotonic() < deadline, "the recording outlived its process"
            time.sleep(0.02)
    finally:
        other_client.release()
        assert other_client.spawned == []
