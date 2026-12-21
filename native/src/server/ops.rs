//! The requests a connection serves after the handshake.
//!
//! A request is `{"v":1,"id":<u32>,"op":<name>,...}` with its arguments beside `op`.
//! `start`, `stop`, `mark`, `metadata`, `read`, `events` and `overlay` answer `unsupported`
//! until the daemon can record.

use std::sync::Arc;
use std::sync::mpsc::Sender;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{Map, Value, json};

use super::connection::{BlobStream, Outgoing};
use super::dedupe::{MAX_KEY_BYTES, Seen};
use super::response::{
    ErrorCode, Failure, Outcome, encode_control, error_message, response_fields,
};
use super::stop::{Pending, PendingError};
use super::{BUILD_VERSION, Daemon, PROTOCOL_VERSION};
use crate::wire::{self, Message};

/// Shortest `watch`, in seconds.
pub const MIN_WATCH_S: f64 = 0.5;
/// Longest `watch`, in seconds.
pub const MAX_WATCH_S: f64 = 30.0;
/// Largest `debug_blob`, in bytes.
const MAX_DEBUG_BLOB_BYTES: u64 = 64 * 1024 * 1024;
/// Longest pause `debug_blob` takes between chunks, in milliseconds.
const MAX_DEBUG_PAUSE_MS: u64 = 1000;

/// Ops that need a recording, which this build cannot make yet.
const RECORDING_OPS: [&str; 7] = [
    "start", "stop", "mark", "metadata", "read", "events", "overlay",
];
/// Non-idempotent ops whose `request_key` the daemon deduplicates. `cancel` and `release` act
/// on their own connection only, so a repeat on another connection has nothing to repeat.
const DEDUPLICATED_OPS: [&str; 6] = ["start", "stop", "mark", "watch", "overlay", "shutdown"];

/// Whether the connection keeps reading after a message.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Flow {
    /// Read the next request.
    Continue,
    /// Stop reading; the queued messages are written and the connection closes.
    Close,
}

/// Sends the response to request `id`, and records it under `key` for deduplication.
fn complete(
    daemon: &Daemon,
    outbox: &Sender<Outgoing>,
    id: u32,
    key: Option<&str>,
    outcome: Outcome,
) {
    let is_busy = matches!(&outcome, Err(failure) if failure.code == ErrorCode::Busy);
    let fields = response_fields(id, outcome);
    if let Some(key) = key {
        if is_busy {
            daemon.dedupe().forget(key);
        } else {
            daemon.dedupe().finish(key, fields.clone());
        }
    }
    // A closed outbox means the connection has ended and nobody is left to answer.
    let _ = outbox.send(Outgoing::Control(encode_control(fields)));
}

/// One connection's requests after the handshake.
#[derive(Debug)]
pub struct Session {
    daemon: Arc<Daemon>,
    outbox: Sender<Outgoing>,
    pending: Pending,
    has_left: bool,
}

impl Session {
    /// A session whose responses go to `outbox`.
    pub fn new(daemon: Arc<Daemon>, outbox: Sender<Outgoing>) -> Self {
        Self {
            daemon,
            outbox,
            pending: Pending::new(),
            has_left: false,
        }
    }

    /// Handles one message from the client.
    pub fn handle(&mut self, raw: &[u8]) -> Flow {
        let control = match wire::decode(raw) {
            Ok(Message::Control(control)) => control,
            Ok(Message::Chunk(_)) => return self.refuse("a client sends control messages only"),
            Err(error) => return self.refuse(&error.to_string()),
        };
        let id = control.id();
        let fields = control.fields();
        let request = match parse_request(fields) {
            Ok(request) => request,
            Err(failure) => {
                complete(&self.daemon, &self.outbox, id, None, Err(failure));
                return Flow::Continue;
            }
        };
        let key = request
            .key
            .filter(|_| DEDUPLICATED_OPS.contains(&request.op));
        if let Some(key) = key {
            match self.daemon.dedupe().begin(key) {
                Seen::New => {}
                Seen::Running => {
                    let failure = Failure::new(ErrorCode::Busy, "the same request is running");
                    complete(&self.daemon, &self.outbox, id, None, Err(failure));
                    return Flow::Continue;
                }
                Seen::Done(mut response) => {
                    response.insert("id".into(), json!(id));
                    let _ = self
                        .outbox
                        .send(Outgoing::Control(encode_control(response)));
                    return Flow::Continue;
                }
            }
        }
        self.run(id, request.op, fields, key)
    }

