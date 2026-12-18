"""Tests for reading the log of a frame process."""

import pytest
from freerun.plugin.frame_log import filter_failure, frame_times

TIME_BASE_LINE = (
    "[Parsed_showinfo_4 @ 000001c713004cc0] config in time_base: 1/10240, frame_rate: 10/1\n"
)
# Lines ffmpeg 9.0.1 writes when `scale` rounds the height of a 320x2 crop at size 128 to 0 px.
SCALE_FAILURE = (
    "[Parsed_scale_3 @ 0000024f247673c0] Rescaled dimensions 128x0 are invalid, output "
    "dimensions must be positive.\n"
    "[Parsed_scale_3 @ 0000024f247673c0] Failed to configure output pad on Parsed_scale_3\n"
    "[vf#0:0 @ 0000024f22690dc0] Error reinitializing filters!\n"
    "[vost#0:0/mjpeg @ 0000024f226905c0] [enc:mjpeg @ 0000024f2268e580] Could not open encoder "
    "before EOF\n"
    "Conversion failed!\n"
)
# Lines ffmpeg 8.1.2 writes at the verbose level when `crop` keeps 0 px of 4:1:0 video, with a line
# of another thread between the reason and the failure.
CROP_FAILURE = (
    "[Parsed_scale_1 @ 000001b670b08980] w:160 h:160 flags:'' interl:0\n"
    "[Parsed_crop_0 @ 000001b670b07540] w:320 h:240 sar:1/1 -> w:160 h:0 sar:1/1\n"
    "[Parsed_crop_0 @ 000001b670b07540] Invalid too big or non positive size for width '160' or "
    "height '0'\n"
    "[dec:svq1 @ 000001b670ad6940] Starting thread...\n"
    "[Parsed_crop_0 @ 000001b670b07540] Failed to configure input pad on Parsed_crop_0\n"
    "[vf#0:0 @ 000001b670ac67c0] Error reinitializing filters!\n"
)


def test_frame_times_read_exponents_without_a_time_base() -> None:
    line = "[Parsed_showinfo_3 @ 0x1] n:   0 pts:      1 pts_time:1.11111e-05 duration: 1"
    assert frame_times(line) == [1.11111e-05]


def test_frame_times_come_from_pts_and_the_time_base() -> None:
    stderr = (
        "[Parsed_showinfo_3 @ 000001fe6e35fa40] config in time_base: 1/90000, frame_rate: 30/1\n"
        "[Parsed_showinfo_3 @ 000001fe6e35fa40] n:   0 pts:3240126001 pts_time:36001.4\n"
    )
    assert frame_times(stderr) == [3240126001 / 90000]


def test_frame_times_ignore_lines_that_do_not_start_with_showinfo() -> None:
    stderr = (
        "    title           : x] n: 0 pts: 0 pts_time:99.5 \n"
        "[Parsed_showinfo_0 @ 0x1] n:   0 pts:      0 pts_time:0\n"
    )
    assert frame_times(stderr) == [0.0]


def test_frame_times_read_a_line_that_follows_a_progress_line() -> None:
    stderr = (
        "[Parsed_showinfo_2 @ 000001c9f829dac0] n:   0 pts:      0 pts_time:0\n"
        "frame=   30 fps=0.0 q=4.0 size=     567KiB time=00:00:00.00 elapsed=0:00:00.51    \r"
        "[Parsed_showinfo_2 @ 000001c9f829dac0] n:   1 pts:  15360 pts_time:0.5\n"
    )
    assert frame_times(stderr) == [0.0, 0.5]


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (
            SCALE_FAILURE,
            "Rescaled dimensions 128x0 are invalid, output dimensions must be positive.",
        ),
        (CROP_FAILURE, "Invalid too big or non positive size for width '160' or height '0'"),
    ],
    ids=["scale", "crop"],
)
def test_a_filter_that_could_not_be_set_up_gives_the_line_it_logged_last(
    stderr: str, reason: str
) -> None:
    assert filter_failure(stderr) == reason


def test_a_filter_failure_without_a_reason_gives_the_failure() -> None:
    stderr = "[Parsed_crop_0 @ 0x1] Failed to configure input pad on Parsed_crop_0\n"
    assert filter_failure(stderr) == "Failed to configure input pad on Parsed_crop_0"


@pytest.mark.parametrize(
    "stderr",
    [
        TIME_BASE_LINE + SCALE_FAILURE,
        "[vf#0:0 @ 0x1] Error while filtering: Invalid argument\n",
        "    title           : [Parsed_crop_0 @ 0x1] Failed to configure input pad on crop\n",
    ],
    ids=["filters set up", "no filter failure", "not at a line start"],
)
def test_a_log_without_a_filter_that_could_not_be_set_up_gives_no_failure(stderr: str) -> None:
    assert filter_failure(stderr) is None
