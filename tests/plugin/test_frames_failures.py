"""Tests for the logs of frame processes that fail or write no frame."""

import subprocess
from pathlib import Path

import pytest
from freerun.plugin.frames import NO_FRAME_ERROR, FrameDecode, collect_frames
from freerun.plugin.process import ProcessFailedError
from freerun.plugin.seek_failure import SeekFailedError
from media_reads import encoded, read_file, request

SHOWINFO_LINE = "[Parsed_showinfo_3 @ 0x1] n:   0 pts:      0 pts_time:0\n"
TIME_BASE_LINE = "[Parsed_showinfo_3 @ 0x1] config in time_base: 1/90000, frame_rate: 30/1\n"
# ffmpeg 7.0 and later after a read that set up its filters and wrote no frame.
NO_FRAME = f"{TIME_BASE_LINE}{NO_FRAME_ERROR}\n"
PATH = Path("clip.vob")
SEEK_FAILED_LINE = "[in#0/mpeg @ 000001f7ccc02a40] could not seek to position 5.528\n"
# The fake jobs below finish at once and ignore the deadline they are given.
DEADLINE_S = 0.0


class FailedJob:
    """A finished frame process that exited with an error after writing `stderr`."""

    def __init__(self, stderr: str) -> None:
        self.stderr = stderr

    def finish(self, _: float) -> tuple[bytes, str]:
        raise ProcessFailedError("clip.vob could not be read", self.stderr)


class FinishedJob:
    """A finished frame process that exited with code 0 after writing `stdout` and `stderr`."""

    def __init__(self, stderr: str, stdout: bytes = b"") -> None:
        self.stderr = stderr
        self.stdout = stdout

    def finish(self, _: float) -> tuple[bytes, str]:
        return self.stdout, self.stderr


def test_a_range_without_a_frame_gives_no_frames() -> None:
    job = FailedJob(NO_FRAME)
    assert collect_frames(job, PATH, deadline_s=DEADLINE_S) == FrameDecode(())


NONE_READ = "[in#0/avi @ 0x1]   Input stream #0:0 (video): 0 packets read (0 bytes); \n"
THREE_READ = "[in#0/avi @ 0x1]   Input stream #0:1 (video): 3 packets read (9 bytes); \n"


@pytest.mark.parametrize(
    "summary",
    [NONE_READ, "  Input stream #0:0 (video): 0 packets read (0 bytes); 0 frames decoded; \n"],
    ids=["ffmpeg 6.1 and later", "ffmpeg 6.0"],
)
def test_a_process_that_read_no_packet_says_so(summary: str) -> None:
    job = FailedJob(f"{NO_FRAME}{summary}")
    assert not collect_frames(job, PATH, deadline_s=DEADLINE_S).has_packets


def test_a_process_that_exits_without_an_error_after_reading_no_packet_says_so() -> None:
    # ffmpeg can exit with 0 after a read that writes no frame.
    assert not collect_frames(FinishedJob(NONE_READ), PATH, deadline_s=DEADLINE_S).has_packets


def test_packets_of_an_audio_stream_do_not_count_as_video_packets() -> None:
    # ffmpeg 5.1 and 6.0 count the packets of every stream of the input, mapped or not.
    audio_read = "  Input stream #0:1 (audio): 3 packets read (9 bytes); \n"
    job = FailedJob(f"{NO_FRAME}{NONE_READ}{audio_read}")
    assert not collect_frames(job, PATH, deadline_s=DEADLINE_S).has_packets


def test_the_frames_written_carry_the_time_base_of_their_times() -> None:
    stderr = (
        "[Parsed_showinfo_3 @ 0x1] config in time_base: 1/90000, frame_rate: 30/1\n"
        "[Parsed_showinfo_3 @ 0x1] n:   0 pts:   3000 pts_time:0.0333333\n"
    )
    job = FinishedJob(stderr, stdout=b"\xff\xd8\x00\xff\xd9")
    decode = collect_frames(job, PATH, deadline_s=DEADLINE_S)
    assert decode.time_base_s == 1 / 90000
    assert decode.first_s == 3000 / 90000


@pytest.mark.parametrize(
    "summary",
    [
        THREE_READ,
        NONE_READ + THREE_READ,
        "    title           : Input stream #0:0 (video): 0 packets read\n",
        "",
    ],
    ids=["read", "one stream read", "title", "no count"],
)
def test_a_process_that_read_a_packet_or_gave_no_count_has_packets(summary: str) -> None:
    job = FailedJob(f"{NO_FRAME}{summary}")
    assert collect_frames(job, PATH, deadline_s=DEADLINE_S).has_packets


