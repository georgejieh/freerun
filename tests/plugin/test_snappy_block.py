"""Tests for decompressing Snappy block data."""

import pytest
from freerun.plugin.snappy_block import SnappyError, decompress

LIMIT = 1 << 20


def test_literals_and_an_overlapping_one_byte_offset_copy() -> None:
    # Length 13; literal "abc"; copy 9 bytes from 3 back; literal "d".
    data = bytes([13, 0x08]) + b"abc" + bytes([0x15, 0x03, 0x00]) + b"d"
    assert decompress(data, max_bytes=LIMIT) == b"abcabcabcabcd"


def test_two_and_four_byte_offset_copies() -> None:
    # Length 9; literal "xyz"; copy 3 from 3 back (2-byte offset); copy 3 (4-byte offset).
    data = (
        bytes([9, 0x08]) + b"xyz" + bytes([(2 << 2) | 2, 3, 0]) + bytes([(2 << 2) | 3, 6, 0, 0, 0])
    )
    assert decompress(data, max_bytes=LIMIT) == b"xyzxyzxyz"


def test_a_literal_with_a_two_byte_length() -> None:
    payload = bytes(range(256)) * 2
    data = bytes([0x80, 0x04, 61 << 2]) + (len(payload) - 1).to_bytes(2, "little") + payload
    assert decompress(data, max_bytes=LIMIT) == payload


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (bytes([5, 0x08]) + b"ab", "ends inside"),
        (bytes([4, 0x00]) + b"a" + bytes([0x01, 0x05]), "before the start"),
        (bytes([9, 0x08]) + b"abc", "shorter"),
        (bytes([2, 0x08]) + b"abc", "longer"),
        (bytes([0x80, 0x80, 0x80, 0x80, 0x80, 0x01]), "varint"),
    ],
)
def test_invalid_data_is_refused(data: bytes, reason: str) -> None:
    with pytest.raises(SnappyError, match=reason):
        decompress(data, max_bytes=LIMIT)


def test_data_over_the_limit_is_refused_before_decoding() -> None:
    with pytest.raises(SnappyError, match="over 4"):
        decompress(bytes([5, 0x10]) + b"hello", max_bytes=4)
