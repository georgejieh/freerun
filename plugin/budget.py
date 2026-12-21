"""Per-read media limits, so one read never exceeds what a request can carry."""

import dataclasses
import math
from dataclasses import dataclass

from .read_request import MAX_SIZE, ReadRequest
from .results import JPEG_DATA_URL_PREFIX, Frame, ReadResult
from .route import Route

# A 768 px JPEG at quality 80 is 30 to 60 KB; the estimate takes the high end.
JPEG_BYTES_AT_768 = 60_000
REFERENCE_SIZE = 768
WAV_BYTES_PER_S = 32_000  # 16 kHz x 1 channel x 2 bytes
BASE64_GROWTH = 4 / 3


@dataclass(frozen=True, slots=True)
class Limits:
    """The most one read may return, so that two reads fit in one Hermes request.

    Hermes keeps at most 100 images and 24,000,000 bytes of image data URLs per request.
    `max_b64_bytes` counts the media as Hermes counts images: the length of each frame's data
    URL, plus the base64 clip.
    """

    max_frames: int = 50
    max_size: int = MAX_SIZE
    max_b64_bytes: int = 12_000_000
    max_audio_s: float = 240.0


def route_audio_note(route: Route) -> str | None:
    """Why media on `route` leave the audio out, or None when they carry it."""
    if route == "codex":
        return None
    if route == "unknown":
        return "audio left out: the model endpoint of this session is not known yet"
    return "audio left out: the current model takes no audio in tool results"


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


def media_b64_bytes(frames: tuple[Frame, ...], wav_b64: str | None) -> int:
    """Size of a read's media as counted against `Limits.max_b64_bytes`."""
    image_bytes = sum(len(JPEG_DATA_URL_PREFIX) + len(frame.jpeg_b64) for frame in frames)
    return image_bytes + len(wav_b64 or "")


def fit_request(
    request: ReadRequest, route: Route, limits: Limits
) -> tuple[ReadRequest, tuple[str, ...]]:
    """`request` reduced to fit `route` and `limits`: audio first, then frame rate, then size."""
    notes: list[str] = []
    span_s = request.end_s - request.start_s
    audio_note = route_audio_note(route)
    if request.has_audio and audio_note is not None:
        request = dataclasses.replace(request, has_audio=False)
        notes.append(audio_note)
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
    """`result` within the frame and byte limits.

    Frames over the count are thinned evenly. Over the byte limit, every other frame is dropped,
    then the audio, then a last frame that alone exceeds the limit.
    """
    frames = result.frames
    wav_b64 = result.wav_b64
    notes = list(result.notes)
    if len(frames) <= limits.max_frames and (
        media_b64_bytes(frames, wav_b64) <= limits.max_b64_bytes
    ):
        return result
    if len(frames) > limits.max_frames:
        step = len(frames) / limits.max_frames
        frames = tuple(frames[int(i * step)] for i in range(limits.max_frames))
        notes.append(
            f"kept {len(frames)} of {len(result.frames)} frames to stay within "
            f"{limits.max_frames} frames"
        )
    counted = len(frames)
    while len(frames) > 1 and media_b64_bytes(frames, wav_b64) > limits.max_b64_bytes:
        frames = frames[::2]
    if len(frames) < counted:
        notes.append(f"kept {len(frames)} of {counted} frames to stay within the size limit")
    if media_b64_bytes(frames, wav_b64) > limits.max_b64_bytes and wav_b64 is not None:
        wav_b64 = None
        notes.append("audio left out to stay within the size limit")
    if frames and media_b64_bytes(frames, wav_b64) > limits.max_b64_bytes:
        frames = ()
        notes.append("frames left out: one frame is larger than the size limit")
    return dataclasses.replace(result, frames=frames, wav_b64=wav_b64, notes=tuple(notes))
