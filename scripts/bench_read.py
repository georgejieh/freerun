"""Time `freerun_read` on a 1080p video file, from tool call to the result handed to Hermes.

Usage: python scripts/bench_read.py [--runs N]

The request matches the file-read row of docs/perf.md: 10 s at 10 fps, 768 px, with audio, on
the Codex route. The 30 s source file is built once into .cache/bench/.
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


def source_file(ffmpeg: str) -> Path:
    """A 30 s 1920x1080 30 fps video with a tone, built on first use."""
    path = BENCH_DIR / "1080p.mp4"
    if not path.exists():
        BENCH_DIR.mkdir(parents=True, exist_ok=True)
        partial = path.with_name("partial_1080p.mp4")
        run_ffmpeg(
            ffmpeg,
            *lavfi("testsrc2=size=1920x1080:rate=30:duration=30"),
            *lavfi("sine=frequency=440:sample_rate=48000:duration=30"),
            *VIDEO,
            *AUDIO,
            str(partial),
        )
        partial.replace(path)
    return path


def time_reads(tools: FileTools, path: Path, runs: int) -> list[float]:
    """Wall-clock seconds of each read, after one untimed read to warm the file cache."""
    args = {"source": str(path), "start_s": 10.0, "end_s": 20.0, "fps": 10, "size": 768}
    times_s: list[float] = []
    for index in range(runs + 1):
        started = time.perf_counter()
        result = tools.read(args, session_id=SESSION_ID)
        elapsed = time.perf_counter() - started
        if not isinstance(result, dict):
            raise RuntimeError(f"read failed: {result}")
        if index:
            times_s.append(elapsed)
    return times_s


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
    times_s = sorted(time_reads(tools, source_file(ffmpeg), args.runs))
    p95 = times_s[min(len(times_s) - 1, round(0.95 * (len(times_s) - 1)))]
    print(f"{platform.system()} {platform.release()}, {platform.processor() or platform.machine()}")
    print(f"runs {len(times_s)}, median {statistics.median(times_s) * 1000:.0f} ms, ", end="")
    print(f"p95 {p95 * 1000:.0f} ms, min {times_s[0] * 1000:.0f} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
