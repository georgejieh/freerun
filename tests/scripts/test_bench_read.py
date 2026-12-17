"""Tests for the read benchmark's arguments."""

import bench_read
import pytest


@pytest.mark.parametrize("runs", ["0", "-3"])
def test_runs_below_one_are_rejected(runs: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        bench_read.main(["--runs", runs])
    assert exit_info.value.code == 2
    assert "--runs" in capsys.readouterr().err
