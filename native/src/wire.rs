//! Messages between freerund and the plugin, and the assembly of blob responses.
//!
//! The pipe keeps message boundaries, so each message is one JSON control message or one chunk.
//! A control message is a UTF-8 JSON object of at most 64 KiB with an unsigned 32-bit `id`. A
//! chunk is a 16-byte header (byte 0 is 0x00, so a chunk is never JSON; bytes 1 to 3 are zero;
//! then the request id, the sequence number and a zero word, each a u32 little-endian) and at
//! most 256 KiB of data. A blob response is a header control message (`id`, `total_bytes`,
//! `chunks`, `content_type`), its chunks in sequence from 0, then a trailer (`end`, `bytes_sent`,
//! `stopped`) or an error response for the same id in place of the trailer.
//!
//! `plugin/wire.py` implements the same format with the same names and error codes.

use std::collections::HashMap;

use serde_json::{Map, Value};
use thiserror::Error;

/// Largest control message, in bytes.
pub const MAX_CONTROL_BYTES: usize = 64 * 1024;
/// Largest data part of a chunk, in bytes.
pub const MAX_CHUNK_DATA_BYTES: usize = 256 * 1024;
/// Length of a chunk header, in bytes.
pub const CHUNK_HEADER_BYTES: usize = 16;

/// A message or stream that breaks the wire format. `code` names the rule it breaks.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
#[error("{code}: {message}")]
pub struct WireError {
    /// The rule broken, such as `sequence_gap`; the same string as in the plugin.
    pub code: &'static str,
    /// What was found.
    pub message: String,
}

impl WireError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

/// One JSON control message. `fields` is the whole object, `id` included.
#[derive(Debug, Clone, PartialEq)]
pub struct Control {
    id: u32,
    fields: Map<String, Value>,
}

impl Control {
    /// A control message from its fields, which must carry an `id` from 0 to `u32::MAX`.
    pub fn new(fields: Map<String, Value>) -> Result<Self, WireError> {
        let id = fields
            .get("id")
            .and_then(Value::as_u64)
            .and_then(|id| u32::try_from(id).ok())
            .ok_or_else(|| {
                WireError::new(
                    "bad_id",
                    "a control message needs an `id` from 0 to 4294967295",
                )
            })?;
        Ok(Self { id, fields })
    }

    /// The request id the message belongs to.
    pub fn id(&self) -> u32 {
        self.id
    }

    /// The whole JSON object.
    pub fn fields(&self) -> &Map<String, Value> {
        &self.fields
    }
}

/// One binary chunk of a blob: its request id, its sequence number from 0, and its data.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Chunk {
    /// The request the chunk belongs to.
    pub id: u32,
    /// The position of the chunk in its blob, from 0.
    pub sequence: u32,
    /// The bytes the chunk carries.
    pub data: Vec<u8>,
}

/// One message as the pipe carries it.
#[derive(Debug, Clone, PartialEq)]
pub enum Message {
    /// A JSON control message.
    Control(Control),
    /// A binary chunk of a blob.
    Chunk(Chunk),
}

/// A complete blob response. `is_stopped` says the sender ended it early on request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Blob {
    /// The request the blob answers.
    pub id: u32,
    /// The media type the header declared.
    pub content_type: String,
    /// The chunks' data, joined.
    pub data: Vec<u8>,
    /// Whether the sender stopped before sending every declared byte.
    pub is_stopped: bool,
}

/// An error response that ended a blob stream in place of its trailer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BlobError {
    /// The request the error answers.
    pub id: u32,
    /// The error code, such as `capture_failed`.
    pub code: String,
    /// What went wrong, for the model to read.
    pub message: String,
}

/// What `BlobAssembler::feed` hands on once a message completes something.
#[derive(Debug, Clone, PartialEq)]
pub enum Output {
    /// A control message that is not part of a blob stream.
    Control(Control),
    /// A blob whose trailer arrived.
    Blob(Blob),
    /// An error response that ended a blob stream.
    BlobError(BlobError),
}

/// The bytes of one message: canonical JSON for a control message, header and data for a chunk.
///
/// Canonical JSON has sorted keys, no spaces, UTF-8 text without escapes for non-ASCII
/// characters, and no trailing newline, so both implementations produce the same bytes.
pub fn encode(message: &Message) -> Result<Vec<u8>, WireError> {
    match message {
        Message::Chunk(chunk) => {
            let mut encoded = Vec::with_capacity(CHUNK_HEADER_BYTES + chunk.data.len());
            write_chunk(&mut encoded, chunk.id, chunk.sequence, &chunk.data)?;
            Ok(encoded)
        }
        Message::Control(control) => {
            // serde_json's map is ordered by key, so the output has sorted keys.
            let encoded = serde_json::to_vec(&control.fields)
                .map_err(|error| WireError::new("bad_control", error.to_string()))?;
            if encoded.len() > MAX_CONTROL_BYTES {
                return Err(WireError::new(
                    "control_too_large",
                    format!("{} bytes of control message", encoded.len()),
                ));
            }
            Ok(encoded)
        }
    }
}

