"""Tests for starting freerund."""

import pytest
from freerun.plugin.daemon_spawn import minimal_environment


def test_daemon_environment_holds_only_the_listed_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    environment = minimal_environment()
    assert environment["SYSTEMROOT"] == r"C:\Windows"
    assert "OPENAI_API_KEY" not in environment
    assert "PATH" not in environment
