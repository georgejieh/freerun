"""The recording this Hermes process started, and the keys of the conversation that owns it.

freerund stops a recording when the connection that started it ends, so the record names that
connection and holds only while it is open. A start reserves the record before it is sent: the
exact owner id freerund will hold, and the conversation and session keys that owner answers to.
The start's answer commits it with the recording id and the connection, replacing any held
record, since freerund runs one recording at a time; a refusal drops the reservation and leaves
the held record as it was. A grant that moves from a session id to a conversation id while the
record exists adds the new key, so the record never depends on what the consent cache keeps.

A recording also stops without this process: by the stop hotkey, two Esc presses, or `/freerun
stop` in another Hermes process. An answer to a request sent while the record is held that names
no recording, or another one, shows that the record's recording is gone and drops the record, so
a record never stands for a later recording, even one of the same owner.
"""

import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol


class Connection(Protocol):
    """A connection to freerund, as the record needs it."""

    @property
    def is_gone(self) -> bool:
        """Whether the connection has ended or is closing."""
        ...


@dataclass(slots=True)
class Record:
    """One owner: its id at freerund, its keys, and the recording it started on `connection`."""

    owner_id: str
    keys: set[str]
    recording_id: str | None = None
    connection: Connection | None = None


class Ownership:
    """The owner record of this process's recording.

    Every method holds the lock briefly and calls nothing outside this class, so a caller may
    hold its own locks while it calls one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: Record | None = None
        self._pending: Record | None = None

    def reserve(self, owner_id: str, keys: Iterable[str]) -> None:
        """Reserve the record of a start about to be sent with `owner_id`."""
        with self._lock:
            self._pending = Record(owner_id, {key for key in keys if key})

    def commit(self, recording_id: str | None, connection: Connection) -> None:
        """Make the reserved record the held one, for the recording started on `connection`."""
        with self._lock:
            if self._pending is not None:
                self._pending.recording_id = recording_id
                self._pending.connection = connection
                self._held, self._pending = self._pending, None

    def roll_back(self) -> None:
        """Drop the reserved record of a start that left no recording."""
        with self._lock:
            self._pending = None

    def alias(self, key: str, new_key: str) -> None:
        """Let every record that answers to `key` answer to `new_key` too."""
        with self._lock:
            for record in (self._live(), self._pending):
                if record is not None and key in record.keys:
                    record.keys.add(new_key)

    def answers_to(self, key: object) -> bool:
        """Whether the held or reserved record answers to `key`."""
        with self._lock:
            records = (self._live(), self._pending)
            return any(record is not None and key in record.keys for record in records)

    def record_for(self, key: str) -> Record | None:
        """The held record when it answers to `key`, else None."""
        with self._lock:
            held = self._live()
            return held if held is not None and key in held.keys else None

    def held(self) -> Record | None:
        """The held record, to pass to `observed` with the answer to a request sent now."""
        with self._lock:
            return self._live()

    def is_held(self) -> bool:
        """Whether a record is held, so its connection holds a recording and must stay open."""
        with self._lock:
            return self._live() is not None

    def take(self, keys: Iterable[str]) -> Record | None:
        """The held record, dropped, when it answers to any of `keys`; else None."""
        with self._lock:
            held = self._live()
            if held is None or held.keys.isdisjoint(keys):
                return None
            self._held = None
            return held

    def observed(self, record: Record | None, recording_id: object) -> bool:
        """Drop `record` when an answer shows its recording is gone; whether it was dropped.

        `record` is what `held` returned before the request was sent, so the answer was made
        after its recording started. `recording_id` is the recording freerund holds by that
        answer, or None when it holds none. A record already replaced or dropped is left alone.
        """
        with self._lock:
            if record is None or self._held is not record or record.recording_id == recording_id:
                return False
            self._held = None
            return True

    def _live(self) -> Record | None:
        """The held record, dropped once its connection has ended; the caller holds the lock."""
        held = self._held
        if held is not None and (held.connection is None or held.connection.is_gone):
            self._held = held = None
        return held
