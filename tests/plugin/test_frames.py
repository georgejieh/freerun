"""Tests for reading the frames of a range."""

import base64
import math
import re
import struct
from pathlib import Path

import pytest
from freerun.plugin import video_file
from freerun.plugin.frames import (
    NO_FRAME_ERROR,
    FrameDecode,
    FramePlan,
    collect_frames,
    frame_times,
    frames_in_range,
    split_jpegs,
    start_frames,
)
from freerun.plugin.probe import probe
from freerun.plugin.process import ProcessFailedError
from freerun.plugin.results import Frame
from freerun.plugin.seek_failure import SeekFailedError
from media_reads import (
    FRAME_30_S,
    decode_stats,
    frame_commands,
    read_file,
    record_commands,
    request,
)

SOF_MARKERS = {0xC0, 0xC1, 0xC2}
SHOWINFO_LINE = "[Parsed_showinfo_3 @ 0x1] n:   0 pts:      0 pts_time:0\n"
PATH = Path("clip.vob")
SEEK_FAILED_LINE = "[in#0/mpeg @ 000001f7ccc02a40] could not seek to position 5.528\n"
# The fake jobs below finish at once and ignore the deadline they are given.
DEADLINE_S = 0.0
# `count.mp4` is MPEG-4 part 2 at 30 fps with ffmpeg's default keyframe interval of 12 frames.
COUNT_FPS = 30
COUNT_KEYFRAME_INTERVAL = 12


def jpeg_size(frame: Frame) -> tuple[int, int]:
    """Width and height from the start-of-frame marker of a base64 JPEG."""
    data = base64.b64decode(frame.jpeg_b64)
    position = 2
    while position < len(data):
        marker = data[position + 1]
        if marker in SOF_MARKERS:
            height, width = struct.unpack(">HH", data[position + 5 : position + 9])
            return width, height
        position += 2 + struct.unpack(">H", data[position + 2 : position + 4])[0]
    raise AssertionError("no start-of-frame marker")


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


def test_split_jpegs_separates_concatenated_images() -> None:
    first = b"\xff\xd8\x01\x02\xff\xd9"
    second = b"\xff\xd8\x03\xff\x00\xff\xd9"
    assert split_jpegs(first + second) == [first, second]


def test_split_jpegs_rejects_other_data() -> None:
    with pytest.raises(ValueError, match="JPEG"):
        split_jpegs(b"not an image")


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


def test_a_range_without_a_frame_gives_no_frames() -> None:
    job = FailedJob(f"{NO_FRAME_ERROR}\n")
    assert collect_frames(job, PATH, deadline_s=DEADLINE_S) == FrameDecode(())


NONE_READ = "[in#0/avi @ 0x1]   Input stream #0:0 (video): 0 packets read (0 bytes); \n"
THREE_READ = "[in#0/avi @ 0x1]   Input stream #0:1 (video): 3 packets read (9 bytes); \n"


@pytest.mark.parametrize(
    "summary",
    [NONE_READ, "  Input stream #0:0 (video): 0 packets read (0 bytes); 0 frames decoded; \n"],
    ids=["ffmpeg 6.1 and later", "ffmpeg 6.0"],
)
def test_a_process_that_read_no_packet_says_so(summary: str) -> None:
    job = FailedJob(f"{NO_FRAME_ERROR}\n{summary}")
    assert not collect_frames(job, PATH, deadline_s=DEADLINE_S).has_packets


def test_a_process_that_exits_without_an_error_after_reading_no_packet_says_so() -> None:
    # ffmpeg can exit with 0 after a read that writes no frame.
    assert not collect_frames(FinishedJob(NONE_READ), PATH, deadline_s=DEADLINE_S).has_packets


def test_packets_of_an_audio_stream_do_not_count_as_video_packets() -> None:
    # ffmpeg 5.1 and 6.0 count the packets of every stream of the input, mapped or not.
    audio_read = "  Input stream #0:1 (audio): 3 packets read (9 bytes); \n"
    job = FailedJob(f"{NO_FRAME_ERROR}\n{NONE_READ}{audio_read}")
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
    job = FailedJob(f"{NO_FRAME_ERROR}\n{summary}")
    assert collect_frames(job, PATH, deadline_s=DEADLINE_S).has_packets


