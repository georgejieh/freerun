"""Tests for the video-file tool handlers, end to end over the media fixtures."""

import base64
import json
import math
import struct
from pathlib import Path

import pytest
from freerun.plugin import handlers
from freerun.plugin.budget import Limits
from freerun.plugin.handlers import NO_LIVE_RECORDING, FileTools
from freerun.plugin.process import ProcessTimeoutError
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
def test_a_range_from_before_a_late_start_is_clamped_before_fps_is_fitted(
    tools: FileTools, media: dict[str, Path]
) -> None:
    envelope = tools.read(
        {"source": str(media["offset.mp4"]), "start_s": 0, "end_s": 3, "fps": 30},
        session_id=CODEX_SESSION,
    )
    header = envelope["content"][0]["text"]
    assert "range clamped to the recording: 1.48 to 3.00 s" in header
    assert "fps lowered" not in header
    assert sum(part["type"] == "image_url" for part in envelope["content"]) == 45


@pytest.mark.media
def test_a_file_without_a_duration_gets_an_error_saying_so(
    tools: FileTools, media: dict[str, Path]
) -> None:
    result = tools.read({"source": str(media["no_duration.h264"])}, session_id=CODEX_SESSION)
    assert "has no known duration" in error_of(result)
    report = json.loads(tools.metadata({"source": str(media["no_duration.h264"])}))
    assert (report["duration_s"], report["end_s"]) == (None, None)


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


@pytest.mark.parametrize(
    "error",
    [
        ProcessTimeoutError("ffprobe took longer than 30 s on clip.mp4"),
        FileNotFoundError(2, "No such file", "ffprobe"),
        OverflowError("too large"),
        ValueError("bad file"),
    ],
)
def test_handlers_turn_failures_into_errors(
    tools: FileTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")

    def failing_probe(*_: object) -> None:
        raise error

    monkeypatch.setattr(handlers, "find_tool", lambda name: name)
    monkeypatch.setattr(handlers, "probe", failing_probe)
    for result in (tools.metadata({"source": str(clip)}), tools.read({"source": str(clip)})):
        assert error_of(result)


@pytest.mark.media
@pytest.mark.parametrize(("key", "value"), [("size", math.inf), ("fps", math.nan)])
def test_non_finite_argument_becomes_an_error(
    tools: FileTools, media: dict[str, Path], key: str, value: float
) -> None:
    result = tools.read({"source": str(media["count.mp4"]), key: value})
    assert f"{key} must be a finite number" in error_of(result)


@pytest.mark.media
def test_frames_are_never_scaled_above_the_source(tools: FileTools, media: dict[str, Path]) -> None:
    envelope = tools.read(
        {"source": str(media["count.mp4"]), "start_s": 0, "end_s": 1, "fps": 1, "size": 1000},
        session_id=CODEX_SESSION,
    )
    image = next(part for part in envelope["content"] if part["type"] == "image_url")
    data = base64.b64decode(image["image_url"]["url"].partition(",")[2])
    position = 2
    while data[position + 1] not in {0xC0, 0xC1, 0xC2}:
        position += 2 + struct.unpack(">H", data[position + 2 : position + 4])[0]
    height, width = struct.unpack(">HH", data[position + 5 : position + 9])
    assert (width, height) == (640, 360)
    assert "size lowered from 1000 to the source's 640 px" in envelope["content"][0]["text"]


@pytest.mark.media
def test_delivered_frames_stay_within_the_frame_setting(media: dict[str, Path]) -> None:
    tools = FileTools(Settings(max_frames_per_read=5), RouteTable(), Limits())
    envelope = tools.read({"source": str(media["count.mp4"]), "start_s": 0, "end_s": 1, "fps": 30})
    assert sum(part["type"] == "image_url" for part in envelope["content"]) <= 5
