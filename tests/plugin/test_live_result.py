"""Tests for the tool result of a live read, and the plugin's time to build it."""

import statistics
import time

from freerun.plugin.budget import Limits
from freerun.plugin.live_read import parse_read_blob
from freerun.plugin.live_result import in_seconds, live_envelope, seconds_fields
from freerun.plugin.timeline import TimelineEvent
from live_fakes import read_blob

# 45,000 bytes of JPEG make 60,000 of base64, the high end of a 768 px frame at quality 80.
JPEG_BYTES = 45_000
FRAMES = 20
RUNS = 30
BUDGET_MS = 3.0


def test_times_in_freerund_text_are_given_in_seconds() -> None:
    text = "`end_us` 2500000 lies past 1000000 us; the recording is at 1234567 us"
    assert in_seconds(text) == "`end_s` 2500000 lies past 1.00 s; the recording is at 1.23 s"


def test_microsecond_fields_become_seconds_at_any_depth() -> None:
    fields = {"duration_us": 1_500_000, "span": {"start_us": 0}, "marks": [{"t_us": 2}], "n": 3}
    assert seconds_fields(fields) == {
        "duration_s": 1.5,
        "span": {"start_s": 0.0},
        "marks": [{"t_s": 0.0}],
        "n": 3,
    }


def test_frames_over_the_limit_are_thinned_with_a_note() -> None:
    read = parse_read_blob(read_blob([1_000_000 + index * 10_000 for index in range(10)]))
    envelope = live_envelope(read, [], title="t", notes=[], limits=Limits(max_frames=5))
    images = [part for part in envelope["content"] if part["type"] == "image_url"]
    assert len(images) == 5
    assert "kept 5 of 10 frames" in envelope["content"][0]["text"]


def test_the_header_maps_frame_pixels_to_the_screen() -> None:
    screen = {
        "area": "monitor", "x": 1920, "y": 0, "width": 1920, "height": 1080,
        "content": {"left": 0, "top": 0, "width": 768, "height": 432},
        "scale_x": 2.5, "scale_y": 2.5,
    }  # fmt: skip
    read = parse_read_blob(read_blob(screen=screen))
    assert read.screen is not None
    envelope = live_envelope(read, [], title="t", notes=[], limits=Limits())
    header = envelope["content"][0]["text"]
    assert "Frame to screen: the frames show the monitor at (1920, 0)" in header
    assert "Screen x = 1920 + (frame x - 0) * 2.5" in header


def test_a_read_of_20_frames_is_parsed_and_assembled_within_its_budget() -> None:
    blob = read_blob(
        [1_000_000 + index * 500_000 for index in range(FRAMES)],
        start_us=1_000_000,
        end_us=11_000_000,
        jpeg_bytes=JPEG_BYTES,
    )
    events = [TimelineEvent(2_000_000, "mark", label="go"), TimelineEvent(3_000_000, "audio_onset")]
    times_ms = []
    for _ in range(RUNS):
        started = time.perf_counter()
        read = parse_read_blob(blob)
        envelope = live_envelope(read, events, title="t", notes=[], limits=Limits())
        times_ms.append((time.perf_counter() - started) * 1000)
    assert len(envelope["content"]) == 2 + 2 * FRAMES
    median_ms = statistics.median(times_ms)
    print(f"parse and assemble {FRAMES} frames of 60 KB base64: median {median_ms:.3f} ms")
    assert median_ms < BUDGET_MS
