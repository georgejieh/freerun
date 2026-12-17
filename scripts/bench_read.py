"""Time `freerun_read` on a 1080p video file, from tool call to the result handed to Hermes.

Usage: python scripts/bench_read.py [--runs N]

The request matches the file-read row of docs/perf.md: 10 s at 10 fps, 768 px, with audio, on
the Codex route. Two 30 s sources are built once into .cache/bench/: MPEG-4 at 30 fps, and MJPEG
at 60 fps with PCM audio, the format Godot's Movie Maker writes.
"""

import argparse
import platform
import shutil
import statistics
import sys
import time
import types
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH_DIR = ROOT / ".cache" / "bench"
SESSION_ID = "bench"

package = types.ModuleType("freerun")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("freerun", package)

from freerun.plugin.budget import Limits  # noqa: E402
from freerun.plugin.handlers import FileTools  # noqa: E402
from freerun.plugin.route import CODEX_PROVIDER, RouteTable  # noqa: E402
from freerun.plugin.settings import Settings  # noqa: E402
from make_fixtures import AUDIO, VIDEO, lavfi, run_ffmpeg  # noqa: E402

SOURCES = {
    "1080p30.mp4": ("testsrc2=size=1920x1080:rate=30:duration=30", (*VIDEO, *AUDIO)),
    "1080p60.avi": (
        "testsrc2=size=1920x1080:rate=60:duration=30",
        ("-c:v", "mjpeg", "-q:v", "4", "-c:a", "pcm_s16le"),
    ),
}


def source_file(ffmpeg: str, name: str) -> Path:
    """The 30 s benchmark video `name`, with a tone, built on first use."""
    path = BENCH_DIR / name
    if not path.exists():
        BENCH_DIR.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f"partial_{name}")
        video, codecs = SOURCES[name]
        run_ffmpeg(
            ffmpeg,
            *lavfi(video),
            *lavfi("sine=frequency=440:sample_rate=48000:duration=30"),
            *codecs,
            str(partial),
        )
        partial.replace(path)
    return path


def time_reads(tools: FileTools, path: Path, runs: int) -> tuple[list[float], int, bool]:
    """Seconds of each read after one untimed warm-up, with the frames and audio delivered.

    The frame count is the last read's; the per-read frame cap can make it smaller than asked.
    """
    args = {"source": str(path), "start_s": 10.0, "end_s": 20.0, "fps": 10, "size": 768}
    times_s: list[float] = []
    content: list[dict[str, object]] = []
    for index in range(runs + 1):
        started = time.perf_counter()
        result = tools.read(args, session_id=SESSION_ID)
        elapsed = time.perf_counter() - started
        if not isinstance(result, dict):
            raise RuntimeError(f"read failed: {result}")
        content = result["content"]
        if index:
            times_s.append(elapsed)
    frames = sum(part["type"] == "image_url" for part in content)
    has_audio = any(part["type"] == "input_audio" for part in content)
    return times_s, frames, has_audio


def main(argv: Sequence[str] | None = None) -> int:
    """Run the benchmark, print the timings, and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=10, help="timed reads")
    args = parser.parse_args(argv)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("ffmpeg is not on PATH", file=sys.stderr)
        return 1
    routes = RouteTable()
    routes.on_pre_api_request(session_id=SESSION_ID, provider=CODEX_PROVIDER)
    tools = FileTools(Settings(), routes, Limits())
    print(f"{platform.system()} {platform.release()}, {platform.processor() or platform.machine()}")
    for name in SOURCES:
        times_s, frames, has_audio = time_reads(tools, source_file(ffmpeg, name), args.runs)
        times_s.sort()
        p95 = times_s[min(len(times_s) - 1, round(0.95 * (len(times_s) - 1)))]
        median_ms = statistics.median(times_s) * 1000
        audio = "with audio" if has_audio else "no audio"
        print(f"{name}: {frames} frames, {audio}, runs {len(times_s)}, ", end="")
        print(f"median {median_ms:.0f} ms, ", end="")
        print(f"p95 {p95 * 1000:.0f} ms, min {times_s[0] * 1000:.0f} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
