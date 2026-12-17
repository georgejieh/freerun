"""Tests for reading frames and audio from video files."""

import array
import base64
import io
import math
import re
import struct
import time
import wave
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin.probe import probe
from freerun.plugin.read_request import ReadRequest
from freerun.plugin.results import Frame, ReadResult
from freerun.plugin.video_file import audio_onsets, read_video_file, split_jpegs

RATE_HZ = 16_000
SOF_MARKERS = {0xC0, 0xC1, 0xC2}


BASE_REQUEST = ReadRequest(
    source="file",
    start_s=0.0,
    end_s=2.0,
    fps=2.0,
    size=320,
    crop=None,
    has_frames=True,
    has_audio=False,
    skip_unchanged=False,
)


def read_file(path: Path, request: ReadRequest, ffmpeg: str, *, ffprobe: str) -> ReadResult:
    """Probe `path`, then read it."""
    return read_video_file(path, request, ffmpeg, info=probe(path, ffprobe))


def request(start_s: float = 0.0, end_s: float = 2.0, **changes: object) -> ReadRequest:
    return replace(BASE_REQUEST, start_s=start_s, end_s=end_s, **changes)


def jpeg_size(frame: Frame) -> tuple[int, int]:
    """Width and height from the start-of-frame marker of a base64 JPEG."""
    data = base64.b64decode(frame.jpeg_b64)
    position = 2
    while position < len(data):
        marker = data[position + 1]
        if marker in SOF_MARKERS:
            height, width = struct.unpack(">HH", data[position + 5 : position + 9])
            return width, height
        position += 2 + struct.unpack(">H", data[position + 2 : position + 4])[0]
    raise AssertionError("no start-of-frame marker")


def onset_times(notes: tuple[str, ...]) -> list[float]:
    """The times in the `audio onsets` note."""
    note = next(n for n in notes if n.startswith("audio onsets: "))
    return [float(t) for t in re.findall(r"\d+\.\d+", note)]


def tone(duration_s: float, amplitude: float = 0.5, hertz: float = 1000.0) -> bytes:
    count = round(duration_s * RATE_HZ)
    samples = array.array(
        "h",
        (
            round(amplitude * 32767 * math.sin(2 * math.pi * hertz * i / RATE_HZ))
            for i in range(count)
        ),
    )
    return samples.tobytes()


def silence(duration_s: float) -> bytes:
    return bytes(round(duration_s * RATE_HZ) * 2)


def test_audio_onsets_finds_each_tone_burst_after_silence() -> None:
    pcm = silence(1.0) + tone(0.2) + silence(0.5) + tone(0.2) + silence(0.5)
    onsets = audio_onsets(pcm, RATE_HZ)
    assert onsets == pytest.approx((1.0, 1.7), abs=0.01)


def test_audio_onsets_gives_one_onset_for_a_long_tone() -> None:
    assert len(audio_onsets(silence(0.5) + tone(2.0) + silence(0.5), RATE_HZ)) == 1


def test_audio_onsets_ignores_sound_present_from_the_start() -> None:
    assert audio_onsets(tone(2.0) + silence(1.0), RATE_HZ) == ()


def test_audio_onsets_ignores_sound_below_the_minimum_level() -> None:
    assert audio_onsets(silence(0.5) + tone(0.5, amplitude=0.005), RATE_HZ) == ()


def test_audio_onsets_of_empty_audio_is_empty() -> None:
    assert audio_onsets(b"", RATE_HZ) == ()


def test_audio_onsets_handles_ten_minutes_in_under_a_second() -> None:
    pattern = silence(0.7) + tone(0.1) + silence(0.2)
    pcm = pattern * 600
    started_s = time.perf_counter()
    onsets = audio_onsets(pcm, RATE_HZ)
    assert time.perf_counter() - started_s < 1.0
    assert len(onsets) == 600


def test_split_jpegs_separates_concatenated_images() -> None:
    first = b"\xff\xd8\x01\x02\xff\xd9"
    second = b"\xff\xd8\x03\xff\x00\xff\xd9"
    assert split_jpegs(first + second) == [first, second]


def test_split_jpegs_rejects_other_data() -> None:
    with pytest.raises(ValueError, match="JPEG"):
        split_jpegs(b"not an image")


@pytest.mark.media
def test_frame_count_follows_fps(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["count.mp4"], request(0.0, 10.0, fps=2.0), ffmpeg, ffprobe=ffprobe)
    assert len(result.frames) == 20
    gaps = [b.t_s - a.t_s for a, b in zip(result.frames, result.frames[1:], strict=False)]
    assert gaps == pytest.approx([0.5] * 19, abs=0.04)
    assert result.wav_b64 is None


