"""Tests for the tool errors of freerund's failures."""

import json

import pytest
from freerun.plugin.consent import CONSENT_REQUIRED
from freerun.plugin.daemon import DaemonError, DaemonGone, DaemonRequestError, DaemonUnsupported
from freerun.plugin.live_errors import (
    NOT_RECORDING,
    NOT_RECORDING_READ,
    OFF_WINDOWS,
    daemon_failure,
)


def failure(error: DaemonError | TimeoutError, op: str) -> dict[str, object]:
    return json.loads(daemon_failure(error, op))


@pytest.mark.parametrize(
    ("code", "op", "expected"),
    [
        ("not_recording", "mark", NOT_RECORDING),
        ("not_recording", "metadata", NOT_RECORDING_READ),
        ("consent_required", "start", CONSENT_REQUIRED),
        ("capture_failed", "start", "Capture could not start: no window"),
        ("cancelled", "watch", "The watch was cancelled before it returned anything."),
        ("bad_request", "read", "no window"),
    ],
)
def test_each_error_code_has_its_message(code: str, op: str, expected: str) -> None:
    assert failure(DaemonRequestError(code, "no window"), op) == {"error": expected, "code": code}


def test_busy_reads_say_to_wait_for_the_running_ones() -> None:
    error = failure(DaemonRequestError("busy", "2 reads are running"), "watch")["error"]
    assert error.startswith("freerund is busy: 2 reads are running.")


def test_unsupported_outside_reads_keeps_freerund_words() -> None:
    error = DaemonRequestError("unsupported", "freerund records on Windows only so far")
    assert failure(error, "start")["error"] == "freerund records on Windows only so far"


@pytest.mark.parametrize(
    ("error", "code", "words"),
    [
        (DaemonUnsupported("no"), "unsupported", OFF_WINDOWS),
        (TimeoutError(), "timeout", "did not answer `read` in time"),
        (DaemonGone("the connection to freerund ended"), "daemon_gone", "try again"),
        (DaemonError("no freerund binary is configured"), "daemon_failed", "binary is configured"),
    ],
)
def test_failures_to_reach_freerund_are_named(
    error: DaemonError | TimeoutError, code: str, words: str
) -> None:
    result = failure(error, "read")
    assert result["code"] == code
    assert words in result["error"]
