"""What a read returns, before it becomes a Hermes tool result."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Frame:
    """One JPEG frame, base64-encoded, at its time in seconds from the start of the source."""

    t_s: float
    jpeg_b64: str


@dataclass(frozen=True, slots=True)
class ReadResult:
    """The frames and audio of one read.

    `start_s` and `end_s` are the range actually covered, which can be shorter than the range
    asked for. `wav_b64` is a 16 kHz mono WAV of that range, base64-encoded. `notes` say what
    was reduced, skipped or left out.
    """

    start_s: float
    end_s: float
    frames: tuple[Frame, ...]
    wav_b64: str | None
    notes: tuple[str, ...]