@pytest.mark.media
@pytest.mark.parametrize(
    ("name", "span_s"),
    [("offset.mp4", (2.0, 2.5)), ("vfr.mkv", (2.0, 2.5)), ("count.mp4", (1.0, 1.5))],
)
def test_frame_timestamps_are_source_times(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, span_s: tuple[float, float]
) -> None:
    start_s, end_s = span_s
    result = read_file(media[name], request(start_s, end_s, fps=10.0), ffmpeg, ffprobe=ffprobe)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(5)], abs=0.04)
    assert (result.start_s, result.end_s) == span_s


@pytest.mark.media
def test_vfr_frames_keep_their_source_spacing(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["vfr.mkv"], request(1.9, 2.4, fps=60.0), ffmpeg, ffprobe=ffprobe)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([1.9, 1.933, 1.967, 2.0, 2.1, 2.2, 2.3], abs=0.01)


@pytest.mark.media
def test_range_is_clamped_to_the_file(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["offset.mp4"], request(0.0, 20.0, fps=1.0), ffmpeg, ffprobe=ffprobe)
    assert result.start_s == pytest.approx(1.48, abs=0.03)
    assert result.end_s == pytest.approx(4.5, abs=0.03)
    assert result.frames[0].t_s >= result.start_s - 0.001


@pytest.mark.media
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("count.mp4", (320, 180)),
        ("portrait.mp4", (180, 320)),
        ("rotated.mp4", (180, 320)),
    ],
)
def test_long_edge_is_scaled_to_size(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, expected: tuple[int, int]
) -> None:
    result = read_file(media[name], request(0.0, 1.0, fps=1.0), ffmpeg, ffprobe=ffprobe)
    assert jpeg_size(result.frames[0]) == expected


@pytest.mark.media
def test_crop_halves_the_width_of_the_view(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    whole = read_file(
        media["count.mp4"], request(0.0, 1.0, fps=1.0, size=360), ffmpeg, ffprobe=ffprobe
    )
    half = read_file(
        media["count.mp4"],
        request(0.0, 1.0, fps=1.0, size=360, crop=(0.0, 0.0, 0.5, 1.0)),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert jpeg_size(whole.frames[0]) == (360, 202)
    assert jpeg_size(half.frames[0]) == (320, 360)


@pytest.mark.media
def test_audio_offset_is_visible_in_timestamps(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["av_offset.mp4"],
        request(2.0, 4.0, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert result.frames == ()
    assert onset_times(result.notes) == pytest.approx([3.3], abs=0.02)


@pytest.mark.media
def test_onsets_match_planted_sounds(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(
        media["av_offset.mp4"],
        request(0.0, 7.0, fps=1.0, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert onset_times(result.notes) == pytest.approx([1.3, 3.3, 5.3], abs=0.02)
    assert len(result.frames) == 7


@pytest.mark.media
def test_wav_is_16_khz_mono_and_matches_the_range(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["count.mp4"],
        request(1.0, 3.5, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert result.wav_b64 is not None
    with wave.open(io.BytesIO(base64.b64decode(result.wav_b64))) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, RATE_HZ)
        assert wav.getnframes() / RATE_HZ == pytest.approx(2.5, abs=0.05)
    assert not any(note.startswith("audio onsets") for note in result.notes)


@pytest.mark.media
def test_silent_file_gets_a_no_audio_note(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["silent.mp4"], request(0.0, 2.0, has_audio=True), ffmpeg, ffprobe=ffprobe
    )
    assert "no audio in this file" in result.notes
    assert result.wav_b64 is None
    assert len(result.frames) > 0


@pytest.mark.media
def test_unreadable_file_raises_naming_the_path(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    with pytest.raises(ValueError, match=r"broken\.mp4"):
        read_file(media["broken.mp4"], request(), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
def test_range_outside_the_file_raises(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    with pytest.raises(ValueError, match=r"count\.mp4"):
        read_file(media["count.mp4"], request(20.0, 30.0), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
@pytest.mark.parametrize("fps", [1.0, 7.0, 10.0, 60.0])
def test_packet_filter_keeps_the_frames_select_picks(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, fps: float
) -> None:
    path = media["loop60.avi"]
    info = probe(path, ffprobe)
    assert info.codec == "mjpeg"
    read = request(0.25, 1.9, fps=fps)
    filtered = read_video_file(path, read, ffmpeg, info=info)
    decoded = read_video_file(path, read, ffmpeg, info=replace(info, codec=""))
    assert [f.t_s for f in filtered.frames] == [f.t_s for f in decoded.frames]
    assert [f.jpeg_b64 for f in filtered.frames] == [f.jpeg_b64 for f in decoded.frames]


@pytest.mark.media
def test_each_step_gives_its_first_frame(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["count.mp4"], request(0.0, 2.0, fps=7.0), ffmpeg, ffprobe=ffprobe)
    times = [round(frame.t_s * 30) for frame in result.frames]
    assert times == [math.ceil(k * 30 / 7 - 1e-9) for k in range(14)]
