"""Tests for finding ffmpeg's report of a failed input seek."""

from pathlib import Path

import pytest
from freerun.plugin.seek_failure import SeekFailedError, check_seek

PATH = Path("/videos/clip.vob")


@pytest.mark.parametrize(
    "line",
    [
        "[in#0/mpeg @ 000001f7ccc02a40] could not seek to position 5.528",
        "[in#1/mov,mp4,m4a,3gp,3g2,mj2 @ 0x55d5c0e4a8c0] could not seek to position 5.528",
        f"{PATH}: could not seek to position 5.528",
    ],
    ids=["ffmpeg 6.1 and later, Windows", "ffmpeg 6.1 and later, POSIX", "ffmpeg 5.1 and 6.0"],
)
def test_a_failed_seek_is_found(line: str) -> None:
    stderr = f"Input #0, mpeg, from '{PATH}':\n{line}\n"
    with pytest.raises(SeekFailedError, match=r"^ffmpeg could not seek to position 5\.528$"):
        check_seek(stderr, PATH)


def test_a_failed_seek_after_a_progress_line_is_found() -> None:
    stderr = (
        "frame=    0 fps=0.0 q=0.0 size=       0KiB\r"
        "[in#0/flv @ 0x1] could not seek to position 0.044\n"
    )
    with pytest.raises(SeekFailedError):
        check_seek(stderr, PATH)


@pytest.mark.parametrize(
    "stderr",
    [
        "  Metadata:\n    title           : could not seek to position 1.0\n",
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/videos/could not seek to position 1.0.mp4':\n",
        "/videos/other.vob: could not seek to position 5.528\n",
        "    title           : [in#0/flv @ 0x1] could not seek to position 1.0\n",
    ],
    ids=["title", "file name", "another input", "log prefix in a title"],
)
def test_the_words_outside_a_seek_report_are_not_a_failed_seek(stderr: str) -> None:
    check_seek(stderr, PATH)
