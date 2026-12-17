"""Locating ffmpeg and ffprobe, and reading a video file's stream metadata."""

import json
import math
import re
import shutil
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .process import run

PROBE_TIMEOUT_S = 30.0
PROBE_CEILING_BYTES = 1024 * 1024
VERSION_TIMEOUT_S = 10.0
VERSION_CEILING_BYTES = 64 * 1024
PROBE_ENTRIES = (
    "format=format_name,start_time,duration"
    ":stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,"
    "start_time,duration"
    ":stream_disposition=attached_pic"
    ":stream_side_data=rotation"
)
VERSION_PATTERN = re.compile(r"ffmpeg version n?(\d+)\.(\d+)")

_version_lock = threading.Lock()
_versions: dict[str, tuple[int, int] | None] = {}


@dataclass(frozen=True, slots=True)
class VideoInfo:
    """What a video file holds, as a viewer sees it.

    `width` and `height` are display dimensions: a stream stored with 90 or 270 degree rotation
    reports them swapped. `start_s` is the first timestamp in the file, which is not always 0.
    `fps` is the larger of the stream's nominal and average rates. `is_constant_rate` holds when
    the two are equal and the average comes from a frame count in the container's index.
    `video_stream` and `audio_stream` are the stream indexes a read decodes; `audio_stream` is
    None when the file has no audio, and `audio_start_s` is where the audio stream starts.
    `duration_s` is None when neither the container nor the video stream states one.
    """

    duration_s: float | None
    width: int
    height: int
    fps: float
    start_s: float
    rotation: int
    codec: str = ""
    container: str = ""
    is_constant_rate: bool = False
    video_stream: int = 0
    audio_stream: int | None = None
    audio_start_s: float = 0.0

    @property
    def end_s(self) -> float | None:
        """Time in seconds where the file ends; None when its duration is unknown."""
        return None if self.duration_s is None else self.start_s + self.duration_s

    @property
    def has_audio(self) -> bool:
        """Whether the file has an audio stream."""
        return self.audio_stream is not None


def find_tool(name: str) -> str | None:
    """Path of `name` (`ffmpeg` or `ffprobe`) on PATH, which includes the tools Hermes manages."""
    return shutil.which(name)


def probe(path: Path, ffprobe: str) -> VideoInfo:
    """Metadata of the video file at `path`; raises ValueError naming it when it is not one."""
    command = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        PROBE_ENTRIES,
        str(path),
    ]
    stdout, _ = run(
        command, limit_bytes=PROBE_CEILING_BYTES, timeout_s=PROBE_TIMEOUT_S, label=str(path)
    )
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} could not be read: ffprobe gave no metadata") from error
    streams = report.get("streams", [])
    video = next((s for s in streams if is_main_video(s)), None)
    if video is None:
        raise ValueError(f"{path} has no video stream")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    file_format = report.get("format", {})
    start_s = float(file_format.get("start_time") or 0.0)
    rotation = stream_rotation(video)
    width, height = int(video["width"]), int(video["height"])
    if rotation in {90, 270}:
        width, height = height, width
    container = str(file_format.get("format_name") or "")
    return VideoInfo(
        duration_s=duration(file_format, video, container, start_s),
        width=width,
        height=height,
        fps=frame_rate(video),
        start_s=start_s,
        rotation=rotation,
        codec=str(video.get("codec_name") or ""),
        container=container,
        is_constant_rate=is_constant_rate(video),
        video_stream=int(video["index"]),
        audio_stream=None if audio is None else int(audio["index"]),
        audio_start_s=start_s if audio is None else float(audio.get("start_time") or start_s),
    )


def is_main_video(stream: dict[str, object]) -> bool:
    """Whether `stream` is video and not a cover image attached to the file."""
    disposition = stream.get("disposition") or {}
    return stream.get("codec_type") == "video" and not disposition.get("attached_pic")


def duration(
    file_format: dict[str, object], video: dict[str, object], container: str, start_s: float
) -> float | None:
    """Length of the file in seconds, or None when neither it nor its video stream states one.

    ffmpeg writes a Matroska segment duration that counts from time 0, so for a file whose
    timestamps start later, the stated duration is the time where the file ends.
    """
    stated_s = _seconds(file_format.get("duration")) or _seconds(video.get("duration"))
    if stated_s is None:
        return None
    if "matroska" in container and stated_s > start_s > 0:
        return stated_s - start_s
    return stated_s


def _seconds(value: object) -> float | None:
    """A positive time from ffprobe's JSON, which writes N/A or nothing when there is none."""
    try:
        seconds = float(value)
    except TypeError, ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def stream_rotation(video: dict[str, object]) -> int:
    """Display rotation of a video stream in degrees, 0, 90, 180 or 270."""
    for side_data in video.get("side_data_list") or []:
        if isinstance(side_data, dict) and "rotation" in side_data:
            return round(float(side_data["rotation"])) % 360
    return 0


def frame_rate(video: dict[str, object]) -> float:
    """The larger of a video stream's nominal and average frames per second; 0 when unknown."""
    rates = [rate for key in ("r_frame_rate", "avg_frame_rate") if (rate := _rate(video, key))]
    return float(max(rates, default=0))


def is_constant_rate(video: dict[str, object]) -> bool:
    """Whether every frame of a stream lasts the same time, as far as the container shows.

    Matroska reports a nominal average rate and no frame count, so a stream without
    `nb_frames` is not taken as constant.
    """
    nominal, average = _rate(video, "r_frame_rate"), _rate(video, "avg_frame_rate")
    frame_count = str(video.get("nb_frames") or "0")
    return (
        nominal is not None and nominal == average and frame_count.isdigit() and frame_count != "0"
    )


def _rate(video: dict[str, object], key: str) -> Fraction | None:
    """The rate `key` of a stream as a fraction, or None when it is missing or zero."""
    numerator, _, denominator = str(video.get(key) or "0/0").partition("/")
    if not (numerator.isdigit() and denominator.isdigit()) or "0" in {numerator, denominator}:
        return None
    return Fraction(int(numerator), int(denominator))


def ffmpeg_version(ffmpeg: str) -> tuple[int, int] | None:
    """Major and minor version of the ffmpeg at `ffmpeg`, read once per path; None when unknown."""
    with _version_lock:
        if ffmpeg not in _versions:
            stdout, _ = run(
                [ffmpeg, "-version"],
                limit_bytes=VERSION_CEILING_BYTES,
                timeout_s=VERSION_TIMEOUT_S,
                label="ffmpeg -version",
            )
            _versions[ffmpeg] = parse_version(stdout.decode("utf-8", errors="replace"))
        return _versions[ffmpeg]


def parse_version(text: str) -> tuple[int, int] | None:
    """Major and minor version from `ffmpeg -version` output; None for a build without one."""
    match = VERSION_PATTERN.search(text)
    return None if match is None else (int(match[1]), int(match[2]))