@pytest.mark.parametrize(
    "stderr",
    [
        "Error while decoding stream #0:0\n",
        f"{TIME_BASE_LINE}{SHOWINFO_LINE}{NO_FRAME_ERROR}\n",
        f"{NO_FRAME_ERROR}\n",
    ],
    ids=["decoding error", "frames written", "filters not set up"],
)
def test_a_frame_process_that_fails_is_an_error(stderr: str) -> None:
    with pytest.raises(ProcessFailedError):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


def test_a_filter_failure_before_the_first_frame_is_an_error_with_its_reason() -> None:
    stderr = (
        "[Parsed_scale_3 @ 0x1] Rescaled dimensions 128x0 are invalid, output dimensions must be "
        "positive.\n"
        "[Parsed_scale_3 @ 0x1] Failed to configure output pad on Parsed_scale_3\n"
        "[vf#0:0 @ 0x2] Error reinitializing filters!\n"
        f"[vost#0:0/mjpeg @ 0x3] [enc:mjpeg @ 0x4] {NO_FRAME_ERROR}\n"
        "Conversion failed!\n"
    )
    message = "clip.vob could not be read at this crop and size: Rescaled dimensions 128x0"
    with pytest.raises(ProcessFailedError, match=message) as failure:
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)
    assert failure.value.stderr == stderr


# What ffmpeg 9.0 logs when a crop that fits the frames of a rotated video fails on the stream's
# stored size, which it uses when no frame reached the filters.
FAILED_AT_END = (
    "[Parsed_crop_2 @ 0x1] Invalid too big or non positive size for width '640' or height '0'\n"
    "[Parsed_crop_2 @ 0x1] Failed to configure input pad on Parsed_crop_2\n"
    "[vf#0:0 @ 0x2] Error initializing filters!\n"
    f"[vost#0:0/mjpeg @ 0x3] [enc:mjpeg @ 0x4] {NO_FRAME_ERROR}\n"
)


@pytest.mark.parametrize(
    "stderr",
    [FAILED_AT_END, FAILED_AT_END.replace("[vf#0:0 @ 0x2] ", "")],
    ids=["ffmpeg 8.0 and later", "ffmpeg 6.1 to 7.1"],
)
def test_filters_that_fail_with_no_frame_to_set_them_up_give_no_frames(stderr: str) -> None:
    decode = collect_frames(FailedJob(f"{stderr}{NONE_READ}"), PATH, deadline_s=DEADLINE_S)
    assert decode == FrameDecode((), has_packets=False)


def test_a_filter_failure_on_a_frame_is_an_error_whatever_a_title_says() -> None:
    title = "    title           : Error initializing filters!\n"
    stderr = f"{title}{FAILED_AT_END.replace('initializing', 'reinitializing')}"
    with pytest.raises(ProcessFailedError, match="at this crop and size: Invalid too big"):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


def test_a_video_of_unknown_format_with_no_frame_is_an_error_that_says_so() -> None:
    stderr = (
        "[vist#0:0/h264 @ 0x1] [dec:h264 @ 0x2] Decoding error: Invalid data found when "
        "processing input\n"
        "[vf#0:0 @ 0x3] Cannot determine format of input 0:0 after EOF\n"
        f"[vost#0:0/mjpeg @ 0x4] [enc:mjpeg @ 0x5] {NO_FRAME_ERROR}\n"
        "Conversion failed!\n"
    )
    message = (
        "clip.vob could not be read: no video frame reached the filters, and ffmpeg could not "
        "determine the video's pixel format: Cannot determine format of input 0:0 after EOF$"
    )
    with pytest.raises(ProcessFailedError, match=message) as failure:
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)
    assert failure.value.stderr == stderr


@pytest.mark.parametrize(
    "line",
    [
        "Cannot determine format of input 0:0 after EOF",
        "Cannot determine format of input stream 0:0 after EOF",
    ],
    ids=["ffmpeg 7.0 and 7.1", "ffmpeg 5.1 to 6.1"],
)
def test_an_unknown_format_is_found_in_the_line_ffmpeg_before_8_0_writes(line: str) -> None:
    stderr = f"{line}\nError marking filters as finished\nConversion failed!\n"
    with pytest.raises(ProcessFailedError, match=f"pixel format: {line}$"):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


def test_a_title_that_holds_the_unknown_format_line_is_not_a_failure_to_name() -> None:
    stderr = "    title           : Cannot determine format of input 0:0 after EOF\n"
    with pytest.raises(ProcessFailedError, match=r"^clip\.vob could not be read$"):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


