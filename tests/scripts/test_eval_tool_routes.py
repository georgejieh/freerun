"""Tests for the tool routes evaluation."""

from pathlib import Path

import eval_tool_routes
import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sessions" / "tool_routes.jsonl"


def test_the_count_takes_direct_bridged_and_act_and_watch_calls() -> None:
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    # computer_use, mcp__computer_use, freerun_act_and_watch, a bridge batch entry, a legacy
    # single bridge call; web_search, a tool message, read_file and bad arguments count nothing.
    assert eval_tool_routes.count_computer_use(lines) == 5


def test_a_session_without_tool_calls_counts_zero() -> None:
    assert eval_tool_routes.count_computer_use(['{"messages": [{"role": "user"}]}', ""]) == 0


def test_a_dry_run_prints_every_command_and_runs_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_run(*_: object, **__: object) -> None:
        raise AssertionError("a dry run ran a command")

    monkeypatch.setattr(eval_tool_routes.subprocess, "run", no_run)
    code = eval_tool_routes.main(["--dry-run", "--work-dir", str(tmp_path), "--model", "m"])
    assert code == 0
    out = capsys.readouterr().out
    assert out.count("hermes -z") == len(eval_tool_routes.JOBS)
    assert out.count("sessions export") == len(eval_tool_routes.JOBS)
    assert "--model m" in out
    assert list(tmp_path.iterdir()) == []
