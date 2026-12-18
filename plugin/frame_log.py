"""What the log of a frame process says: frame times, their time base, packets and filter errors."""

import re

from .seek_failure import INPUT_LOG_PREFIX

# A line starts after a newline, or after the carriage return that ends a progress line.
LINE_START = r"(?:^|\r)"
ADDRESS = r" @ (?:0x)?[0-9a-fA-F]+\] "
SHOWINFO_PREFIX = LINE_START + r"\[Parsed_showinfo_\d+" + ADDRESS
# `showinfo` writes this line when its input is set up, before any frame reaches it.
SHOWINFO_TIME_BASE = re.compile(SHOWINFO_PREFIX + r"config in time_base: (\d+)/(\d+)", re.MULTILINE)
SHOWINFO_PATTERN = re.compile(
    SHOWINFO_PREFIX + r"n:\s*\d+ pts:\s*(-?\d+) pts_time:(\S+)", re.MULTILINE
)
# What ffmpeg writes at the verbose level in its final statistics, for each input stream it used;
# 6.1 and later write it under the input's log name.
PACKETS_READ_PATTERN = re.compile(
    rf"{LINE_START}(?:{INPUT_LOG_PREFIX})? *Input stream #\d+:\d+ \(video\): (\d+) packets read",
    re.MULTILINE,
)
# What ffmpeg logs under a filter's name when the filter cannot be set up; the filter may log why
# on a line before it.
FILTER_FAILURE_PATTERN = re.compile(
    LINE_START
    + r"\[([^\]\r\n]+)"
    + ADDRESS
    + r"(Failed to configure (?:input|output) pad on [^\r\n]*)",
    re.MULTILINE,
)
# The log name a line can start with, such as `[vf#0:0 @ 0x1] `; ffmpeg before 8.0 writes the next
# two lines without one.
LOG_PREFIX = r"(?:\[[^\]\r\n]+" + ADDRESS + r")?"
# What ffmpeg 6.1 and later log when no frame reached the filters and setting them up at the end
# of the input failed. From 7.0 that set-up uses the stream's stored size without its display
# rotation, so a crop of a rotated video can fail there that fits every frame.
FILTERS_FAILED_AT_END = re.compile(
    LINE_START + LOG_PREFIX + r"Error initializing filters!", re.MULTILINE
)
# What ffmpeg logs when no frame reached the filters and it could not determine the pixel format
# of the input from the stream either.
UNKNOWN_FORMAT_PATTERN = re.compile(
    LINE_START + LOG_PREFIX + r"(Cannot determine format of input [^\r\n]*)", re.MULTILINE
)
# What ffmpeg logs when it stops because too large a share of a stream's packets failed to decode;
# the line starts with the log names of the input stream and the decoder, or with none.
DECODE_ERROR_RATE_PATTERN = re.compile(
    LINE_START + r"(?:\[[^\]\r\n]+\] )*(Decode error rate \S+ exceeds maximum \S+)", re.MULTILINE
)


def frame_times(stderr: str) -> list[float]:
    """Time of each frame `showinfo` reported in ffmpeg's `stderr`, in seconds.

    Times come from each frame's pts and the filter's time base, which keep full precision;
    `pts_time` is used when the time base line is missing.
    """
    matches = SHOWINFO_PATTERN.findall(stderr)
    time_base = showinfo_time_base(stderr)
    if time_base is None:
        return [float(pts_time) for _, pts_time in matches]
    numerator, denominator = time_base
    return [int(pts) * numerator / denominator for pts, _ in matches]


def showinfo_time_base(stderr: str) -> tuple[int, int] | None:
    """The numerator and denominator of the `showinfo` time base in `stderr`; None when absent."""
    match = SHOWINFO_TIME_BASE.search(stderr)
    if match is None or "0" in {match[1], match[2]}:
        return None
    return int(match[1]), int(match[2])


def has_packets(stderr: str) -> bool:
    """Whether ffmpeg's `stderr` reports a packet read from a video stream, or reports no count."""
    counts = PACKETS_READ_PATTERN.findall(stderr)
    return not counts or any(int(count) > 0 for count in counts)


def filter_failure(stderr: str) -> str | None:
    """Why ffmpeg could not set up a filter before `showinfo`, from its `stderr`; None otherwise.

    The reason is the last line the failed filter logged before the failure, such as a crop or
    scale whose size is 0 px. `showinfo` is the last filter of the chain and logs its time base
    once its input is set up, so a failure before that line is one of the filters before it.
    """
    failure = FILTER_FAILURE_PATTERN.search(stderr)
    if failure is None or SHOWINFO_TIME_BASE.search(stderr):
        return None
    name = re.escape(failure[1])
    filter_line = re.compile(LINE_START + rf"\[{name}" + ADDRESS + r"([^\r\n]+)", re.MULTILINE)
    reasons = filter_line.findall(stderr, 0, failure.start())
    return reasons[-1] if reasons else failure[2]
