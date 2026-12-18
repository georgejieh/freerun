"""Generate the media fixtures the tests read, from ffmpeg's test sources.

Usage: python scripts/make_fixtures.py [--out DIR]

Every fixture is built from fixed settings, so two runs give the same timing and layout. A fixture
that already exists is kept.

Built-in encoders only (MPEG-4 part 2, MPEG-2, MJPEG, PNG, AAC, AC-3, PCM), apart from the H.264
fixtures (`gop2.ts`, `gop5.ts`, `gop70.ts`, `gop70.mpg`, `h264_aac.flv`, `no_duration.h264`,
`fragmented.mp4`, `open_gop.mp4`, `paused.mp4`, `jittered.mp4` and `onset_g60.mkv`), which need
libx264, as in the ffmpeg builds of Hermes, Debian, Homebrew and Chocolatey.
"""

# One builder per fixture, each a few lines of ffmpeg arguments, so the file runs past 400 lines.

import argparse
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / ".cache" / "fixtures"
TIMEOUT_S = 120

VIDEO = ("-c:v", "mpeg4", "-q:v", "4", "-pix_fmt", "yuv420p")
AUDIO = ("-c:a", "aac", "-b:a", "96k")
# The `av_offset.mp4` flashes and beeps: white frames at 1, 3 and 5 s, beeps 300 ms later.
# `late_audio.mp4` has the same flashes and beeps, in an audio stream that starts 300 ms late and
# ends at 6.5 s, so the beeps fall at 1.3, 3.3 and 5.3 s.
FLASH_TIMES_S = (1.0, 3.0, 5.0)
BEEP_DELAY_S = 0.3
LATE_AUDIO_END_S = 6.5
VFR_TIMES = "setpts='if(lt(N,60),N/30,2+(N-60)/10)/TB'"
GOP_S = 2.0
LONG_GOP_S = 5.0
# Longer than the 60 s the keyframe search looks back.
VERY_LONG_GOP_S = 70.0
VERY_LONG_GOP_DURATION_S = 100
VERY_LONG_GOP_FPS = 10
# Past the 5 s that ffprobe analyzes by default in a Matroska file to find each stream's start.
AUDIO_AFTER_PROBE_S = 5.5
# How late the video and the audio start in `late_video.vob` and `late_audio.vob`.
VOB_LATE_VIDEO_S = 0.7
VOB_LATE_AUDIO_S = 5.5
LATE_VIDEO_S = 0.5
LATE_AVI_VIDEO_S = 0.7
# Past the start ffprobe finds for a Matroska video stream; it reports the file's start instead.
UNPROBED_LATE_VIDEO_S = 6.0
LATE_START_S = 12000.0
# A title that looks like a `showinfo` frame line when ffmpeg prints the file's metadata.
SHOWINFO_LOOKALIKE = "x] n: 0 pts: 0 pts_time:99.5 "
# A title that holds the words ffmpeg writes when an input seek fails.
SEEK_FAILURE_LOOKALIKE = "could not seek to position 1.0"
# The second stream of each kind in `multi_stream.mp4` is marked default, so ffmpeg's own
# stream choice picks it; the first audio stream has a beep at this time.
MULTI_STREAM_BEEP_S = 1.0
TRUNCATED_FRACTION = 0.4
H264_GOP2 = (
    *("-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"),
    *("-g", "60", "-keyint_min", "60", "-sc_threshold", "0"),
)
# Frames at 30 fps for 1 s, then one frame every 0.5 s for 3 s, in each 4 s, as a screen recording
# with pauses gives.
PAUSED_CADENCE = "select='lt(mod(t\\,4)\\,1)+between(mod(t\\,4)\\,1\\,4)*not(mod(n\\,15))'"
# Frame times at 30 fps that jitter by up to a fifth of a frame, in units of 1/90000 s.
JITTERED_TIMES = "settb=1/90000,setpts='floor((N+0.2*sin(N*1.7))*3000)'"
# H.264 with B-frames at the frame times it is given, in fragmented MP4.
FRAGMENTED_H264 = (
    *("-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"),
    *("-bf", "3", "-sc_threshold", "0", "-fps_mode", "passthrough"),
    *("-movflags", "frag_keyframe+empty_moov"),
)
# A tone whose pitch rises with time and whose level is 30% for the first 0.1 s of each second.
RISING_TONE = "0.5*sin(2*PI*(300+40*t)*t)*(1-0.7*lt(mod(t,1),0.1))"


