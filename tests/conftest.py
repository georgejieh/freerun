"""Shared test setup: the plugin as package `freerun`, and generated media fixtures."""

import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = ROOT / ".cache" / "fixtures"

package = types.ModuleType("freerun")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("freerun", package)

from freerun.plugin.probe import find_tool  # noqa: E402
from make_fixtures import make_all  # noqa: E402


def require_tool(name: str) -> str:
    """Path of an ffmpeg tool; skips the test without it, and fails it in CI."""
    path = find_tool(name)
    if path is None:
        message = f"{name} not found on PATH or in Hermes's tool folders"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    return path


@pytest.fixture(scope="session")
def ffmpeg() -> str:
    return require_tool("ffmpeg")


@pytest.fixture(scope="session")
def ffprobe() -> str:
    return require_tool("ffprobe")


@pytest.fixture(scope="session")
def media(ffmpeg: str) -> dict[str, Path]:
    """Every media fixture by file name, built on first use."""
    return make_all(FIXTURE_DIR, ffmpeg)
