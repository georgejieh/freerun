//! Connection tests over an in-memory link, so they run on every platform.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{Map, Value, json};

use super::*;
use crate::server::handshake::{
    KEY_BYTES, Key, Nonce, client_proof, from_hex, server_proof, to_hex,
};
use crate::server::{Daemon, DaemonEvent};
use crate::wire::{BlobAssembler, MAX_CONTROL_BYTES, Message, Output, decode};

const KEY: Key = [5; KEY_BYTES];
const WAIT: Duration = Duration::from_secs(5);

/// The daemon's end of an in-memory link.
struct MemoryLink {
    from_client: Mutex<Receiver<Vec<u8>>>,
    to_client: Mutex<Option<Sender<Vec<u8>>>>,
    is_closed: AtomicBool,
    /// While set, the client reads nothing, so every write waits for its deadline.
    is_stalled: Arc<AtomicBool>,
}

impl Link for MemoryLink {
    fn receive(&self, deadline: Option<Instant>) -> Result<Vec<u8>, LinkError> {
        let from_client = self.from_client.lock().unwrap();
        loop {
            if self.is_closed.load(Ordering::SeqCst) {
                return Err(LinkError::Closed);
            }
            if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                return Err(LinkError::TimedOut);
            }
            match from_client.recv_timeout(Duration::from_millis(5)) {
                Ok(message) if message.len() > MAX_CONTROL_BYTES => {
                    return Err(LinkError::TooLarge(MAX_CONTROL_BYTES));
                }
                Ok(message) => return Ok(message),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return Err(LinkError::Closed),
            }
        }
    }

    fn send(&self, message: &[u8], deadline: Option<Instant>) -> Result<(), LinkError> {
        while self.is_stalled.load(Ordering::SeqCst) {
            if self.is_closed.load(Ordering::SeqCst) {
                return Err(LinkError::Closed);
            }
            if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                return Err(LinkError::TimedOut);
            }
            thread::sleep(Duration::from_millis(5));
        }
        match self.to_client.lock().unwrap().as_ref() {
            Some(to_client) => to_client
                .send(message.to_vec())
                .map_err(|_| LinkError::Closed),
            None => Err(LinkError::Closed),
        }
    }

    fn close(&self) {
        self.is_closed.store(true, Ordering::SeqCst);
        self.to_client.lock().unwrap().take();
    }
}

/// The client's end: sends raw messages and reads what the daemon sent, in order.
struct TestClient {
    to_daemon: Option<Sender<Vec<u8>>>,
    from_daemon: Receiver<Vec<u8>>,
    events: Receiver<DaemonEvent>,
    daemon: Arc<Daemon>,
    is_stalled: Arc<AtomicBool>,
}

impl TestClient {
    /// Connects a client to a new daemon whose connection runs on its own thread.
    fn connect() -> Self {
        Self::connect_with(|daemon| daemon)
    }

    /// Connects a client to a new daemon that `setup` has set up.
    fn connect_with(setup: impl FnOnce(Daemon) -> Daemon) -> Self {
        let (events_sender, events) = mpsc::channel();
        let daemon = Arc::new(setup(Daemon::new(KEY, events_sender)));
        Self::join(daemon, events)
    }

    /// Connects a client to `daemon`, which reports to `events`.
    fn join(daemon: Arc<Daemon>, events: Receiver<DaemonEvent>) -> Self {
        let (to_daemon, from_client) = mpsc::channel();
        let (to_client, from_daemon) = mpsc::channel();
        let is_stalled = Arc::new(AtomicBool::new(false));
        let link = MemoryLink {
            from_client: Mutex::new(from_client),
            to_client: Mutex::new(Some(to_client)),
            is_closed: AtomicBool::new(false),
            is_stalled: Arc::clone(&is_stalled),
        };
        spawn(link, Arc::clone(&daemon));
        Self {
            to_daemon: Some(to_daemon),
            from_daemon,
            events,
            daemon,
            is_stalled,
        }
    }

    fn send(&self, message: Vec<u8>) {
        self.to_daemon.as_ref().unwrap().send(message).unwrap();
    }

    fn send_json(&self, value: Value) {
        self.send(serde_json::to_vec(&value).unwrap());
    }

    /// Sends unless the daemon has already closed the link, which is a valid outcome too.
    fn send_json_unless_closed(&self, value: Value) {
        let _ = self
            .to_daemon
            .as_ref()
            .unwrap()
            .send(serde_json::to_vec(&value).unwrap());
    }

