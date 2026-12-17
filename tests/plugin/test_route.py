"""Tests for routing by the session's provider."""

from freerun.plugin.route import MAX_SESSIONS, RouteTable


def test_codex_provider_routes_to_codex() -> None:
    table = RouteTable()
    table.on_pre_api_request(session_id="s1", provider="openai-codex", model="m", base_url="u")
    assert table.route_for("s1") == "codex"


def test_unknown_session_route_is_unknown() -> None:
    assert RouteTable().route_for("nobody") == "unknown"


def test_route_follows_a_model_switch() -> None:
    table = RouteTable()
    table.on_pre_api_request(session_id="s1", provider="openai-codex", model="m", base_url="u")
    table.on_pre_api_request(session_id="s1", provider="openrouter", model="other", base_url="v")
    assert table.route_for("s1") == "frames_only"
    assert table.endpoint("s1").model == "other"


def test_request_without_a_session_is_ignored() -> None:
    table = RouteTable()
    table.on_pre_api_request(provider="openai-codex", api_mode="responses", request={})
    assert table.endpoint("") is None


def test_provider_name_is_normalised() -> None:
    table = RouteTable()
    table.on_pre_api_request(session_id="s1", provider=" OpenAI-Codex ", model="m", base_url="u")
    assert table.route_for("s1") == "codex"


def test_table_keeps_only_the_latest_sessions() -> None:
    table = RouteTable()
    table.on_pre_api_request(session_id="kept", provider="openai-codex")
    for index in range(MAX_SESSIONS + 10):
        table.on_pre_api_request(session_id=f"s{index}", provider="openai-codex")
        if index == MAX_SESSIONS // 2:
            table.on_pre_api_request(session_id="kept", provider="openai-codex")
    assert table.endpoint("s0") is None
    assert table.endpoint("kept") is not None
    assert table.endpoint(f"s{MAX_SESSIONS + 9}") is not None
