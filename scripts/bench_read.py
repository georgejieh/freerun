"""Time `freerun_read` on a 1080p video file, from tool call to the result handed to Hermes.

Usage: python scripts/bench_read.py [--runs N]

The request matches the file-read row of docs/perf.md: 10 s at 10 fps, 768 px, with audio, on
the Codex route. Two 30 s sources are built once into .cache/bench/: MPEG-4 at 30 fps, and MJPEG
at 60 fps with PCM audio, the format Godot's Movie Maker writes.

For that read and for a default read (only `source`), it also prints the media size (each
image's data URL, as Hermes counts images, plus the base64 clip) and two estimates of the image
tokens: OpenAI's patch formula for GPT-5.2 and later (32 px patches, times 1.2, from the "Images
and vision" guide), and Hermes's flat 1,500 tokens per image before it learns a model's price
(`DEFAULT_IMAGE_TOKEN_COST` in Hermes's `agent/image_token_cost.py`).
"""

import argparse
import base64
import math
import platform
import shutil
import statistics
import sys
import tempfile
import time
import types
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH_DIR = ROOT / ".cache" / "bench"
SESSION_ID = "bench"
PATCH_PX = 32
PATCH_TOKEN_MULTIPLIER = 1.2
HERMES_IMAGE_TOKENS = 1500
JPEG_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2})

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
        with tempfile.TemporaryDirectory(dir=BENCH_DIR) as scratch:
            built = Path(scratch) / name
            video, codecs = SOURCES[name]
            run_ffmpeg(
                ffmpeg,
                *lavfi(video),
                *lavfi("sine=frequency=440:sample_rate=48000:duration=30"),
                *codecs,
                str(built),
            )
            built.replace(path)
    return path


def read(tools: FileTools, args: dict[str, object]) -> list[dict[str, object]]:
    """The content parts of one read; raises when the read fails."""
    result = tools.read(args, session_id=SESSION_ID)
    if not isinstance(result, dict):
        raise RuntimeError(f"read failed: {result}")
    return result["content"]


def time_reads(tools: FileTools, path: Path, runs: int) -> tuple[list[float], str]:
    """Seconds of each read after one untimed warm-up, and what the last read delivered.

    The frame count is the last read's; the per-read frame cap can make it smaller than asked.
    """
    args = {"source": str(path), "start_s": 10.0, "end_s": 20.0, "fps": 10, "size": 768}
    times_s: list[float] = []
    content: list[dict[str, object]] = []
    for index in range(runs + 1):
        started = time.perf_counter()
        content = read(tools, args)
        elapsed = time.perf_counter() - started
        if index:
            times_s.append(elapsed)
    return times_s, describe(content)


def describe(content: list[dict[str, object]]) -> str:
    """Frames, audio, media bytes and estimated image tokens of a read's content."""
    urls = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
    clips = [part["input_audio"]["data"] for part in content if part["type"] == "input_audio"]
    media_bytes = sum(map(len, urls)) + sum(map(len, clips))
    patch_tokens = sum(patch_formula_tokens(url) for url in urls)
    audio = "with audio" if clips else "no audio"
    return (
        f"{len(urls)} frames, {audio}, {media_bytes:,} bytes, image tokens "
        f"{patch_tokens:,} (OpenAI patches) or {len(urls) * HERMES_IMAGE_TOKENS:,} (Hermes flat)"
    )


def patch_formula_tokens(data_url: str) -> int:
    """OpenAI's token estimate for one image: 32 px patches covering it, times 1.2, rounded up."""
    width, height = jpeg_size(base64.b64decode(data_url.partition(",")[2]))
    patches = math.ceil(width / PATCH_PX) * math.ceil(height / PATCH_PX)
    return math.ceil(patches * PATCH_TOKEN_MULTIPLIER)


def jpeg_size(data: bytes) -> tuple[int, int]:
    """Width and height from a JPEG's start-of-frame marker."""
    position = 2
    while data[position + 1] not in JPEG_SOF_MARKERS:
        position += 2 + int.from_bytes(data[position + 2 : position + 4], "big")
    height = int.from_bytes(data[position + 5 : position + 7], "big")
    width = int.from_bytes(data[position + 7 : position + 9], "big")
    return width, height


def main(argv: Sequence[str] | None = None) -> int:
    """Run the benchmark, print the timings, and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=10, help="timed reads")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("ffmpeg is not on PATH", file=sys.stderr)
        return 1
    routes = RouteTable()
    routes.on_pre_api_request(session_id=SESSION_ID, provider=CODEX_PROVIDER)
    tools = FileTools(Settings(), routes, Limits())
    print(f"{platform.system()} {platform.release()}, {platform.processor() or platform.machine()}")
    for name in SOURCES:
        path = source_file(ffmpeg, name)
        times_s, delivered = time_reads(tools, path, args.runs)
        times_s.sort()
        p95 = times_s[min(len(times_s) - 1, round(0.95 * (len(times_s) - 1)))]
        median_ms = statistics.median(times_s) * 1000
        print(f"{name}: {delivered}; runs {len(times_s)}, ", end="")
        print(f"median {median_ms:.0f} ms, ", end="")
        print(f"p95 {p95 * 1000:.0f} ms, min {times_s[0] * 1000:.0f} ms")
        print(f"{name}, default read: {describe(read(tools, {'source': str(path)}))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
