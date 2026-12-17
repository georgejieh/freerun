"""Tests for turning a read into a Hermes tool result."""

import pytest
from freerun.plugin.results import UNTRUSTED_NOTE, Frame, ReadResult, media_line, to_envelope

RESULT = ReadResult(
    start_s=2.0,
    end_s=4.0,
    frames=(Frame(2.0, "AAAA"), Frame(2.5, "BBBB")),
    wav_b64="UklGRg==",
    notes=("fps lowered to 2",),
)


def test_envelope_is_multimodal() -> None:
    envelope = to_envelope(RESULT, "/videos/run.avi")
    assert envelope["_multimodal"] is True
    assert isinstance(envelope["content"], list)


def test_header_names_range_notes_and_untrusted_content() -> None:
    header = to_envelope(RESULT, "/videos/run.avi")["content"][0]["text"]
    assert "/videos/run.avi: 2.00 to 4.00 s." in header
    assert "Media: 2 frames and an audio clip." in header
    assert "fps lowered to 2" in header
    assert UNTRUSTED_NOTE in header


def test_each_frame_is_a_timestamp_then_an_image() -> None:
    parts = to_envelope(RESULT, "x")["content"][1:5]
    assert [part["type"] for part in parts] == ["text", "image_url", "text", "image_url"]
    assert parts[0]["text"] == "t=2.00s"
    assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"
    assert parts[2]["text"] == "t=2.50s"


def test_audio_is_the_last_part() -> None:
    last = to_envelope(RESULT, "x")["content"][-1]
    assert last == {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}}


def test_no_audio_part_without_a_clip() -> None:
    silent = ReadResult(0.0, 1.0, (), None, ())
    content = to_envelope(silent, "x")["content"]
    assert len(content) == 1
    assert "Media: none." in content[0]["text"]


def test_text_summary_is_the_header_without_the_untrusted_note() -> None:
    envelope = to_envelope(RESULT, "/videos/run.avi")
    summary = envelope["text_summary"]
    assert summary.splitlines() == [
        "freerun read of /videos/run.avi: 2.00 to 4.00 s.",
        "fps lowered to 2",
        "Media: 2 frames and an audio clip.",
    ]
    assert envelope["content"][0]["text"] == f"{summary}\n{UNTRUSTED_NOTE}"


@pytest.mark.parametrize(
    ("frame_count", "has_audio", "line"),
    [
        (1, False, "Media: 1 frame, no audio clip."),
        (0, True, "Media: an audio clip, no frames."),
        (0, False, "Media: none."),
    ],
)
def test_media_line_names_what_the_read_carries(
    frame_count: int, *, has_audio: bool, line: str
) -> None:
    assert media_line(frame_count, has_audio=has_audio) == line
