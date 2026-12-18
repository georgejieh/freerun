"""Tests for checking and clamping read arguments."""

import math
from dataclasses import replace

import pytest
from freerun.plugin.read_request import ReadRequest, parse_read_args
from freerun.plugin.settings import Settings

SETTINGS = Settings()


def parse(
    args: dict[str, object],
    *,
    recording_span_s: tuple[float, float] = (0.0, 30.0),
    capture_fps: float = 30.0,
    frame_size: tuple[int, int] = (3840, 2160),
) -> tuple[ReadRequest, tuple[str, ...]]:
    return parse_read_args(
        args,
        SETTINGS,
        recording_span_s=recording_span_s,
        capture_fps=capture_fps,
        frame_size=frame_size,
    )


def test_defaults_read_the_last_ten_seconds_with_frames_and_audio() -> None:
    request, notes = parse({})
    assert (request.start_s, request.end_s, request.fps, request.size) == (20.0, 30.0, 2.0, 768)
    assert request.has_frames and request.has_audio
    assert request.source == "live"
    assert notes == ()


def test_end_before_start_is_rejected() -> None:
    with pytest.raises(ValueError, match="after start_s"):
        parse({"start_s": 5, "end_s": 4})


def test_start_past_the_end_is_rejected() -> None:
    with pytest.raises(ValueError, match="past the end"):
        parse({"start_s": 31, "end_s": 40})


def test_range_beyond_the_recording_is_clamped_with_a_note() -> None:
    request, notes = parse({"start_s": -2, "end_s": 40})
    assert (request.start_s, request.end_s) == (0.0, 30.0)
    assert any("clamped" in note for note in notes)


def test_range_is_clamped_to_a_recording_that_starts_late_before_fps_is_fitted() -> None:
    request, notes = parse({"start_s": 0, "end_s": 36004.4}, recording_span_s=(36001.4, 36031.4))
    assert (request.start_s, request.end_s, request.fps) == (36001.4, 36004.4, 2.0)
    assert "range clamped to the recording: 36001.40 to 36004.40 s" in notes
    assert not any(note.startswith("fps lowered") for note in notes)


def test_range_before_the_recording_is_rejected() -> None:
    with pytest.raises(ValueError, match="before the recording starts"):
        parse({"start_s": 0, "end_s": 1}, recording_span_s=(1.5, 4.5))


def test_fps_above_the_capture_rate_is_lowered() -> None:
    request, notes = parse({"start_s": 0, "end_s": 1, "fps": 60}, capture_fps=30.0)
    assert request.fps == 30.0
    assert any("recording's 30" in note for note in notes)


def test_fps_must_be_positive() -> None:
    with pytest.raises(ValueError, match="above 0"):
        parse({"fps": 0})


def test_frame_cap_lowers_fps() -> None:
    request, notes = parse({"start_s": 0, "end_s": 30, "fps": 10})
    assert request.fps == pytest.approx(SETTINGS.max_frames_per_read / 30)
    assert any("frames" in note for note in notes)


@pytest.mark.parametrize("crop", [[0.5, 0.5, 0.6, 0.1], [-0.1, 0, 0.5, 0.5], [0, 0, 0, 0.5]])
def test_crop_outside_the_unit_square_is_rejected(crop: list[float]) -> None:
    with pytest.raises(ValueError, match="crop"):
        parse({"crop": crop})


def test_crop_must_have_four_numbers() -> None:
    with pytest.raises(ValueError, match=r"\[x, y, w, h\]"):
        parse({"crop": [0, 0, 1]})


@pytest.mark.parametrize(
    "crop",
    [[0, 0, 0.004, 0.5], [0, 0, 0.5, 0.0004], [0, 0, 1.49 / 320, 0.5], [0, 0, 0.5, 1.49 / 180]],
    ids=["width", "height", "1.49 px wide", "1.49 px high"],
)
def test_a_crop_that_keeps_less_than_2_px_on_a_side_is_rejected(crop: list[float]) -> None:
    with pytest.raises(ValueError, match="less than 2 px on a side of the 320x180 frame"):
        parse({"crop": crop}, frame_size=(320, 180))


@pytest.mark.parametrize(
    ("crop", "frame_size"),
    [
        ([0, 0, 2 / 320, 2 / 180], (320, 180)),
        ([0, 0, 2 / 98, 2 / 98], (98, 98)),
        ([0, 0, 2 / 49, 2 / 49], (49, 49)),
        ([0, 0, 1.5 / 320, 1.5 / 180], (320, 180)),
    ],
    ids=["320x180", "98x98", "49x49", "1.5 px, rounded to 2"],
)
def test_a_crop_of_2_px_on_each_side_is_kept(
    crop: list[float], frame_size: tuple[int, int]
) -> None:
    request, _ = parse({"crop": crop}, frame_size=frame_size)
    assert request.crop == tuple(crop)


