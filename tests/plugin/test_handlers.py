"""Tests for the video-file tool handlers, end to end over the media fixtures."""

import json
from pathlib import Path

import pytest
from freerun.plugin.budget import Limits
from freerun.plugin.handlers import NO_LIVE_RECORDING, FileTools
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings

CODEX_SESSION = "codex-session"


@pytest.fixture
def tools() -> FileTools:
    routes = RouteTable()
    routes.on_pre_api_request(
        session_id=CODEX_SESSION, provider="openai-codex", model="m", base_url="u"
    )
    return FileTools(Settings(), routes, Limits())


def error_of(result: object) -> str:
    assert isinstance(result, str)
    return json.loads(result)["error"]


def test_live_source_without_a_recording_says_what_to_pass(tools: FileTools) -> None:
    assert error_of(tools.read({"source": "live"})) == NO_LIVE_RECORDING
    assert error_of(tools.metadata({})) == NO_LIVE_RECORDING


def test_relative_path_is_refused(tools: FileTools) -> None:
    assert "absolute path" in error_of(tools.read({"source": "clip.mp4"}))


def test_missing_file_is_refused(tools: FileTools, tmp_path: Path) -> None:
    assert "does not exist" in error_of(tools.read({"source": str(tmp_path / "none.mp4")}))


@pytest.mark.media
def test_metadata_describes_the_file(tools: FileTools, media: dict[str, Path]) -> None:
    report = json.loads(tools.metadata({"source": str(media["count.mp4"])}))
    assert (report["width"], report["height"], report["has_audio"]) == (640, 360, True)
    assert report["duration_s"] == pytest.approx(10.0, abs=0.1)


@pytest.mark.media
def test_read_returns_timed_frames_and_audio(tools: FileTools, media: dict[str, Path]) -> None:
    envelope = tools.read(
        {"source": str(media["count.mp4"]), "start_s": 2.0, "end_s": 4.0, "fps": 2},
        session_id=CODEX_SESSION,
    )
    content = envelope["content"]
    labels = [part["text"] for part in content if part["type"] == "text"][1:]
    assert labels == ["t=2.00s", "t=2.50s", "t=3.00s", "t=3.50s"]
    assert content[-1]["type"] == "input_audio"


@pytest.mark.media
def test_read_for_an_unknown_provider_leaves_audio_out(
    tools: FileTools, media: dict[str, Path]
) -> None:
    envelope = tools.read({"source": str(media["count.mp4"]), "start_s": 0, "end_s": 1})
    content = envelope["content"]
    assert all(part["type"] != "input_audio" for part in content)
    assert "audio left out" in content[0]["text"]


@pytest.mark.media
def test_bad_arguments_become_an_error(tools: FileTools, media: dict[str, Path]) -> None:
    result = tools.read({"source": str(media["count.mp4"]), "start_s": 5, "end_s": 1})
    assert "after start_s" in error_of(result)


@pytest.mark.media
def test_unreadable_file_becomes_an_error(tools: FileTools, media: dict[str, Path]) -> None:
    assert "broken.mp4" in error_of(tools.read({"source": str(media["broken.mp4"])}))


@pytest.mark.media
def test_envelope_shape_matches_hermes(tools: FileTools, media: dict[str, Path]) -> None:
    registry = pytest.importorskip("tools.registry")
    envelope = tools.read(
        {"source": str(media["count.mp4"]), "start_s": 0, "end_s": 1}, session_id=CODEX_SESSION
    )
    assert registry.ToolRegistry._normalize_handler_result("freerun_read", envelope) is envelope