/// Replaces the contents of `out` with one chunk message, so a sender can reuse one buffer for
/// every chunk of a blob.
pub fn write_chunk(
    out: &mut Vec<u8>,
    id: u32,
    sequence: u32,
    data: &[u8],
) -> Result<(), WireError> {
    if data.len() > MAX_CHUNK_DATA_BYTES {
        return Err(WireError::new(
            "chunk_too_large",
            format!("{} bytes of chunk data", data.len()),
        ));
    }
    out.clear();
    out.extend_from_slice(&[0; 4]);
    out.extend_from_slice(&id.to_le_bytes());
    out.extend_from_slice(&sequence.to_le_bytes());
    out.extend_from_slice(&[0; 4]);
    out.extend_from_slice(data);
    Ok(())
}

/// The message held in `raw`, one message as the pipe delivered it.
pub fn decode(raw: &[u8]) -> Result<Message, WireError> {
    let Some(&first) = raw.first() else {
        return Err(WireError::new("truncated", "an empty message"));
    };
    if first == 0 {
        return decode_chunk(raw).map(Message::Chunk);
    }
    if raw.len() > MAX_CONTROL_BYTES {
        return Err(WireError::new(
            "control_too_large",
            format!("{} bytes of control message", raw.len()),
        ));
    }
    let value: Value = serde_json::from_slice(raw)
        .map_err(|error| WireError::new("bad_control", format!("not UTF-8 JSON ({error})")))?;
    let Value::Object(fields) = value else {
        return Err(WireError::new(
            "bad_control",
            "a control message must be a JSON object",
        ));
    };
    Control::new(fields).map(Message::Control)
}

fn decode_chunk(raw: &[u8]) -> Result<Chunk, WireError> {
    let Some((header, data)) = raw.split_first_chunk::<CHUNK_HEADER_BYTES>() else {
        return Err(WireError::new(
            "truncated",
            format!("a chunk header of {} bytes", raw.len()),
        ));
    };
    let word = |offset: usize| {
        u32::from_le_bytes([
            header[offset],
            header[offset + 1],
            header[offset + 2],
            header[offset + 3],
        ])
    };
    if word(0) != 0 || word(12) != 0 {
        return Err(WireError::new(
            "bad_reserved",
            "reserved chunk header bytes are not zero",
        ));
    }
    if data.len() > MAX_CHUNK_DATA_BYTES {
        return Err(WireError::new(
            "chunk_too_large",
            format!("{} bytes of chunk data", data.len()),
        ));
    }
    Ok(Chunk {
        id: word(4),
        sequence: word(8),
        data: data.to_vec(),
    })
}

/// A blob stream whose header has arrived: what it declared and what has come so far.
#[derive(Debug)]
struct OpenStream {
    content_type: String,
    total_bytes: u64,
    chunk_count: u32,
    received_chunks: u32,
    data: Vec<u8>,
}

/// Joins the chunks of each blob response on one connection, keyed by request id.
///
/// `feed` takes every message the connection receives, in order. A header opens a stream, a
/// chunk extends it, and a trailer or an error response for that id closes it. Any other control
/// message is passed through. A message that breaks the format returns `WireError`, after which
/// the connection is closed.
#[derive(Debug, Default)]
pub struct BlobAssembler {
    streams: HashMap<u32, OpenStream>,
}

impl BlobAssembler {
    /// An assembler with no open streams.
    pub fn new() -> Self {
        Self::default()
    }

    /// Take one message; return a complete result, a passed-through control or nothing.
    pub fn feed(&mut self, message: Message) -> Result<Option<Output>, WireError> {
        let control = match message {
            Message::Chunk(chunk) => return self.add_chunk(chunk).map(|()| None),
            Message::Control(control) => control,
        };
        let id = control.id();
        let Some(stream) = self.streams.remove(&id) else {
            if control.fields.contains_key("total_bytes") {
                self.streams.insert(id, open_stream(&control)?);
                return Ok(None);
            }
            if control.fields.contains_key("end") {
                return Err(WireError::new(
                    "unknown_stream",
                    format!("a trailer for id {id} with no stream"),
                ));
            }
            return Ok(Some(Output::Control(control)));
        };
        if control.fields.contains_key("end") {
            return close_stream(&control, stream).map(|blob| Some(Output::Blob(blob)));
        }
        if control.fields.get("ok") == Some(&Value::Bool(false)) {
            return blob_error(&control).map(|error| Some(Output::BlobError(error)));
        }
        Err(WireError::new(
            "bad_control",
            format!("id {id} has an open stream"),
        ))
    }