@pytest.mark.parametrize(
    "stderr",
    ["Error while decoding stream #0:0\n", f"{SHOWINFO_LINE}{NO_FRAME_ERROR}\n"],
    ids=["decoding error", "frames written"],
)
def test_a_frame_process_that_fails_is_an_error(stderr: str) -> None:
    with pytest.raises(ProcessFailedError):
        collect_frames(FailedJob(stderr), PATH, deadline_s=DEADLINE_S)


def test_a_failed_seek_is_not_read_as_a_range_without_frames() -> None:
    job = FailedJob(f"{SEEK_FAILED_LINE}{NO_FRAME_ERROR}\n")
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_frames(job, PATH, deadline_s=DEADLINE_S)


def test_a_failed_seek_is_found_when_ffmpeg_exits_without_an_error() -> None:
    with pytest.raises(SeekFailedError, match=r"could not seek to position 5\.528"):
        collect_frames(FinishedJob(SEEK_FAILED_LINE), PATH, deadline_s=DEADLINE_S)


@pytest.mark.media
def test_frame_count_follows_fps(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["count.mp4"], request(0.0, 10.0, fps=2.0), ffmpeg, ffprobe=ffprobe)
    assert len(result.frames) == 20
    gaps = [b.t_s - a.t_s for a, b in zip(result.frames, result.frames[1:], strict=False)]
    assert gaps == pytest.approx([0.5] * 19, abs=FRAME_30_S)
    assert result.wav_b64 is None


@pytest.mark.media
@pytest.mark.parametrize(
    ("name", "span_s"),
    [("offset.mp4", (2.0, 2.5)), ("vfr.mkv", (2.0, 2.5)), ("count.mp4", (1.0, 1.5))],
)
def test_frame_timestamps_are_source_times(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, span_s: tuple[float, float]
) -> None:
    start_s, end_s = span_s
    result = read_file(media[name], request(start_s, end_s, fps=10.0), ffmpeg, ffprobe=ffprobe)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([start_s + 0.1 * i for i in range(5)], abs=FRAME_30_S)
    assert (result.start_s, result.end_s) == span_s


@pytest.mark.media
def test_vfr_frames_keep_their_source_spacing(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["vfr.mkv"], request(1.9, 2.4, fps=60.0), ffmpeg, ffprobe=ffprobe)
    times_s = [frame.t_s for frame in result.frames]
    assert times_s == pytest.approx([1.9, 1.933, 1.967, 2.0, 2.1, 2.2, 2.3], abs=0.01)


@pytest.mark.media
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("count.mp4", (320, 180)),
        ("portrait.mp4", (180, 320)),
        ("rotated.mp4", (180, 320)),
    ],
)
def test_long_edge_is_scaled_to_size(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, name: str, expected: tuple[int, int]
) -> None:
    result = read_file(media[name], request(0.0, 1.0, fps=1.0), ffmpeg, ffprobe=ffprobe)
    assert jpeg_size(result.frames[0]) == expected


@pytest.mark.media
def test_crop_halves_the_width_of_the_view(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    whole = read_file(
        media["count.mp4"], request(0.0, 1.0, fps=1.0, size=360), ffmpeg, ffprobe=ffprobe
    )
    half = read_file(
        media["count.mp4"],
        request(0.0, 1.0, fps=1.0, size=360, crop=(0.0, 0.0, 0.5, 1.0)),
        ffmpeg,
        ffprobe=ffprobe,
    )
    assert jpeg_size(whole.frames[0]) == (360, 202)
    assert jpeg_size(half.frames[0]) == (320, 360)


@pytest.mark.media
def test_each_step_gives_its_first_frame(media: dict[str, Path], ffmpeg: str, ffprobe: str) -> None:
    result = read_file(media["count.mp4"], request(0.0, 2.0, fps=7.0), ffmpeg, ffprobe=ffprobe)
    times = [round(frame.t_s * 30) for frame in result.frames]
    assert times == [math.ceil(k * 30 / 7 - 1e-9) for k in range(14)]


@pytest.mark.media
@pytest.mark.parametrize("fps", [10.0, 60.0])
def test_the_frame_just_before_the_range_end_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, fps: float
) -> None:
    result = read_file(media["loop60.avi"], request(0.5, 1.004, fps=fps), ffmpeg, ffprobe=ffprobe)
    assert result.frames[-1].t_s == pytest.approx(1.0)


