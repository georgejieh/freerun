"""Decompression of the Snappy block format, which GitHub stores attestation bundles in.

The format (google/snappy, format_description.txt): the uncompressed length as a little-endian
base-128 varint, then elements. The low two bits of an element's tag byte give its kind: 0 is
a literal, 1 a copy with an 11-bit offset, 2 a copy with a 16-bit offset, 3 a copy with a
32-bit offset. A copy repeats bytes already written, from `offset` bytes back, and may overlap
what it writes.
"""

LITERAL = 0
COPY_1 = 1
COPY_2 = 2
COPY_4 = 3
# A literal tag above this length code takes its length from the next 1 to 4 bytes.
LITERAL_INLINE_MAX = 59
VARINT_MAX_BYTES = 5


class SnappyError(ValueError):
    """The data is not valid Snappy block data."""


def _varint(data: bytes) -> tuple[int, int]:
    """The varint at the start of `data` and the number of bytes it takes."""
    value = 0
    for index in range(min(len(data), VARINT_MAX_BYTES)):
        value |= (data[index] & 0x7F) << (7 * index)
        if data[index] < 0x80:
            return value, index + 1
    raise SnappyError("the length is not a valid varint")


def _take(data: bytes, start: int, count: int) -> bytes:
    """`count` bytes of `data` from `start`; raises `SnappyError` when fewer remain."""
    if start + count > len(data):
        raise SnappyError("the data ends inside an element")
    return data[start : start + count]


def decompress(data: bytes, *, max_bytes: int) -> bytes:
    """The bytes `data` encodes; raises `SnappyError` when invalid or longer than `max_bytes`."""
    length, index = _varint(data)
    if length > max_bytes:
        raise SnappyError(f"the data decompresses to {length} bytes, over {max_bytes}")
    out = bytearray()
    while index < len(data):
        tag = data[index]
        index += 1
        kind = tag & 0x03
        if kind == LITERAL:
            size = tag >> 2
            if size > LITERAL_INLINE_MAX:
                width = size - LITERAL_INLINE_MAX
                size = int.from_bytes(_take(data, index, width), "little")
                index += width
            size += 1
            out += _take(data, index, size)
            index += size
        else:
            if kind == COPY_1:
                size = 4 + ((tag >> 2) & 0x07)
                offset = ((tag >> 5) << 8) | _take(data, index, 1)[0]
                index += 1
            else:
                width = 2 if kind == COPY_2 else 4
                size = 1 + (tag >> 2)
                offset = int.from_bytes(_take(data, index, width), "little")
                index += width
            if offset == 0 or offset > len(out):
                raise SnappyError("a copy reaches before the start of the data")
            start = len(out) - offset
            while size > 0:
                piece = out[start : start + min(size, offset)]
                out += piece
                size -= len(piece)
        if len(out) > length:
            raise SnappyError("the data is longer than its stated length")
    if len(out) != length:
        raise SnappyError("the data is shorter than its stated length")
    return bytes(out)
