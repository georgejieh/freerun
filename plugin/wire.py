"""Messages between the plugin and freerund, and the assembly of blob responses.

The pipe keeps message boundaries, so each message is one JSON control message or one chunk.
A control message is a UTF-8 JSON object of at most 64 KiB with an unsigned 32-bit `id`. A chunk
is a 16-byte header (byte 0 is 0x00, so a chunk is never JSON; bytes 1 to 3 are zero; then the
request id, the sequence number and a zero word, each a u32 little-endian) and at most 256 KiB of
data. A blob response is a header control message (`id`, `total_bytes`, `chunks`,
`content_type`), its chunks in sequence from 0, then a trailer (`end`, `bytes_sent`, `stopped`)
or an error response for the same id in place of the trailer.

`native/src/wire.rs` implements the same format with the same names and error codes.
"""

import json
import math
import struct
from dataclasses import dataclass

MAX_CONTROL_BYTES = 64 * 1024
MAX_CHUNK_DATA_BYTES = 256 * 1024
CHUNK_HEADER_BYTES = 16
MAX_ID = 0xFFFF_FFFF
MAX_U64 = 0xFFFF_FFFF_FFFF_FFFF
_CHUNK_HEADER = struct.Struct("<4sIII")
_CHUNK_MARKER = b"\x00\x00\x00\x00"


class WireError(Exception):
    """A message or stream that breaks the wire format. `code` names the rule it breaks."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def _is_u32(value: object) -> bool:
    """Whether `value` is an integer, not a bool, in the range of a u32."""
    return type(value) is int and 0 <= value <= MAX_ID


def _is_u64(value: object) -> bool:
    """Whether `value` is an integer, not a bool, in the range of a u64."""
    return type(value) is int and 0 <= value <= MAX_U64


@dataclass(frozen=True, slots=True)
class Control:
    """One JSON control message. `fields` is the whole object, `id` included."""

    fields: dict[str, object]

    def __post_init__(self) -> None:
        if not _is_u32(self.fields.get("id")):
            raise WireError("bad_id", "a control message needs an `id` from 0 to 4294967295")

    @property
    def id(self) -> int:
        """The request id the message belongs to."""
        return int(self.fields["id"])


@dataclass(frozen=True, slots=True)
class Chunk:
    """One binary chunk of a blob: its request id, its sequence number from 0, and its data."""

    id: int
    sequence: int
    data: bytes

    def __post_init__(self) -> None:
        if not _is_u32(self.id):
            raise WireError("bad_id", "a chunk id must be from 0 to 4294967295")
        if not _is_u32(self.sequence):
            raise ValueError("a chunk sequence must be from 0 to 4294967295")


@dataclass(frozen=True, slots=True)
class Blob:
    """A complete blob response. `is_stopped` says the sender ended it early on request."""

    id: int
    content_type: str
    data: bytes
    is_stopped: bool


@dataclass(frozen=True, slots=True)
class BlobError:
    """An error response that ended a blob stream in place of its trailer."""

    id: int
    code: str
    message: str


def encode(message: Control | Chunk) -> bytes:
    """The bytes of one message: canonical JSON for a control message, header and data for a chunk.

    Canonical JSON has sorted keys, no spaces, UTF-8 text without escapes for non-ASCII
    characters, and no trailing newline, so both implementations produce the same bytes. Raises
    `WireError` for a message that breaks the format: one too large, or fields that are not
    JSON, such as text that is not valid Unicode.
    """
    if isinstance(message, Chunk):
        if len(message.data) > MAX_CHUNK_DATA_BYTES:
            raise WireError("chunk_too_large", f"{len(message.data)} bytes of chunk data")
        header = _CHUNK_HEADER.pack(_CHUNK_MARKER, message.id, message.sequence, 0)
        return header + message.data
    try:
        encoded = json.dumps(
            message.fields,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise WireError("bad_control", f"not UTF-8 JSON ({error})") from None
    if len(encoded) > MAX_CONTROL_BYTES:
        raise WireError("control_too_large", f"{len(encoded)} bytes of control message")
    return encoded


def _reject_constant(name: str) -> object:
    """Refuse `NaN` and `Infinity`, which are not JSON."""
    raise ValueError(f"{name} is not JSON")


def _parse_finite(text: str) -> float:
    """A JSON number as a float, refusing one too large for a 64-bit float."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is out of range")
    return value