    fn add_chunk(&mut self, chunk: Chunk) -> Result<(), WireError> {
        let Some(stream) = self.streams.get_mut(&chunk.id) else {
            return Err(WireError::new(
                "unknown_stream",
                format!("a chunk for id {} with no stream", chunk.id),
            ));
        };
        if chunk.sequence != stream.received_chunks {
            return Err(WireError::new(
                "sequence_gap",
                format!(
                    "chunk {} where {} was due",
                    chunk.sequence, stream.received_chunks
                ),
            ));
        }
        let received = stream.data.len() as u64 + chunk.data.len() as u64;
        if stream.received_chunks >= stream.chunk_count || received > stream.total_bytes {
            return Err(WireError::new(
                "total_mismatch",
                "more chunks or bytes than the header declared",
            ));
        }
        stream.data.extend_from_slice(&chunk.data);
        stream.received_chunks += 1;
        Ok(())
    }
}

fn open_stream(header: &Control) -> Result<OpenStream, WireError> {
    let fields = header.fields();
    let total_bytes = fields.get("total_bytes").and_then(Value::as_u64);
    let chunk_count = fields
        .get("chunks")
        .and_then(Value::as_u64)
        .and_then(|count| u32::try_from(count).ok());
    let content_type = fields.get("content_type").and_then(Value::as_str);
    let (Some(total_bytes), Some(chunk_count), Some(content_type)) =
        (total_bytes, chunk_count, content_type)
    else {
        return Err(WireError::new(
            "bad_control",
            "a blob header needs `total_bytes`, `chunks` and `content_type`",
        ));
    };
    Ok(OpenStream {
        content_type: content_type.to_owned(),
        total_bytes,
        chunk_count,
        received_chunks: 0,
        data: Vec::new(),
    })
}

fn close_stream(trailer: &Control, stream: OpenStream) -> Result<Blob, WireError> {
    let fields = trailer.fields();
    let is_end = fields.get("end") == Some(&Value::Bool(true));
    let bytes_sent = fields.get("bytes_sent").and_then(Value::as_u64);
    let is_stopped = fields.get("stopped").and_then(Value::as_bool);
    let (true, Some(bytes_sent), Some(is_stopped)) = (is_end, bytes_sent, is_stopped) else {
        return Err(WireError::new(
            "bad_control",
            "a trailer needs `end`, `bytes_sent` and `stopped`",
        ));
    };
    let received_bytes = stream.data.len() as u64;
    let is_complete =
        received_bytes == stream.total_bytes && stream.received_chunks == stream.chunk_count;
    if bytes_sent != received_bytes || !(is_complete || is_stopped) {
        return Err(WireError::new(
            "total_mismatch",
            format!(
                "{received_bytes} bytes in {} chunks arrived, {bytes_sent} were sent and {} in {} declared",
                stream.received_chunks, stream.total_bytes, stream.chunk_count
            ),
        ));
    }
    Ok(Blob {
        id: trailer.id(),
        content_type: stream.content_type,
        data: stream.data,
        is_stopped,
    })
}

