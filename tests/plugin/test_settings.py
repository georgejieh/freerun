"""Tests for reading settings."""

import logging

import pytest
from freerun.plugin.settings import Settings


def test_settings_defaults() -> None:
    settings = Settings()
    assert (settings.read_size, settings.read_fps, settings.max_frames_per_read) == (768, 2.0, 60)
    assert settings.excluded_apps == ()


def test_settings_read_known_keys() -> None:
    settings = Settings.from_mapping(
        {"read_size": 1024, "read_fps": 5, "excluded_apps": ["Signal", "1Password"]}
    )
    assert settings.read_size == 1024
    assert settings.read_fps == 5.0
    assert settings.excluded_apps == ("Signal", "1Password")


def test_settings_ignore_unknown_and_mistyped_keys(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping(
            {"no_such_key": 1, "read_size": "big", "hot_s": True, "excluded_apps": [1]}
        )
    assert settings == Settings()
    assert "read_size" in caplog.text
    assert "hot_s" in caplog.text


def test_settings_treat_none_as_absent() -> None:
    assert Settings.from_mapping({"daemon_path": None}) == Settings()