def decode(raw: bytes) -> Control | Chunk:
    """The message held in `raw`, one message as the pipe delivered it."""
    if not raw:
        raise WireError("truncated", "an empty message")
    if raw[0] == 0:
        if len(raw) < CHUNK_HEADER_BYTES:
            raise WireError("truncated", f"a chunk header of {len(raw)} bytes")
        marker, request_id, sequence, reserved = _CHUNK_HEADER.unpack_from(raw)
        if marker != _CHUNK_MARKER or reserved != 0:
            raise WireError("bad_reserved", "reserved chunk header bytes are not zero")
        data_bytes = len(raw) - CHUNK_HEADER_BYTES
        if data_bytes > MAX_CHUNK_DATA_BYTES:
            raise WireError("chunk_too_large", f"{data_bytes} bytes of chunk data")
        return Chunk(request_id, sequence, bytes(raw[CHUNK_HEADER_BYTES:]))
    if len(raw) > MAX_CONTROL_BYTES:
        raise WireError("control_too_large", f"{len(raw)} bytes of control message")
    try:
        fields = json.loads(
            raw.decode("utf-8"), parse_constant=_reject_constant, parse_float=_parse_finite
        )
    except ValueError as error:
        raise WireError("bad_control", f"not UTF-8 JSON ({error})") from None
    if not isinstance(fields, dict):
        raise WireError("bad_control", "a control message must be a JSON object")
    return Control(fields)


@dataclass(slots=True)
class _OpenStream:
    """A blob stream whose header has arrived: what it declared and what has come so far."""

    content_type: str
    total_bytes: int
    chunk_count: int
    parts: list[bytes]
    received_bytes: int = 0


class BlobAssembler:
    """Joins the chunks of each blob response on one connection, keyed by request id.

    `feed` takes every message the connection receives, in order. A header opens a stream, a
    chunk extends it, and a trailer or an error response for that id closes it. Any other control
    message is passed through. A message that breaks the format raises `WireError`, after which
    the connection is closed.
    """

    def __init__(self) -> None:
        self._streams: dict[int, _OpenStream] = {}

    def feed(self, message: Control | Chunk) -> Control | Blob | BlobError | None:
        """Take one message; return a complete result, a passed-through control or None."""
        if isinstance(message, Chunk):
            self._add_chunk(message)
            return None
        stream = self._streams.get(message.id)
        if stream is None:
            if "total_bytes" in message.fields:
                self._streams[message.id] = _open_stream(message)
                return None
            if "end" in message.fields:
                raise WireError("unknown_stream", f"a trailer for id {message.id} with no stream")
            return message
        del self._streams[message.id]
        if "end" in message.fields:
            return _close_stream(message, stream)
        if message.fields.get("ok") is False:
            return _blob_error(message)
        raise WireError("bad_control", f"id {message.id} has an open stream")

    def _add_chunk(self, chunk: Chunk) -> None:
        """Append a chunk to its stream after checking its order and the declared totals."""
        stream = self._streams.get(chunk.id)
        if stream is None:
            raise WireError("unknown_stream", f"a chunk for id {chunk.id} with no stream")
        if chunk.sequence != len(stream.parts):
            raise WireError(
                "sequence_gap", f"chunk {chunk.sequence} where {len(stream.parts)} was due"
            )
        received = stream.received_bytes + len(chunk.data)
        if len(stream.parts) >= stream.chunk_count or received > stream.total_bytes:
            raise WireError("total_mismatch", "more chunks or bytes than the header declared")
        stream.parts.append(chunk.data)
        stream.received_bytes = received


def _open_stream(header: Control) -> _OpenStream:
    """The stream a header control message declares."""
    total_bytes = header.fields.get("total_bytes")
    chunk_count = header.fields.get("chunks")
    content_type = header.fields.get("content_type")
    if not (_is_u64(total_bytes) and _is_u32(chunk_count) and isinstance(content_type, str)):
        raise WireError(
            "bad_control", "a blob header needs `total_bytes`, `chunks` and `content_type`"
        )
    return _OpenStream(content_type, int(total_bytes), int(chunk_count), [])


def _close_stream(trailer: Control, stream: _OpenStream) -> Blob:
    """The blob a trailer completes, after checking it against what arrived."""
    bytes_sent = trailer.fields.get("bytes_sent")
    is_stopped = trailer.fields.get("stopped")
    if not (
        trailer.fields.get("end") is True and _is_u64(bytes_sent) and isinstance(is_stopped, bool)
    ):
        raise WireError("bad_control", "a trailer needs `end`, `bytes_sent` and `stopped`")
    is_complete = (
        stream.received_bytes == stream.total_bytes and len(stream.parts) == stream.chunk_count
    )
    if bytes_sent != stream.received_bytes or not (is_complete or is_stopped):
        raise WireError(
            "total_mismatch",
            f"{stream.received_bytes} bytes in {len(stream.parts)} chunks arrived, "
            f"{bytes_sent} were sent and {stream.total_bytes} in {stream.chunk_count} declared",
        )
    return Blob(trailer.id, stream.content_type, b"".join(stream.parts), is_stopped)


def _blob_error(response: Control) -> BlobError:
    """The error an error response carries in place of a trailer."""
    error = response.fields.get("error")
    if not isinstance(error, dict):
        raise WireError("bad_control", "an error response needs an `error` object")
    code = error.get("code")
    message = error.get("message")
    if not (isinstance(code, str) and isinstance(message, str)):
        raise WireError("bad_control", "an error needs a `code` and a `message`")
    return BlobError(response.id, code, message)