@pytest.mark.parametrize(
    ("crop", "frame_size"),
    [([0, 0, 0.015, 1.0], (1280, 96)), ([0.4, 0.4, 0.0016, 0.2], (1920, 1080))],
    ids=["19 px of 1280x96", "3 px of 1920x1080"],
)
def test_a_narrow_crop_of_the_long_side_that_keeps_2_px_is_kept(
    crop: list[float], frame_size: tuple[int, int]
) -> None:
    request, _ = parse({"crop": crop}, frame_size=frame_size)
    assert request.crop == tuple(crop)


def test_a_small_crop_of_a_frame_of_unknown_size_is_kept() -> None:
    request, _ = parse({"crop": [0, 0, 0.001, 0.001]}, frame_size=(0, 0))
    assert request.crop == (0, 0, 0.001, 0.001)


def test_a_request_with_a_crop_outside_the_frame_is_refused() -> None:
    request, _ = parse({})
    with pytest.raises(ValueError, match="must lie inside the frame"):
        replace(request, crop=(0.0, 0.0, 3.0, 3.0))


def test_valid_crop_is_kept() -> None:
    request, _ = parse({"crop": [0.25, 0.25, 0.5, 0.5]})
    assert request.crop == (0.25, 0.25, 0.5, 0.5)


@pytest.mark.parametrize(("size", "expected"), [(64, 128), (4096, 2000)])
def test_size_is_clamped(size: int, expected: int) -> None:
    request, notes = parse({"size": size})
    assert request.size == expected
    assert notes


def test_empty_modalities_are_rejected() -> None:
    with pytest.raises(ValueError, match="at least one"):
        parse({"modalities": []})


def test_unknown_modality_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown modalities"):
        parse({"modalities": ["frames", "smell"]})


def test_audio_only_read() -> None:
    request, _ = parse({"modalities": ["audio"]})
    assert request.has_audio and not request.has_frames


def test_non_numeric_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="must be a number"):
        parse({"start_s": "1"})


@pytest.mark.parametrize("key", ["start_s", "end_s", "fps", "size"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_numbers_must_be_finite(key: str, value: float) -> None:
    with pytest.raises(ValueError, match=f"{key} must be a finite number"):
        parse({key: value})


def test_crop_must_be_finite() -> None:
    with pytest.raises(ValueError, match="crop"):
        parse({"crop": [0, 0, math.nan, 0.5]})


@pytest.mark.parametrize("modalities", [[{}], ["frames", 1], "frames"])
def test_modalities_must_be_a_list_of_names(modalities: object) -> None:
    with pytest.raises(ValueError, match="modalities must be a list"):
        parse({"modalities": modalities})


@pytest.mark.parametrize(
    ("args", "expected"),
    [({"size": 1000}, 640), ({"size": 1000, "crop": [0, 0, 0.25, 0.5]}, 180)],
)
def test_size_is_never_above_the_source(args: dict[str, object], expected: int) -> None:
    request, notes = parse(args, frame_size=(640, 360))
    assert request.size == expected
    assert notes == (f"size lowered from 1000 to the source's {expected} px",)


@pytest.mark.parametrize(
    ("crop", "frame_size", "expected"),
    [
        ([0, 0, 2 / 98, 2 / 98], (98, 98), 2),
        ([0, 0, 1.5 / 320, 1.5 / 180], (320, 180), 2),
        ([0, 0, 4 / 98, 4 / 98], (98, 98), 4),
        ([0, 0, 2.5 / 320, 2.5 / 180], (320, 180), 2),
    ],
    ids=[
        "2 px of 98, a product under 2",
        "1.5 px, rounded to 2",
        "4 px of 98, a product under 4",
        "2.5 px, rounded to even",
    ],
)
def test_the_size_of_a_small_crop_is_its_long_side_as_ffmpeg_rounds_it(
    crop: list[float], frame_size: tuple[int, int], expected: int
) -> None:
    # A size of 1 px scales a 2 px crop to 0 px, which ffmpeg 9.0 refuses.
    request, _ = parse({"crop": crop}, frame_size=frame_size)
    assert request.size == expected


def test_a_default_read_of_a_short_recording_that_starts_late_is_not_clamped() -> None:
    request, notes = parse({}, recording_span_s=(12000.0, 12002.0))
    assert (request.start_s, request.end_s) == (12000.0, 12002.0)
    assert notes == ()
