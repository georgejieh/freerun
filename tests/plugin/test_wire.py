"""Tests for the wire format: the golden cases in tests/fixtures/wire and the rules they cover."""

import json
import struct
from pathlib import Path

import pytest
from freerun.plugin.wire import (
    MAX_CHUNK_DATA_BYTES,
    MAX_CONTROL_BYTES,
    Blob,
    BlobAssembler,
    BlobError,
    Chunk,
    Control,
    WireError,
    decode,
    encode,
)

GOLDEN_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "wire"
CASES = sorted(path.stem for path in GOLDEN_DIR.glob("*.json"))
LENGTH = struct.Struct("<I")


def load_case(name: str) -> dict:
    return json.loads((GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8"))


def is_encodable(name: str) -> bool:
    """Whether every message of a case is a control message or a chunk an encoder writes."""
    return all("control" in entry or "chunk" in entry for entry in load_case(name)["messages"])


ENCODABLE_CASES = [name for name in CASES if is_encodable(name)]


def read_container(data: bytes) -> list[bytes]:
    """The messages of a `.bin` file: each a u32 little-endian length, then its bytes."""
    messages = []
    offset = 0
    while offset < len(data):
        (length,) = LENGTH.unpack_from(data, offset)
        offset += LENGTH.size
        messages.append(data[offset : offset + length])
        offset += length
    return messages


def build_generated(entry: dict) -> bytes:
    """The bytes of a generated message, which the `.bin` files do not store."""
    if "generated_chunk" in entry:
        spec = entry["generated_chunk"]
        header = struct.pack("<4xIII", spec["id"], spec["sequence"], 0)
        return header + bytes([spec["fill_byte"]]) * spec["data_bytes"]
    spec = entry["generated_control"]
    head = f'{{"id":{spec["id"]},"pad":"'.encode()
    tail = b'"}'
    return head + bytes([spec["fill_byte"]]) * (spec["total_bytes"] - len(head) - len(tail)) + tail


def raw_messages(name: str) -> list[bytes]:
    """The raw messages of a case, from its `.bin` file or built from its description."""
    bin_path = GOLDEN_DIR / f"{name}.bin"
    if bin_path.exists():
        return read_container(bin_path.read_bytes())
    return [build_generated(entry) for entry in load_case(name)["messages"]]


def as_entry(message: Control | Chunk) -> dict:
    """A decoded message in the form the `.json` files describe it."""
    if isinstance(message, Chunk):
        data = message.data.decode("ascii")
        return {"chunk": {"id": message.id, "sequence": message.sequence, "data": data}}
    return {"control": message.fields}


def as_output(output: Control | Blob | BlobError) -> dict:
    """An assembler output in the form the `.json` files describe it."""
    if isinstance(output, Control):
        return {"control": output.fields}
    if isinstance(output, Blob):
        return {
            "blob": {
                "id": output.id,
                "content_type": output.content_type,
                "data": output.data.decode("ascii"),
                "is_stopped": output.is_stopped,
            }
        }
    return {"blob_error": {"id": output.id, "code": output.code, "message": output.message}}


def run_case(name: str) -> dict:
    """Decode and feed a case's raw messages; return the outcome in the `.json` form."""
    assembler = BlobAssembler()
    outputs = []
    for index, raw in enumerate(raw_messages(name)):
        try:
            output = assembler.feed(decode(raw))
        except WireError as error:
            return {"error": error.code, "at": index}
        if output is not None:
            outputs.append(as_output(output))
    return {"outputs": outputs}


def test_every_listed_case_is_present() -> None:
    expected = {
        "hello",
        "read_request",
        "read_response_two_frames_and_wav",
        "error_out_of_range",
        "error_in_place_of_trailer",
        "chunk_sequence_gap",
        "chunk_over_256k",
        "control_over_64k",
        "total_bytes_mismatch",
        "unknown_stream_id",
        "id_wrap",
        "truncated_chunk_header",
    }
    assert expected <= set(CASES)


@pytest.mark.parametrize("name", CASES)
def test_decoding_a_case_gives_its_outcome(name: str) -> None:
    assert run_case(name) == load_case(name)["outcome"]


@pytest.mark.parametrize("name", ENCODABLE_CASES)
def test_decoded_messages_match_the_described_messages(name: str) -> None:
    decoded = [as_entry(decode(raw)) for raw in raw_messages(name)]
    assert decoded == load_case(name)["messages"]


@pytest.mark.parametrize("name", ENCODABLE_CASES)
def test_encoding_a_case_gives_its_bin_file(name: str) -> None:
    case = load_case(name)
    encoded = []
    for entry in case["messages"]:
        if "control" in entry:
            encoded.append(encode(Control(entry["control"])))
        else:
            spec = entry["chunk"]
            encoded.append(encode(Chunk(spec["id"], spec["sequence"], spec["data"].encode())))
    assert encoded == read_container((GOLDEN_DIR / f"{name}.bin").read_bytes())


def test_canonical_json_sorts_keys_and_keeps_non_ascii_text() -> None:
    message = Control({"op": "mark", "id": 9, "label": 'Größe "x"\n'})
    assert encode(message) == '{"id":9,"label":"Größe \\"x\\"\\n","op":"mark"}'.encode()


def test_control_message_of_exactly_64_kib_is_accepted() -> None:
    head = b'{"id":1,"pad":"'
    raw = head + b"a" * (MAX_CONTROL_BYTES - len(head) - 2) + b'"}'
    assert len(raw) == MAX_CONTROL_BYTES
    assert encode(decode(raw)) == raw


def test_encode_rejects_a_control_message_over_64_kib() -> None:
    with pytest.raises(WireError) as caught:
        encode(Control({"id": 1, "pad": "a" * MAX_CONTROL_BYTES}))
    assert caught.value.code == "control_too_large"


def test_chunk_of_exactly_256_kib_is_accepted() -> None:
    chunk = Chunk(1, 0, b"A" * MAX_CHUNK_DATA_BYTES)
    assert decode(encode(chunk)) == chunk


def test_encode_rejects_a_chunk_over_256_kib() -> None:
    with pytest.raises(WireError) as caught:
        encode(Chunk(1, 0, b"A" * (MAX_CHUNK_DATA_BYTES + 1)))
    assert caught.value.code == "chunk_too_large"


@pytest.mark.parametrize("position", [1, 2, 3, 12, 13, 14, 15])
def test_decode_rejects_nonzero_reserved_bytes(position: int) -> None:
    raw = bytearray(encode(Chunk(1, 0, b"AA")))
    raw[position] = 1
    with pytest.raises(WireError) as caught:
        decode(bytes(raw))
    assert caught.value.code == "bad_reserved"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"", "truncated"),
        (b'{"op":"status"}', "bad_id"),
        (b'{"id":-1}', "bad_id"),
        (b'{"id":1.0}', "bad_id"),
        (b'{"id":true}', "bad_id"),
        (b'{"id":"1"}', "bad_id"),
        (b"[1]", "bad_control"),
        (b'{"id":1', "bad_control"),
        (b"\xff", "bad_control"),
        (b'{"id":1,"x":NaN}', "bad_control"),
        (b'{"id":1,"x":1e400}', "bad_control"),
    ],
)
def test_decode_names_the_rule_a_control_message_breaks(raw: bytes, code: str) -> None:
    with pytest.raises(WireError) as caught:
        decode(raw)
    assert caught.value.code == code


