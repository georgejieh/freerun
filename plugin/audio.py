"""The ffmpeg process that writes the audio of a range as PCM, and the WAV clip made from it."""

import base64
import io
import math
import wave
from pathlib import Path

from .onsets import audio_onsets
from .packets import SEEK_MARGIN_S
from .probe import VideoInfo
from .process import ChildProcess, ProcessFailedError
from .seek_failure import check_seek

SAMPLE_RATE_HZ = 16_000
BYTES_PER_SAMPLE = 2
AUDIO_SEEK_MIN_S = 0.05
AUDIO_MARGIN_BYTES = SAMPLE_RATE_HZ * BYTES_PER_SAMPLE
# A gap shorter than this between the range and the audio stream's edges goes unmentioned.
AUDIO_COVERAGE_TOLERANCE_S = 0.05


def start_audio(
    path: Path,
    ffmpeg: str,
    info: VideoInfo,
    span_s: tuple[float, float],
    *,
    should_seek: bool = True,
) -> ChildProcess:
    """Start the ffmpeg process that writes a range as 16 kHz mono PCM to stdout.

    `-copyts` keeps the file's own timestamps, so the trim to the range and the shift that makes
    the range's start sample 0 work in file time. When the audio stream starts later than the
    range, the gap is filled with silence. The output ends where the range or the audio stream
    ends. The process seeks to `audio_seek_s`; without `should_seek` it decodes from the start of
    the file.
    """
    start_s, end_s = span_s
    seek_s = audio_seek_s(info, start_s) if should_seek else None
    input_seek = [] if seek_s is None else ["-ss", f"{seek_s - info.start_s:.6f}"]
    chain = (
        f"atrim=start={start_s:.6f}:end={end_s:.6f},asetpts=PTS-{start_s:.6f}/TB,"
        "aresample=async=1:first_pts=0"
    )
    command = [
        ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-copyts", *input_seek,
        "-i", str(path),
        "-map", f"0:{info.audio_stream}",
        "-af", chain,
        "-ac", "1",
        "-ar", str(SAMPLE_RATE_HZ),
        "-f", "s16le", "-",
    ]  # fmt: skip
    limit_bytes = math.ceil((end_s - start_s) * SAMPLE_RATE_HZ * BYTES_PER_SAMPLE)
    return ChildProcess(
        command,
        limit_bytes=limit_bytes + AUDIO_MARGIN_BYTES,
        label=str(path),
    )


def audio_seek_s(info: VideoInfo, start_s: float) -> float | None:
    """Where an audio read of a range from `start_s` seeks to, in seconds; None for no seek.

    The seek lies `SEEK_MARGIN_S` before the range, and the trim drops what lies before it. With
    the seek at the range's start, the clip can start with silence where the file has sound, and
    AC-3 audio in an MPEG-PS file comes out one audio frame (32 ms at 48 kHz) late, or ffmpeg
    fails. A seek under 50 ms into the file is left out: an input seek that close to the start
    can drop the leading samples of an AAC stream. A seek before the video stream's start is
    left out too: ffmpeg usually seeks by the video stream, so the seek lands near the video's
    first frame, and the audio before that point is lost.
    """
    seek_s = max(info.start_s, start_s - SEEK_MARGIN_S)
    if seek_s - info.start_s < AUDIO_SEEK_MIN_S or seek_s < info.video_start_s:
        return None
    return seek_s


def collect_pcm(job: ChildProcess, path: Path, *, deadline_s: float) -> bytes:
    """The PCM the process reading `path` wrote, once it finishes by `deadline_s`.

    `deadline_s` is a `time.monotonic` time. Raises SeekFailedError when ffmpeg could not seek,
    whether it then exits with an error or not.
    """
    try:
        pcm, stderr = job.finish(deadline_s)
    except ProcessFailedError as error:
        check_seek(error.stderr, path)
        raise
    check_seek(stderr, path)
    return pcm


def clip(pcm: bytes, span_s: tuple[float, float], info: VideoInfo) -> tuple[str | None, list[str]]:
    """The base64 WAV of the range and its notes, from PCM whose sample 0 is the range's start.

    The PCM ends where the audio stream ends; the clip is padded with silence to the range's end.
    """
    start_s, end_s = span_s
    audio_from_s = max(start_s, info.audio_start_s)
    audio_to_s = min(end_s, start_s + len(pcm) // BYTES_PER_SAMPLE / SAMPLE_RATE_HZ)
    if audio_to_s <= audio_from_s:
        return None, [f"no audio between {start_s:.2f} and {end_s:.2f} s"]
    notes = []
    gaps_s = (audio_from_s - start_s, end_s - audio_to_s)
    if max(gaps_s) > AUDIO_COVERAGE_TOLERANCE_S:
        notes.append(f"audio covers {audio_from_s:.2f} to {audio_to_s:.2f} s")
    span_bytes = round((end_s - start_s) * SAMPLE_RATE_HZ) * BYTES_PER_SAMPLE
    pcm = pcm[:span_bytes] + bytes(max(0, span_bytes - len(pcm)))
    onsets = audio_onsets(pcm, SAMPLE_RATE_HZ)
    if onsets:
        notes.append(f"audio onsets: {', '.join(f'{start_s + t:.2f}' for t in onsets)} s")
    else:
        notes.append("no audio onsets found")
    return base64.b64encode(wav_bytes(pcm)).decode("ascii"), notes


def wav_bytes(pcm: bytes) -> bytes:
    """A WAV file holding 16 kHz mono 16-bit little-endian `pcm`."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(BYTES_PER_SAMPLE)
        wav.setframerate(SAMPLE_RATE_HZ)
        wav.writeframes(pcm)
    return buffer.getvalue()
