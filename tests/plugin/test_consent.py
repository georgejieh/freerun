"""Tests for the one approval a session gives before freerun watches and listens."""

import json
from dataclasses import dataclass, field

import pytest
from freerun.plugin.consent import (
    CONSENT_REQUIRED,
    CRON_REFUSED,
    RULE_KEY,
    Consent,
    in_cron_session,
    prompt,
    requested_audio,
)


@dataclass
class Gate:
    """Hermes's approval gate: asks the user unless the rule key was allowed "always"."""

    answer: str = "once"
    always: set[str] = field(default_factory=set)
    prompts: list[str] = field(default_factory=list)

    def ask(self, message: str, rule_key: str) -> bool:
        if rule_key in self.always:
            return True
        self.prompts.append(message)
        if self.answer == "always":
            self.always.add(rule_key)
        return self.answer != "deny"


@dataclass
class Host:
    """Runs tool calls the way Hermes does: hooks, the gate, then the handler."""

    consent: Consent
    gate: Gate = field(default_factory=Gate)
    captures: list[str] = field(default_factory=list)
    calls: int = 0

    def handler(self, tool_name: str, args: dict[str, object], session_id: str) -> str:
        sources = requested_audio(args) if tool_name == "freerun_start" else frozenset()
        refusal = self.consent.refusal(session_id, sources)
        if refusal is not None:
            return refusal
        self.captures.append(session_id)
        return "started"

    def call(self, tool_name: str, args: dict[str, object], session_id: str) -> str:
        self.calls += 1
        ids = {"session_id": session_id, "tool_call_id": f"call-{self.calls}", "task_id": "t"}
        directive = self.consent.on_pre_tool_call(tool_name=tool_name, args=args, **ids)
        result = None
        if directive is not None and directive["action"] == "block":
            result = directive["message"]
        elif directive is not None and not self.gate.ask(
            directive["message"], directive["rule_key"]
        ):
            result = "BLOCKED: denied"
        if result is None:
            self.consent.on_tool_start(tool_name=tool_name, args=args, **ids)
            result = self.handler(tool_name, args, session_id)
        self.consent.on_post_tool_call(tool_name=tool_name, args=args, result=result, **ids)
        return result

    def dispatch(self, tool_name: str, args: dict[str, object], session_id: str) -> str:
        """`ctx.dispatch_tool`: straight to the handler, no hooks."""
        return self.handler(tool_name, args, session_id)


@pytest.fixture
def host() -> Host:
    return Host(Consent(is_cron=lambda: False))


def code(result: str) -> str:
    return json.loads(result)["code"]


def test_first_start_asks(host: Host) -> None:
    assert host.call("freerun_start", {}, "s1") == "started"
    assert host.gate.prompts == [prompt(None, frozenset({"system", "mic"}))]
    assert "the whole screen" in host.gate.prompts[0]


def test_later_starts_and_the_companion_do_not_ask(host: Host) -> None:
    host.call("freerun_start", {}, "s1")
    host.call("freerun_start", {"target": "window:Commons", "audio_sources": ["mic"]}, "s1")
    host.call("freerun_companion", {"op": "start"}, "s1")
    assert len(host.gate.prompts) == 1
    assert host.captures == ["s1", "s1", "s1"]


def test_a_new_audio_source_asks_again(host: Host) -> None:
    host.call("freerun_start", {"target": "app:Commons"}, "s1")
    host.call("freerun_start", {"target": "app:Commons", "audio_sources": ["app", "system"]}, "s1")
    assert len(host.gate.prompts) == 2
    assert "system audio" in host.gate.prompts[1]


def test_app_audio_approval_does_not_cover_system_audio() -> None:
    consent = Consent(is_cron=lambda: False)
    consent.grant("s1", frozenset({"app"}))
    assert code(consent.refusal("s1", frozenset({"system"}))) == "consent_required"
    assert consent.refusal("s1", frozenset({"app"})) is None


def test_another_session_asks(host: Host) -> None:
    host.call("freerun_start", {}, "s1")
    host.call("freerun_start", {}, "s2")
    assert len(host.gate.prompts) == 2


def test_always_grant_skips_the_prompt_in_a_new_session(host: Host) -> None:
    host.gate.answer = "always"
    host.call("freerun_start", {}, "s1")
    restarted = Host(Consent(is_cron=lambda: False), gate=host.gate)
    assert restarted.call("freerun_start", {}, "s2") == "started"
    assert len(host.gate.prompts) == 1
    assert host.gate.always == {RULE_KEY}


