"""Which route media takes to the model, learned from each session's API requests."""

import threading
from dataclasses import dataclass
from typing import Literal

Route = Literal["codex", "frames_only"]
CODEX_PROVIDER = "openai-codex"


@dataclass(frozen=True, slots=True)
class Endpoint:
    """The provider, model and base URL of a session's latest API request."""

    provider: str
    model: str
    base_url: str


class RouteTable:
    """The latest endpoint of each session, filled by the `pre_api_request` hook.

    Hermes calls hooks and tools from several threads, so every access holds the lock.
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
        """Record the endpoint of a request about to be sent."""
        if not session_id:
            return
        with self._lock:
            self._endpoints[session_id] = Endpoint(provider, model, base_url)

    def endpoint(self, session_id: str) -> Endpoint | None:
        """The session's latest endpoint, or None before its first request."""
        with self._lock:
            return self._endpoints.get(session_id)

    def route_for(self, session_id: str) -> Route:
        """`codex` when the session's provider is the Codex backend; `frames_only` otherwise."""
        endpoint = self.endpoint(session_id)
        if endpoint is not None and endpoint.provider == CODEX_PROVIDER:
            return "codex"
        return "frames_only"
