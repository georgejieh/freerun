"""Which route media takes to the model, learned from each session's API requests."""

import threading
from dataclasses import dataclass
from typing import Literal

Route = Literal["codex", "frames_only", "unknown"]
CODEX_PROVIDER = "openai-codex"
MAX_SESSIONS = 256


@dataclass(frozen=True, slots=True)
class Endpoint:
    """The provider, model and base URL of a session's latest API request."""

    provider: str
    model: str
    base_url: str


class RouteTable:
    """The latest endpoint of each session, filled by the `pre_api_request` hook.

    The table keeps the `MAX_SESSIONS` sessions with the most recent requests. Hermes calls hooks
    and tools from several threads, so every access holds the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._endpoints: dict[str, Endpoint] = {}

    def on_pre_api_request(
        self,
        *,
        session_id: str = "",
        provider: str = "",
        model: str = "",
        base_url: str = "",
        **_: object,
    ) -> None:
        """Record the endpoint of a request about to be sent; the provider name is lower-cased."""
        if not session_id:
            return
        endpoint = Endpoint(str(provider).strip().lower(), model, base_url)
        with self._lock:
            self._endpoints.pop(session_id, None)
            self._endpoints[session_id] = endpoint
            if len(self._endpoints) > MAX_SESSIONS:
                del self._endpoints[next(iter(self._endpoints))]

    def endpoint(self, session_id: str) -> Endpoint | None:
        """The session's latest endpoint, or None before its first request."""
        with self._lock:
            return self._endpoints.get(session_id)

    def route_for(self, session_id: str) -> Route:
        """`codex` for the Codex backend, `unknown` before the first request, else `frames_only`."""
        endpoint = self.endpoint(session_id)
        if endpoint is None:
            return "unknown"
        return "codex" if endpoint.provider == CODEX_PROVIDER else "frames_only"