def test_a_stopped_stream_returns_the_bytes_that_arrived() -> None:
    assembler = BlobAssembler()
    header = {"id": 1, "total_bytes": 4, "chunks": 2, "content_type": "text/plain"}
    assert assembler.feed(Control(header)) is None
    assert assembler.feed(Chunk(1, 0, b"AB")) is None
    trailer = Control({"id": 1, "end": True, "bytes_sent": 2, "stopped": True})
    assert assembler.feed(trailer) == Blob(1, "text/plain", b"AB", is_stopped=True)


def test_a_header_without_its_fields_is_rejected() -> None:
    with pytest.raises(WireError) as caught:
        BlobAssembler().feed(Control({"id": 1, "total_bytes": 2}))
    assert caught.value.code == "bad_control"


def test_streams_for_two_ids_interleave() -> None:
    assembler = BlobAssembler()
    for request_id in (1, 2):
        header = {"id": request_id, "total_bytes": 1, "chunks": 1, "content_type": "text/plain"}
        assembler.feed(Control(header))
    assembler.feed(Chunk(2, 0, b"2"))
    assembler.feed(Chunk(1, 0, b"1"))
    trailer = Control({"id": 1, "end": True, "bytes_sent": 1, "stopped": False})
    assert assembler.feed(trailer) == Blob(1, "text/plain", b"1", is_stopped=False)


def test_generator_output_matches_the_committed_files(tmp_path: Path) -> None:
    import make_wire_golden  # noqa: PLC0415

    for path in make_wire_golden.write_cases(tmp_path):
        assert path.read_bytes() == (GOLDEN_DIR / path.name).read_bytes(), path.name
