"""Tests for the one approval a person gives a conversation before freerun watches and listens."""

import json
from dataclasses import dataclass, field

import pytest
from freerun.plugin.consent import (
    CONSENT_REQUIRED,
    NOT_MAIN_AGENT,
    PROMPT,
    RULE_KEY,
    UNATTENDED,
    UNKNOWN_SENDER,
    Consent,
    rule_key,
)


@dataclass
class Turn:
    """What Hermes's plugin context reports about the running turn."""

    origin: str | None = None
    surface: str = "cli"
    delegated: bool = False
    fork: str = ""
    cron: object = None

    def turn_origin(self) -> str | None:
        return self.origin

    def session_surface(self) -> str:
        return self.surface

    def in_delegated_child(self) -> bool:
        return self.delegated

    def fork_origin(self) -> str:
        return self.fork

    def current_cron_execution(self) -> object:
        return self.cron


@dataclass
class Gate:
    """Hermes's approval gate: YOLO, saved answers per chat route, then the prompt."""

    answer: str = "once"
    yolo: bool = False
    always: set[str] = field(default_factory=set)
    session: set[tuple[str, str]] = field(default_factory=set)
    prompts: list[str] = field(default_factory=list)


@dataclass
class Host:
    """Runs tool calls the way Hermes does: hooks, the approval gate, then the handler."""

    turn: Turn = field(default_factory=Turn)
    gate: Gate = field(default_factory=Gate)
    route: str = "chat"
    other_plugin_rule: str | None = None
    approval_ids_have_session: bool = False
    captures: list[str] = field(default_factory=list)
    consent: Consent = field(init=False)

    def __post_init__(self) -> None:
        self.consent = Consent(self.turn)

    def handler(self, conversation_id: str, session_id: str) -> str:
        refusal = self.consent.refusal(conversation_id, session_id)
        if refusal is not None:
            return refusal
        self.captures.append(conversation_id or session_id)
        return "started"

    def approve(self, rule: str, message: str, ids: dict[str, str]) -> bool:
        pattern_key = f"plugin_rule:{rule}"
        if self.gate.yolo or pattern_key in self.gate.always:
            return True
        if (self.route, pattern_key) in self.gate.session:
            return True
        hook_ids = {"turn_id": ids["turn_id"], "tool_call_id": ids["tool_call_id"]}
        if self.approval_ids_have_session:
            hook_ids["session_id"] = ids["session_id"]
        self.consent.on_pre_approval_request(pattern_key=pattern_key, **hook_ids)
        self.gate.prompts.append(message)
        answer = self.gate.answer
        self.consent.on_post_approval_response(pattern_key=pattern_key, choice=answer, **hook_ids)
        if answer == "session":
            self.gate.session.add((self.route, pattern_key))
        if answer == "always":
            self.gate.always.add(pattern_key)
        return answer in {"once", "session", "always"}

    def call(
        self,
        tool_name: str,
        args: dict[str, object],
        session_id: str,
        call_id: str,
        conversation_id: str = "",
    ) -> str:
        ids = {
            "session_id": session_id,
            "conversation_id": conversation_id,
            "turn_id": f"turn-{session_id}-{call_id}",
            "tool_call_id": call_id,
            "task_id": "t",
        }
        directive = self.consent.on_pre_tool_call(tool_name=tool_name, args=args, **ids)
        if self.other_plugin_rule is not None:
            directive = {
                "action": "approve",
                "message": "other",
                "rule_key": self.other_plugin_rule,
            }
        result = None
        if directive is not None and directive["action"] == "block":
            result = directive["message"]
        elif directive is not None and not self.approve(
            directive["rule_key"], directive["message"], ids
        ):
            result = "BLOCKED: denied"
        if result is None:
            self.consent.on_tool_start(tool_name=tool_name, args=args, **ids)
            result = self.handler(conversation_id, session_id)
        self.consent.on_post_tool_call(tool_name=tool_name, args=args, result=result, **ids)
        return result

    def start(self, session_id: str, call_id: str, conversation_id: str = "") -> str:
        return self.call("freerun_start", {}, session_id, call_id, conversation_id)