    /// The next message, or None once the daemon has closed the link.
    fn next(&self) -> Option<Vec<u8>> {
        match self.from_daemon.recv_timeout(WAIT) {
            Ok(message) => Some(message),
            Err(RecvTimeoutError::Disconnected) => None,
            Err(RecvTimeoutError::Timeout) => panic!("the daemon sent nothing for {WAIT:?}"),
        }
    }

    fn next_fields(&self) -> Map<String, Value> {
        let message = self.next().expect("a message, not a closed link");
        match decode(&message).unwrap() {
            Message::Control(control) => control.fields().clone(),
            Message::Chunk(chunk) => panic!("a chunk for id {}", chunk.id),
        }
    }

    fn challenge_nonce(&self) -> Nonce {
        let challenge = self.next_fields();
        assert_eq!(challenge["op"], "challenge");
        from_hex(challenge["nonce"].as_str().unwrap()).unwrap()
    }

    /// Answers the challenge with `key`; returns the server's nonce and the client's.
    fn answer(&self, key: &Key) -> (Nonce, Nonce) {
        let server_nonce = self.challenge_nonce();
        let client_nonce = [9; 32];
        self.send_json(json!({
            "v": 1, "id": 0, "op": "answer", "nonce": to_hex(&client_nonce),
            "proof": to_hex(&client_proof(key, &server_nonce, &client_nonce)),
        }));
        (server_nonce, client_nonce)
    }

    /// A client that has completed the handshake.
    fn attached() -> Self {
        Self::handshake(Self::connect())
    }

    /// Another client of this client's daemon that has completed the handshake. Only this
    /// client sees the daemon's events.
    fn another(&self) -> Self {
        Self::handshake(Self::join(Arc::clone(&self.daemon), mpsc::channel().1))
    }

    /// Stops reading what the daemon sends, as a client that hangs does.
    fn stall(&self) {
        self.is_stalled.store(true, Ordering::SeqCst);
    }

    /// Ends the connection the way a client that crashed or closed its pipe does.
    fn disconnect(&mut self) {
        self.to_daemon = None;
    }

    fn handshake(client: Self) -> Self {
        let (server_nonce, client_nonce) = client.answer(&KEY);
        let accepted = client.next_fields();
        assert_eq!(accepted["ok"], true);
        let expected = server_proof(&KEY, &server_nonce, &client_nonce);
        assert_eq!(accepted["proof"], to_hex(&expected));
        client
    }

    fn request(&self, id: u32, op: &str, arguments: Value) -> Map<String, Value> {
        let mut fields = arguments.as_object().cloned().unwrap_or_default();
        fields.insert("v".into(), json!(1));
        fields.insert("id".into(), json!(id));
        fields.insert("op".into(), json!(op));
        self.send_json(Value::Object(fields));
        self.next_fields()
    }

    fn assert_closed(&self) {
        assert!(self.next().is_none(), "the link is still open");
    }

    fn wait_for_event(&self, wanted: &DaemonEvent) {
        let deadline = Instant::now() + WAIT;
        while Instant::now() < deadline {
            if self.events.recv_timeout(WAIT).as_ref() == Ok(wanted) {
                return;
            }
        }
        panic!("no {wanted:?} event");
    }
}

fn error_code(fields: &Map<String, Value>) -> &str {
    assert_eq!(fields["ok"], false, "{fields:?}");
    fields["error"]["code"].as_str().unwrap()
}

#[test]
fn hello_reports_protocol_and_build_after_the_handshake() {
    let client = TestClient::attached();
    let hello = client.request(1, "hello", json!({}));
    assert_eq!(hello["id"], 1);
    assert_eq!(hello["protocol"], 5);
    assert_eq!(hello["build"], env!("CARGO_PKG_VERSION"));
}

#[test]
fn wrong_proof_is_dropped_before_any_request() {
    let client = TestClient::connect();
    client.answer(&[6; KEY_BYTES]);
    client.send_json_unless_closed(json!({"v": 1, "id": 1, "op": "hello"}));
    let refusal = client.next_fields();
    assert_eq!(refusal["id"], 0);
    assert_eq!(error_code(&refusal), "bad_request");
    client.assert_closed();
    client.wait_for_event(&DaemonEvent::ClientLeft);
}

