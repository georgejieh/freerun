"""Tests for the fixture generator."""

from pathlib import Path

import make_fixtures
import pytest


def make_with_side_file(_: str, out: Path) -> None:
    """A maker that leaves an intermediate file next to the fixture it writes."""
    out.with_name(f"{out.stem}_intermediate{out.suffix}").write_bytes(b"partial")
    out.write_bytes(b"fixture")


def test_only_the_fixtures_are_left_in_the_output_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        make_fixtures,
        "FIXTURES",
        {"first.mp4": make_with_side_file, "second.mkv": make_with_side_file},
    )
    paths = make_fixtures.make_all(tmp_path / "out", "ffmpeg")
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == [
        "first.mp4",
        "second.mkv",
    ]
    assert all(path.read_bytes() == b"fixture" for path in paths.values())
