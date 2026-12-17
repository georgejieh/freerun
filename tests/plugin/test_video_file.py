"""Tests for reading frames and audio from video files."""

import array
import base64
import io
import math
import re
import struct
import subprocess
import wave
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin import video_file
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.read_request import ReadRequest
from freerun.plugin.results import Frame, ReadResult
from freerun.plugin.video_file import frame_times, read_video_file, split_jpegs

RATE_HZ = 16_000
SOF_MARKERS = {0xC0, 0xC1, 0xC2}
# One frame at 30 fps: the most a time may be off.
FRAME_30_S = 0.034


BASE_REQUEST = ReadRequest(
    source="file",
    start_s=0.0,
    end_s=2.0,
    fps=2.0,
    size=320,
    crop=None,
    has_frames=True,
    has_audio=False,
)


def read_file(path: Path, request: ReadRequest, ffmpeg: str, *, ffprobe: str) -> ReadResult:
    """Probe `path`, then read it."""
    return read_video_file(path, request, ffmpeg, ffprobe=ffprobe, info=probe(path, ffprobe))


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
    assert gaps == pytest.approx([0.5] * 19, abs=FRAME_30_S)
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
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(5)], abs=FRAME_30_S)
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
    assert "no audio onsets found" in result.notes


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
@pytest.mark.parametrize(
    "case",
    [
        ("loop60.avi", 0.25, 1.9),
        ("vfr_mjpeg.mkv", 0.25, 7.5),
        ("vfr_mjpeg.mov", 0.25, 7.5),
        ("vfr_mjpeg.avi", 0.25, 7.5),
    ],
    ids=lambda case: case[0],
)
def test_packet_filter_keeps_the_frames_select_picks(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, case: tuple[str, float, float], fps: float
) -> None:
    name, *span_s = case
    path = media[name]
    info = probe(path, ffprobe)
    assert info.codec == "mjpeg"
    read = request(*span_s, fps=fps)
    filtered = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    decoded = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=replace(info, codec=""))
    assert [f.t_s for f in filtered.frames] == [f.t_s for f in decoded.frames]
    assert [f.jpeg_b64 for f in filtered.frames] == [f.jpeg_b64 for f in decoded.frames]


@pytest.mark.media
def test_packet_filter_is_skipped_before_ffmpeg_7(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = record_commands(monkeypatch)
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda _: (6, 1))
    path = media["loop60.avi"]
    result = read_video_file(
        path, request(0.25, 1.9, fps=7.0), ffmpeg, ffprobe=ffprobe, info=probe(path, ffprobe)
    )
    assert len(result.frames) == 12
    assert all("-bsf:v" not in command for command in commands)


@pytest.mark.media
def test_each_step_gives_its_first_frame(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["count.mp4"], request(0.0, 2.0, fps=7.0), ffmpeg, ffprobe=ffprobe)
    times = [round(frame.t_s * 30) for frame in result.frames]
    assert times == [math.ceil(k * 30 / 7 - 1e-9) for k in range(14)]