#[test]
fn replayed_answer_is_refused_on_a_new_connection() {
    let first = TestClient::connect();
    let server_nonce = first.challenge_nonce();
    let client_nonce = [9; 32];
    let recorded = serde_json::to_vec(&json!({
        "v": 1, "id": 0, "op": "answer", "nonce": to_hex(&client_nonce),
        "proof": to_hex(&client_proof(&KEY, &server_nonce, &client_nonce)),
    }))
    .unwrap();
    first.send(recorded.clone());
    assert_eq!(first.next_fields()["ok"], true);
    let second = TestClient::connect();
    second.challenge_nonce();
    second.send(recorded);
    assert_eq!(error_code(&second.next_fields()), "bad_request");
    second.assert_closed();
}

#[test]
fn recording_ops_need_a_recording_and_unknown_ops_are_bad_requests() {
    let client = TestClient::attached();
    for op in ["stop", "mark", "event", "metadata", "events"] {
        assert_eq!(
            error_code(&client.request(1, op, json!({"kind": "action_start"}))),
            "not_recording"
        );
    }
    let read = client.request(1, "read", json!({"start_us": 0, "fps": 1}));
    assert_eq!(error_code(&read), "not_recording");
    let watch = client.request(1, "watch", json!({"seconds": 1, "fps": 1}));
    assert_eq!(error_code(&watch), "not_recording");
    assert_eq!(
        error_code(&client.request(1, "overlay", json!({}))),
        "unsupported"
    );
    let start = client.request(1, "start", json!({"target": "window:nope"}));
    assert_eq!(error_code(&start), "bad_request");
    assert_eq!(
        error_code(&client.request(2, "fly", json!({}))),
        "bad_request"
    );
    client.send_json(json!({"v": 2, "id": 3, "op": "hello"}));
    assert_eq!(error_code(&client.next_fields()), "bad_request");
}

#[test]
fn oversize_control_message_closes_the_connection() {
    let client = TestClient::attached();
    let padding = "x".repeat(MAX_CONTROL_BYTES);
    client.send_json(json!({"v": 1, "id": 1, "op": "hello", "padding": padding}));
    assert_eq!(error_code(&client.next_fields()), "bad_request");
    client.assert_closed();
}

#[test]
fn release_answers_then_closes_and_counts_the_client_gone() {
    let client = TestClient::attached();
    assert_eq!(client.daemon.client_count(), 1);
    assert_eq!(client.request(1, "release", json!({}))["ok"], true);
    client.assert_closed();
    client.wait_for_event(&DaemonEvent::ClientLeft);
    assert_eq!(client.daemon.client_count(), 0);
}

#[test]
fn shutdown_reply_comes_before_the_shutdown_event() {
    let client = TestClient::attached();
    assert_eq!(client.request(1, "shutdown", json!({}))["ok"], true);
    client.wait_for_event(&DaemonEvent::Shutdown);
}

#[test]
fn blob_streams_whole_and_cancel_stops_it_between_chunks() {
    let client = TestClient::attached();
    let mut assembler = BlobAssembler::new();
    client.send_json(json!({"v": 1, "id": 1, "op": "debug_blob", "total_bytes": 600_000}));
    let blob = loop {
        let message = decode(&client.next().unwrap()).unwrap();
        if let Some(Output::Blob(blob)) = assembler.feed(message).unwrap() {
            break blob;
        }
    };
    assert_eq!(blob.data.len(), 600_000);
    assert!(!blob.is_stopped);
    assert_eq!(blob.data[300], (300 % 251) as u8);

    client.send_json(json!({
        "v": 1, "id": 2, "op": "debug_blob", "total_bytes": 8_000_000, "chunk_pause_ms": 50,
    }));
    client.send_json(json!({"v": 1, "id": 3, "op": "cancel", "request_id": 2}));
    let mut cancel_reply = None;
    let stopped = loop {
        let message = decode(&client.next().unwrap()).unwrap();
        match assembler.feed(message).unwrap() {
            Some(Output::Blob(blob)) => break blob,
            Some(Output::Control(control)) => cancel_reply = Some(control.fields().clone()),
            Some(Output::BlobError(error)) => panic!("{error:?}"),
            None => {}
        }
    };
    // The stop can take effect before the cancel reply is queued, so the reply may follow the
    // trailer.
    let cancel_reply = cancel_reply.unwrap_or_else(|| client.next_fields());
    assert_eq!(cancel_reply["id"], 3);
    assert_eq!(cancel_reply["found"], true);
    assert!(stopped.is_stopped);
    assert!(stopped.data.len() < 8_000_000);
}

#[path = "connection_tests/live.rs"]
mod live;

#[path = "connection_tests/answers.rs"]
mod answers;
