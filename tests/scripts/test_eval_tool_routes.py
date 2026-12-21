"""Tests for the tool routes evaluation."""

import json
import subprocess
from pathlib import Path

import eval_tool_routes
import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sessions" / "tool_routes.jsonl"


def test_the_count_takes_direct_bridged_and_act_and_watch_calls() -> None:
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    # computer_use, mcp__computer_use, freerun_act_and_watch, a bridge batch entry, a legacy
    # single bridge call and a bridged freerun_act_and_watch; web_search, a tool message,
    # read_file and bad arguments count nothing.
    counts = eval_tool_routes.count_calls(lines)
    assert counts.computer_use == 6
    assert counts.sessions == 2


def test_the_count_takes_direct_and_bridged_freerun_start_calls() -> None:
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    assert eval_tool_routes.count_calls(lines).started == 2


def test_a_session_without_tool_calls_counts_zero_and_is_not_measured() -> None:
    counts = eval_tool_routes.count_calls(['{"messages": [{"role": "user"}]}', ""])
    assert counts == eval_tool_routes.Counts(sessions=1)
    assert not counts.is_measured


def test_no_session_is_not_measured() -> None:
    counts = eval_tool_routes.count_calls(["", "  "])
    assert counts == eval_tool_routes.Counts()
    assert not counts.is_measured


def test_a_session_with_freerun_start_is_measured_even_at_zero_calls() -> None:
    line = json.dumps(
        {
            "messages": [
                {"role": "assistant", "tool_calls": [{"function": {"name": "freerun_start"}}]}
            ]
        }
    )
    counts = eval_tool_routes.count_calls([line])
    assert counts.is_measured
    assert counts.computer_use == 0


def fake_hermes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session: str | None) -> None:
    """Make every hermes command succeed and export `session` as the job's session, if any."""

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if command[1:3] == ["sessions", "export"] and session is not None:
            Path(command[3]).write_text(session, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(eval_tool_routes.subprocess, "run", run)
    monkeypatch.setattr(eval_tool_routes.shutil, "which", lambda name: name)


def started_session(*names: str) -> str:
    calls = [{"function": {"name": name}} for name in ("freerun_start", *names)]
    return json.dumps({"messages": [{"role": "assistant", "tool_calls": calls}]}) + "\n"


def test_a_job_without_a_session_is_not_measured_and_fails_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_hermes(monkeypatch, tmp_path, "")
    assert eval_tool_routes.main(["--work-dir", str(tmp_path)]) == 2
    out = capsys.readouterr().out
    assert "not measured (no session)" in out
    assert "in 0 measured job(s)" in out


def test_a_job_that_never_called_freerun_start_is_not_measured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_hermes(monkeypatch, tmp_path, '{"messages": []}\n')
    assert eval_tool_routes.main(["--work-dir", str(tmp_path)]) == 2
    assert "not measured (no freerun_start call)" in capsys.readouterr().out


def test_measured_jobs_without_computer_use_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_hermes(monkeypatch, tmp_path, started_session("web_search"))
    assert eval_tool_routes.main(["--work-dir", str(tmp_path)]) == 0
    assert "total: 0 computer_use call(s)" in capsys.readouterr().out


def test_a_measured_job_that_used_computer_use_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_hermes(monkeypatch, tmp_path, started_session("computer_use"))
    assert eval_tool_routes.main(["--work-dir", str(tmp_path)]) == 1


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
