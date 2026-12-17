"""Tests for linking the checkout into a Hermes home."""

from pathlib import Path

import dev_link
import pytest


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    path = tmp_path / "checkout"
    path.mkdir()
    (path / "plugin.yaml").write_text("name: freerun\n", encoding="utf-8")
    return path


def test_link_points_the_plugin_folder_at_the_checkout(tmp_path: Path, checkout: Path) -> None:
    link = dev_link.link_plugin(tmp_path / "home", checkout)
    assert link == tmp_path / "home" / "plugins" / "freerun"
    assert (link / "plugin.yaml").read_text(encoding="utf-8") == "name: freerun\n"


def test_linking_twice_keeps_the_link(tmp_path: Path, checkout: Path) -> None:
    first = dev_link.link_plugin(tmp_path / "home", checkout)
    assert dev_link.link_plugin(tmp_path / "home", checkout) == first


def test_existing_folder_is_not_replaced(tmp_path: Path, checkout: Path) -> None:
    installed = tmp_path / "home" / "plugins" / "freerun"
    installed.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        dev_link.link_plugin(tmp_path / "home", checkout)
    assert installed.is_dir()


def test_remove_deletes_only_the_link(tmp_path: Path, checkout: Path) -> None:
    link = dev_link.link_plugin(tmp_path / "home", checkout)
    dev_link.unlink_plugin(tmp_path / "home", checkout)
    assert not link.exists()
    assert (checkout / "plugin.yaml").is_file()


def test_remove_refuses_a_real_folder(tmp_path: Path, checkout: Path) -> None:
    installed = tmp_path / "home" / "plugins" / "freerun"
    installed.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        dev_link.unlink_plugin(tmp_path / "home", checkout)
    assert installed.is_dir()


def test_home_option_wins_over_hermes_home(tmp_path: Path) -> None:
    environ = {"HERMES_HOME": str(tmp_path / "env")}
    assert dev_link.development_home(tmp_path / "option", environ) == tmp_path / "option"


def test_home_comes_from_hermes_home_without_an_option(tmp_path: Path) -> None:
    environ = {"HERMES_HOME": str(tmp_path)}
    assert dev_link.development_home(None, environ) == tmp_path


def test_no_home_is_not_defaulted_to_the_normal_one() -> None:
    assert dev_link.development_home(None, {"LOCALAPPDATA": "elsewhere"}) is None


def test_main_refuses_without_a_home(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert dev_link.main([]) == 1
    assert "--home" in capsys.readouterr().err


def test_main_links_into_the_given_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert dev_link.main(["--home", str(tmp_path)]) == 0
    assert (tmp_path / "plugins" / "freerun").exists()
    assert dev_link.main(["--home", str(tmp_path), "--remove"]) == 0
    assert not (tmp_path / "plugins" / "freerun").exists()
