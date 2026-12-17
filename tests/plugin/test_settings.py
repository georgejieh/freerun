"""Tests for reading settings."""

import logging

import pytest
from freerun.plugin.settings import Settings


def test_settings_defaults() -> None:
    settings = Settings()
    assert (settings.read_size, settings.read_fps, settings.max_frames_per_read) == (768, 2.0, 60)


def test_settings_read_known_keys() -> None:
    settings = Settings.from_mapping({"read_size": 1024, "read_fps": 5, "max_frames_per_read": 30})
    assert settings.read_size == 1024
    assert settings.read_fps == 5.0
    assert settings.max_frames_per_read == 30


def test_settings_ignore_unknown_and_mistyped_keys(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping(
            {"no_such_key": 1, "read_size": "big", "max_frames_per_read": True, "read_fps": "2"}
        )
    assert settings == Settings()
    assert "read_size" in caplog.text
    assert "max_frames_per_read" in caplog.text


def test_settings_treat_none_as_absent() -> None:
    assert Settings.from_mapping({"read_size": None}) == Settings()
