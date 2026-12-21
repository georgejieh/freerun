"""Shared test setup: the plugin as package `freerun`, and generated media fixtures."""

import os
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = ROOT / ".cache" / "fixtures"

package = types.ModuleType("freerun")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("freerun", package)

from freerun.plugin.probe import find_tool  # noqa: E402
from freerun.plugin.settings import Settings  # noqa: E402
from make_fixtures import make_all  # noqa: E402


def require_tool(name: str) -> str:
    """Path of an ffmpeg tool; skips the test without it, and fails it in CI."""
    path = find_tool(name)
    if path is None:
        message = f"{name} not found on PATH"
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


def debug_binary() -> Path:
    """Where `cargo build` in native/ writes the daemon."""
    target = Path(os.environ.get("CARGO_TARGET_DIR") or "target")
    if not target.is_absolute():
        target = ROOT / "native" / target
    return target / "debug" / ("freerund.exe" if sys.platform == "win32" else "freerund")


@pytest.fixture
def native_settings() -> Settings:
    """Settings that run the debug build of freerund; skips off Windows and without the build."""
    if sys.platform != "win32":
        pytest.skip("freerund serves on Windows only so far")
    path = debug_binary()
    if not path.is_file():
        message = f"{path} is not built; run `cargo build` in native/"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    return Settings(daemon_path=str(path))


class FakeContext:
    """Records what a plugin registers and serves settings from a dictionary.

    `dispatch_tool` runs the handlers in `dispatchable` and records each call in `dispatched`.
    """

    def __init__(self, config: dict[str, object] | None = None) -> None:
        self.config = config or {}
        self.tools: dict[str, dict[str, object]] = {}
        self.hooks: dict[str, list[Callable[..., object]]] = {}
        self.skills: dict[str, Path] = {}
        self.dispatchable: dict[str, Callable[..., object]] = {}
        self.dispatched: list[tuple[str, dict[str, object], dict[str, object]]] = []

    def get_config(self, key: str, default: object = None) -> object:
        return self.config.get(key, default)

    def register_tool(self, **entry: object) -> None:
        self.tools[str(entry["name"])] = entry

    def register_hook(self, name: str, callback: Callable[..., object]) -> None:
        self.hooks.setdefault(name, []).append(callback)

    def call_hook(self, name: str, **kwargs: object) -> list[object]:
        """What each callback registered for hook `name` returns, as Hermes collects them."""
        return [callback(**kwargs) for callback in self.hooks.get(name, [])]

    def dispatch_tool(self, tool_name: str, args: dict, **kwargs: object) -> object:
        self.dispatched.append((tool_name, dict(args), dict(kwargs)))
        return self.dispatchable[tool_name](args, **kwargs)

    def register_skill(self, name: str, path: Path) -> None:
        self.skills[name] = path

    def session_surface(self) -> str:
        return "cli"

    def session_source(self) -> str:
        return "cli"

    def turn_origin(self) -> str | None:
        return None

    def in_delegated_child(self) -> bool:
        return False

    def fork_origin(self) -> str:
        return ""

    def current_cron_execution(self) -> object:
        return None


@pytest.fixture
def fake_ctx() -> FakeContext:
    return FakeContext()
