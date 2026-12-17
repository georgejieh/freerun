"""Tests for `godot/addons/freerun`, run against a copy of `godot/tests` under Godot."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.godot

REPOSITORY = Path(__file__).resolve().parents[2]
ADDON_DIRECTORY = REPOSITORY / "godot" / "addons" / "freerun"
PROJECT_DIRECTORY = REPOSITORY / "godot" / "tests"
RUN_TIMEOUT_S = 120
FIXED_FPS = 60
PROJECT_FILES = ("project.godot", "main.tscn", "main.gd")


def _godot_binary() -> str:
    binary = os.environ.get("FREERUN_GODOT") or shutil.which("godot")
    if binary is None:
        pytest.skip("godot is not on PATH and FREERUN_GODOT is not set")
    return binary


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the test project with the addon inside it and its import cache built."""
    destination = tmp_path_factory.mktemp("godot_project")
    for name in PROJECT_FILES:
        shutil.copy(PROJECT_DIRECTORY / name, destination / name)
    shutil.copytree(ADDON_DIRECTORY, destination / "addons" / "freerun")
    subprocess.run(
        [_godot_binary(), "--headless", "--path", str(destination), "--import"],
        check=False,
        capture_output=True,
        timeout=RUN_TIMEOUT_S,
    )
    return destination


def _run(project: Path, user_arguments: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            _godot_binary(),
            "--headless",
            "--path",
            str(project),
            "--fixed-fps",
            str(FIXED_FPS),
            "--",
            *user_arguments,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT_S,
    )


def _replay(
    project: Path, tmp_path: Path, script: object
) -> tuple[dict, subprocess.CompletedProcess[str]]:
    script_path = tmp_path / "script.json"
    script_path.write_text(script if isinstance(script, str) else json.dumps(script))
    out_path = tmp_path / "out.json"
    result = _run(
        project,
        ["--freerun-script", str(script_path), "--out", str(out_path), "--max-frames", "600"],
    )
    recorded = json.loads(out_path.read_text()) if out_path.exists() else {}
    return recorded, result


def test_inputs_arrive_at_the_frame_of_their_time(project: Path, tmp_path: Path):
    script = {
        "quit_after_s": 3.0,
        "inputs": [
            {"t_s": 1.0, "action": "ui_accept", "pressed": True},
            {"t_s": 1.1, "action": "ui_accept", "pressed": False},
            {"t_s": 2.0, "key": "SPACE", "pressed": True},
            {"t_s": 2.5, "mouse_button": 1, "position": [640, 360], "pressed": True},
        ],
    }
    recorded, result = _replay(project, tmp_path, script)
    assert result.returncode == 0, result.stderr
    received = recorded["received"]
    assert [entry["kind"] for entry in received] == ["action", "action", "key", "mouse_button"]
    assert [entry["frame"] for entry in received] == [60, 66, 120, 150]
    assert received[2]["key"] == "Space"
    assert received[3]["position"] == [640, 360]
    assert received[1]["pressed"] is False


def test_quit_after_ends_the_run_at_that_time(project: Path, tmp_path: Path):
    recorded, result = _replay(project, tmp_path, {"quit_after_s": 2.0, "inputs": []})
    assert result.returncode == 0, result.stderr
    assert recorded["frames"] == 2 * FIXED_FPS


def test_seed_makes_random_numbers_repeat(project: Path, tmp_path: Path):
    first, _ = _replay(project, tmp_path, {"seed": 7, "quit_after_s": 0.5})
    second, _ = _replay(project, tmp_path, {"seed": 7, "quit_after_s": 0.5})
    other, _ = _replay(project, tmp_path, {"seed": 8, "quit_after_s": 0.5})
    assert first["random_values"] == second["random_values"]
    assert first["random_values"] != other["random_values"]


def test_without_a_script_nothing_is_injected_and_the_run_does_not_quit(
    project: Path, tmp_path: Path
):
    out_path = tmp_path / "out.json"
    result = _run(project, ["--out", str(out_path), "--max-frames", "180"])
    recorded = json.loads(out_path.read_text())
    assert result.returncode == 0, result.stderr
    assert recorded["received"] == []
    assert recorded["frames"] == 180


def _with_inputs(*inputs: dict) -> dict:
    return {"quit_after_s": 1.0, "inputs": list(inputs)}


PRESS = {"t_s": 0.5, "pressed": True}


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("not json", "not a JSON object"),
        ("[1, 2]", "not a JSON object"),
        ({"inputs": []}, "quit_after_s"),
        ({"quit_after_s": "soon", "inputs": []}, "quit_after_s"),
        ({"quit_after_s": 0, "inputs": []}, "quit_after_s"),
        ({"quit_after_s": -1.0, "inputs": []}, "quit_after_s"),
        ('{"quit_after_s": 1e999, "inputs": []}', "quit_after_s must be a finite number"),
        (_with_inputs({"action": "ui_accept", "pressed": True}), "no numeric t_s"),
        (_with_inputs(PRESS), "needs one of"),
        (_with_inputs({**PRESS, "key": "NOT_A_KEY"}), "unknown key"),
        (
            _with_inputs(
                {"t_s": 0.6, "action": "ui_accept", "pressed": True},
                {"t_s": 0.4, "action": "ui_accept", "pressed": False},
            ),
            "before the previous",
        ),
        (_with_inputs({**PRESS, "action": "ui_accept", "key": "SPACE"}), "only one of"),
        (
            _with_inputs({**PRESS, "action": "ui_accept", "mouse_button": 1, "position": [0, 0]}),
            "only one of",
        ),
        (_with_inputs({**PRESS, "action": ""}), "non-empty string"),
        (_with_inputs({**PRESS, "action": 5}), "non-empty string"),
        (_with_inputs({**PRESS, "mouse_button": 0, "position": [0, 0]}), "positive integer"),
        (_with_inputs({**PRESS, "mouse_button": 1.5, "position": [0, 0]}), "positive integer"),
        (_with_inputs({**PRESS, "mouse_button": "left", "position": [0, 0]}), "positive integer"),
        (_with_inputs({**PRESS, "t_s": -0.5, "action": "ui_accept"}), "negative t_s"),
        (_with_inputs({**PRESS, "t_s": 1.0, "action": "ui_accept"}), "at or after quit_after_s"),
        (_with_inputs({**PRESS, "t_s": 1.5, "action": "ui_accept"}), "at or after quit_after_s"),
    ],
    ids=[
        "bad-json",
        "not-object",
        "no-quit-time",
        "quit-time-not-number",
        "quit-time-zero",
        "quit-time-negative",
        "quit-time-infinite",
        "no-time",
        "no-kind",
        "unknown-key",
        "unsorted",
        "action-and-key",
        "action-and-mouse",
        "empty-action",
        "numeric-action",
        "mouse-button-zero",
        "mouse-button-fraction",
        "mouse-button-string",
        "negative-time",
        "time-at-quit",
        "time-after-quit",
    ],
)
def test_invalid_script_exits_with_code_1(
    project: Path, tmp_path: Path, script: object, message: str
):
    _, result = _replay(project, tmp_path, script)
    assert result.returncode == 1
    assert "freerun:" in result.stderr
    assert message in result.stderr


def test_missing_script_file_exits_with_code_1(project: Path, tmp_path: Path):
    result = _run(project, ["--freerun-script", str(tmp_path / "absent.json")])
    assert result.returncode == 1
    assert "script file not found" in result.stderr
