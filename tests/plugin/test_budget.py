"""Tests for keeping reads within per-read limits."""

from freerun.plugin.budget import (
    Limits,
    estimated_b64_bytes,
    fit_request,
    fit_result,
    media_b64_bytes,
)
from freerun.plugin.read_request import ReadRequest
from freerun.plugin.results import Frame, ReadResult

REQUEST = ReadRequest(
    source="clip.mp4",
    start_s=0.0,
    end_s=10.0,
    fps=2.0,
    size=768,
    crop=None,
    has_frames=True,
    has_audio=True,
)
# Hermes keeps at most this many images and data URL bytes in one request.
HERMES_IMAGES_PER_REQUEST = 100
HERMES_IMAGE_BYTES_PER_REQUEST = 24_000_000
HERMES_MANY_IMAGE_SIDE_PX = 2000


def test_frames_only_strips_audio_with_a_note() -> None:
    request, notes = fit_request(REQUEST, "frames_only", Limits())
    assert not request.has_audio
    assert any("audio left out" in note for note in notes)


def test_codex_keeps_audio() -> None:
    request, notes = fit_request(REQUEST, "codex", Limits())
    assert request == REQUEST
    assert notes == ()


def test_read_over_limits_is_reduced_in_order() -> None:
    limits = Limits(max_frames=10, max_size=512, max_audio_s=5.0)
    request, notes = fit_request(REQUEST, "codex", limits)
    assert not request.has_audio
    assert request.fps == 1.0
    assert request.size == 512
    assert [note.split(":")[0].split(" ")[0] for note in notes] == ["audio", "fps", "size"]


def test_byte_limit_lowers_fps() -> None:
    limits = Limits(max_b64_bytes=estimated_b64_bytes(REQUEST) // 2)
    request, notes = fit_request(REQUEST, "codex", limits)
    assert request.fps < REQUEST.fps
    assert estimated_b64_bytes(request) <= limits.max_b64_bytes
    assert any("size limit" in note for note in notes)


def test_result_over_the_byte_limit_drops_frames_then_audio() -> None:
    frames = tuple(Frame(t_s=i, jpeg_b64="x" * 100) for i in range(8))
    result = ReadResult(0.0, 8.0, frames, "a" * 100, ())
    fitted = fit_result(result, Limits(max_b64_bytes=450))
    assert len(fitted.frames) == 2
    assert fitted.wav_b64 is not None
    smaller = fit_result(result, Limits(max_b64_bytes=150))
    assert len(smaller.frames) == 1
    assert smaller.wav_b64 is None
    assert len(smaller.notes) == 2


def test_result_within_the_limit_is_unchanged() -> None:
    result = ReadResult(0.0, 1.0, (Frame(0.0, "x"),), None, ())
    assert fit_result(result, Limits()) is result


def test_unknown_route_says_the_endpoint_is_unknown() -> None:
    request, notes = fit_request(REQUEST, "unknown", Limits())
    assert not request.has_audio
    assert notes == ("audio left out: the model endpoint of this session is not known yet",)


def test_default_limits_leave_room_for_a_second_read() -> None:
    limits = Limits()
    assert 2 * limits.max_frames <= HERMES_IMAGES_PER_REQUEST
    assert 2 * limits.max_b64_bytes <= HERMES_IMAGE_BYTES_PER_REQUEST
    assert limits.max_size <= HERMES_MANY_IMAGE_SIDE_PX
    assert (
        estimated_b64_bytes(
            ReadRequest(
                "x", 0.0, limits.max_audio_s, 0.1, 128, None, has_frames=False, has_audio=True
            )
        )
        <= limits.max_b64_bytes
    )


def test_result_over_the_frame_limit_is_thinned_evenly() -> None:
    frames = tuple(Frame(t_s=float(i), jpeg_b64="x") for i in range(9))
    fitted = fit_result(ReadResult(0.0, 9.0, frames, None, ()), Limits(max_frames=3))
    assert [frame.t_s for frame in fitted.frames] == [0.0, 3.0, 6.0]
    assert fitted.notes == ("kept 3 of 9 frames to stay within 3 frames",)


def test_byte_limit_counts_each_frame_as_a_data_url() -> None:
    frames = (Frame(0.0, "x" * 100), Frame(1.0, "x" * 100))
    result = ReadResult(0.0, 2.0, frames, None, ())
    assert media_b64_bytes(frames, None) == 2 * len("data:image/jpeg;base64,") + 200
    assert len(fit_result(result, Limits(max_b64_bytes=220)).frames) == 1


def test_a_frame_larger_than_the_byte_limit_is_left_out() -> None:
    result = ReadResult(0.0, 1.0, (Frame(0.0, "x" * 100),), "a" * 10, ())
    fitted = fit_result(result, Limits(max_b64_bytes=50))
    assert fitted.frames == ()
    assert fitted.wav_b64 is None
    assert "frames left out: one frame is larger than the size limit" in fitted.notes
