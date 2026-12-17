"""Tests for keeping reads within per-read limits."""

from freerun.plugin.budget import Limits, estimated_b64_bytes, fit_request, fit_result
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
    skip_unchanged=True,
)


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
