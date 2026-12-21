"""Shared test setup: the plugin as package `freerun`, and generated media fixtures."""

import contextlib
import json
import os
import sys
import types
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = ROOT / ".cache" / "fixtures"

package = types.ModuleType("freerun")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("freerun", package)

from freerun.plugin import provenance, release_http  # noqa: E402
from freerun.plugin.probe import find_tool  # noqa: E402
from freerun.plugin.settings import Settings  # noqa: E402
from make_fixtures import make_all  # noqa: E402


class NoNetwork(urllib.request.HTTPSHandler):
    """An HTTPS handler that fails the test that uses it."""

    def https_open(self, req: urllib.request.Request) -> None:
        raise AssertionError(f"a test tried to reach {req.full_url}")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the network and away from an installed gh CLI."""
    monkeypatch.setattr(release_http, "https_handler", NoNetwork)
    monkeypatch.setattr(provenance, "find_gh", lambda: None)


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

    `handle_function_call` stands in for Hermes's tool path: it runs the `pre_tool_call` hooks,
    which may block a call or ask approval for it (recorded in `approvals`), then `on_tool_start`,
    the handler in `callable_tools` and `post_tool_call`. Each call is recorded in `called`.
    """

    def __init__(self, config: dict[str, object] | None = None) -> None:
        self.config = config or {}
        self.tools: dict[str, dict[str, object]] = {}
        self.hooks: dict[str, list[Callable[..., object]]] = {}
        self.middleware: dict[str, list[Callable[..., object]]] = {}
        self.skills: dict[str, Path] = {}
        self.commands: dict[str, dict[str, object]] = {}
        self.callable_tools: dict[str, Callable[..., object]] = {}
        self.called: list[tuple[str, dict[str, object], dict[str, object]]] = []
        self.approvals: list[tuple[str, dict[str, object]]] = []

    def get_config(self, key: str, default: object = None) -> object:
        return self.config.get(key, default)

    def register_tool(self, **entry: object) -> None:
        self.tools[str(entry["name"])] = entry

    def register_hook(self, name: str, callback: Callable[..., object]) -> None:
        self.hooks.setdefault(name, []).append(callback)

    def register_middleware(self, kind: str, callback: Callable[..., object]) -> None:
        self.middleware.setdefault(kind, []).append(callback)

    def call_hook(self, name: str, **kwargs: object) -> list[object]:
        """What each callback registered for hook `name` returns, as Hermes collects them."""
        return [callback(**kwargs) for callback in self.hooks.get(name, [])]

    def handle_function_call(self, tool_name: str, args: dict, **ids: object) -> object:
        """A tool call through the hooks, as `tools.calls.handle_function_call` makes it."""
        self.called.append((tool_name, dict(args), dict(ids)))
        hook_ids = {key: value or "" for key, value in ids.items() if key != "user_task"}
        for directive in self.call_hook(
            "pre_tool_call", tool_name=tool_name, args=args, **hook_ids
        ):
            if not isinstance(directive, dict):
                continue
            if directive.get("action") == "block":
                result = json.dumps({"error": directive["message"]})
                self.call_hook("post_tool_call", tool_name=tool_name, args=args, result=result,
                               status="blocked", **hook_ids)  # fmt: skip
                return result
            if directive.get("action") == "approve":
                self.approvals.append((tool_name, directive))
        self.call_hook("on_tool_start", tool_name=tool_name, args=args, **hook_ids)
        result = self.callable_tools[tool_name](args, **ids)
        self.call_hook("post_tool_call", tool_name=tool_name, args=args, result=result,
                       duration_ms=100, status="ok", **hook_ids)  # fmt: skip
        return result

    def register_skill(self, name: str, path: Path) -> None:
        self.skills[name] = path

    def register_command(self, name: str, handler: Callable[..., object], **entry: object) -> None:
        self.commands[name] = {"handler": handler, **entry}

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
def fake_ctx(monkeypatch: pytest.MonkeyPatch) -> FakeContext:
    """A FakeContext whose `handle_function_call` serves as Hermes's `tools.calls`."""
    ctx = FakeContext()

    @contextlib.contextmanager
    def suppress_post_tool_call_hook(*, suppressed: bool = True) -> Iterator[None]:
        yield

    calls = types.ModuleType("tools.calls")
    calls.handle_function_call = ctx.handle_function_call
    calls.suppress_post_tool_call_hook = suppress_post_tool_call_hook
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.calls", calls)
    return ctx
