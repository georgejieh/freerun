"""Tests for the check runner, against a temporary repository."""

import subprocess
from pathlib import Path

import check
import pytest


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check, "NATIVE_MANIFEST", tmp_path / "native" / "Cargo.toml")
    return tmp_path


def test_tracked_files_include_untracked_and_exclude_ignored(repo: Path) -> None:
    (repo / "new.py").write_text("x = 1\n")
    (repo / "ignored.txt").write_text("x\n")
    assert check.tracked_files() == [Path(".gitignore"), Path("new.py")]


def test_text_rules_report_a_broken_file(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "notes.md").write_text("text \n")
    assert not check.check_text_rules()
    assert "notes.md:1: trailing whitespace" in capsys.readouterr().out


def test_text_rules_pass_on_clean_files(repo: Path) -> None:
    (repo / "notes.md").write_text("text\n")
    assert check.check_text_rules()


def test_cargo_steps_run_only_when_the_crate_exists(repo: Path) -> None:
    names = [step.name for step in check.steps(should_fix=False)]
    assert not any(name.startswith("cargo") for name in names)
    (repo / "native").mkdir()
    (repo / "native" / "Cargo.toml").write_text("")
    names = [step.name for step in check.steps(should_fix=False)]
    assert names[-3:] == ["cargo fmt", "cargo clippy", "cargo test"]


def test_fix_formats_before_checking(repo: Path) -> None:
    names = [step.name for step in check.steps(should_fix=True)]
    assert names[:3] == ["ruff format", "ruff fix", "ruff format"]


def test_main_stops_before_tools_when_text_rules_fail(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "notes.md").write_text("text \n")
    monkeypatch.setattr(check, "steps", lambda **_: pytest.fail("tools ran"))
    assert check.main([]) == 1
