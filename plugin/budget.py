"""Per-read media limits, so one read never exceeds what a request can carry."""

import dataclasses
import math
from dataclasses import dataclass

from .read_request import ReadRequest
from .results import ReadResult
from .route import Route

# A 768 px JPEG at quality 80 is 30 to 60 KB; the estimate takes the high end.
JPEG_BYTES_AT_768 = 60_000
REFERENCE_SIZE = 768
WAV_BYTES_PER_S = 32_000  # 16 kHz x 1 channel x 2 bytes
BASE64_GROWTH = 4 / 3


@dataclass(frozen=True, slots=True)
class Limits:
    """The most one read may return, matching the limits Hermes applies to its own video reads."""

    max_frames: int = 240
    max_size: int = 2048
    max_b64_bytes: int = 40 * 1024 * 1024
    max_audio_s: float = 600.0


def frame_b64_bytes(size: int) -> int:
    """Expected base64 size of one JPEG frame at long edge `size`."""
    return int(JPEG_BYTES_AT_768 * (size / REFERENCE_SIZE) ** 2 * BASE64_GROWTH)


def audio_b64_bytes(span_s: float) -> int:
    """Expected base64 size of a WAV covering `span_s` seconds."""
    return int(span_s * WAV_BYTES_PER_S * BASE64_GROWTH)


def estimated_b64_bytes(request: ReadRequest) -> int:
    """Expected base64 size of a read's frames and audio."""
    span_s = request.end_s - request.start_s
    total = 0
    if request.has_frames:
        total += math.ceil(span_s * request.fps) * frame_b64_bytes(request.size)
    if request.has_audio:
        total += audio_b64_bytes(span_s)
    return total


def fit_request(
    request: ReadRequest, route: Route, limits: Limits
) -> tuple[ReadRequest, tuple[str, ...]]:
    """`request` reduced to fit `route` and `limits`: audio first, then frame rate, then size."""
    notes: list[str] = []
    span_s = request.end_s - request.start_s
    if request.has_audio and route == "frames_only":
        request = dataclasses.replace(request, has_audio=False)
        notes.append("audio left out: the current model takes no audio in tool results")
    if request.has_audio and span_s > limits.max_audio_s:
        request = dataclasses.replace(request, has_audio=False)
        notes.append(f"audio left out: the range is longer than {limits.max_audio_s:g} s")
    if request.has_frames and span_s * request.fps > limits.max_frames:
        fps = limits.max_frames / span_s
        notes.append(f"fps lowered to {fps:.3g} to stay within {limits.max_frames} frames")
        request = dataclasses.replace(request, fps=fps)
    if request.size > limits.max_size:
        notes.append(f"size lowered to {limits.max_size}")
        request = dataclasses.replace(request, size=limits.max_size)
    if request.has_frames and estimated_b64_bytes(request) > limits.max_b64_bytes:
        audio_bytes = audio_b64_bytes(span_s) if request.has_audio else 0
        frame_count = (limits.max_b64_bytes - audio_bytes) // frame_b64_bytes(request.size)
        if frame_count < 1 and request.has_audio:
            request = dataclasses.replace(request, has_audio=False)
            notes.append("audio left out to stay within the request size limit")
            frame_count = limits.max_b64_bytes // frame_b64_bytes(request.size)
        fps = max(frame_count, 1) / span_s
        notes.append(f"fps lowered to {fps:.3g} to stay within the request size limit")
        request = dataclasses.replace(request, fps=fps)
    return request, tuple(notes)


def fit_result(result: ReadResult, limits: Limits) -> ReadResult:
    """`result` within the byte limit, dropping every other frame and then the audio."""
    frames = result.frames
    wav_b64 = result.wav_b64
    notes = list(result.notes)

    def total() -> int:
        return sum(len(frame.jpeg_b64) for frame in frames) + len(wav_b64 or "")

    if total() <= limits.max_b64_bytes:
        return result
    while len(frames) > 1 and total() > limits.max_b64_bytes:
        frames = frames[::2]
    if len(frames) < len(result.frames):
        notes.append(
            f"kept {len(frames)} of {len(result.frames)} frames to stay within the size limit"
        )
    if total() > limits.max_b64_bytes and wav_b64 is not None:
        wav_b64 = None
        notes.append("audio left out to stay within the size limit")
    return dataclasses.replace(result, frames=frames, wav_b64=wav_b64, notes=tuple(notes))
