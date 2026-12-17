"""Tests for routing by the session's provider."""

from freerun.plugin.route import RouteTable


def test_codex_provider_routes_to_codex() -> None:
    table = RouteTable()
    table.on_pre_api_request(session_id="s1", provider="openai-codex", model="m", base_url="u")
    assert table.route_for("s1") == "codex"


def test_unknown_session_is_frames_only() -> None:
    assert RouteTable().route_for("nobody") == "frames_only"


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