    fn run(&mut self, id: u32, op: &str, fields: &Map<String, Value>, key: Option<&str>) -> Flow {
        let outcome = match op {
            "hello" => Ok(object(
                json!({"protocol": PROTOCOL_VERSION, "build": BUILD_VERSION}),
            )),
            "status" => Ok(object(json!({
                "clients": self.daemon.client_count(),
                "pending": self.pending.len(),
                "recording": false,
            }))),
            "cancel" => self.cancel(fields),
            "watch" => match self.watch(id, fields, key) {
                Ok(()) => return Flow::Continue,
                Err(failure) => Err(failure),
            },
            "release" => {
                complete(&self.daemon, &self.outbox, id, key, Ok(Map::new()));
                self.leave();
                return Flow::Close;
            }
            "shutdown" => {
                complete(&self.daemon, &self.outbox, id, key, Ok(Map::new()));
                let _ = self.outbox.send(Outgoing::Shutdown);
                return Flow::Continue;
            }
            "debug_blob" if cfg!(debug_assertions) => match self.debug_blob(id, fields) {
                Ok(()) => return Flow::Continue,
                Err(failure) => Err(failure),
            },
            op if RECORDING_OPS.contains(&op) => Err(Failure::new(
                ErrorCode::Unsupported,
                format!("`{op}` needs recording, which this freerund build cannot do yet"),
            )),
            op => Err(Failure::new(
                ErrorCode::BadRequest,
                format!("unknown op `{op}`"),
            )),
        };
        complete(&self.daemon, &self.outbox, id, key, outcome);
        Flow::Continue
    }

    /// Answers a message that breaks the protocol with an error for id 0, then closes.
    pub fn refuse(&mut self, message: &str) -> Flow {
        let error = error_message(0, ErrorCode::BadRequest, message);
        let _ = self.outbox.send(Outgoing::Control(error));
        Flow::Close
    }

    fn cancel(&self, fields: &Map<String, Value>) -> Outcome {
        let target = fields
            .get("request_id")
            .and_then(Value::as_u64)
            .and_then(|target| u32::try_from(target).ok())
            .ok_or_else(|| {
                Failure::new(ErrorCode::BadRequest, "`cancel` needs a `request_id` u32")
            })?;
        Ok(object(json!({"found": self.pending.cancel(target)})))
    }

    fn begin(&self, id: u32) -> Result<super::stop::StopSignal, Failure> {
        self.pending.begin(id).map_err(|error| match error {
            PendingError::DuplicateId(_) => Failure::new(ErrorCode::BadRequest, error.to_string()),
            PendingError::Full => Failure::new(ErrorCode::Busy, error.to_string()),
        })
    }

    /// Waits the requested seconds, or less when cancelled, and answers with an empty result.
    /// The daemon cannot capture yet, so a watch has no frames to return.
    fn watch(
        &self,
        id: u32,
        fields: &Map<String, Value>,
        key: Option<&str>,
    ) -> Result<(), Failure> {
        let seconds = fields
            .get("seconds")
            .and_then(Value::as_f64)
            .filter(|seconds| (MIN_WATCH_S..=MAX_WATCH_S).contains(seconds))
            .ok_or_else(|| {
                Failure::new(
                    ErrorCode::BadRequest,
                    format!("`watch` needs `seconds` from {MIN_WATCH_S} to {MAX_WATCH_S}"),
                )
            })?;
        let signal = self.begin(id)?;
        let daemon = Arc::clone(&self.daemon);
        let outbox = self.outbox.clone();
        let pending = self.pending.clone();
        let key = key.map(str::to_owned);
        let spawned = thread::Builder::new().name("watch".into()).spawn(move || {
            let started = Instant::now();
            let was_cancelled = signal.wait_for(Duration::from_secs_f64(seconds));
            pending.finish(id);
            let notes: Vec<&str> = if was_cancelled {
                vec!["cancelled"]
            } else {
                vec![]
            };
            let waited_s = (started.elapsed().as_secs_f64() * 1000.0).round() / 1000.0;
            let result = object(json!({"waited_s": waited_s, "notes": notes}));
            complete(&daemon, &outbox, id, key.as_deref(), Ok(result));
        });
        spawned.map(|_| ()).map_err(|error| {
            self.pending.finish(id);
            Failure::new(ErrorCode::Internal, format!("no watch thread: {error}"))
        })
    }