fn blob_error(response: &Control) -> Result<BlobError, WireError> {
    let Some(error) = response.fields().get("error").and_then(Value::as_object) else {
        return Err(WireError::new(
            "bad_control",
            "an error response needs an `error` object",
        ));
    };
    let code = error.get("code").and_then(Value::as_str);
    let message = error.get("message").and_then(Value::as_str);
    let (Some(code), Some(message)) = (code, message) else {
        return Err(WireError::new(
            "bad_control",
            "an error needs a `code` and a `message`",
        ));
    };
    Ok(BlobError {
        id: response.id(),
        code: code.to_owned(),
        message: message.to_owned(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn control(text: &str) -> Message {
        decode(text.as_bytes()).expect("valid control message")
    }

    #[test]
    fn decode_rejects_a_control_message_without_an_id() {
        let error = decode(br#"{"op":"status"}"#).unwrap_err();
        assert_eq!(error.code, "bad_id");
    }

    #[test]
    fn decode_rejects_an_id_above_u32() {
        let error = decode(br#"{"id":4294967296}"#).unwrap_err();
        assert_eq!(error.code, "bad_id");
    }

    #[test]
    fn decode_rejects_a_negative_or_fractional_id() {
        assert_eq!(decode(br#"{"id":-1}"#).unwrap_err().code, "bad_id");
        assert_eq!(decode(br#"{"id":1.0}"#).unwrap_err().code, "bad_id");
        assert_eq!(decode(br#"{"id":true}"#).unwrap_err().code, "bad_id");
    }

    #[test]
    fn decode_rejects_json_that_is_not_an_object() {
        assert_eq!(decode(b"[1]").unwrap_err().code, "bad_control");
        assert_eq!(decode(b"{\"id\":1").unwrap_err().code, "bad_control");
        assert_eq!(decode(b"\xff").unwrap_err().code, "bad_control");
    }

    #[test]
    fn decode_rejects_an_empty_message() {
        assert_eq!(decode(b"").unwrap_err().code, "truncated");
    }

    #[test]
    fn a_control_message_of_exactly_64_kib_is_accepted() {
        let prefix = r#"{"id":1,"pad":""#;
        let pad = "a".repeat(MAX_CONTROL_BYTES - prefix.len() - 2);
        let text = format!("{prefix}{pad}\"}}");
        assert_eq!(text.len(), MAX_CONTROL_BYTES);
        let message = decode(text.as_bytes()).unwrap();
        assert_eq!(encode(&message).unwrap(), text.as_bytes());
    }

    #[test]
    fn a_chunk_of_exactly_256_kib_is_accepted() {
        let chunk = Message::Chunk(Chunk {
            id: 1,
            sequence: 0,
            data: vec![b'A'; MAX_CHUNK_DATA_BYTES],
        });
        let encoded = encode(&chunk).unwrap();
        assert_eq!(decode(&encoded).unwrap(), chunk);
    }

    #[test]
    fn encode_rejects_an_oversize_chunk() {
        let chunk = Message::Chunk(Chunk {
            id: 1,
            sequence: 0,
            data: vec![0; MAX_CHUNK_DATA_BYTES + 1],
        });
        assert_eq!(encode(&chunk).unwrap_err().code, "chunk_too_large");
    }

    #[test]
    fn decode_rejects_nonzero_reserved_bytes_in_each_reserved_position() {
        for position in [1, 2, 3, 12, 13, 14, 15] {
            let mut raw = encode(&Message::Chunk(Chunk {
                id: 1,
                sequence: 0,
                data: b"AA".to_vec(),
            }))
            .unwrap();
            raw[position] = 1;
            assert_eq!(decode(&raw).unwrap_err().code, "bad_reserved");
        }
    }

    #[test]
    fn a_stopped_stream_returns_the_bytes_that_arrived() {
        let mut assembler = BlobAssembler::new();
        let header = control(r#"{"chunks":2,"content_type":"text/plain","id":1,"total_bytes":4}"#);
        assert_eq!(assembler.feed(header).unwrap(), None);
        let chunk = Message::Chunk(Chunk {
            id: 1,
            sequence: 0,
            data: b"AB".to_vec(),
        });
        assert_eq!(assembler.feed(chunk).unwrap(), None);
        let trailer = control(r#"{"bytes_sent":2,"end":true,"id":1,"stopped":true}"#);
        let Some(Output::Blob(blob)) = assembler.feed(trailer).unwrap() else {
            panic!("no blob");
        };
        assert_eq!(blob.data, b"AB");
        assert!(blob.is_stopped);
    }

    #[test]
    fn a_trailer_that_disagrees_with_the_bytes_received_is_rejected() {
        let mut assembler = BlobAssembler::new();
        let header = control(r#"{"chunks":1,"content_type":"text/plain","id":1,"total_bytes":2}"#);
        assembler.feed(header).unwrap();
        let chunk = Message::Chunk(Chunk {
            id: 1,
            sequence: 0,
            data: b"AB".to_vec(),
        });
        assembler.feed(chunk).unwrap();
        let trailer = control(r#"{"bytes_sent":3,"end":true,"id":1,"stopped":false}"#);
        assert_eq!(assembler.feed(trailer).unwrap_err().code, "total_mismatch");
    }

    #[test]
    fn a_header_without_its_fields_is_rejected() {
        let mut assembler = BlobAssembler::new();
        let header = control(r#"{"id":1,"total_bytes":2}"#);
        assert_eq!(assembler.feed(header).unwrap_err().code, "bad_control");
    }

    #[test]
    fn streams_for_two_ids_interleave() {
        let mut assembler = BlobAssembler::new();
        for id in [1, 2] {
            let header =
                format!(r#"{{"chunks":1,"content_type":"text/plain","id":{id},"total_bytes":1}}"#);
            assembler.feed(control(&header)).unwrap();
        }
        for id in [2, 1] {
            let chunk = Message::Chunk(Chunk {
                id,
                sequence: 0,
                data: vec![b'0' + id as u8],
            });
            assembler.feed(chunk).unwrap();
        }
        let trailer = control(r#"{"bytes_sent":1,"end":true,"id":1,"stopped":false}"#);
        let Some(Output::Blob(blob)) = assembler.feed(trailer).unwrap() else {
            panic!("no blob");
        };
        assert_eq!(blob.data, b"1");
    }
}
