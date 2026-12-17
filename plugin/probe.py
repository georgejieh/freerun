"""Locating ffmpeg and ffprobe, and reading a video file's stream metadata."""

import json
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

PROBE_TIMEOUT_S = 30


@dataclass(frozen=True, slots=True)
class VideoInfo:
    """What a video file holds, as a viewer sees it.

    `width` and `height` are display dimensions: a stream stored with 90 or 270 degree rotation
    reports them swapped. `start_s` is the first timestamp in the file, which is not always 0.
    """

    duration_s: float
    width: int
    height: int
    fps: float
    has_audio: bool
    start_s: float
    rotation: int


def find_tool(name: str) -> str | None:
    """Path of `name` (`ffmpeg` or `ffprobe`), searching where Hermes searches when it runs."""
    try:
        from hermes_platform.resolver import locate_command  # noqa: PLC0415
    except ImportError:
        return shutil.which(name)
    command = locate_command(name).command
    return command[0] if command else None


def probe(path: Path, ffprobe: str) -> VideoInfo:
    """Metadata of the video file at `path`; raises ValueError naming it when it is not one."""
    command = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        timeout=PROBE_TIMEOUT_S,
        check=False,
    )
    if result.returncode != 0:
        reason = result.stderr.strip().splitlines()[-1:] or ["unreadable"]
        raise ValueError(f"{path} is not a readable video file: {reason[0]}")
    report = json.loads(result.stdout)
    streams = report.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError(f"{path} has no video stream")
    file_format = report.get("format", {})
    rotation = stream_rotation(video)
    width, height = int(video["width"]), int(video["height"])
    if rotation in {90, 270}:
        width, height = height, width
    return VideoInfo(
        duration_s=float(file_format.get("duration") or video.get("duration") or 0.0),
        width=width,
        height=height,
        fps=frame_rate(video),
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        start_s=float(file_format.get("start_time") or 0.0),
        rotation=rotation,
    )


def stream_rotation(video: dict[str, object]) -> int:
    """Display rotation of a video stream in degrees, 0, 90, 180 or 270."""
    for side_data in video.get("side_data_list") or []:
        if isinstance(side_data, dict) and "rotation" in side_data:
            return round(float(side_data["rotation"])) % 360
    return 0


def frame_rate(video: dict[str, object]) -> float:
    """Average frames per second of a video stream, or its nominal rate when that is unknown."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        text = str(video.get(key) or "0/0")
        numerator, _, denominator = text.partition("/")
        if denominator not in {"", "0"} and numerator != "0":
            return float(Fraction(int(numerator), int(denominator)))
    return 0.0
