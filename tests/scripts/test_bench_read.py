"""Tests for the read benchmark."""

from pathlib import Path

import bench_read
import pytest


@pytest.mark.parametrize("runs", ["0", "-3"])
def test_runs_below_one_are_rejected(runs: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        bench_read.main(["--runs", runs])
    assert exit_info.value.code == 2
    assert "--runs" in capsys.readouterr().err


def test_a_failed_source_build_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_ffmpeg(_: str, *args: str) -> None:
        Path(args[-1]).write_bytes(b"partial")
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(bench_read, "BENCH_DIR", tmp_path)
    monkeypatch.setattr(bench_read, "run_ffmpeg", failing_ffmpeg)
    with pytest.raises(RuntimeError):
        bench_read.source_file("ffmpeg", "1080p30.mp4")
    assert list(tmp_path.iterdir()) == []
