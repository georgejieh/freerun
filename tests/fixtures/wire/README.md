# Wire protocol golden cases

`scripts/make_wire_golden.py` writes these files; edit the script, not the files, and run it again. `tests/plugin/test_wire.py` and `native/tests/wire_golden.rs` check both implementations of the wire format against them.

Each case has a `<case>.json` file and, when every message is small enough to store, a `<case>.bin` file.

## `<case>.json`

- `description`: what the case shows.
- `messages`: the messages in the order the pipe delivers them. Each is one of:
  - `{"control": {...}}`: a control message, stored in `.bin` as canonical JSON (sorted keys, separators `,` and `:`, UTF-8 without escapes for non-ASCII characters, no trailing newline).
  - `{"chunk": {"id", "sequence", "data"}}`: a chunk whose data is the ASCII text `data`.
  - `{"raw_hex": "..."}`: bytes that no encoder writes, given in hexadecimal.
  - `{"generated_chunk": {"id", "sequence", "fill_byte", "data_bytes"}}`: a chunk header followed by `data_bytes` copies of `fill_byte`.
  - `{"generated_control": {"id", "fill_byte", "total_bytes"}}`: the text `{"id":<id>,"pad":"` followed by copies of `fill_byte` and then `"}`, `total_bytes` long in all.
- `outcome`: either `{"outputs": [...]}`, what a blob assembler hands on when it is fed every message, or `{"error": "<code>", "at": <n>}`, the error code raised by decoding or feeding message `n`, counted from 0. An output is `{"control": {...}}` for a control message passed through, `{"blob": {"id", "content_type", "data", "is_stopped"}}` for a complete blob whose data is ASCII text, or `{"blob_error": {"id", "code", "message"}}` for an error reply that ended a stream.

## `<case>.bin`

The messages in order, each written as its length in bytes (unsigned 32-bit, little-endian) followed by its bytes. The pipe keeps message boundaries itself, so this container exists only to store several messages in one file.

Cases with a generated message (`chunk_over_256k`, `control_over_64k`) have no `.bin` file. The tests build their bytes from the description, which keeps more than 300 KB of fill bytes out of the repository.
