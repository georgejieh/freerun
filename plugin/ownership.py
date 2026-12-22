"""The recording this Hermes process started, and the keys of the conversation that owns it.

A start reserves the record before it is sent: the exact owner id freerund will hold, and the
conversation and session keys that owner answers to. The start's answer commits it with the
recording id, or a refusal rolls it back. A grant that moves from a session id to a conversation
id while the record exists adds the new key, so the record never depends on what the consent
cache keeps. Only an answer about the recording it holds clears the record: a stop that names
it, a stop by its owner id that freerund refuses because that owner runs nothing, or a `status`
that shows it is gone.

When the owner's conversation ends, the record owes a stop. It keeps owing it until freerund
confirms the recording stopped or is gone, so a stop that fails is sent again later.
"""

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass


@dataclass(slots=True)
class _Record:
    """One owner: its id at freerund, its keys, and what is known of its recording."""

    owner_id: str
    keys: set[str]
    # None until an answer names the recording, as after a start whose answer was lost.
    recording_id: str | None = None
    is_owed_stop: bool = False


class Ownership:
    """The owner record of this process's recording.

    Every method holds the lock briefly and calls nothing outside this class, so a caller may
    hold its own locks while it calls one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: _Record | None = None
        self._pending: _Record | None = None

    def reserve(self, owner_id: str, keys: Iterable[str]) -> None:
        """Reserve the record of a start about to be sent with `owner_id`."""
        with self._lock:
            self._pending = _Record(owner_id, {key for key in keys if key})

    def commit(self, recording_id: str | None, *, is_owed_stop: bool = False) -> None:
        """Make the reserved record the held one, for `recording_id`.

        A start freerund accepted means any earlier recording has ended, so it replaces the
        held record. `is_owed_stop` marks a recording the start's caller could not keep.
        """
        with self._lock:
            if self._pending is None:
                return
            self._pending.recording_id = recording_id
            self._pending.is_owed_stop = is_owed_stop
            self._held, self._pending = self._pending, None

    def roll_back(self) -> None:
        """Drop the reserved record of a start that started nothing."""
        with self._lock:
            self._pending = None

    def alias(self, key: str, new_key: str) -> None:
        """Let every record that answers to `key` answer to `new_key` too."""
        with self._lock:
            for record in (self._held, self._pending):
                if record is not None and key in record.keys:
                    record.keys.add(new_key)

    def answers_to(self, key: object) -> bool:
        """Whether the held or reserved record answers to `key`."""
        with self._lock:
            return any(
                record is not None and key in record.keys for record in (self._held, self._pending)
            )

    def owner_id_for(self, key: str) -> str | None:
        """The owner id of the held record when it answers to `key`, else None."""
        with self._lock:
            held = self._held
            return held.owner_id if held is not None and key in held.keys else None

    def is_owner_id(self, owner_id: object) -> bool:
        """Whether `owner_id` is the held record's owner id."""
        with self._lock:
            return self._held is not None and self._held.owner_id == owner_id

    def is_held(self) -> bool:
        """Whether a record is held, so the connection that started it must stay open."""
        with self._lock:
            return self._held is not None

    def end(self, keys: Iterable[str]) -> None:
        """Mark the held record as owing a stop when it answers to any of `keys`."""
        with self._lock:
            if self._held is not None and not self._held.keys.isdisjoint(keys):
                self._held.is_owed_stop = True

    def owed_stop(self) -> str | None:
        """The owner id of a held record that owes a stop, or None."""
        with self._lock:
            held = self._held
            return held.owner_id if held is not None and held.is_owed_stop else None

    def stopped(self, recording_id: object, owner_id: str | None = None) -> None:
        """Clear the held record when a stop answer names its recording.

        A stop sent with `owner_id` stopped that owner's recording, so it also clears a held
        record of that owner whose recording id was never learned.
        """
        with self._lock:
            held = self._held
            if held is None:
                return
            is_named = held.recording_id is not None and held.recording_id == recording_id
            is_owners = owner_id == held.owner_id and held.recording_id is None
            if is_named or is_owners:
                self._held = None

    def runs_nothing(self, owner_id: str) -> None:
        """Clear the held record of `owner_id`: freerund says that owner runs no recording."""
        with self._lock:
            if self._held is not None and self._held.owner_id == owner_id:
                self._held = None

    def confirm(self, status: Mapping[str, object]) -> bool:
        """Whether `status` shows the held recording still held; clears the record if not."""
        with self._lock:
            held = self._held
            if held is None:
                return False
            recording_id = status.get("recording_id")
            is_running = (
                status.get("recording") is True
                and status.get("owner") == held.owner_id
                and held.recording_id in {None, recording_id}
            )
            if not is_running:
                self._held = None
            elif held.recording_id is None and isinstance(recording_id, str):
                held.recording_id = recording_id
            return is_running