@pytest.fixture(autouse=True)
def attended(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HERMES_CRON_SESSION", "HERMES_SESSION_ACTOR_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def host() -> Host:
    return Host()


def chat_host(monkeypatch: pytest.MonkeyPatch, person: str) -> Host:
    monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", person)
    return Host(turn=Turn(surface="telegram"))


def code(result: str) -> str:
    return json.loads(result)["code"]


def error(result: str) -> str:
    return json.loads(result)["error"]


def test_first_start_asks_with_the_full_scope(host: Host) -> None:
    assert host.start("s1", "c1") == "started"
    assert host.gate.prompts == [PROMPT]
    assert "screen and windows" in PROMPT
    assert "app audio, system audio and the microphone" in PROMPT


@pytest.mark.parametrize("answer", ["once", "session", "always"])
def test_one_approval_covers_later_starts_and_the_companion(host: Host, answer: str) -> None:
    host.gate.answer = answer
    host.start("s1", "c1")
    host.call("freerun_start", {"target": "window:Commons", "audio_sources": ["app"]}, "s1", "c2")
    host.call("freerun_start", {"target": "monitor:2"}, "s1", "c3")
    host.call("freerun_companion", {"op": "start"}, "s1", "c4")
    assert len(host.gate.prompts) == 1
    assert host.captures == ["s1"] * 4


def test_another_conversation_asks(host: Host) -> None:
    host.start("s1", "c1")
    host.start("s2", "c1")
    assert len(host.gate.prompts) == 2


def test_always_skips_the_prompt_after_a_restart(host: Host) -> None:
    host.gate.answer = "always"
    host.start("s1", "c1")
    restarted = Host(gate=host.gate)
    assert restarted.start("s2", "c1") == "started"
    assert len(host.gate.prompts) == 1
    assert host.gate.always == {f"plugin_rule:{RULE_KEY}"}


def test_hermes_settings_that_skip_prompts_stand_for_the_answer(host: Host) -> None:
    host.gate.yolo = True
    assert host.start("s1", "c1") == "started"
    assert host.gate.prompts == []


def test_denied_start_opens_no_capture_and_leaves_no_grant(host: Host) -> None:
    host.gate.answer = "deny"
    assert host.start("s1", "c1") == "BLOCKED: denied"
    assert host.captures == []
    assert code(host.handler("", "s1")) == "consent_required"


@pytest.mark.parametrize("ids", ["documented", "with_session"])
def test_a_denial_is_matched_with_the_documented_ids(host: Host, ids: str) -> None:
    host.approval_ids_have_session = ids == "with_session"
    host.gate.answer = "deny"
    host.start("s1", "c1")
    host.consent.on_tool_start(tool_name="freerun_start", session_id="s1", tool_call_id="c1")
    assert code(host.handler("", "s1")) == "consent_required"


def test_a_repeated_call_id_in_another_session_grants_nothing(host: Host) -> None:
    host.consent.on_pre_tool_call(
        tool_name="freerun_start", args={}, session_id="A", turn_id="tA", tool_call_id="call_0"
    )
    host.consent.on_tool_start(tool_name="tool_search", session_id="B", tool_call_id="call_0")
    host.consent.on_tool_start(tool_name="tool_search", session_id="A", tool_call_id="call_0")
    host.consent.on_post_approval_response(
        pattern_key=f"plugin_rule:{RULE_KEY}", choice="deny", turn_id="tA", tool_call_id="call_0"
    )
    host.consent.on_tool_start(tool_name="freerun_start", session_id="A", tool_call_id="call_0")
    assert code(host.handler("", "A")) == "consent_required"


def test_another_plugins_prompt_does_not_grant(host: Host) -> None:
    host.other_plugin_rule = "guard"
    assert code(host.start("s1", "c1")) == "consent_required"
    assert host.gate.prompts == ["other"]
    host.other_plugin_rule = None
    host.start("s1", "c2")
    assert host.gate.prompts == ["other", PROMPT]


def test_dispatch_without_a_grant_is_refused(host: Host) -> None:
    assert json.loads(host.handler("", "s1")) == {
        "error": CONSENT_REQUIRED,
        "code": "consent_required",
    }
    assert host.captures == []


def test_dispatch_while_a_prompt_is_open_is_refused(host: Host) -> None:
    host.consent.on_pre_tool_call(
        tool_name="freerun_start", args={}, session_id="s1", tool_call_id="c1"
    )
    assert code(host.handler("", "s1")) == "consent_required"


def test_dispatch_after_a_grant_runs(host: Host) -> None:
    host.start("s1", "c1")
    assert host.handler("", "s1") == "started"


def test_grant_survives_compression(host: Host) -> None:
    host.start("s1", "c1", conversation_id="s1")
    assert host.start("s2", "c2", conversation_id="s1") == "started"
    assert len(host.gate.prompts) == 1


def test_a_session_id_alone_finds_its_conversation_after_compression(host: Host) -> None:
    host.start("s1", "c1", conversation_id="s1")
    host.consent.on_post_compaction(session_id="s2", old_session_id="s1")
    assert host.handler("", "s2") == "started"
    host.consent.grant("", "s3")
    host.consent.on_post_compaction(session_id="s4", old_session_id="s3")
    assert host.handler("s3", "s4") == "started"


@pytest.mark.parametrize("answer", ["once", "session", "always"])
def test_a_grant_belongs_to_the_person_who_asked(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    host = chat_host(monkeypatch, "alice")
    host.gate.answer = answer
    host.start("s1", "c1")
    monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", "bob")
    assert code(host.handler("", "s1")) == "consent_required"
    host.start("s1", "c2")
    assert len(host.gate.prompts) == 2
    assert {rule_key("alice"), rule_key("bob")} == {"freerun:alice", "freerun:bob"}


def test_a_chat_turn_with_no_single_sender_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    host = chat_host(monkeypatch, "")
    assert host.start("s1", "c1") == UNKNOWN_SENDER
    assert error(host.handler("", "s1")) == UNKNOWN_SENDER
    with pytest.raises(ValueError, match="several people"):
        host.consent.grant("", "s1")
    assert host.gate.prompts == []


@pytest.mark.parametrize(
    "turn",
    [
        Turn(cron=object()),
        Turn(surface="webhook"),
        Turn(surface="msgraph_webhook"),
        Turn(surface="api_server"),
        Turn(origin="kanban_wake"),
        Turn(origin="process_notification"),
        Turn(origin="delegation_result"),
    ],
)
def test_unattended_turns_are_refused_even_with_a_grant(turn: Turn) -> None:
    host = Host(turn=turn)
    host.consent._grants[("s1", "")] = None
    assert host.start("s1", "c1") == UNATTENDED
    assert error(host.handler("", "s1")) == UNATTENDED
    assert host.gate.prompts == []
    assert host.captures == []


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_the_cron_marker_is_refused(
    host: Host, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("HERMES_CRON_SESSION", value)
    assert host.consent.blocker() == UNATTENDED


@pytest.mark.parametrize("turn", [Turn(delegated=True), Turn(fork="background_review")])
def test_subagents_and_forks_cannot_start(turn: Turn) -> None:
    host = Host(turn=turn)
    host.consent._grants[("s1", "")] = None
    assert host.start("s1", "c1") == NOT_MAIN_AGENT
    assert error(host.handler("", "s1")) == NOT_MAIN_AGENT


def test_user_command_grants_directly(host: Host) -> None:
    host.consent.grant("", "s1")
    assert host.start("s1", "c1") == "started"
    assert host.gate.prompts == []


def test_a_grant_needs_an_id(host: Host) -> None:
    with pytest.raises(ValueError, match="id"):
        host.consent.grant("", "")
    assert code(host.handler("", "")) == "consent_required"


def test_session_end_drops_the_grant(host: Host) -> None:
    host.start("s1", "c1")
    host.consent.on_session_end(session_id="s1")
    host.start("s1", "c2")
    assert len(host.gate.prompts) == 2


def test_session_end_after_compression_drops_the_conversation(host: Host) -> None:
    host.start("s1", "c1", conversation_id="s1")
    host.consent.on_post_compaction(session_id="s2", old_session_id="s1")
    host.consent.on_session_end(session_id="s2")
    assert code(host.handler("s1", "s2")) == "consent_required"


def test_reset_drops_the_old_session(host: Host) -> None:
    host.start("old", "c1")
    host.consent.on_session_end(session_id="new", old_session_id="old")
    assert code(host.handler("", "old")) == "consent_required"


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
    host = Host(turn=Turn(cron=object()))
    assert (
        host.consent.on_pre_tool_call(
            tool_name=tool_name, args=args, session_id="s1", tool_call_id="c1"
        )
        is None
    )


def test_call_without_ids_is_left_to_the_handler(host: Host) -> None:
    assert host.consent.on_pre_tool_call(tool_name="freerun_start", args={}) is None


def test_the_local_rule_key_covers_all_of_freerun(host: Host) -> None:
    directive = host.consent.on_pre_tool_call(
        tool_name="freerun_start", args={}, session_id="s1", tool_call_id="c1"
    )
    assert directive == {"action": "approve", "message": PROMPT, "rule_key": RULE_KEY}