def run_ffmpeg(ffmpeg: str, *args: str) -> None:
    """Run ffmpeg quietly and raise with its error text when it fails."""
    command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {' '.join(command)}\n{result.stderr}")


def lavfi(source: str) -> tuple[str, ...]:
    """Input arguments for one lavfi test source."""
    return ("-f", "lavfi", "-i", source)


def make_count(ffmpeg: str, out: Path) -> None:
    """10 s, 640x360, 30 fps test pattern with a frame counter and a 440 Hz tone."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=640x360:rate=30:duration=10"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=10"),
        *VIDEO,
        *AUDIO,
        "-shortest",
        str(out),
    )


def make_silent(ffmpeg: str, out: Path) -> None:
    """2 s test pattern with no audio stream."""
    run_ffmpeg(ffmpeg, *lavfi("testsrc=size=640x360:rate=30:duration=2"), *VIDEO, str(out))


def make_portrait(ffmpeg: str, out: Path) -> None:
    """2 s, 360x640 test pattern with a tone."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=360x640:rate=30:duration=2"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=2"),
        *VIDEO,
        *AUDIO,
        "-shortest",
        str(out),
    )


def make_rotated(ffmpeg: str, out: Path) -> None:
    """2 s, 640x360 stream stored with 90 degree display rotation, so it shows as 360x640."""
    landscape = out.with_name("rotated_source.mp4")
    run_ffmpeg(ffmpeg, *lavfi("testsrc=size=640x360:rate=30:duration=2"), *VIDEO, str(landscape))
    run_ffmpeg(ffmpeg, "-display_rotation", "90", "-i", str(landscape), "-c", "copy", str(out))
    landscape.unlink()


def make_vfr(ffmpeg: str, out: Path) -> None:
    """Variable frame rate: 60 frames at 30 fps, then 60 frames at 10 fps (8 s in all)."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=640x360:rate=30:duration=4"),
        "-vf",
        VFR_TIMES,
        "-fps_mode",
        "passthrough",
        *VIDEO,
        str(out),
    )


def make_vfr_mjpeg(ffmpeg: str, out: Path) -> None:
    """MJPEG at a variable frame rate, timed like `vfr.mkv`, in the container `out` names."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=320x180:rate=30:duration=4"),
        "-vf",
        VFR_TIMES,
        "-fps_mode",
        "passthrough",
        "-c:v",
        "mjpeg",
        "-q:v",
        "4",
        str(out),
    )


