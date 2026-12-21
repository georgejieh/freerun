"""Write the wire protocol golden cases that the Python and Rust tests read.

Usage: python scripts/make_wire_golden.py [--out DIR]

Each case is `<case>.json`, the messages and the outcome expected from them, and, unless a message
is too large to store, `<case>.bin`, the raw messages. `tests/fixtures/wire/README.md` describes
both. The output depends only on this file, so a second run changes nothing.
"""

import argparse
import base64
import json
import struct
import sys
import types
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "tests" / "fixtures" / "wire"

package = types.ModuleType("freerun")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("freerun", package)

from freerun.plugin.wire import (  # noqa: E402
    MAX_CHUNK_DATA_BYTES,
    MAX_CONTROL_BYTES,
    MAX_ID,
    Chunk,
    Control,
    encode,
)

LENGTH = struct.Struct("<I")
# A JPEG start marker, a label and an end marker: enough to look like a frame, not to decode.
FRAME_BYTES = (b"\xff\xd8\xff\xe0frame zero\xff\xd9", b"\xff\xd8\xff\xe0frame one\xff\xd9")
# A WAV header for 16 kHz mono 16-bit PCM with four samples.
WAV_BYTES = (
    b"RIFF"
    + LENGTH.pack(44)
    + b"WAVEfmt "
    + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
    + b"data"
    + LENGTH.pack(8)
    + struct.pack("<4h", 0, 1000, -1000, 0)
)
MEDIA_TEXT = "\n".join(base64.b64encode(part).decode("ascii") for part in [*FRAME_BYTES, WAV_BYTES])
MEDIA_CHUNK_CHARS = 40


def control(**fields: object) -> dict[str, object]:
    """A control message entry."""
    return {"control": {"v": 1, **fields}}


def chunk(request_id: int, sequence: int, data: str) -> dict[str, object]:
    """A chunk entry whose data is ASCII text, as base64 media is."""
    return {"chunk": {"id": request_id, "sequence": sequence, "data": data}}


def blob_messages(request_id: int, text: str, chunk_chars: int) -> list[dict[str, object]]:
    """The header, chunks and trailer of a complete blob response carrying `text`."""
    parts = [text[start : start + chunk_chars] for start in range(0, len(text), chunk_chars)]
    return [
        control(
            id=request_id,
            ok=True,
            total_bytes=len(text),
            chunks=len(parts),
            content_type="text/plain",
        ),
        *(chunk(request_id, sequence, part) for sequence, part in enumerate(parts)),
        control(id=request_id, end=True, bytes_sent=len(text), stopped=False),
    ]


def blob_output(request_id: int, text: str) -> dict[str, object]:
    """The expected output of a complete blob response."""
    return {
        "blob": {
            "id": request_id,
            "content_type": "text/plain",
            "data": text,
            "is_stopped": False,
        }
    }


def outputs(*entries: dict[str, object]) -> dict[str, object]:
    """An outcome in which every message is accepted, with what the assembler hands on."""
    return {"outputs": list(entries)}


def failure(code: str, at: int) -> dict[str, object]:
    """An outcome in which message `at` (from 0) is rejected with error `code`."""
    return {"error": code, "at": at}