def test_filters_that_fail_with_no_frame_give_no_frames_without_an_encoder_line() -> None:
    # ffmpeg 6.1 logs no encoder line after the filters fail to set up.
    stderr = (
        "[Parsed_crop_1 @ 0x1] Invalid too big or non positive size for width '160'\n"
        "[Parsed_crop_1 @ 0x1] Failed to configure input pad on Parsed_crop_1\n"
        "Error initializing filters!\n"
        "Error marking filters as finished\n"
    )
    assert collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S) == FrameDecode(())


@pytest.mark.parametrize(
    "failure",
    [FAILED_AT_END.replace("initializing", "reinitializing"), FAILED_AT_END],
    ids=["on a frame", "with no frame"],
)
def test_a_failed_seek_is_found_before_a_filter_failure(failure: str) -> None:
    job = FailedJob(f"{SEEK_FAILED_LINE}{failure}")
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_frames(job, PATH, deadline_s=DEADLINE_S)


def test_a_failed_seek_is_not_read_as_a_range_without_frames() -> None:
    job = FailedJob(f"{SEEK_FAILED_LINE}{NO_FRAME_ERROR}\n")
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_frames(job, PATH, deadline_s=DEADLINE_S)


def test_a_failed_seek_is_found_when_ffmpeg_exits_without_an_error() -> None:
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_frames(FinishedJob(SEEK_FAILED_LINE), PATH, deadline_s=DEADLINE_S)


RATE_LINE = "Decode error rate 0.909091 exceeds maximum 0.666667"


@pytest.mark.parametrize(
    "line",
    [
        f"[vist#0:0/mjpeg @ 0x1] [dec:mjpeg @ 0x2] {RATE_LINE}",
        f"[vist#0:0/mjpeg @ 0x1] {RATE_LINE}",
        RATE_LINE,
    ],
    ids=["ffmpeg 7.0 and later", "ffmpeg 6.1", "ffmpeg before 6.1"],
)
def test_too_many_undecodable_frames_are_an_error_that_gives_the_rate(line: str) -> None:
    stderr = (
        "[mjpeg @ 0x3] No JPEG data found in image\n"
        "[vist#0:0/mjpeg @ 0x1] [dec:mjpeg @ 0x2] Error submitting packet to decoder\n"
        f"{TIME_BASE_LINE}{line}\nConversion failed!\n"
    )
    message = (
        r"^clip\.vob could not be read: too many frames could not be decoded: "
        r"Decode error rate 0\.909091 exceeds maximum 0\.666667$"
    )
    with pytest.raises(ProcessFailedError, match=message) as failure:
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)
    assert failure.value.stderr == stderr


def test_a_title_that_holds_the_decode_error_rate_line_is_not_a_failure_to_name() -> None:
    stderr = "    title           : Decode error rate 0.9 exceeds maximum 0.666667\n"
    with pytest.raises(ProcessFailedError, match=r"^clip\.vob could not be read$"):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


def test_a_decode_error_rate_that_stays_in_range_is_not_a_failure_to_name() -> None:
    stderr = "[vist#0:0/mjpeg @ 0x1] [dec:mjpeg @ 0x2] Decode error rate 0.5\n"
    with pytest.raises(ProcessFailedError, match=r"^clip\.vob could not be read$"):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


MJPEG = ("-c:v", "mjpeg")
ENTRIES = ("-show_entries", "packet=pts_time,pos,size")


def zeroed_packets(path: Path, before_s: float, ffprobe: str) -> None:
    """Zeroes the data of the video packets of `path` that start before `before_s`."""
    listing = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "csv=p=0", *ENTRIES, str(path)],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    data = bytearray(path.read_bytes())
    for row in listing.split():
        pts_s, position, size = row.split(",")[:3]
        if float(pts_s) < before_s:
            data[int(position) : int(position) + int(size)] = bytes(int(size))
    path.write_bytes(data)


@pytest.mark.media
def test_a_range_of_undecodable_frames_is_an_error_that_gives_the_rate(
    ffmpeg: str, ffprobe: str, tmp_path: Path
) -> None:
    clip = encoded(
        ffmpeg, tmp_path / "zeroed.mov", "testsrc2=size=160x120:rate=10:duration=6", MJPEG
    )
    zeroed_packets(clip, 4.0, ffprobe)
    decode = [ffmpeg, "-v", "error", "-ss", "2", "-t", "0.5", "-i", str(clip), "-f", "null", "-"]
    log = subprocess.run(decode, capture_output=True, text=True, check=False).stderr
    if "Decode error rate" not in log:
        pytest.skip("this ffmpeg build decodes the zeroed packets without stopping")
    with pytest.raises(ProcessFailedError, match="too many frames could not be decoded: Decode"):
        read_file(clip, request(2.0, 2.5, fps=10.0), ffmpeg, ffprobe=ffprobe)