def make_offset(ffmpeg: str, out: Path) -> None:
    """3 s test pattern and tone whose streams start at 1.5 s."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=640x360:rate=30:duration=3"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=3"),
        *VIDEO,
        *AUDIO,
        "-shortest",
        "-output_ts_offset",
        "1.5",
        str(out),
    )


def make_flashes(ffmpeg: str, out: Path, beep_delay_s: float) -> None:
    """7 s of black with a 0.1 s white flash at 1, 3 and 5 s, each with a 50 ms beep after it."""
    first_flash_s = FLASH_TIMES_S[0]
    first_beep_s = first_flash_s + beep_delay_s
    flash = f"gte(t,{first_flash_s})*lt(mod(t-{first_flash_s},2),0.1)"
    beep = f"gte(t,{first_beep_s})*lt(mod(t-{first_beep_s},2),0.05)"
    run_ffmpeg(
        ffmpeg,
        *lavfi("color=c=black:size=640x360:rate=30:duration=7"),
        *lavfi(f"aevalsrc='0.5*sin(2*PI*1000*t)*{beep}':s=48000:d=7"),
        "-vf",
        f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='{flash}'",
        *VIDEO,
        *AUDIO,
        "-shortest",
        str(out),
    )


def make_av_offset(ffmpeg: str, out: Path) -> None:
    """Flashes at 1, 3 and 5 s with a beep 300 ms after each, in streams that start together."""
    make_flashes(ffmpeg, out, BEEP_DELAY_S)


def make_late_audio(ffmpeg: str, out: Path) -> None:
    """Flashes at 1, 3 and 5 s, beeps at 1.3, 3.3 and 5.3 s; the audio runs from 0.3 to 6.5 s."""
    synced = out.with_name("late_audio_source.mp4")
    make_flashes(ffmpeg, synced, 0.0)
    run_ffmpeg(
        ffmpeg,
        "-i",
        str(synced),
        "-itsoffset",
        f"{BEEP_DELAY_S}",
        "-t",
        f"{LATE_AUDIO_END_S}",
        "-i",
        str(synced),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c",
        "copy",
        str(out),
    )
    synced.unlink()


def make_late_audio_copy(ffmpeg: str, out: Path) -> None:
    """`late_audio.mp4` copied into the container `out` names, with its codec headers in band."""
    source = out.with_name("late_audio_copy_source.mp4")
    make_late_audio(ffmpeg, source)
    run_ffmpeg(ffmpeg, "-i", str(source), "-c", "copy", "-bsf:v", "dump_extra", str(out))
    source.unlink()


def make_late_video(ffmpeg: str, out: Path) -> None:
    """2 s of test pattern and tone, with the video stream starting 0.5 s after the audio."""
    source = out.with_name("late_video_source.mp4")
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=2"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=2"),
        *VIDEO,
        *AUDIO,
        str(source),
    )
    run_ffmpeg(
        ffmpeg,
        "-itsoffset",
        f"{LATE_VIDEO_S}",
        "-i",
        str(source),
        "-i",
        str(source),
        *("-map", "0:v", "-map", "1:a", "-c", "copy"),
        str(out),
    )
    source.unlink()


def make_late_video_avi(ffmpeg: str, out: Path) -> None:
    """6 s of MJPEG and PCM in AVI; the video's frames start 0.7 s after the audio.

    The AVI also holds one frame at time 0.
    """
    run_ffmpeg(
        ffmpeg,
        *("-itsoffset", f"{LATE_AVI_VIDEO_S}"),
        *lavfi("testsrc=size=160x90:rate=30:duration=6"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=6"),
        *("-c:v", "mjpeg", "-q:v", "5", "-c:a", "pcm_s16le"),
        str(out),
    )


def make_late_video_mkv(ffmpeg: str, out: Path) -> None:
    """13 s of `RISING_TONE` in Matroska, with 5 s of video that starts 6 s after it."""
    run_ffmpeg(
        ffmpeg,
        *("-itsoffset", f"{UNPROBED_LATE_VIDEO_S}"),
        *lavfi("testsrc=size=160x90:rate=30:duration=5"),
        *lavfi(f"aevalsrc='{RISING_TONE}':s=44100:d=13"),
        *VIDEO,
        *AUDIO,
        str(out),
    )


def make_gop2(ffmpeg: str, out: Path) -> None:
    """10 s, 320x180, 30 fps H.264 in MPEG-TS with a keyframe every 2 s."""
    keyframe_interval = str(round(GOP_S * 30))
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=320x180:rate=30:duration=10"),
        "-c:v",
        "libx264",
        "-g",
        keyframe_interval,
        "-keyint_min",
        keyframe_interval,
        "-sc_threshold",
        "0",
        "-pix_fmt",
        "yuv420p",
        str(out),
    )


def make_gop5(ffmpeg: str, out: Path) -> None:
    """12 s, 160x90, 30 fps, keyframes every 5 s: H.264 for `.ts`, MPEG-2 for `.mpg`."""
    keyframe_interval = str(round(LONG_GOP_S * 30))
    if out.suffix == ".ts":
        codec = ("-c:v", "libx264", "-preset", "ultrafast", "-sc_threshold", "0")
    else:
        codec = ("-c:v", "mpeg2video", "-q:v", "5")
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=12"),
        *codec,
        *("-g", keyframe_interval, "-keyint_min", keyframe_interval, "-pix_fmt", "yuv420p"),
        str(out),
    )


def make_gop70(ffmpeg: str, out: Path) -> None:
    """100 s, 64x36, 10 fps H.264 with a keyframe every 70 s, in MPEG-TS or MPEG-PS by suffix."""
    keyframe_interval = str(round(VERY_LONG_GOP_S * VERY_LONG_GOP_FPS))
    source = f"testsrc=size=64x36:rate={VERY_LONG_GOP_FPS}:duration={VERY_LONG_GOP_DURATION_S}"
    container = ("-f", "mpeg") if out.suffix == ".mpg" else ()
    run_ffmpeg(
        ffmpeg,
        *lavfi(source),
        *("-c:v", "libx264", "-preset", "ultrafast", "-sc_threshold", "0", "-pix_fmt", "yuv420p"),
        *("-g", keyframe_interval, "-keyint_min", keyframe_interval),
        *container,
        str(out),
    )


def make_seek_fails(ffmpeg: str, out: Path) -> None:
    """12 s of black MPEG-2 video and AC-3 beeps in a VOB, a layout in which ffmpeg's seeks fail.

    Beeps of 50 ms start at 1 s and repeat every 1.5 s.
    """
    beep = "gte(t,1)*lt(mod(t-1,1.5),0.05)"
    run_ffmpeg(
        ffmpeg,
        *lavfi("color=c=black:size=160x90:rate=30:duration=12"),
        *lavfi(f"aevalsrc='0.5*sin(2*PI*1000*t)*{beep}':s=48000:d=12"),
        *("-c:v", "mpeg2video", "-q:v", "5", "-g", "60", "-c:a", "ac3", "-f", "vob"),
        str(out),
    )


def make_late_vob(ffmpeg: str, out: Path) -> None:
    """`seek_fails.vob` remuxed so the video starts late (`late_video.vob`) or the audio does."""
    source = out.with_name("late_vob_source.vob")
    make_seek_fails(ffmpeg, source)
    if out.stem == "late_video":
        inputs = ("-itsoffset", f"{VOB_LATE_VIDEO_S}", "-i", str(source), "-i", str(source))
    else:
        inputs = ("-i", str(source), "-itsoffset", f"{VOB_LATE_AUDIO_S}", "-i", str(source))
    run_ffmpeg(
        ffmpeg, *inputs, *("-map", "0:v", "-map", "1:a", "-c", "copy", "-f", "vob"), str(out)
    )
    source.unlink()


def make_audio_after_probe(ffmpeg: str, out: Path) -> None:
    """8 s of test pattern in Matroska with a 2 s tone that starts at 5.5 s."""
    video = out.with_name("audio_after_probe_video.mkv")
    audio = out.with_name("audio_after_probe_audio.mka")
    run_ffmpeg(ffmpeg, *lavfi("testsrc=size=160x90:rate=30:duration=8"), *VIDEO, str(video))
    run_ffmpeg(
        ffmpeg, *lavfi("sine=frequency=440:sample_rate=48000:duration=2"), *AUDIO, str(audio)
    )
    run_ffmpeg(
        ffmpeg,
        *("-i", str(video), "-itsoffset", f"{AUDIO_AFTER_PROBE_S}", "-i", str(audio)),
        *("-map", "0:v", "-map", "1:a", "-c", "copy"),
        str(out),
    )
    video.unlink()
    audio.unlink()


def make_no_duration(ffmpeg: str, out: Path) -> None:
    """1 s of raw H.264, a stream that states no duration."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=1"),
        *("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-f", "h264"),
        str(out),
    )


