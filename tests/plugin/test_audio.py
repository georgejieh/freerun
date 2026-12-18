"""Tests for reading the audio of a range."""

import array
import base64
import io
import re
import subprocess
import wave
from dataclasses import replace
from pathlib import Path

import pytest
from freerun.plugin.audio import audio_seek_s, clip, collect_pcm
from freerun.plugin.packets import SEEK_MARGIN_S
from freerun.plugin.probe import VideoInfo, probe
from freerun.plugin.process import ProcessFailedError
from freerun.plugin.seek_failure import SeekFailedError
from freerun.plugin.video_file import read_video_file
from media_reads import (
    FRAME_30_S,
    RATE_HZ,
    onset_times,
    read_file,
    request,
    tone,
    wav_frame_count,
)

INFO = VideoInfo(
    duration_s=1.0, width=320, height=180, fps=30.0, start_s=0.0, rotation=0, audio_stream=1
)
PATH = Path("clip.vob")
SEEK_FAILED_LINE = "[in#0/mpeg @ 0000012b2e5e7d80] could not seek to position 5.528\n"
# The fake jobs below finish at once and ignore the deadline they are given.
DEADLINE_S = 0.0
LATE_VIDEO_INFO = replace(INFO, duration_s=20.0, video_start_s=5.0)
SAMPLES_2_MS = RATE_HZ // 500
# Where the copy of `av_offset.mp4` that starts late starts, in seconds.
LATE_FILE_START_S = 100.0


def wav_samples(wav_b64: str) -> array.array:
    """The 16-bit samples of a base64 WAV."""
    with wave.open(io.BytesIO(base64.b64decode(wav_b64))) as wav:
        return array.array("h", wav.readframes(wav.getnframes()))


class FinishedJob:
    """A finished audio process that wrote `pcm` and `stderr`."""

    def __init__(self, pcm: bytes, stderr: str) -> None:
        self.output = (pcm, stderr)

    def finish(self, _: float) -> tuple[bytes, str]:
        return self.output


class FailedJob:
    """A finished audio process that exited with an error after writing `stderr`."""

    def __init__(self, stderr: str) -> None:
        self.stderr = stderr

    def finish(self, _: float) -> tuple[bytes, str]:
        raise ProcessFailedError("clip.vob could not be read", self.stderr)


def test_a_40_ms_clip_is_returned() -> None:
    wav_b64, notes = clip(tone(0.04), (0.0, 0.04), INFO)
    assert wav_b64 is not None
    assert wav_frame_count(wav_b64) == round(0.04 * RATE_HZ)
    assert not any(note.startswith(("no audio between", "audio covers")) for note in notes)


def test_a_range_with_40_ms_of_audio_returns_it_padded() -> None:
    wav_b64, notes = clip(tone(0.04), (0.0, 1.0), INFO)
    assert wav_b64 is not None
    assert wav_frame_count(wav_b64) == RATE_HZ
    assert "audio covers 0.00 to 0.04 s" in notes


def test_a_failed_seek_is_not_read_as_silence() -> None:
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_pcm(FinishedJob(b"", SEEK_FAILED_LINE), PATH, deadline_s=DEADLINE_S)


def test_a_failed_seek_is_found_when_ffmpeg_exits_with_an_error() -> None:
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_pcm(FailedJob(SEEK_FAILED_LINE), PATH, deadline_s=DEADLINE_S)


def test_an_audio_process_that_fails_without_a_failed_seek_is_an_error() -> None:
    with pytest.raises(ProcessFailedError):
        collect_pcm(FailedJob("Error while decoding stream #0:1\n"), PATH, deadline_s=DEADLINE_S)


