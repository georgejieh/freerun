"""Tests for the fixture generator."""

from pathlib import Path

import make_fixtures
import pytest


def test_only_the_fixtures_are_left_in_the_output_folder(
    tmp_path: Path, ffmpeg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        make_fixtures,
        "FIXTURES",
        {
            "rotated.mp4": make_fixtures.make_rotated,
            "broken.mp4": make_fixtures.make_broken,
        },
    )
    paths = make_fixtures.make_all(tmp_path / "out", ffmpeg)
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == [
        "broken.mp4",
        "rotated.mp4",
    ]
    assert all(path.stat().st_size > 0 for path in paths.values())
