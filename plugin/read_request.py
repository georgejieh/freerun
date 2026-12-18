"""A read of frames and audio, checked and clamped from the model's tool arguments, and its file."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .probe import VideoInfo
from .settings import Settings

MIN_SIZE = 128
# With an image above 2000 px on a side in a request, Hermes keeps 20 images instead of 100.
MAX_SIZE = 2000
MAX_FPS = 60.0
# ffmpeg's crop, by default, rounds each side to whole pixels with `lrint`, ties to even, then down
# to a multiple of the chroma subsampling on that axis: 2 on both axes of 4:2:0 video, 4 on both
# axes of 4:1:0. A read asks for at least 2 px a side, which ffmpeg keeps on axes subsampled by at
# most 2; on an axis subsampled by 4 it refuses a side that rounds to under 4 px, and the read
# returns its reason.
MIN_CROP_PX = 2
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

    def __post_init__(self) -> None:
        if self.crop is not None:
            check_crop_inside(self.crop)


@dataclass(frozen=True, slots=True)
class ReadSource:
    """The file a read decodes, its probe result, the tools that read it and the read's deadline.

    `version` is ffmpeg's major and minor version, None when unknown. `deadline_s` is the
    `time.monotonic` time by which every process of the read must finish.
    """

    path: Path
    info: VideoInfo
    ffmpeg: str
    ffprobe: str
    version: tuple[int, int] | None
    deadline_s: float


def parse_read_args(
    args: Mapping[str, object],
    settings: Settings,
    *,
    recording_span_s: tuple[float, float],
    capture_fps: float,
    frame_size: tuple[int, int],
) -> tuple[ReadRequest, tuple[str, ...]]:
    """The read the arguments ask for, fitted to a recording at `capture_fps`.

    `recording_span_s` is where the recording starts and ends, in seconds; the range is
    clamped to it before the frame rate is fitted. `frame_size` is the recording's width and
    height; frames are never scaled above it. Values the read can honour in part are clamped
    and described in the returned notes. Arguments that make no sense raise ValueError with a
    message the model can act on.
    """
    notes: list[str] = []
    start_s, end_s = clamped_range(args, recording_span_s, notes)
    fps = fitted_fps(args, settings, capture_fps=capture_fps, span_s=end_s - start_s, notes=notes)
    crop = parse_crop(args.get("crop"), frame_size)
    size = fit_size(number(args, "size", settings.read_size), crop, frame_size, notes)
    modalities = parse_modalities(args.get("modalities", ["frames", "audio"]))
    request = ReadRequest(
        source=str(args.get("source", "live")),
        start_s=start_s,
        end_s=end_s,
        fps=fps,
        size=size,
        crop=crop,
        has_frames="frames" in modalities,
        has_audio="audio" in modalities,
    )
    return request, tuple(notes)


def clamped_range(
    args: Mapping[str, object], recording_span_s: tuple[float, float], notes: list[str]
) -> tuple[float, float]:
    """The range `start_s` to `end_s` the arguments ask for, clamped to `recording_span_s`.

    The range defaults to the recording's last `DEFAULT_SPAN_S`. A clamp is noted in `notes`.
    """
    first_s, last_s = recording_span_s
    end_s = number(args, "end_s", last_s)
    start_s = number(args, "start_s", max(first_s, end_s - DEFAULT_SPAN_S))
    if end_s <= start_s:
        raise ValueError(f"end_s ({end_s}) must be after start_s ({start_s})")
    if start_s >= last_s:
        raise ValueError(f"start_s ({start_s}) is past the end of the recording ({last_s} s)")
    if end_s <= first_s:
        raise ValueError(f"end_s ({end_s}) is before the recording starts ({first_s} s)")
    if start_s < first_s or end_s > last_s:
        start_s, end_s = max(first_s, start_s), min(last_s, end_s)
        notes.append(f"range clamped to the recording: {start_s:.2f} to {end_s:.2f} s")
    return start_s, end_s


def fitted_fps(
    args: Mapping[str, object],
    settings: Settings,
    *,
    capture_fps: float,
    span_s: float,
    notes: list[str],
) -> float:
    """The `fps` argument, lowered to the recording's rate and to the frame cap over `span_s`.

    Each lowering is noted in `notes`.
    """
    fps = number(args, "fps", settings.read_fps)
    if fps <= 0:
        raise ValueError(f"fps must be above 0, got {fps}")
    fps_limit = min(MAX_FPS, capture_fps) if capture_fps > 0 else MAX_FPS
    if fps > fps_limit:
        notes.append(f"fps lowered from {fps:g} to the recording's {fps_limit:g}")
        fps = fps_limit
    if span_s * fps > settings.max_frames_per_read:
        capped = settings.max_frames_per_read / span_s
        notes.append(
            f"fps lowered from {fps:g} to {capped:.3g} to stay within "
            f"{settings.max_frames_per_read} frames; read a shorter range for more"
        )
        fps = capped
    return fps


def parse_modalities(value: object) -> frozenset[str]:
    """The names in the `modalities` argument, a non-empty list of `frames` and `audio`."""
    is_name_list = isinstance(value, list | tuple) and all(isinstance(name, str) for name in value)
    if not is_name_list or not value:
        raise ValueError("modalities must be a list naming at least one of: frames, audio")
    unknown = set(value) - MODALITIES
    if unknown:
        raise ValueError(f"unknown modalities {sorted(unknown)}; use frames, audio or both")
    return frozenset(value)


def fit_size(
    value: float,
    crop: tuple[float, float, float, float] | None,
    frame_size: tuple[int, int],
    notes: list[str],
) -> int:
    """Long edge `value` clamped to the allowed sizes and to the cropped source; notes appended.

    Each side of the cropped source is rounded to whole pixels as ffmpeg's crop rounds it before
    the chroma rounding.
    """
    size = int(value)
    if not MIN_SIZE <= size <= MAX_SIZE:
        clamped = min(MAX_SIZE, max(MIN_SIZE, size))
        notes.append(f"size {size} clamped to {clamped}")
        size = clamped
    width, height = frame_size
    crop_w, crop_h = (crop[2], crop[3]) if crop else (1.0, 1.0)
    source_long_side = max(round(width * crop_w), round(height * crop_h))
    if 0 < source_long_side < size:
        notes.append(f"size lowered from {size} to the source's {source_long_side} px")
        size = source_long_side
    return size


def number(args: Mapping[str, object], key: str, default: float) -> float:
    """Finite numeric argument `key`, or `default` when it is absent."""
    value = args.get(key)
    if value is None:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{key} must be a number, got {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    return float(value)


def parse_crop(
    value: object, frame_size: tuple[int, int]
) -> tuple[float, float, float, float] | None:
    """A crop `[x, y, w, h]` as fractions of the frame, checked to lie inside it.

    On a frame of `frame_size`, its display width and height, the crop keeps at least
    `MIN_CROP_PX` on each side once ffmpeg rounds it to whole pixels, before it rounds down to the
    chroma subsampling; a side of 0 px is not checked.
    """
    if value is None:
        return None
    is_four_numbers = (
        isinstance(value, list | tuple)
        and len(value) == 4
        and all(
            isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
            for v in value
        )
    )
    if not is_four_numbers:
        raise ValueError("crop must be [x, y, w, h] with each value a finite number from 0 to 1")
    crop = tuple(float(v) for v in value)
    check_crop_inside(crop)
    for side_px, fraction in zip(frame_size, crop[2:], strict=True):
        # ffmpeg multiplies in double precision and rounds ties to even, as `round` does.
        if side_px > 0 and round(side_px * fraction) < MIN_CROP_PX:
            raise ValueError(
                f"crop {list(crop)} keeps less than {MIN_CROP_PX} px on a side of the "
                f"{frame_size[0]}x{frame_size[1]} frame; widen it"
            )
    return crop


def check_crop_inside(crop: tuple[float, float, float, float]) -> None:
    """Raise ValueError unless the crop `[x, y, w, h]` lies inside the frame and is not empty."""
    x, y, w, h = crop
    if min(x, y) < 0 or w <= 0 or h <= 0 or x + w > 1 or y + h > 1:
        raise ValueError(f"crop {list(crop)} must lie inside the frame (0 to 1 on each axis)")