def test_denied_start_opens_no_capture_and_leaves_no_grant(host: Host) -> None:
    host.gate.answer = "deny"
    assert host.call("freerun_start", {}, "s1") == "BLOCKED: denied"
    assert host.captures == []
    assert code(host.dispatch("freerun_start", {}, "s1")) == "consent_required"


def test_dispatch_without_a_grant_is_refused(host: Host) -> None:
    result = host.dispatch("freerun_start", {}, "s1")
    assert json.loads(result) == {"error": CONSENT_REQUIRED, "code": "consent_required"}
    assert host.captures == []
    assert host.gate.prompts == []


def test_dispatch_while_a_prompt_is_open_is_refused(host: Host) -> None:
    directive = host.consent.on_pre_tool_call(
        tool_name="freerun_start", args={}, session_id="s1", tool_call_id="c1"
    )
    assert directive is not None
    assert directive["action"] == "approve"
    assert code(host.dispatch("freerun_start", {}, "s1")) == "consent_required"


def test_dispatch_after_a_grant_runs(host: Host) -> None:
    host.call("freerun_start", {}, "s1")
    assert host.dispatch("freerun_companion", {"op": "start"}, "s1") == "started"


def test_cron_is_refused() -> None:
    host = Host(Consent(is_cron=lambda: True))
    assert host.call("freerun_start", {}, "s1") == CRON_REFUSED
    assert host.gate.prompts == []
    assert code(host.dispatch("freerun_start", {}, "s1")) == "consent_required"
    assert host.captures == []


def test_cron_is_refused_even_with_a_grant() -> None:
    consent = Consent(is_cron=lambda: True)
    consent.grant("s1", frozenset({"system", "mic"}))
    assert json.loads(consent.refusal("s1", frozenset()))["error"] == CRON_REFUSED


def test_user_command_grants_directly(host: Host) -> None:
    host.consent.grant("s1", requested_audio({}))
    assert host.call("freerun_start", {}, "s1") == "started"
    assert host.gate.prompts == []


def test_session_end_drops_the_grant(host: Host) -> None:
    host.call("freerun_start", {}, "s1")
    host.consent.on_session_end(session_id="s1")
    host.call("freerun_start", {}, "s1")
    assert len(host.gate.prompts) == 2


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("freerun_read", {"source": "live"}),
        ("freerun_companion", {"op": "stop"}),
        ("freerun_stop", {}),
        ("terminal", {"command": "ls"}),
    ],
)
def test_other_calls_are_not_gated(tool_name: str, args: dict[str, object]) -> None:
    consent = Consent(is_cron=lambda: True)
    assert (
        consent.on_pre_tool_call(tool_name=tool_name, args=args, session_id="s1", tool_call_id="c1")
        is None
    )


def test_call_without_ids_is_left_to_the_handler(host: Host) -> None:
    assert host.consent.on_pre_tool_call(tool_name="freerun_start", args={}) is None
    assert code(host.handler("freerun_start", {}, "")) == "consent_required"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({}, {"system", "mic"}),
        ({"target": "monitor:2"}, {"system", "mic"}),
        ({"target": "window:Commons"}, {"app"}),
        ({"target": "app:godot"}, {"app"}),
        ({"audio_sources": []}, set()),
        ({"audio_sources": ["mic", "speaker"]}, {"mic"}),
    ],
)
def test_requested_audio(args: dict[str, object], expected: set[str]) -> None:
    assert requested_audio(args) == expected


@pytest.mark.parametrize(
    ("target", "sources", "expected"),
    [
        (
            None,
            {"system", "mic"},
            "watch the whole screen and listen to system audio and the microphone?",
        ),
        ("monitor:2", set(), "watch monitor 2?"),
        ("window:Commons", {"app"}, 'watch the window "Commons" and listen to the app\'s audio?'),
        (
            "app:godot",
            {"app", "system", "mic"},
            "the app's audio, system audio and the microphone?",
        ),
    ],
)
def test_prompt_names_target_and_audio(target: object, sources: set[str], expected: str) -> None:
    assert expected in prompt(target, frozenset(sources))


@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_cron_session_from_the_environment(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HERMES_CRON_SESSION", value)
    assert in_cron_session()


@pytest.mark.parametrize("value", ["", "0", "false"])
def test_other_sessions_are_not_cron(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HERMES_CRON_SESSION", value)
    assert not in_cron_session()
