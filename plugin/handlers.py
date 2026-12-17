"""Tool handlers for reads from video files."""

import dataclasses
import json
import logging
import time
from pathlib import Path

from .budget import Limits, fit_request, fit_result
from .probe import find_tool, probe
from .read_request import parse_read_args
from .results import to_envelope
from .route import RouteTable
from .settings import Settings
from .video_file import READ_TIMEOUT_S, file_span, read_video_file

logger = logging.getLogger(__name__)

NO_LIVE_RECORDING = (
    "No live recording is running. Pass the absolute path of a video file as `source`."
)
# Failures a read can meet: bad arguments and unreadable files raise ValueError, a child process
# that cannot start raises OSError, and one that runs past its deadline raises
# ProcessTimeoutError, a ValueError.
READ_ERRORS = (ValueError, OverflowError, OSError)


class FileTools:
    """`freerun_metadata` and `freerun_read` for video files.

    Handlers never raise: a bad argument or an unreadable file becomes an error the model reads.
    """

    def __init__(self, settings: Settings, routes: RouteTable, limits: Limits) -> None:
        self._settings = settings
        self._routes = routes
        self._limits = dataclasses.replace(
            limits, max_frames=min(limits.max_frames, settings.max_frames_per_read)
        )

    def metadata(self, args: dict[str, object], **_: object) -> str:
        """Describe the video file named by `source`."""
        try:
            info = probe(video_path(args), required_tool("ffprobe"))
        except READ_ERRORS as error:
            return failure(args, error)
        return json.dumps(
            {
                "source": args["source"],
                "start_s": info.start_s,
                "end_s": info.end_s,
                "duration_s": info.duration_s,
                "width": info.width,
                "height": info.height,
                "fps": info.fps,
                "has_audio": info.has_audio,
            }
        )

    def read(self, args: dict[str, object], **context: object) -> dict[str, object] | str:
        """Frames and audio of a range of the video file named by `source`.

        The probe and every process of the read finish within `READ_TIMEOUT_S` of the call.
        """
        deadline_s = time.monotonic() + READ_TIMEOUT_S
        try:
            path = video_path(args)
            ffprobe = required_tool("ffprobe")
            info = probe(path, ffprobe, deadline_s=deadline_s)
            request, notes = parse_read_args(
                args,
                self._settings,
                recording_span_s=file_span(path, info),
                capture_fps=info.fps,
                frame_size=(info.width, info.height),
            )
            route = self._routes.route_for(str(context.get("session_id") or ""))
            request, fit_notes = fit_request(request, route, self._limits)
            ffmpeg = required_tool("ffmpeg")
            result = read_video_file(
                path, request, ffmpeg, ffprobe=ffprobe, info=info, deadline_s=deadline_s
            )
        except READ_ERRORS as error:
            return failure(args, error)
        result = dataclasses.replace(result, notes=(*notes, *fit_notes, *result.notes))
        return to_envelope(fit_result(result, self._limits), str(args["source"]))


def video_path(args: dict[str, object]) -> Path:
    """The existing video file named by `args["source"]`."""
    source = args.get("source")
    if not isinstance(source, str) or source in {"", "live"}:
        raise ValueError(NO_LIVE_RECORDING)
    path = Path(source).expanduser()
    if not path.is_absolute():
        raise ValueError(f"source must be an absolute path, got {source!r}")
    if not path.is_file():
        raise ValueError(f"{path} does not exist or is not a file")
    return path


def required_tool(name: str) -> str:
    """Path of ffmpeg or ffprobe, or ValueError saying it is missing."""
    path = find_tool(name)
    if path is None:
        raise ValueError(f"{name} was not found; install ffmpeg or put it on PATH")
    return path


def failure(args: dict[str, object], error: Exception) -> str:
    """The tool error for `error`: its message for a ValueError, else what failed and why."""
    if isinstance(error, ValueError):
        return error_result(str(error))
    logger.warning("freerun read of %s failed: %s", args.get("source"), error)
    return error_result(f"reading {args.get('source')} failed: {error}")


def error_result(message: str) -> str:
    """A tool error the model can read and act on."""
    return json.dumps({"error": message})
