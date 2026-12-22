//! Responses on the wire: the protocol's error codes and the encoding of a request's outcome.
//!
//! A response is `{"v":1,"id":...,"ok":true,...}` or
//! `{"v":1,"id":...,"ok":false,"error":{"code","message"}}`.

use serde_json::{Map, Value, json};

use crate::wire::{self, Control, Message};

/// The error codes of the wire protocol.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorCode {
    /// The request needs a recording and none is running.
    NotRecording,
    /// The requested range is outside the replay buffer.
    OutOfRange,
    /// The request is malformed or names an unknown op.
    BadRequest,
    /// Capture failed.
    CaptureFailed,
    /// The daemon or the connection is at a limit; try again later.
    Busy,
    /// This build or platform cannot do what was asked.
    Unsupported,
    /// The user has not approved recording.
    ConsentRequired,
    /// The request was cancelled before it produced anything.
    Cancelled,
    /// The running recording belongs to another owner than the request names.
    NotOwner,
    /// The request names a recording that is no longer the running one.
    RecordingChanged,
    /// The recording has ended: it is held for reads, and takes no new marks, events or
    /// watches.
    RecordingEnded,
    /// The daemon failed.
    Internal,
}

impl ErrorCode {
    /// The code as it appears on the wire.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::NotRecording => "not_recording",
            Self::OutOfRange => "out_of_range",
            Self::BadRequest => "bad_request",
            Self::CaptureFailed => "capture_failed",
            Self::Busy => "busy",
            Self::Unsupported => "unsupported",
            Self::ConsentRequired => "consent_required",
            Self::Cancelled => "cancelled",
            Self::NotOwner => "not_owner",
            Self::RecordingChanged => "recording_changed",
            Self::RecordingEnded => "recording_ended",
            Self::Internal => "internal",
        }
    }
}

/// A request that failed: its error code and a message for the model to read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    /// The wire error code.
    pub code: ErrorCode,
    /// What went wrong.
    pub message: String,
}

impl Failure {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

/// The result fields of a successful request, or why it failed.
pub type Outcome = Result<Map<String, Value>, Failure>;

/// The encoded control message holding `fields`. A response too large for a control message
/// becomes an `internal` error.
pub fn encode_control(fields: Map<String, Value>) -> Vec<u8> {
    let id = fields.get("id").cloned().unwrap_or(json!(0));
    Control::new(fields)
        .and_then(|control| wire::encode(&Message::Control(control)))
        .unwrap_or_else(|error| {
            let fallback = json!({"v": 1, "id": id, "ok": false, "error": {
                "code": ErrorCode::Internal.as_str(), "message": error.to_string(),
            }});
            serde_json::to_vec(&fallback).unwrap_or_default()
        })
}

/// The response fields for request `id` with `outcome`.
pub fn response_fields(id: u32, outcome: Outcome) -> Map<String, Value> {
    let mut fields = Map::new();
    fields.insert("v".into(), json!(1));
    fields.insert("id".into(), json!(id));
    match outcome {
        Ok(result) => {
            fields.insert("ok".into(), json!(true));
            fields.extend(result);
        }
        Err(failure) => {
            fields.insert("ok".into(), json!(false));
            fields.insert(
                "error".into(),
                json!({"code": failure.code.as_str(), "message": failure.message}),
            );
        }
    }
    fields
}

/// The encoded error response for request `id`.
pub fn error_message(id: u32, code: ErrorCode, message: &str) -> Vec<u8> {
    encode_control(response_fields(id, Err(Failure::new(code, message))))
}
