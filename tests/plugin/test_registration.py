"""Tests for registering freerun with Hermes."""

import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest
from freerun.plugin import schemas
from freerun.plugin.daemon import DaemonClient
from freerun.plugin.registration import TOOLSET, register
from freerun.plugin.settings import setting_names

ROOT = Path(__file__).resolve().parents[2]


def manifest() -> dict[str, object]:
    """plugin.yaml read as flat keys and lists; enough for the fields these tests check."""
    fields: dict[str, object] = {}
    key = ""
    for line in (ROOT / "plugin.yaml").read_text(encoding="utf-8").splitlines():
        if line.startswith("  - ") and key:
            fields.setdefault(key, []).append(line[4:].strip())
        elif line and not line.startswith(" "):
            key, _, value = line.partition(":")
            value = value.split(" #")[0].strip()
            if value:
                fields[key] = value
    return fields


def test_register_registers_declared_tools(fake_ctx: object) -> None:
    register(fake_ctx)
    assert sorted(fake_ctx.tools) == sorted(manifest()["provides_tools"])
    assert {entry["toolset"] for entry in fake_ctx.tools.values()} == {TOOLSET}


def test_register_registers_declared_hooks(fake_ctx: object) -> None:
    register(fake_ctx)
    assert sorted(fake_ctx.hooks) == sorted(manifest()["provides_hooks"])


def test_register_registers_the_freerun_command_to_run_during_a_turn(fake_ctx: object) -> None:
    register(fake_ctx)
    entry = fake_ctx.commands["freerun"]
    assert entry["busy_policy"] == "dispatch"
    assert entry["args_hint"].startswith("start")
    reply = entry["handler"](
        "start", source=None, session_id="s1", session_key="s1", platform="cli"
    )
    assert "start freerun from the conversation" in reply.lower()


def test_register_registers_declared_middleware(fake_ctx: object) -> None:
    register(fake_ctx)
    assert sorted(fake_ctx.middleware) == sorted(manifest()["provides_middleware"])


@pytest.mark.parametrize("schema", schemas.TOOLS, ids=lambda schema: schema["name"])
def test_every_tool_schema_is_an_object_whose_required_fields_exist(
    schema: dict[str, object],
) -> None:
    parameters = schema["parameters"]
    assert parameters["type"] == "object"
    assert set(parameters.get("required", [])) <= set(parameters["properties"])
    assert schema["description"]
    for name, field in parameters["properties"].items():
        assert field.get("description"), name


def test_tool_schemas_match_their_names(fake_ctx: object) -> None:
    register(fake_ctx)
    for name, entry in fake_ctx.tools.items():
        assert entry["schema"]["name"] == name


def test_registered_handlers_take_the_ids_hermes_passes_and_ask_consent(
    fake_ctx: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[str] = []

    class Client:
        is_gone = False

        def connect(self, *, may_start: bool = True) -> object:
            return self

        def request(
            self, op: str, args: object, *, timeout_s: float, **_: object
        ) -> dict[str, object]:
            requests.append(op)
            return {"v": 1, "id": 1, "ok": True, "recording_id": "ab", "duration_us": 1_000_000}

    monkeypatch.setattr(DaemonClient, "attach", lambda settings, **_: Client())
    register(fake_ctx)
    stop = fake_ctx.tools["freerun_stop"]["handler"]
    # Hermes passes these keyword arguments to every tool handler (tools/calls.py).
    ids = {"task_id": "t", "session_id": "s1", "conversation_id": "c1", "user_task": None}
    assert json.loads(stop({}, **ids))["code"] == "consent_required"
    hook_ids = {"session_id": "s1", "conversation_id": "c1", "tool_call_id": "call-1"}
    asked, guarded, paused = fake_ctx.call_hook(
        "pre_tool_call", tool_name="freerun_start", args={}, **hook_ids
    )
    assert guarded is None
    assert paused is None
    assert asked["action"] == "approve"
    fake_ctx.call_hook("on_tool_start", tool_name="freerun_start", **hook_ids)
    assert json.loads(stop({}, **ids)) == {"recording_id": "ab", "duration_s": 1.0}
    other = {**ids, "session_id": "s2", "conversation_id": "c2"}
    assert json.loads(stop({}, **other))["code"] == "consent_required"
    assert requests == ["stop"]


def test_register_reads_settings(fake_ctx: object) -> None:
    fake_ctx.config = {"read_size": 512}
    register(fake_ctx)
    assert fake_ctx.tools["freerun_read"]["handler"].__self__._settings.read_size == 512


def test_register_tells_a_null_setting_from_a_missing_one(fake_ctx: object) -> None:
    fake_ctx.config = {"excluded_apps": None}
    register(fake_ctx)
    settings = fake_ctx.tools["freerun_read"]["handler"].__self__._settings
    [reason] = settings.capture_refusals
    assert reason.startswith("the setting excluded_apps=None is null")


def test_register_takes_defaults_for_settings_left_out(fake_ctx: object) -> None:
    fake_ctx.config = {}
    register(fake_ctx)
    settings = fake_ctx.tools["freerun_read"]["handler"].__self__._settings
    assert settings.capture_refusals == ()


def test_every_skill_is_registered(fake_ctx: object) -> None:
    register(fake_ctx)
    folders = {path.parent.name for path in (ROOT / "skills").glob("*/SKILL.md")}
    assert folders
    assert set(fake_ctx.skills) == folders
    for name, path in fake_ctx.skills.items():
        assert f"name: {name}\n" in path.read_text(encoding="utf-8")


def test_package_root_exposes_register() -> None:
    spec = importlib.util.spec_from_file_location(
        "freerun_root", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    assert callable(module.register)


def test_plugin_yaml_version_matches_release_manifest() -> None:
    released = json.loads((ROOT / ".release-please-manifest.json").read_text())["."]
    if released == "0.0.0":
        pytest.skip("no release yet")
    assert manifest()["version"] == released


def test_config_schema_covers_every_setting() -> None:
    text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
    schema_keys = {
        line.split(":")[0].strip()
        for line in text.split("config_schema:")[1].splitlines()
        if line.startswith("  ")
    }
    assert schema_keys == set(setting_names())


def test_pyproject_declares_no_dependencies() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "project" not in pyproject
    assert "build-system" not in pyproject
