"""Tests for finding the target freerund records from the model's `target` argument."""

import sys

import pytest
from freerun.plugin import window_target
from freerun.plugin.window_target import Window, resolve_target, visible_windows

WINDOWS = [
    Window(0x10, "Godot Engine - Commons"),
    Window(0x20, "Commons (DEBUG)"),
    Window(0x30, "Notes"),
]


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(window_target, "visible_windows", lambda: WINDOWS)


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("screen", ("screen", False)),
        ("monitor:1", ("monitor:1", False)),
        ("window:1234", ("window:1234", True)),
        ("window:0x4D2", ("window:0x4D2", True)),
        ("test_pattern", ("test_pattern", False)),
    ],
)
def test_targets_freerund_takes_pass_unchanged(target: str, expected: tuple[str, bool]) -> None:
    assert resolve_target(target) == expected


@pytest.mark.usefixtures("windows")
def test_a_full_title_wins_over_titles_that_contain_it() -> None:
    assert resolve_target("window:notes") == ("window:48", True)


@pytest.mark.usefixtures("windows")
def test_a_title_contained_in_one_window_names_it() -> None:
    assert resolve_target("window:DEBUG") == ("window:32", True)


@pytest.mark.usefixtures("windows")
def test_a_title_in_several_windows_lists_them() -> None:
    with pytest.raises(ValueError, match=r"2 windows match 'commons'.*window:0x10.*window:0x20"):
        resolve_target("window:commons")


@pytest.mark.usefixtures("windows")
def test_a_title_in_no_window_is_refused() -> None:
    with pytest.raises(ValueError, match="no visible window"):
        resolve_target("window:Paint")


@pytest.mark.parametrize("target", [5, False, "", "  "])
def test_a_target_that_is_not_text_is_refused(target: object) -> None:
    with pytest.raises(ValueError, match="target must be screen, monitor:<n>"):
        resolve_target(target)


@pytest.mark.skipif(sys.platform != "win32", reason="window titles are read on Windows only")
def test_visible_windows_have_handles_and_titles() -> None:
    assert all(window.handle and window.title for window in visible_windows())
