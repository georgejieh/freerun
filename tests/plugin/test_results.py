"""Tests for turning a read into a Hermes tool result."""

from freerun.plugin.results import UNTRUSTED_NOTE, Frame, ReadResult, to_envelope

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
    assert "/videos/run.avi: 2.00 to 4.00 s, 2 frames, audio included" in header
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
    assert "audio not included" in content[0]["text"]


def test_text_summary_says_the_media_was_not_seen() -> None:
    summary = to_envelope(RESULT, "/videos/run.avi")["text_summary"]
    assert "/videos/run.avi, 2.00 to 4.00 s" in summary
    assert "not available on this route" in summary
    assert "2 frames" not in summary
