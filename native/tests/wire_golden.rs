//! Checks the wire format against the golden cases in `tests/fixtures/wire`, which the plugin's
//! tests read too.

use std::fs;
use std::path::{Path, PathBuf};

use freerund::wire::{BlobAssembler, Chunk, Control, Message, Output, decode, encode};
use serde_json::{Value, json};

const LISTED_CASES: [&str; 12] = [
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
];

fn golden_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/fixtures/wire")
}

fn case_names() -> Vec<String> {
    let mut names: Vec<String> = fs::read_dir(golden_dir())
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
        })
        .map(|path| path.file_stem().unwrap().to_string_lossy().into_owned())
        .collect();
    names.sort();
    names
}

fn load_case(name: &str) -> Value {
    let text = fs::read_to_string(golden_dir().join(format!("{name}.json"))).unwrap();
    serde_json::from_str(&text).unwrap()
}

fn messages(case: &Value) -> &Vec<Value> {
    case["messages"].as_array().unwrap()
}

fn is_encodable(case: &Value) -> bool {
    messages(case)
        .iter()
        .all(|entry| entry.get("control").is_some() || entry.get("chunk").is_some())
}

/// The messages of a `.bin` file: each a u32 little-endian length, then its bytes.
fn read_container(data: &[u8]) -> Vec<Vec<u8>> {
    let mut messages = Vec::new();
    let mut rest = data;
    while let Some((length, tail)) = rest.split_first_chunk::<4>() {
        let length = u32::from_le_bytes(*length) as usize;
        messages.push(tail[..length].to_vec());
        rest = &tail[length..];
    }
    assert!(
        rest.is_empty(),
        "a partial length at the end of the container"
    );
    messages
}

fn number(value: &Value) -> usize {
    usize::try_from(value.as_u64().unwrap()).unwrap()
}

/// The bytes of a generated message, which the `.bin` files do not store.
fn build_generated(entry: &Value) -> Vec<u8> {
    if let Some(spec) = entry.get("generated_chunk") {
        let mut raw = vec![0; 4];
        for field in ["id", "sequence"] {
            let word = u32::try_from(spec[field].as_u64().unwrap()).unwrap();
            raw.extend_from_slice(&word.to_le_bytes());
        }
        raw.extend_from_slice(&[0; 4]);
        let fill = u8::try_from(spec["fill_byte"].as_u64().unwrap()).unwrap();
        raw.extend(std::iter::repeat_n(fill, number(&spec["data_bytes"])));
        return raw;
    }
    let spec = &entry["generated_control"];
    let head = format!(r#"{{"id":{},"pad":""#, spec["id"]).into_bytes();
    let tail = br#""}"#;
    let fill = u8::try_from(spec["fill_byte"].as_u64().unwrap()).unwrap();
    let fill_count = number(&spec["total_bytes"]) - head.len() - tail.len();
    let mut raw = head;
    raw.extend(std::iter::repeat_n(fill, fill_count));
    raw.extend_from_slice(tail);
    raw
}

fn raw_messages(name: &str, case: &Value) -> Vec<Vec<u8>> {
    let bin_path = golden_dir().join(format!("{name}.bin"));
    if bin_path.exists() {
        return read_container(&fs::read(bin_path).unwrap());
    }
    messages(case).iter().map(build_generated).collect()
}

fn ascii(data: &[u8]) -> String {
    assert!(data.is_ascii(), "blob data in the golden cases is ASCII");
    String::from_utf8(data.to_vec()).unwrap()
}

/// A decoded message in the form the `.json` files describe it.
fn as_entry(message: &Message) -> Value {
    match message {
        Message::Control(control) => json!({ "control": control.fields() }),
        Message::Chunk(chunk) => json!({
            "chunk": { "id": chunk.id, "sequence": chunk.sequence, "data": ascii(&chunk.data) }
        }),
    }
}

/// An assembler output in the form the `.json` files describe it.
fn as_output(output: &Output) -> Value {
    match output {
        Output::Control(control) => json!({ "control": control.fields() }),
        Output::Blob(blob) => json!({
            "blob": {
                "id": blob.id,
                "content_type": blob.content_type,
                "data": ascii(&blob.data),
                "is_stopped": blob.is_stopped,
            }
        }),
        Output::BlobError(error) => json!({
            "blob_error": { "id": error.id, "code": error.code, "message": error.message }
        }),
    }
}

/// Decode and feed a case's raw messages; return the outcome in the `.json` form.
fn run_case(name: &str, case: &Value) -> Value {
    let mut assembler = BlobAssembler::new();
    let mut outputs = Vec::new();
    for (index, raw) in raw_messages(name, case).iter().enumerate() {
        match decode(raw).and_then(|message| assembler.feed(message)) {
            Ok(Some(output)) => outputs.push(as_output(&output)),
            Ok(None) => {}
            Err(error) => return json!({ "error": error.code, "at": index }),
        }
    }
    json!({ "outputs": outputs })
}

fn message_from_entry(entry: &Value) -> Message {
    if let Some(fields) = entry.get("control") {
        return Message::Control(Control::new(fields.as_object().unwrap().clone()).unwrap());
    }
    let spec = &entry["chunk"];
    Message::Chunk(Chunk {
        id: u32::try_from(spec["id"].as_u64().unwrap()).unwrap(),
        sequence: u32::try_from(spec["sequence"].as_u64().unwrap()).unwrap(),
        data: spec["data"].as_str().unwrap().as_bytes().to_vec(),
    })
}

#[test]
fn every_listed_case_is_present() {
    let names = case_names();
    for name in LISTED_CASES {
        assert!(
            names.iter().any(|found| found == name),
            "missing case {name}"
        );
    }
}

#[test]
fn decoding_each_case_gives_its_outcome() {
    for name in case_names() {
        let case = load_case(&name);
        assert_eq!(run_case(&name, &case), case["outcome"], "case {name}");
    }
}

#[test]
fn decoded_messages_match_the_described_messages() {
    for name in case_names() {
        let case = load_case(&name);
        if !is_encodable(&case) {
            continue;
        }
        let decoded: Vec<Value> = raw_messages(&name, &case)
            .iter()
            .map(|raw| as_entry(&decode(raw).unwrap()))
            .collect();
        assert_eq!(&decoded, messages(&case), "case {name}");
    }
}

#[test]
fn encoding_each_case_gives_its_bin_file() {
    for name in case_names() {
        let case = load_case(&name);
        if !is_encodable(&case) {
            continue;
        }
        let encoded: Vec<Vec<u8>> = messages(&case)
            .iter()
            .map(|entry| encode(&message_from_entry(entry)).unwrap())
            .collect();
        assert_eq!(encoded, raw_messages(&name, &case), "case {name}");
    }
}

#[test]
fn encode_rejects_the_oversize_generated_control_message() {
    let case = load_case("control_over_64k");
    let raw = build_generated(&messages(&case)[0]);
    let text = String::from_utf8(raw).unwrap();
    let fields: serde_json::Map<String, Value> = serde_json::from_str(&text).unwrap();
    let message = Message::Control(Control::new(fields).unwrap());
    assert_eq!(encode(&message).unwrap_err().code, "control_too_large");
}

#[test]
fn canonical_json_sorts_keys_and_keeps_non_ascii_text() {
    let fields = json!({ "op": "mark", "id": 9, "label": "Größe \"x\"\n" });
    let message = Message::Control(Control::new(fields.as_object().unwrap().clone()).unwrap());
    assert_eq!(
        encode(&message).unwrap(),
        "{\"id\":9,\"label\":\"Größe \\\"x\\\"\\n\",\"op\":\"mark\"}".as_bytes()
    );
}