@pytest.mark.media
@pytest.mark.parametrize("fps", [10.0, 60.0])
def test_a_frame_within_the_tolerance_before_the_range_is_read(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, fps: float
) -> None:
    path = media["vfr_mjpeg.mkv"]
    result = read_file(path, request(0.5005, 1.0, fps=fps), ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(0.5, abs=0.0001)


@pytest.mark.media
@pytest.mark.parametrize("fps", [2.0, 10.0])
def test_a_frame_at_the_tolerance_is_read_when_the_decode_starts_before_it(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, fps: float
) -> None:
    result = read_file(media["count.mp4"], request(0.501, 1.101, fps=fps), ffmpeg, ffprobe=ffprobe)
    assert result.frames[0].t_s == pytest.approx(0.5, abs=0.0001)


@pytest.mark.media
def test_a_read_that_starts_on_a_keyframe_decodes_from_that_keyframe(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_s, end_s = 2.0, 2.5
    assert start_s * COUNT_FPS % COUNT_KEYFRAME_INTERVAL == 0
    commands = record_commands(monkeypatch)
    read_file(media["count.mp4"], request(start_s, end_s, fps=10.0), ffmpeg, ffprobe=ffprobe)
    (command,) = frame_commands(commands)
    decoded = int(re.search(r"(\d+) frames decoded", decode_stats(command))[1])
    frames_to_stop = (end_s - start_s) * COUNT_FPS + 1
    assert decoded < frames_to_stop + COUNT_KEYFRAME_INTERVAL


@pytest.mark.media
def test_metadata_that_looks_like_a_frame_line_is_ignored(
    media: dict[str, Path], ffmpeg: str, ffprobe: str
) -> None:
    result = read_file(media["showinfo_title.mp4"], request(0.0, 2.0), ffmpeg, ffprobe=ffprobe)
    assert [frame.t_s for frame in result.frames] == pytest.approx([0.0, 0.5, 1.0, 1.5])


@pytest.mark.media
def test_a_seek_that_rounds_to_the_file_start_is_left_out(
    media: dict[str, Path], ffmpeg: str, ffprobe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = media["count.mp4"]
    info = probe(path, ffprobe)
    commands = record_commands(monkeypatch)
    plan = FramePlan(seek_s=info.start_s + 0.000_000_4, can_drop_packets=False, timeout_advice="")
    start_frames(path, request(0.0, 1.0), ffmpeg, info, plan).close()
    assert "-ss" not in commands[0]


@pytest.mark.parametrize(
    ("decoded_s", "expected_s"),
    [([0.9, 1.5], [1.5]), ([0.9995, 1.5], [0.9995, 1.5]), ([1.9995], [])],
    ids=["before the range", "within the tolerance", "at the range's end"],
)
def test_the_first_frame_decoded_is_kept_only_in_the_range(
    decoded_s: list[float], expected_s: list[float]
) -> None:
    decoded = tuple(Frame(t_s=t_s, jpeg_b64="") for t_s in decoded_s)
    kept = frames_in_range(decoded, request(1.0, 2.0))
    assert [frame.t_s for frame in kept] == expected_s


@pytest.mark.media
@pytest.mark.parametrize(
    "case", [((6, 0), False), ((6, 1), True), (None, False)], ids=["6.0", "6.1", "unknown"]
)
def test_the_encoder_keeps_the_filters_time_base_from_ffmpeg_6_1(
    media: dict[str, Path],
    ffmpeg: str,
    ffprobe: str,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[tuple[int, int] | None, bool],
) -> None:
    version, has_option = case
    monkeypatch.setattr(video_file, "ffmpeg_version", lambda *_, **__: version)
    commands = record_commands(monkeypatch)
    result = read_file(media["count.mp4"], request(1.0, 2.0), ffmpeg, ffprobe=ffprobe)
    command = " ".join(frame_commands(commands)[0])
    assert len(result.frames) == 2
    assert ("-enc_time_base filter" in command) == has_option