@pytest.mark.media
def test_audio_before_a_late_video_stream_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    read = request(0.06, 2.1, has_frames=False, has_audio=True)
    result = read_file(media["late_video.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert "no audio onsets found" in result.notes
    covers = next(n for n in result.notes if n.startswith("audio covers"))
    assert re.fullmatch(r"audio covers 0\.06 to 2\.0[0-4] s", covers), covers


@pytest.mark.media
def test_audio_of_an_mpeg_ps_file_whose_video_starts_late_is_on_time(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    path = media["late_video.vob"]
    start_s = probe(path, ffprobe).start_s
    result = read_file(
        path,
        request(start_s + 0.2, start_s + 4.0, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert onset_times(result.notes) == pytest.approx([start_s + 1.0, start_s + 2.5], abs=0.005)


@pytest.mark.media
@pytest.mark.parametrize("offset_s", [7.0, 7.9])
def test_audio_of_an_mpeg_ps_file_whose_audio_starts_late_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, offset_s: float
) -> None:
    path = media["late_audio.vob"]
    info = probe(path, ffprobe)
    result = read_file(
        path,
        request(info.start_s + offset_s, info.end_s, has_frames=False, has_audio=True),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert onset_times(result.notes) == pytest.approx([info.start_s + 8.0], abs=0.005)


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
    assert wav_frame_count(result.wav_b64) == round((span_s[1] - span_s[0]) * RATE_HZ)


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
def test_audio_that_starts_past_the_probe_window_is_noted(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    path = media["audio_after_probe.mkv"]
    assert probe(path, ffprobe).audio_start_s == 0.0
    result = read_file(path, request(0.0, 8.0, has_audio=True), ffmpeg, ffprobe=ffprobe)
    note = next(n for n in result.notes if n.startswith("audio covers"))
    covered = re.fullmatch(r"audio covers (\d+\.\d+) to (\d+\.\d+) s", note)
    assert covered, note
    assert float(covered[1]) == pytest.approx(5.5, abs=0.04), note
    assert float(covered[2]) == pytest.approx(7.5, abs=0.04), note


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
    assert wav_frame_count(result.wav_b64) == 2 * RATE_HZ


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


def test_an_audio_seek_that_lands_on_the_video_start_is_kept() -> None:
    start_s = LATE_VIDEO_INFO.video_start_s + SEEK_MARGIN_S
    assert audio_seek_s(LATE_VIDEO_INFO, start_s) == LATE_VIDEO_INFO.video_start_s


def test_an_audio_seek_before_a_late_video_start_is_left_out() -> None:
    start_s = LATE_VIDEO_INFO.video_start_s + SEEK_MARGIN_S / 2
    assert audio_seek_s(LATE_VIDEO_INFO, start_s) is None


@pytest.mark.media
def test_audio_after_a_seek_has_sound_from_its_first_samples(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    read = request(4.0, 4.5, has_frames=False, has_audio=True)
    result = read_file(media["count.mp4"], read, ffmpeg, ffprobe=ffprobe)
    assert "no audio onsets found" in result.notes
    samples = wav_samples(result.wav_b64)
    peak = max(abs(sample) for sample in samples)
    assert max(abs(sample) for sample in samples[:SAMPLES_2_MS]) > peak / 2


@pytest.mark.media
def test_the_onset_after_an_audio_seek_is_the_file_s_own(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    read = request(6.0, 7.0, has_frames=False, has_audio=True)
    result = read_file(media["onset_g60.mkv"], read, ffmpeg, ffprobe=ffprobe)
    assert onset_times(result.notes) == pytest.approx([6.1], abs=0.04)


def test_an_audio_seek_under_50_ms_into_the_file_is_left_out() -> None:
    assert audio_seek_s(INFO, SEEK_MARGIN_S + 0.04) is None
    assert audio_seek_s(INFO, SEEK_MARGIN_S + 0.06) == pytest.approx(0.06)


@pytest.mark.media
def test_an_audio_seek_in_a_file_that_starts_late_counts_from_its_start(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    path = tmp_path / "late_start.mkv"
    copy = [ffmpeg, "-v", "error", "-i", str(media["av_offset.mp4"]), "-c", "copy"]
    subprocess.run([*copy, "-output_ts_offset", f"{LATE_FILE_START_S}", str(path)], check=True)
    start_s = LATE_FILE_START_S + 5.0
    read = request(start_s, start_s + 1.0, has_frames=False, has_audio=True)
    result = read_file(path, read, ffmpeg, ffprobe=ffprobe)
    assert onset_times(result.notes) == pytest.approx([start_s + 0.3], abs=0.04)
