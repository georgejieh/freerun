"""Tests for finding the times sounds begin in audio."""

import array
import json
import math
import time
from pathlib import Path

import pytest
from freerun.plugin.onsets import audio_onsets

RATE_HZ = 16_000
FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "onsets"


def tone(duration_s: float, amplitude: float = 0.5, hertz: float = 1000.0) -> bytes:
    count = round(duration_s * RATE_HZ)
    samples = array.array(
        "h",
        (
            round(amplitude * 32767 * math.sin(2 * math.pi * hertz * i / RATE_HZ))
            for i in range(count)
        ),
    )
    return samples.tobytes()


def silence(duration_s: float) -> bytes:
    return bytes(round(duration_s * RATE_HZ) * 2)


def test_audio_onsets_finds_each_tone_burst_after_silence() -> None:
    pcm = silence(1.0) + tone(0.2) + silence(0.5) + tone(0.2) + silence(0.5)
    onsets = audio_onsets(pcm, RATE_HZ)
    assert onsets == pytest.approx((1.0, 1.7), abs=0.01)


def test_audio_onsets_gives_one_onset_for_a_long_tone() -> None:
    assert len(audio_onsets(silence(0.5) + tone(2.0) + silence(0.5), RATE_HZ)) == 1


def test_audio_onsets_ignores_sound_present_from_the_start() -> None:
    assert audio_onsets(tone(2.0) + silence(1.0), RATE_HZ) == ()


def test_audio_onsets_ignores_sound_below_the_minimum_level() -> None:
    assert audio_onsets(silence(0.5) + tone(0.5, amplitude=0.005), RATE_HZ) == ()


def test_audio_onsets_of_empty_audio_is_empty() -> None:
    assert audio_onsets(b"", RATE_HZ) == ()


def test_audio_onsets_handles_ten_minutes_in_under_a_second() -> None:
    pattern = silence(0.7) + tone(0.1) + silence(0.2)
    pcm = pattern * 600
    started_s = time.perf_counter()
    onsets = audio_onsets(pcm, RATE_HZ)
    assert time.perf_counter() - started_s < 1.0
    assert len(onsets) == 600


def test_audio_onsets_finds_the_onsets_planted_in_the_shared_fixture() -> None:
    planted = json.loads((FIXTURE_DIR / "planted.json").read_text(encoding="utf-8"))
    pcm = (FIXTURE_DIR / "planted.pcm").read_bytes()
    onsets = audio_onsets(pcm, planted["rate_hz"])
    assert onsets == pytest.approx(tuple(planted["onsets_s"]), abs=planted["tolerance_s"])


def test_onset_fixture_generator_matches_the_committed_files(tmp_path: Path) -> None:
    import make_onset_fixture  # noqa: PLC0415

    make_onset_fixture.write(tmp_path)
    for name in ("planted.pcm", "planted.json"):
        assert (tmp_path / name).read_bytes() == (FIXTURE_DIR / name).read_bytes(), name