def cases() -> dict[str, dict]:
    """Every golden case by name: a description, its messages and the expected outcome."""
    hello = control(id=1, op="hello")
    hello_reply = control(id=1, ok=True, protocol=1, build="0.1.0")
    read = control(
        id=2,
        op="read",
        start_us=0,
        end_us=10_000_000,
        fps=2,
        size=768,
        modalities=["frames", "audio"],
        skip_unchanged=True,
    )
    error_reply = control(
        id=3,
        ok=False,
        error={"code": "out_of_range", "message": "the range starts after the recording ends"},
    )
    capture_error = control(
        id=4,
        ok=False,
        error={"code": "capture_failed", "message": 'the window "Größe" closed'},
    )
    gap_header = control(id=5, ok=True, total_bytes=6, chunks=3, content_type="text/plain")
    short_header = control(id=7, ok=True, total_bytes=30, chunks=2, content_type="text/plain")
    wrap_text = "AAAA"
    status = control(id=0, op="status")
    return {
        "hello": {
            "description": "A hello request and its reply: control messages pass through.",
            "messages": [hello, hello_reply],
            "outcome": outputs(hello, hello_reply),
        },
        "read_request": {
            "description": "A read request with a list, a boolean and integer times.",
            "messages": [read],
            "outcome": outputs(read),
        },
        "read_response_two_frames_and_wav": {
            "description": "A blob of two base64 frames and a base64 WAV, one per line, in "
            f"chunks of {MEDIA_CHUNK_CHARS} bytes.",
            "messages": blob_messages(2, MEDIA_TEXT, MEDIA_CHUNK_CHARS),
            "outcome": outputs(blob_output(2, MEDIA_TEXT)),
        },
        "error_out_of_range": {
            "description": "An error reply with no stream open passes through.",
            "messages": [error_reply],
            "outcome": outputs(error_reply),
        },
        "error_in_place_of_trailer": {
            "description": "An error reply ends an open stream in place of its trailer.",
            "messages": [
                control(id=4, ok=True, total_bytes=8, chunks=2, content_type="text/plain"),
                chunk(4, 0, "AAAA"),
                capture_error,
            ],
            "outcome": outputs(
                {
                    "blob_error": {
                        "id": 4,
                        "code": "capture_failed",
                        "message": 'the window "Größe" closed',
                    }
                }
            ),
        },
        "chunk_sequence_gap": {
            "description": "Chunk 2 arrives where chunk 1 is due.",
            "messages": [gap_header, chunk(5, 0, "AA"), chunk(5, 2, "AA")],
            "outcome": failure("sequence_gap", 2),
        },
        "chunk_over_256k": {
            "description": "A chunk with one byte more data than allowed, built from a fill byte.",
            "messages": [
                {
                    "generated_chunk": {
                        "id": 6,
                        "sequence": 0,
                        "fill_byte": ord("A"),
                        "data_bytes": MAX_CHUNK_DATA_BYTES + 1,
                    }
                }
            ],
            "outcome": failure("chunk_too_large", 0),
        },
        "control_over_64k": {
            "description": 'A control message one byte over the limit: {"id":6,"pad":"aaa...a"}.',
            "messages": [
                {
                    "generated_control": {
                        "id": 6,
                        "fill_byte": ord("a"),
                        "total_bytes": MAX_CONTROL_BYTES + 1,
                    }
                }
            ],
            "outcome": failure("control_too_large", 0),
        },
        "total_bytes_mismatch": {
            "description": "The trailer ends the stream with fewer bytes than the header declared.",
            "messages": [
                short_header,
                chunk(7, 0, "AAAAAAAAAA"),
                chunk(7, 1, "BBBBBBBBBB"),
                control(id=7, end=True, bytes_sent=20, stopped=False),
            ],
            "outcome": failure("total_mismatch", 3),
        },
        "unknown_stream_id": {
            "description": "A chunk for an id with no open stream.",
            "messages": [chunk(77, 0, "AAAA")],
            "outcome": failure("unknown_stream", 0),
        },
        "id_wrap": {
            "description": "A blob for the largest id, then a request with id 0.",
            "messages": [*blob_messages(MAX_ID, wrap_text, len(wrap_text)), status],
            "outcome": outputs(blob_output(MAX_ID, wrap_text), status),
        },
        "truncated_chunk_header": {
            "description": "A message that starts with 0x00 but holds only 10 bytes.",
            "messages": [{"raw_hex": "00000000080000000000"}],
            "outcome": failure("truncated", 0),
        },
        "chunk_bad_reserved": {
            "description": "A chunk whose last reserved word is not zero.",
            "messages": [{"raw_hex": "00000000080000000000000001000000" + b"AA".hex()}],
            "outcome": failure("bad_reserved", 0),
        },
        "control_not_object": {
            "description": "A control message that is JSON but not an object.",
            "messages": [{"raw_hex": b'[{"id":1}]'.hex()}],
            "outcome": failure("bad_control", 0),
        },
        "control_id_out_of_range": {
            "description": "A control message whose id is one above the largest u32.",
            "messages": [{"raw_hex": b'{"id":4294967296,"op":"status"}'.hex()}],
            "outcome": failure("bad_id", 0),
        },
    }


def raw_message(entry: dict) -> bytes | None:
    """The bytes of a message entry, or None for a generated one that is not stored."""
    if "control" in entry:
        return encode(Control(entry["control"]))
    if "chunk" in entry:
        fields = entry["chunk"]
        return encode(Chunk(fields["id"], fields["sequence"], fields["data"].encode("ascii")))
    if "raw_hex" in entry:
        return bytes.fromhex(entry["raw_hex"])
    return None


def container(messages: list[bytes]) -> bytes:
    """Messages in the test container: each one as a u32 little-endian length, then its bytes."""
    return b"".join(LENGTH.pack(len(message)) + message for message in messages)


def write_cases(out: Path) -> list[Path]:
    """Write every case into `out` and return the paths written."""
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, case in cases().items():
        json_path = out / f"{name}.json"
        json_path.write_text(
            json.dumps(case, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )
        written.append(json_path)
        raws = [raw_message(entry) for entry in case["messages"]]
        if all(raw is not None for raw in raws):
            bin_path = out / f"{name}.bin"
            bin_path.write_bytes(container([raw for raw in raws if raw is not None]))
            written.append(bin_path)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    """Write the cases and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="folder to write into")
    args = parser.parse_args(argv)
    for path in write_cases(args.out):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
