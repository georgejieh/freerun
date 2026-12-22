"""Tests for finding a program on PATH without the current folder."""

import os
import sys
from pathlib import Path

import pytest
from freerun.plugin import provenance
from freerun.plugin.programs import find_program

NAME = "gh"
# The tests' autouse fixture replaces `find_gh` so no test runs a real gh; this one checks it.
FIND_GH = provenance.find_gh


def planted(folder: Path) -> Path:
    """A program called `NAME` in `folder`, as this platform names one."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / (f"{NAME}.exe" if sys.platform == "win32" else NAME)
    program.write_bytes(b"MZ")
    program.chmod(0o755)
    return program


def test_the_current_folder_is_never_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    planted(project)
    monkeypatch.chdir(project)
    assert find_program(NAME, path="") is None
    assert find_program(NAME, path=os.pathsep.join([".", "", "bin"])) is None
    assert find_program(NAME, path=str(project)) is None


def test_the_first_absolute_path_folder_holding_it_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    planted(tmp_path / "relative")
    installed = planted(tmp_path / "installed")
    later = planted(tmp_path / "later")
    search = os.pathsep.join(["relative", str(tmp_path / "empty"), f'"{installed.parent}"',
                              str(later.parent)])  # fmt: skip
    found = find_program(NAME, path=search)
    assert found is not None
    assert Path(found) == installed
    assert Path(found).is_absolute()


@pytest.mark.skipif(sys.platform != "win32", reason="drive-relative paths exist on Windows")
def test_a_path_entry_without_a_drive_is_not_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = planted(tmp_path / "rooted").parent
    monkeypatch.chdir(tmp_path)
    without_drive = str(folder)[len(folder.drive) :]
    assert find_program(NAME, path=without_drive) is None
    assert find_program(NAME, path=f"{folder.drive}rooted") is None


def test_gh_comes_from_path_never_from_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "none"))
    # Without it, `shutil.which` on Windows searches the current folder first.
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    assert FIND_GH() is None


def test_gh_runs_from_its_own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = planted(tmp_path / "gh-cli")
    runs: list[dict[str, object]] = []
    monkeypatch.setattr(provenance.subprocess, "run", lambda command, **kwargs: runs.append(kwargs))
    provenance.run_gh([str(gh), "--version"])
    assert runs[0]["cwd"] == gh.parent
