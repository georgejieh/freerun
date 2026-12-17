"""A read of frames and audio, checked and clamped from the model's tool arguments."""

from collections.abc import Mapping
from dataclasses import dataclass

from .settings import Settings

MIN_SIZE = 128
MAX_SIZE = 2048
MAX_FPS = 60.0
DEFAULT_SPAN_S = 10.0
MODALITIES = frozenset({"frames", "audio"})


@dataclass(frozen=True, slots=True)
class ReadRequest:
    """One read: a time range, how densely to sample it, and what to return."""

    source: str
    start_s: float
    end_s: float
    fps: float
    size: int
    crop: tuple[float, float, float, float] | None
    has_frames: bool
    has_audio: bool
    skip_unchanged: bool


def parse_read_args(
    args: Mapping[str, object], settings: Settings, *, duration_s: float, capture_fps: float
) -> tuple[ReadRequest, tuple[str, ...]]:
    """The read the arguments ask for, fitted to a recording of `duration_s` at `capture_fps`.

    Values the read can honour in part are clamped and described in the returned notes.
    Arguments that make no sense raise ValueError with a message the model can act on.
    """
    notes: list[str] = []
    end_s = number(args, "end_s", duration_s)
    start_s = number(args, "start_s", max(0.0, end_s - DEFAULT_SPAN_S))
    if end_s <= start_s:
        raise ValueError(f"end_s ({end_s}) must be after start_s ({start_s})")
    if start_s >= duration_s:
        raise ValueError(f"start_s ({start_s}) is past the end of the recording ({duration_s} s)")
    if start_s < 0 or end_s > duration_s:
        start_s, end_s = max(0.0, start_s), min(duration_s, end_s)
        notes.append(f"range clamped to the recording: {start_s:.2f} to {end_s:.2f} s")

    fps = number(args, "fps", settings.read_fps)
    if fps <= 0:
        raise ValueError(f"fps must be above 0, got {fps}")
    fps_limit = min(MAX_FPS, capture_fps) if capture_fps > 0 else MAX_FPS
    if fps > fps_limit:
        notes.append(f"fps lowered from {fps:g} to the recording's {fps_limit:g}")
        fps = fps_limit
    span_s = end_s - start_s
    if span_s * fps > settings.max_frames_per_read:
        capped = settings.max_frames_per_read / span_s
        notes.append(
            f"fps lowered from {fps:g} to {capped:.3g} to stay within "
            f"{settings.max_frames_per_read} frames; read a shorter range for more"
        )
        fps = capped

    size = int(number(args, "size", settings.read_size))
    if not MIN_SIZE <= size <= MAX_SIZE:
        clamped = min(MAX_SIZE, max(MIN_SIZE, size))
        notes.append(f"size {size} clamped to {clamped}")
        size = clamped

    modalities = args.get("modalities", ["frames", "audio"])
    if not isinstance(modalities, list | tuple) or not modalities:
        raise ValueError("modalities must name at least one of: frames, audio")
    unknown = set(modalities) - MODALITIES
    if unknown:
        raise ValueError(f"unknown modalities {sorted(unknown)}; use frames, audio or both")

    skip_unchanged = args.get("skip_unchanged", True)
    if not isinstance(skip_unchanged, bool):
        raise ValueError("skip_unchanged must be true or false")

    request = ReadRequest(
        source=str(args.get("source", "live")),
        start_s=start_s,
        end_s=end_s,
        fps=fps,
        size=size,
        crop=parse_crop(args.get("crop")),
        has_frames="frames" in modalities,
        has_audio="audio" in modalities,
        skip_unchanged=skip_unchanged,
    )
    return request, tuple(notes)


def number(args: Mapping[str, object], key: str, default: float) -> float:
    """Numeric argument `key`, or `default` when it is absent."""
    value = args.get(key)
    if value is None:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{key} must be a number, got {value!r}")
    return float(value)


def parse_crop(value: object) -> tuple[float, float, float, float] | None:
    """A crop `[x, y, w, h]` as fractions of the frame, checked to lie inside it."""
    if value is None:
        return None
    is_four_numbers = (
        isinstance(value, list | tuple)
        and len(value) == 4
        and all(isinstance(v, int | float) and not isinstance(v, bool) for v in value)
    )
    if not is_four_numbers:
        raise ValueError("crop must be [x, y, w, h] with each value from 0 to 1")
    x, y, w, h = (float(v) for v in value)
    if min(x, y) < 0 or w <= 0 or h <= 0 or x + w > 1 or y + h > 1:
        raise ValueError(f"crop {[x, y, w, h]} must lie inside the frame (0 to 1 on each axis)")
    return (x, y, w, h)