    /// Streams `total_bytes` of patterned data as a blob, pausing `chunk_pause_ms` between
    /// chunks. Debug builds only: the tests use it to measure stops and lost connections.
    fn debug_blob(&self, id: u32, fields: &Map<String, Value>) -> Result<(), Failure> {
        let total_bytes = fields
            .get("total_bytes")
            .and_then(Value::as_u64)
            .filter(|total| *total <= MAX_DEBUG_BLOB_BYTES)
            .ok_or_else(|| Failure::new(ErrorCode::BadRequest, "bad `total_bytes`"))?;
        let pause_ms = match fields.get("chunk_pause_ms") {
            None => 0,
            Some(value) => value
                .as_u64()
                .filter(|pause| *pause <= MAX_DEBUG_PAUSE_MS)
                .ok_or_else(|| Failure::new(ErrorCode::BadRequest, "bad `chunk_pause_ms`"))?,
        };
        let length = usize::try_from(total_bytes)
            .map_err(|_| Failure::new(ErrorCode::BadRequest, "bad `total_bytes`"))?;
        let data = patterned_bytes(length);
        let signal = self.begin(id)?;
        let stream = BlobStream::new(
            id,
            "application/octet-stream",
            data,
            signal,
            self.pending.clone(),
            Duration::from_millis(pause_ms),
        );
        let _ = self.outbox.send(Outgoing::Blob(stream));
        Ok(())
    }

    /// Counts this client as gone from the daemon, once.
    fn leave(&mut self) {
        if !self.has_left {
            self.has_left = true;
            self.daemon.client_left();
        }
    }

    /// Ends the session: stops every pending request and counts the client as gone.
    pub fn end(&mut self) {
        self.pending.stop_all();
        self.leave();
    }
}

/// The parts of a request every op needs.
struct Request<'a> {
    op: &'a str,
    key: Option<&'a str>,
}

fn parse_request(fields: &Map<String, Value>) -> Result<Request<'_>, Failure> {
    if fields.get("v").and_then(Value::as_u64) != Some(1) {
        return Err(Failure::new(ErrorCode::BadRequest, "`v` must be 1"));
    }
    let op = fields
        .get("op")
        .and_then(Value::as_str)
        .ok_or_else(|| Failure::new(ErrorCode::BadRequest, "a request needs an `op`"))?;
    let key = match fields.get("request_key") {
        None => None,
        Some(Value::String(key)) if !key.is_empty() && key.len() <= MAX_KEY_BYTES => {
            Some(key.as_str())
        }
        Some(_) => {
            return Err(Failure::new(
                ErrorCode::BadRequest,
                format!("`request_key` must be text of 1 to {MAX_KEY_BYTES} bytes"),
            ));
        }
    };
    Ok(Request { op, key })
}

/// `length` bytes where byte `i` is `i % 251`, so a reader can check order and size.
fn patterned_bytes(length: usize) -> Vec<u8> {
    const PERIOD: usize = 251;
    let pattern: Vec<u8> = (0..=u8::MAX).take(PERIOD).collect();
    let mut data = Vec::with_capacity(length);
    while data.len() < length {
        let take = (length - data.len()).min(PERIOD);
        data.extend_from_slice(&pattern[..take]);
    }
    data
}

fn object(value: Value) -> Map<String, Value> {
    match value {
        Value::Object(fields) => fields,
        _ => Map::new(),
    }
}
