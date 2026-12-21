"""Tests for the tool schemas the model sees."""

from freerun.plugin import schemas
from freerun.plugin.live_request import DEFAULT_SPAN_US, MAX_WATCH_S, MIN_WATCH_S
from freerun.plugin.read_request import DEFAULT_SPAN_S, MAX_SIZE


def test_read_schema_states_the_default_range() -> None:
    description = schemas.READ["parameters"]["properties"]["start_s"]["description"]
    assert DEFAULT_SPAN_S == DEFAULT_SPAN_US / 1_000_000 == 10
    assert "a read with no range returns the last 10 s" in description


def test_read_schema_states_the_size_range() -> None:
    description = schemas.READ["parameters"]["properties"]["size"]["description"]
    assert f"128 to {MAX_SIZE}" in description
    assert "Never larger than the video" in description


def test_watch_schema_states_the_watch_range() -> None:
    description = schemas.WATCH["parameters"]["properties"]["seconds"]["description"]
    assert f"{MIN_WATCH_S:g} to {MAX_WATCH_S:g}" in description


def test_live_tools_take_no_source_and_name_times_in_seconds() -> None:
    for schema in (schemas.START, schemas.STOP, schemas.STATUS, schemas.MARK, schemas.WATCH):
        properties = schema["parameters"]["properties"]
        assert "source" not in properties
        assert not [name for name in properties if name.endswith("_us")]