def make_late_start(ffmpeg: str, out: Path) -> None:
    """2 s of test pattern in Matroska, with timestamps starting at 12000 s."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=2"),
        *VIDEO,
        *("-output_ts_offset", f"{LATE_START_S}"),
        str(out),
    )


def make_showinfo_title(ffmpeg: str, out: Path) -> None:
    """2 s of test pattern whose title looks like a line `showinfo` writes for a frame."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=2"),
        *VIDEO,
        *("-metadata", f"title={SHOWINFO_LOOKALIKE}"),
        str(out),
    )


def make_seek_title(ffmpeg: str, out: Path) -> None:
    """2 s of test pattern and tone whose title holds the words of a failed seek."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=2"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=2"),
        *VIDEO,
        *AUDIO,
        *("-metadata", f"title={SEEK_FAILURE_LOOKALIKE}"),
        str(out),
    )


def make_h264_flv(ffmpeg: str, out: Path) -> None:
    """4 s of test pattern and tone, H.264 with B-frames and AAC in FLV.

    The audio starts at the file's start, 44 ms, and the video 23 ms after it. ffmpeg cannot
    seek to the file's start in it.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=4"),
        *lavfi("sine=frequency=440:sample_rate=44100:duration=4"),
        *("-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-pix_fmt", "yuv420p"),
        *AUDIO,
        str(out),
    )


