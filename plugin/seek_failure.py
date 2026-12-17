"""ffmpeg's report that an input seek failed, after which it goes on reading and can exit with 0."""

import re
from pathlib import Path

SEEK_FAILED_MESSAGE = "could not seek to position"
# ffmpeg 6.1 and later write the report under the input's log name, `[in#N/<format> @ <address>]`;
# 5.1 and 6.0 write it after the input path and a colon. Either way it starts a line, after a
# newline or the carriage return that ends a progress line. Metadata lines start with spaces and
# other lines quote the path, so a title or file name holding the words does not match.
INPUT_LOG_PREFIX = r"\[in#\d+/[^\]\r\n]* @ (?:0x)?[0-9a-fA-F]+\] "


class SeekFailedError(ValueError):
    """ffmpeg could not seek to the input position it was given, so its output misses the range."""


def check_seek(stderr: str, path: Path) -> None:
    """Raise SeekFailedError when ffmpeg's `stderr` says its seek in the input `path` failed."""
    prefix = f"(?:{INPUT_LOG_PREFIX}|{re.escape(str(path))}: )"
    pattern = rf"(?:^|\r){prefix}({SEEK_FAILED_MESSAGE}[^\r\n]*)"
    match = re.search(pattern, stderr, re.MULTILINE)
    if match:
        raise SeekFailedError(f"ffmpeg {match[1]}")
