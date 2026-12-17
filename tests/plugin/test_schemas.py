"""Tests for the tool schemas the model sees."""

from freerun.plugin import schemas
from freerun.plugin.read_request import MAX_SIZE


def test_read_schema_states_the_default_range() -> None:
    description = schemas.READ["parameters"]["properties"]["start_s"]["description"]
    assert "only source returns the last 10 s" in description


def test_read_schema_states_the_size_range() -> None:
    description = schemas.READ["parameters"]["properties"]["size"]["description"]
    assert f"128 to {MAX_SIZE}" in description
    assert "Never larger than the video" in description