def make_bframes_ts(ffmpeg: str, out: Path) -> None:
    """12 s, 160x90, 10 fps MPEG-2 with two B-frames between references, in MPEG-TS.

    Keyframes after the first are decoded 0.3 s before they are shown; a seek to the time one
    is shown lands after it.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=10:duration=12"),
        *("-c:v", "mpeg2video", "-q:v", "5", "-bf", "2", "-g", "50", "-pix_fmt", "yuv420p"),
        str(out),
    )


def make_fragmented(ffmpeg: str, out: Path) -> None:
    """6 s, 160x90, 30 fps H.264 with B-frames and a keyframe every 2 s, in fragmented MP4.

    The file has no edit list, so each keyframe is decoded at a whole second and shown two frames
    later.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc2=size=160x90:rate=30:duration=6"),
        *H264_GOP2,
        *("-movflags", "frag_keyframe+empty_moov"),
        str(out),
    )


def make_open_gop(ffmpeg: str, out: Path) -> None:
    """6 s, 160x90, 30 fps open-GOP H.264 in MP4, with a keyframe every 2 s.

    The frames shown just before each keyframe after the first can be decoded after it.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc2=size=160x90:rate=30:duration=6"),
        *H264_GOP2,
        *("-x264-params", "open-gop=1"),
        str(out),
    )


def make_paused(ffmpeg: str, out: Path) -> None:
    """8 s, 160x90 H.264 with B-frames at `PAUSED_CADENCE`, a keyframe every 12 frames.

    ffprobe reports 30 fps, and keyframes after a pause are decoded long before they are shown.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc2=size=160x90:rate=30:duration=8"),
        *("-vf", PAUSED_CADENCE),
        *FRAGMENTED_H264,
        *("-g", "12", "-keyint_min", "12"),
        str(out),
    )


