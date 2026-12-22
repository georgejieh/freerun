"""Locating ffmpeg and ffprobe, and reading a video file's stream metadata."""

import json
import math
import re
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .process import ProcessTimeoutError, run
from .programs import find_program

PROBE_TIMEOUT_S = 30.0
PROBE_CEILING_BYTES = 1024 * 1024
VERSION_CEILING_BYTES = 64 * 1024
PROBE_ENTRIES = (
    "format=format_name,start_time,duration"
    ":stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,"
    "start_time,duration"
    ":stream_disposition=attached_pic"
    ":stream_side_data=rotation,displaymatrix"
)
VERSION_PATTERN = re.compile(r"ffmpeg version n?(\d+)\.(\d+)")
DISPLAY_MATRIX_SIZE = 9
# The display matrix holds 16.16 fixed-point numbers in its first two columns.
FIXED_POINT_ONE = 1 << 16

_version_lock = threading.Lock()
_versions: dict[str, tuple[int, int] | None] = {}


@dataclass(frozen=True, slots=True)
class VideoInfo:
    """What a video file holds, as a viewer sees it.

    `width` and `height` are display dimensions: a stream stored with 90 or 270 degree rotation
    reports them swapped. `start_s` is the first timestamp in the file, which is not always 0.
    `fps` is the larger of the stream's nominal and average rates, and `average_fps` the average
    rate, 0 when unknown.
    `video_stream` and `audio_stream` are the stream indexes a read decodes; `audio_stream` is
    None when the file has no audio. `video_start_s` and `audio_start_s` are where those streams
    start; each is `start_s` when ffprobe states none.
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
    video_stream: int = 0
    audio_stream: int | None = None
    video_start_s: float = 0.0
    audio_start_s: float = 0.0
    average_fps: float = 0.0

    @property
    def end_s(self) -> float | None:
        """Time in seconds where the file ends; None when its duration is unknown."""
        return None if self.duration_s is None else self.start_s + self.duration_s

    @property
    def has_audio(self) -> bool:
        """Whether the file has an audio stream."""
        return self.audio_stream is not None


def find_tool(name: str) -> str | None:
    """Path of `name` (`ffmpeg` or `ffprobe`) on PATH, which includes the tools Hermes manages.

    The current folder is never searched; see `find_program`.
    """
    return find_program(name)


def probe(path: Path, ffprobe: str, *, deadline_s: float | None = None) -> VideoInfo:
    """Metadata of the video file at `path`; raises ValueError naming it when it is not one.

    ffprobe must finish by `deadline_s`, a `time.monotonic` time, or within `PROBE_TIMEOUT_S`
    when it is None.
    """
    if deadline_s is None:
        deadline_s = time.monotonic() + PROBE_TIMEOUT_S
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
        command, limit_bytes=PROBE_CEILING_BYTES, deadline_s=deadline_s, label=str(path)
    )
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} could not be read: ffprobe gave no metadata") from error
    return video_info(report, path)


def video_info(report: dict[str, object], path: Path) -> VideoInfo:
    """What the ffprobe JSON `report` on `path` says the file holds; ValueError without video."""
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
        video_stream=int(video["index"]),
        audio_stream=None if audio is None else int(audio["index"]),
        video_start_s=float(video.get("start_time") or start_s),
        audio_start_s=start_s if audio is None else float(audio.get("start_time") or start_s),
        average_fps=float(_fraction(video, "avg_frame_rate") or 0),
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
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def stream_rotation(video: dict[str, object]) -> int:
    """Counterclockwise display rotation of a video stream in whole degrees from 0 to 359.

    ffmpeg rounds the angle of the stream's display matrix half away from zero, and turns the
    frames when that gives 90 or 270, either way. ffprobe's `rotation` field truncates the
    angle, so the angle comes from the matrix, and from that field only when ffprobe gives no
    matrix or a matrix this cannot read. An entry with neither gives 0.
    """
    for side_data in video.get("side_data_list") or []:
        if not isinstance(side_data, dict):
            continue
        if "displaymatrix" in side_data:
            angle = _matrix_angle(str(side_data["displaymatrix"]))
            if angle is None:
                angle = float(side_data.get("rotation", 0))
        elif "rotation" in side_data:
            angle = float(side_data["rotation"])
        else:
            continue
        return int(math.copysign(math.floor(abs(angle) + 0.5), angle)) % 360
    return 0


def _matrix_angle(text: str) -> float | None:
    """The counterclockwise angle in degrees of ffprobe's `displaymatrix` text.

    The text holds nine numbers after line offsets, three to a line. The angle is computed as
    `av_display_rotation_get` computes it. It is None for a text that does not hold nine numbers,
    and 0 for a matrix with a column of zeros, which `av_display_rotation_get` gives no angle and
    ffmpeg does not turn.
    """
    try:
        values = [
            int(number) for line in text.splitlines() for number in line.split(":")[-1].split()
        ]
    except ValueError:
        return None
    if len(values) != DISPLAY_MATRIX_SIZE:
        return None
    a, b, _, c, d = (value / FIXED_POINT_ONE for value in values[:5])
    scale_x, scale_y = math.hypot(a, c), math.hypot(b, d)
    if scale_x == 0 or scale_y == 0:
        return 0.0
    return -(math.atan2(b / scale_y, a / scale_x) * 180 / math.pi)


def frame_rate(video: dict[str, object]) -> float:
    """The larger of a video stream's nominal and average frames per second; 0 when unknown."""
    rates = [rate for key in ("r_frame_rate", "avg_frame_rate") if (rate := _fraction(video, key))]
    return float(max(rates, default=0))


def _fraction(video: dict[str, object], key: str) -> Fraction | None:
    """The fraction `key` of a stream, a rate or a time base, or None when it is missing or zero."""
    numerator, _, denominator = str(video.get(key) or "0/0").partition("/")
    if not (numerator.isdigit() and denominator.isdigit()) or "0" in {numerator, denominator}:
        return None
    return Fraction(int(numerator), int(denominator))


def ffmpeg_version(ffmpeg: str, *, deadline_s: float) -> tuple[int, int] | None:
    """Major and minor version of the ffmpeg at `ffmpeg`, read once per path; None when unknown.

    The lookup, and the wait for another thread's lookup, end by `deadline_s`, a `time.monotonic`
    time, or raise ProcessTimeoutError.
    """
    if not _version_lock.acquire(timeout=max(0.0, deadline_s - time.monotonic())):
        raise ProcessTimeoutError(f"the version of {ffmpeg} could not be read in time")
    try:
        if ffmpeg not in _versions:
            stdout, _ = run(
                [ffmpeg, "-version"],
                limit_bytes=VERSION_CEILING_BYTES,
                deadline_s=deadline_s,
                label="ffmpeg -version",
            )
            _versions[ffmpeg] = parse_version(stdout.decode("utf-8", errors="replace"))
        return _versions[ffmpeg]
    finally:
        _version_lock.release()


def parse_version(text: str) -> tuple[int, int] | None:
    """Major and minor version from `ffmpeg -version` output; None for a build without one."""
    match = VERSION_PATTERN.search(text)
    return None if match is None else (int(match[1]), int(match[2]))