def record_commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Commands of every child process started from now on."""
    commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        commands.append(command)
        return real_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    return commands


def record_processes(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """Every ffmpeg and ffprobe process started from now on."""
    processes: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def recording_popen(command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        process = real_popen(command, **kwargs)
        if Path(command[0]).stem.lower() in {"ffmpeg", "ffprobe"}:
            processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    return processes


def test_frame_times_read_exponents_without_a_time_base() -> None:
    line = "[Parsed_showinfo_3 @ 0x1] n:   0 pts:      1 pts_time:1.11111e-05 duration: 1"
    assert frame_times(line) == [1.11111e-05]


def test_frame_times_come_from_pts_and_the_time_base() -> None:
    stderr = (
        "[Parsed_showinfo_3 @ 000001fe6e35fa40] config in time_base: 1/90000, frame_rate: 30/1\n"
        "[Parsed_showinfo_3 @ 000001fe6e35fa40] n:   0 pts:3240126000 pts_time:36001.4\n"
    )
    assert frame_times(stderr) == [3240126000 / 90000]


def test_frame_times_ignore_lines_that_do_not_start_with_showinfo() -> None:
    stderr = (
        "    title           : x] n: 0 pts: 0 pts_time:99.5 \n"
        "[Parsed_showinfo_0 @ 0x1] n:   0 pts:      0 pts_time:0\n"
    )
    assert frame_times(stderr) == [0.0]


def test_frame_times_read_a_line_that_follows_a_progress_line() -> None:
    stderr = (
        "[Parsed_showinfo_2 @ 000001c9f829dac0] n:   0 pts:      0 pts_time:0\n"
        "frame=   30 fps=0.0 q=4.0 size=     567KiB time=00:00:00.00 elapsed=0:00:00.51    \r"
        "[Parsed_showinfo_2 @ 000001c9f829dac0] n:   1 pts:  15360 pts_time:0.5\n"
    )
    assert frame_times(stderr) == [0.0, 0.5]


@pytest.mark.media
@pytest.mark.parametrize(
    ("span_s", "beeps_s"),
    [
        ((0.0, 7.0), [1.3, 3.3, 5.3]),
        ((0.02, 4.0), [1.3, 3.3]),
        ((0.5, 4.0), [1.3, 3.3]),
        ((2.9, 3.6), [3.3]),
    ],
)
def test_onsets_of_a_late_audio_stream_are_in_file_time(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    span_s: tuple[float, float],
    beeps_s: list[float],
) -> None:
    result = read_file(
        media["late_audio.mp4"],
        request(*span_s, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert onset_times(result.notes) == pytest.approx(beeps_s, abs=FRAME_30_S)
    with wave.open(io.BytesIO(base64.b64decode(result.wav_b64))) as wav:
        assert wav.getnframes() == round((span_s[1] - span_s[0]) * RATE_HZ)


@pytest.mark.media
def test_audio_that_starts_late_is_noted(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(
        media["late_audio.mp4"],
        request(0.0, 7.0, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    note = next(n for n in result.notes if n.startswith("audio covers"))
    assert re.fullmatch(r"audio covers 0\.(2[89]|30) to 6\.(49|50|51) s", note)


@pytest.mark.media
def test_audio_that_ends_early_is_padded_and_noted(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["late_audio.mp4"],
        request(5.0, 7.0, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    note = next(n for n in result.notes if n.startswith("audio covers"))
    assert re.fullmatch(r"audio covers 5\.00 to 6\.(49|50|51) s", note)
    with wave.open(io.BytesIO(base64.b64decode(result.wav_b64))) as wav:
        assert wav.getnframes() == 2 * RATE_HZ


@pytest.mark.media
def test_range_without_audio_gets_a_note_and_no_clip(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["loop60.avi"],
        request(2.005, 2.0167, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert result.wav_b64 is None
    assert any(note.startswith("no audio between 2.00") for note in result.notes)


@pytest.mark.media
@pytest.mark.parametrize("offset_s", [0.5, 2.5, 3.0, 5.1])
def test_frames_of_a_transport_stream_lie_in_the_range(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, offset_s: float
) -> None:
    path = media["gop2.ts"]
    info = probe(path, ffprobe)
    start_s = info.start_s + offset_s
    result = read_video_file(
        path, request(start_s, start_s + 1.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(10)], abs=FRAME_30_S)
    assert not any(note.startswith("the first frame") for note in result.notes)


@pytest.mark.media
def test_late_first_frame_is_noted(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    path = media["gop2.ts"]
    info = replace(probe(path, ffprobe), container="")
    start_s = info.start_s + 2.5
    result = read_video_file(
        path, request(start_s, start_s + 2.0, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    assert result.frames
    assert all(start_s <= frame.t_s < start_s + 2.0 for frame in result.frames)
    first_s = result.frames[0].t_s
    assert first_s > start_s + 0.5
    late_s = first_s - start_s
    assert f"the first frame read is at {first_s:.2f} s, {late_s:.2f} s into the range" in (
        result.notes
    )


@pytest.mark.media
def test_reads_decode_the_first_video_and_audio_streams(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(
        media["multi_stream.mp4"],
        request(0.0, 2.0, fps=1.0, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert jpeg_size(result.frames[0]) == (320, 180)
    assert onset_times(result.notes) == pytest.approx([1.0], abs=FRAME_30_S)


@pytest.mark.media
@pytest.mark.parametrize(
    "case",
    [
        ("count.mp4", r"read a shorter range$"),
        ("loop60.avi", r"read a shorter range or lower fps$"),
    ],
    ids=lambda case: case[0],
)
def test_timeout_advice_names_what_shortens_the_read(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str],
) -> None:
    name, advice = case
    monkeypatch.setattr(video_file, "PROCESS_TIMEOUT_S", 0.001)
    with pytest.raises(ValueError, match=rf"took longer than 0.001 s.*; {advice}"):
        read_file(media[name], request(0.0, 1.5), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
def test_output_past_the_ceiling_stops_the_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(video_file, "FRAME_CEILING_BYTES", 100)
    with pytest.raises(ValueError, match="passed 1200 bytes"):
        read_file(media["count.mp4"], request(0.0, 5.0), ffmpeg, ffprobe=ffprobe)


@pytest.mark.media
@pytest.mark.parametrize(
    "change",
    [None, ("PROCESS_TIMEOUT_S", 0.001), ("FRAME_CEILING_BYTES", 100)],
    ids=["success", "timeout", "sibling failure"],
)
def test_every_process_is_reaped_and_its_pipes_closed(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    change: tuple[str, float] | None,
) -> None:
    info = probe(media["count.mp4"], ffprobe)
    processes = record_processes(monkeypatch)
    if change:
        monkeypatch.setattr(video_file, *change)
    read = request(0.0, 5.0, has_audio=True)
    try:
        read_video_file(media["count.mp4"], read, ffmpeg, ffprobe=ffprobe, info=info)
    except ValueError:
        assert change is not None
    assert len(processes) == 2
    for process in processes:
        assert process.returncode is not None
        assert process.stdout.closed
        assert process.stderr.closed


INFO = VideoInfo(
    duration_s=1.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, audio_stream=1
)


def wav_frame_count(wav_b64: str) -> int:
    with wave.open(io.BytesIO(base64.b64decode(wav_b64))) as wav:
        return wav.getnframes()


def test_a_40_ms_clip_is_returned() -> None:
    wav_b64, notes = video_file._clip(tone(0.04), (0.0, 0.04), INFO)
    assert wav_b64 is not None
    assert wav_frame_count(wav_b64) == round(0.04 * RATE_HZ)
    assert not any(note.startswith(("no audio between", "audio covers")) for note in notes)


def test_a_range_with_40_ms_of_audio_returns_it_padded() -> None:
    wav_b64, notes = video_file._clip(tone(0.04), (0.0, 1.0), INFO)
    assert wav_b64 is not None
    assert wav_frame_count(wav_b64) == RATE_HZ
    assert "audio covers 0.00 to 0.04 s" in notes


@pytest.mark.media
@pytest.mark.parametrize("name", ["gop5.ts", "gop5.mpg"])
@pytest.mark.parametrize("offset_s", [0.5, 3.9, 4.95, 7.0, 9.95, 11.0])
def test_frames_after_a_long_gop_lie_in_the_range(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, offset_s: float
) -> None:
    path = media[name]
    info = probe(path, ffprobe)
    start_s = info.start_s + offset_s
    end_s = min(start_s + 1.0, info.end_s)
    result = read_video_file(
        path, request(start_s, end_s, fps=10.0), ffmpeg, ffprobe=ffprobe, info=info
    )
    step_count = math.ceil((end_s - start_s) * 10 - 0.01)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(step_count)], abs=FRAME_30_S)


@pytest.mark.media
@pytest.mark.parametrize("name", ["late_audio.ts", "late_audio.mkv"])
@pytest.mark.parametrize(
    "case",
    [((0.0, 7.0), [1.3, 3.3, 5.3]), ((0.02, 4.0), [1.3, 3.3]), ((2.9, 3.6), [3.3])],
    ids=["whole", "near the start", "one beep"],
)
def test_onsets_of_late_audio_are_in_file_time_in_every_container(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    name: str,
    case: tuple[tuple[float, float], list[float]],
) -> None:
    span_s, beeps_s = case
    path = media[name]
    info = probe(path, ffprobe)
    start_s, end_s = (info.start_s + t for t in span_s)
    read = request(start_s, end_s, has_frames=False, has_audio=True)
    result = read_video_file(path, read, ffmpeg, ffprobe=ffprobe, info=info)
    expected_s = [info.start_s + beep_s for beep_s in beeps_s]
    assert onset_times(result.notes) == pytest.approx(expected_s, abs=FRAME_30_S)


@pytest.mark.media
@pytest.mark.parametrize(
    "case",
    [
        ("vfr.mkv", (2.02, 2.07), False),
        ("count.mp4", (5.005, 5.03), True),
        ("late_video.mp4", (0.0, 0.4), True),
    ],
    ids=lambda case: case[0],
)
def test_a_range_without_a_frame_gets_a_note_and_keeps_its_audio(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, case: tuple[str, tuple[float, float], bool]
) -> None:
    name, span_s, has_audio = case
    read = request(*span_s, fps=30.0, has_audio=has_audio)
    result = read_file(media[name], read, ffmpeg, ffprobe=ffprobe)
    assert result.frames == ()
    assert f"no frame could be read between {span_s[0]:.2f} and {span_s[1]:.2f} s" in result.notes
    assert (result.wav_b64 is not None) == has_audio


@pytest.mark.media
def test_metadata_that_looks_like_a_frame_line_is_ignored(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["showinfo_title.mp4"], request(0.0, 2.0), ffmpeg, ffprobe=ffprobe)
    assert [frame.t_s for frame in result.frames] == pytest.approx([0.0, 0.5, 1.0, 1.5])


def test_ffmpeg_before_5_1_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda _: (5, 0))
    with pytest.raises(ValueError, match=r"ffmpeg 5\.0 is installed; freerun needs ffmpeg 5\.1"):
        read_video_file(Path("clip.mp4"), request(), "ffmpeg", ffprobe="ffprobe", info=INFO)
