"""Finds the times sounds begin in 16-bit PCM audio."""

import math
import operator
import sys
from array import array
from bisect import bisect_left, insort
from collections import deque

_SUMPROD = getattr(math, "sumprod", None)
BYTES_PER_SAMPLE = 2
ONSET_WINDOW_S = 0.01
ONSET_FLOOR_SPAN_S = 0.5
ONSET_FACTOR = 3.0
ONSET_MIN_LEVEL = 500.0
ONSET_REFRACTORY_S = 0.1


def audio_onsets(pcm: bytes, rate: int) -> tuple[float, ...]:
    """Times in seconds from the start of `pcm` where a sound begins.

    `pcm` is 16-bit little-endian mono at `rate` Hz. A window of 10 ms is an onset when its level
    passes both a minimum and a multiple of the median level of the previous 500 ms, the previous
    window was not already above that bar, and 100 ms have passed since the last onset. A sound
    present from the first window is not an onset.
    """
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // BYTES_PER_SAMPLE * BYTES_PER_SAMPLE])
    if sys.byteorder == "big":
        samples.byteswap()
    window = max(1, round(rate * ONSET_WINDOW_S))
    floor_windows = round(ONSET_FLOOR_SPAN_S / ONSET_WINDOW_S)
    refractory_windows = round(ONSET_REFRACTORY_S / ONSET_WINDOW_S)

    recent: deque[float] = deque()
    ordered: list[float] = []
    onsets: list[float] = []
    is_loud = False
    last_index = -refractory_windows
    for index, level in enumerate(_window_levels(samples, window)):
        if ordered:
            bar = max(ordered[len(ordered) // 2] * ONSET_FACTOR, ONSET_MIN_LEVEL)
            is_rising = level > bar
            if is_rising and not is_loud and index - last_index >= refractory_windows:
                onsets.append(index * window / rate)
                last_index = index
        else:
            is_rising = level > ONSET_MIN_LEVEL
        is_loud = is_rising
        recent.append(level)
        insort(ordered, level)
        if len(recent) > floor_windows:
            del ordered[bisect_left(ordered, recent.popleft())]
    return tuple(onsets)


def _sum_of_squares(chunk: memoryview) -> int:
    """The sum of the squares of `chunk`; `math.sumprod` does it faster where it exists (3.12+)."""
    if _SUMPROD is not None:
        return _SUMPROD(chunk, chunk)
    return sum(map(operator.mul, chunk, chunk))


def _window_levels(samples: "array[int]", window: int) -> list[float]:
    """Root-mean-square level of each full window of `window` samples."""
    view = memoryview(samples)
    return [
        math.sqrt(_sum_of_squares(chunk) / window)
        for chunk in (view[i : i + window] for i in range(0, len(view) - window + 1, window))
    ]