def make_jittered(ffmpeg: str, out: Path) -> None:
    """4 s, 160x90 H.264 with B-frames at `JITTERED_TIMES`, a keyframe every 30 frames.

    The fragmented MP4 counts time in units of 1/90000 s, and ffprobe reports that as the rate.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc2=size=160x90:rate=30:duration=4"),
        *("-vf", JITTERED_TIMES),
        *FRAGMENTED_H264,
        *("-g", "30", "-keyint_min", "30", "-enc_time_base", "1:90000"),
        *("-video_track_timescale", "90000"),
        str(out),
    )


def make_onset_g60(ffmpeg: str, out: Path) -> None:
    """12 s of `RISING_TONE` and H.264 without B-frames in Matroska, a keyframe every 2 s.

    The tone's level steps up 0.1 s after each whole second.
    """
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=160x90:rate=30:duration=12"),
        *lavfi(f"aevalsrc='{RISING_TONE}':s=44100:d=12"),
        *H264_GOP2,
        "-bf",
        "0",
        *AUDIO,
        str(out),
    )


def make_multi_stream(ffmpeg: str, out: Path) -> None:
    """2 s with two video streams, two audio streams and a cover image.

    Streams in order: 640x360 video, 480x854 video (default), mono audio with a beep at 1 s,
    silent stereo audio (default), and a PNG cover.
    """
    cover = out.with_name("multi_stream_cover.png")
    run_ffmpeg(ffmpeg, *lavfi("color=c=red:size=64x64"), "-frames:v", "1", str(cover))
    beep = f"gte(t,{MULTI_STREAM_BEEP_S})*lt(t,{MULTI_STREAM_BEEP_S + 0.05})"
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=640x360:rate=30:duration=2"),
        *lavfi("testsrc=size=480x854:rate=30:duration=2"),
        *lavfi(f"aevalsrc='0.5*sin(2*PI*1000*t)*{beep}':s=48000:d=2"),
        *lavfi("anullsrc=channel_layout=stereo:sample_rate=48000:d=2"),
        "-i",
        str(cover),
        *("-map", "0", "-map", "1", "-map", "2", "-map", "3", "-map", "4"),
        *VIDEO,
        "-c:v:2",
        "png",
        *AUDIO,
        *("-disposition:v:0", "0", "-disposition:v:1", "default"),
        *("-disposition:v:2", "attached_pic"),
        *("-disposition:a:0", "0", "-disposition:a:1", "default"),
        "-t",
        "2",
        str(out),
    )
    cover.unlink()


def make_broken(ffmpeg: str, out: Path) -> None:
    """The first 40% of a finished MP4, which leaves it without its index."""
    whole = out.with_name("broken_source.mp4")
    make_count(ffmpeg, whole)
    data = whole.read_bytes()
    out.write_bytes(data[: int(len(data) * TRUNCATED_FRACTION)])
    whole.unlink()


def make_loop60(ffmpeg: str, out: Path) -> None:
    """2 s at 60 fps, MJPEG with PCM audio, with frame 60 shown twice (121 frames)."""
    run_ffmpeg(
        ffmpeg,
        *lavfi("testsrc=size=640x360:rate=60:duration=2"),
        *lavfi("sine=frequency=440:sample_rate=48000:duration=2"),
        "-vf",
        "loop=loop=1:size=1:start=60,setpts=N/60/TB",
        "-c:v",
        "mjpeg",
        "-q:v",
        "4",
        "-c:a",
        "pcm_s16le",
        str(out),
    )


FIXTURES: dict[str, Callable[[str, Path], None]] = {
    "count.mp4": make_count,
    "silent.mp4": make_silent,
    "portrait.mp4": make_portrait,
    "rotated.mp4": make_rotated,
    "vfr.mkv": make_vfr,
    "offset.mp4": make_offset,
    "av_offset.mp4": make_av_offset,
    "broken.mp4": make_broken,
    "loop60.avi": make_loop60,
    "vfr_mjpeg.mkv": make_vfr_mjpeg,
    "vfr_mjpeg.mov": make_vfr_mjpeg,
    "vfr_mjpeg.avi": make_vfr_mjpeg,
    "late_audio.mp4": make_late_audio,
    "late_audio.ts": make_late_audio_copy,
    "late_audio.mkv": make_late_audio_copy,
    "late_video.mp4": make_late_video,
    "late_video.avi": make_late_video_avi,
    "late_video.mkv": make_late_video_mkv,
    "gop2.ts": make_gop2,
    "gop5.ts": make_gop5,
    "gop5.mpg": make_gop5,
    "gop70.ts": make_gop70,
    "gop70.mpg": make_gop70,
    "seek_fails.vob": make_seek_fails,
    "late_video.vob": make_late_vob,
    "late_audio.vob": make_late_vob,
    "audio_after_probe.mkv": make_audio_after_probe,
    "no_duration.h264": make_no_duration,
    "late_start.mkv": make_late_start,
    "showinfo_title.mp4": make_showinfo_title,
    "seek_title.mp4": make_seek_title,
    "h264_aac.flv": make_h264_flv,
    "bframes.ts": make_bframes_ts,
    "fragmented.mp4": make_fragmented,
    "open_gop.mp4": make_open_gop,
    "paused.mp4": make_paused,
    "jittered.mp4": make_jittered,
    "onset_g60.mkv": make_onset_g60,
    "multi_stream.mp4": make_multi_stream,
}


def make_all(out_dir: Path, ffmpeg: str) -> dict[str, Path]:
    """Build every missing fixture in `out_dir` and return all fixture paths by name.

    Each fixture and its intermediate files are built in a private temporary folder; only the
    finished file is moved into `out_dir`.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name, make in FIXTURES.items():
        path = out_dir / name
        if not path.exists():
            with tempfile.TemporaryDirectory() as scratch:
                built = Path(scratch) / name
                make(ffmpeg, built)
                shutil.move(built, path)
        paths[name] = path
    return paths


def main(argv: Sequence[str] | None = None) -> int:
    """Build the fixtures and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder")
    args = parser.parse_args(argv)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("ffmpeg is not on PATH", file=sys.stderr)
        return 1
    for path in make_all(args.out, ffmpeg).values():
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
