"""Write the audio onset fixture that the Python and Rust onset detectors are tested on.

Usage: python scripts/make_onset_fixture.py [--out DIR]

It writes `planted.pcm`, 16-bit little-endian mono audio at 16 kHz with sounds planted over a
low noise floor, and `planted.json`, the rate and the planted onset times in seconds. The output
depends only on this file, so a second run changes nothing.
"""

import argparse
import json
import math
import random
import sys
from array import array
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "tests" / "fixtures" / "onsets"
RATE_HZ = 16_000
DURATION_S = 4.0
SEED = 20261221
# The detectors' allowed distance from a planted onset, in seconds: two 10 ms windows.
TOLERANCE_S = 0.02
# Peak of the noise floor, in sample units: about -54 dBFS.
NOISE_PEAK = 60
FULL_SCALE = 32_767

Signal = Callable[[float], float]


def _tone(hertz: float, amplitude: float) -> Signal:
    """A sine of `hertz` at `amplitude` of full scale, as a function of the time in seconds."""
    return lambda t_s: amplitude * FULL_SCALE * math.sin(2 * math.pi * hertz * t_s)


def _burst(amplitude: float, rng: random.Random) -> Signal:
    """Seeded white noise at `amplitude` of full scale, as a function of the time in seconds."""
    return lambda _t_s: rng.uniform(-amplitude, amplitude) * FULL_SCALE


def planted_sounds(rng: random.Random) -> list[tuple[float, float, Signal]]:
    """The planted sounds: start in seconds, length in seconds and the signal.

    The sounds differ in pitch, level and length, two start between the detector's 10 ms
    windows, and each starts after at least 500 ms of floor, so each is one onset.
    """
    return [
        (0.5, 0.15, _tone(1_000.0, 0.2)),
        (1.205, 0.2, _tone(440.0, 0.05)),
        (1.9, 0.4, _tone(220.0, 0.3)),
        (3.003, 0.1, _burst(0.4, rng)),
        (3.5, 0.02, _tone(2_000.0, 0.5)),
    ]


def make_samples() -> "tuple[array[int], list[float]]":
    """The fixture's samples and its planted onset times in seconds."""
    # Seeded so the fixture is the same on every run; nothing here is secret.
    rng = random.Random(SEED)  # noqa: S311
    count = round(DURATION_S * RATE_HZ)
    values = [rng.uniform(-NOISE_PEAK, NOISE_PEAK) for _ in range(count)]
    sounds = planted_sounds(rng)
    for start_s, length_s, signal in sounds:
        first = math.ceil(start_s * RATE_HZ)
        for index in range(first, min(count, round((start_s + length_s) * RATE_HZ))):
            values[index] += signal(index / RATE_HZ - start_s)
    samples = array("h", (max(-32_768, min(FULL_SCALE, round(value))) for value in values))
    return samples, [start_s for start_s, _, _ in sounds]


def write(out: Path) -> None:
    """Write `planted.pcm` and `planted.json` into `out`."""
    samples, onsets_s = make_samples()
    if sys.byteorder == "big":
        samples.byteswap()
    out.mkdir(parents=True, exist_ok=True)
    (out / "planted.pcm").write_bytes(samples.tobytes())
    description = {
        "description": "16-bit little-endian mono PCM with sounds planted over a noise floor",
        "rate_hz": RATE_HZ,
        "onsets_s": onsets_s,
        "tolerance_s": TOLERANCE_S,
    }
    (out / "planted.json").write_bytes((json.dumps(description, indent=2) + "\n").encode("utf-8"))


def main(argv: Sequence[str] | None = None) -> int:
    """Write the fixture and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="folder to write into")
    args = parser.parse_args(argv)
    write(args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
