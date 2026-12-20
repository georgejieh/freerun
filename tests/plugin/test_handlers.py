"""Tests for the video-file tool handlers, end to end over the media fixtures."""

import base64
import json
import math
import struct
import threading
import time
from pathlib import Path

import pytest
from freerun.plugin import handlers, video_file
from freerun.plugin import probe as probe_module
from freerun.plugin.budget import Limits
from freerun.plugin.handlers import NO_LIVE_RECORDING, FileTools
from freerun.plugin.probe import VideoInfo
from freerun.plugin.process import ProcessTimeoutError
from freerun.plugin.route import RouteTable
from freerun.plugin.settings import Settings

CODEX_SESSION = "codex-session"
INFO = VideoInfo(duration_s=10.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0)
# How long each stand-in process of a slow read runs, in seconds.
PROBE_RUN_S = 1.0
VERSION_RUN_S = 9.0
SLOW_VERSION_RUN_S = 35.0
DECODE_RUN_S = 29.0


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


@pytest.mark.media
def test_a_thin_crop_follows_the_display_axes_of_a_rotated_video(
    tools: FileTools, media: dict[str, Path]
) -> None:
    # `rotated.mp4` is stored 640x360 and shown 360x640: 2/640 is 2 px of its height and 1.1 px
    # of its width.
    read = {"source": str(media["rotated.mp4"]), "modalities": ["frames"], "end_s": 0.5}
    high = tools.read({**read, "crop": [0, 0, 1.0, 2 / 640]})
    assert not isinstance(high, str), high
    wide = tools.read({**read, "crop": [0, 0, 2 / 640, 1.0]})
    assert "less than 2 px on a side of the 360x640 frame" in error_of(wide)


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

    def failing_probe(*_: object, **__: object) -> None:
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


class FakeClock:
    """A `time.monotonic` that moves only when a stand-in process runs."""

    def __init__(self) -> None:
        self.now_s = 0.0

    def monotonic(self) -> float:
        return self.now_s

    def run(self, duration_s: float, deadline_s: float) -> None:
        """Move on by `duration_s`; past `deadline_s`, stop there with ProcessTimeoutError."""
        if self.now_s + duration_s > deadline_s:
            self.now_s = max(self.now_s, deadline_s)
            raise ProcessTimeoutError("a stand-in process ran past its deadline")
        self.now_s += duration_s


class SlowFrameJob:
    """A frame process that runs `DECODE_RUN_S` on `clock`, then writes one frame at 0 s."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock

    def finish(self, deadline_s: float) -> tuple[bytes, str]:
        self.clock.run(DECODE_RUN_S, deadline_s)
        return b"\xff\xd8\xff\xd9", "[Parsed_showinfo_3 @ 0x1] n:   0 pts:      0 pts_time:0\n"

    def close(self) -> None:
        """Nothing to stop."""


def test_a_read_with_a_cold_version_cache_ends_at_its_deadline(
    tools: FileTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)

    def deadline_of(options: dict[str, object]) -> float:
        return options.get("deadline_s") or clock.now_s + options["timeout_s"]

    def slow_probe(*_: object, **options: object) -> VideoInfo:
        clock.run(PROBE_RUN_S, deadline_of({"timeout_s": probe_module.PROBE_TIMEOUT_S, **options}))
        return INFO

    def slow_version_lookup(*_: object, **options: object) -> tuple[bytes, str]:
        clock.run(VERSION_RUN_S, deadline_of(options))
        return b"ffmpeg version 9.0.1", ""

    monkeypatch.setattr(handlers, "required_tool", str)
    monkeypatch.setattr(handlers, "probe", slow_probe)
    monkeypatch.setattr(probe_module, "_versions", {})
    monkeypatch.setattr(probe_module, "run", slow_version_lookup)
    monkeypatch.setattr(video_file, "start_frames", lambda *_: SlowFrameJob(clock))
    args = {"source": str(clip), "start_s": 0, "end_s": 1, "fps": 1, "modalities": ["frames"]}
    result = tools.read(args)
    assert "took longer than 30 s to read" in error_of(result)
    assert clock.now_s == video_file.READ_TIMEOUT_S


def test_a_version_check_that_outlasts_the_read_ends_at_the_deadline(
    tools: FileTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"")
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)

    def probe(*_: object, **__: object) -> VideoInfo:
        clock.now_s += PROBE_RUN_S
        return INFO

    def slow_version_lookup(*_: object, **options: object) -> tuple[bytes, str]:
        clock.run(SLOW_VERSION_RUN_S, options["deadline_s"])
        return b"ffmpeg version 9.0.1", ""

    monkeypatch.setattr(handlers, "required_tool", str)
    monkeypatch.setattr(handlers, "probe", probe)
    monkeypatch.setattr(probe_module, "_versions", {})
    monkeypatch.setattr(probe_module, "run", slow_version_lookup)
    args = {"source": str(clip), "start_s": 0, "end_s": 1, "fps": 1, "modalities": ["frames"]}
    assert error_of(tools.read(args))
    assert clock.now_s == video_file.READ_TIMEOUT_S


@pytest.mark.media
def test_a_read_whose_audio_thread_cannot_start_returns_an_error(
    tools: FileTools, media: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        if thread.name.startswith("ThreadPoolExecutor"):
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    args = {"source": str(media["count.mp4"]), "start_s": 4, "end_s": 5}
    result = tools.read(args, session_id=CODEX_SESSION)
    assert "no thread could read its audio: can't start new thread" in error_of(result)
