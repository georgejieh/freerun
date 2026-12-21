//! A client of the real `freerund` binary over its named pipe: starts a daemon in a fresh
//! runtime folder, attaches, sends requests and reads control messages and blobs.

use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
use std::os::windows::io::AsRawHandle;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};

use freerund::server::handshake::{client_proof, from_hex, to_hex};
use freerund::wire::{Blob, BlobAssembler, Output, decode};
use serde_json::{Map, Value, json};
use windows::Win32::Foundation::HANDLE;
use windows::Win32::System::Pipes::{PIPE_READMODE_MESSAGE, SetNamedPipeHandleState};

/// Largest message the daemon sends: a full chunk and its header.
const MAX_MESSAGE_BYTES: usize = 300_000;

/// A daemon started for one test or bench, killed when dropped.
pub struct Daemon {
    child: Child,
    dir: PathBuf,
}

impl Daemon {
    /// Starts `binary` serving a runtime folder named after `name`.
    pub fn start(binary: &str, name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("freerund-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let mut child = Command::new(binary)
            .arg("serve")
            .arg("--runtime-dir")
            .arg(&dir)
            .stdout(Stdio::piped())
            .spawn()
            .expect("freerund starts");
        let mut line = String::new();
        BufReader::new(child.stdout.take().expect("a stdout pipe"))
            .read_line(&mut line)
            .expect("freerund says it is ready");
        assert_eq!(line.trim(), "ready");
        Self { child, dir }
    }

    /// The daemon's process id.
    pub fn process_id(&self) -> u32 {
        self.child.id()
    }

    /// A client that has passed the handshake.
    pub fn attach(&self) -> Pipe {
        let text = std::fs::read_to_string(self.dir.join("daemon.json")).expect("daemon.json");
        let info: Value = serde_json::from_str(&text).expect("daemon.json is JSON");
        let key: [u8; 32] = from_hex(info["key"].as_str().expect("a key")).expect("a hex key");
        let mut pipe = Pipe::open(info["endpoint"].as_str().expect("an endpoint"));
        let challenge = pipe.receive().expect("a challenge");
        let server_nonce = from_hex(challenge["nonce"].as_str().expect("a nonce")).expect("hex");
        let client_nonce = [7; 32];
        pipe.send(&json!({
            "v": 1, "id": 0, "op": "answer", "nonce": to_hex(&client_nonce),
            "proof": to_hex(&client_proof(&key, &server_nonce, &client_nonce)),
        }));
        assert_eq!(pipe.receive().expect("an answer")["ok"], true);
        pipe
    }
}

impl Drop for Daemon {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// A client end of the pipe in message read mode.
pub struct Pipe {
    file: File,
    buffer: Vec<u8>,
}

impl Pipe {
    fn open(endpoint: &str) -> Self {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .open(endpoint)
            .expect("the pipe opens");
        let mode = PIPE_READMODE_MESSAGE;
        // SAFETY: the handle belongs to `file`, which outlives the call.
        unsafe { SetNamedPipeHandleState(HANDLE(file.as_raw_handle()), Some(&mode), None, None) }
            .expect("message read mode");
        Self {
            file,
            buffer: vec![0; MAX_MESSAGE_BYTES],
        }
    }

    /// Sends one control message.
    pub fn send(&mut self, value: &Value) {
        self.file
            .write_all(&serde_json::to_vec(value).expect("JSON"))
            .expect("the message is sent");
    }

    /// Sends request `id` with `op` and the fields of `arguments`.
    pub fn send_request(&mut self, id: u32, op: &str, arguments: Value) {
        let mut fields = arguments.as_object().cloned().unwrap_or_default();
        fields.insert("v".into(), json!(1));
        fields.insert("id".into(), json!(id));
        fields.insert("op".into(), json!(op));
        self.send(&Value::Object(fields));
    }

    /// Sends a request and returns the next control message, its answer.
    pub fn request(&mut self, id: u32, op: &str, arguments: Value) -> Map<String, Value> {
        self.send_request(id, op, arguments);
        let answer = self.receive().expect("an answer");
        answer.as_object().cloned().unwrap_or_default()
    }

    /// The next raw message, or None once the daemon has closed the pipe.
    pub fn receive_raw(&mut self) -> Option<Vec<u8>> {
        match self.file.read(&mut self.buffer) {
            Ok(0) => None,
            Ok(length) => Some(self.buffer[..length].to_vec()),
            Err(error) if error.kind() == ErrorKind::BrokenPipe => None,
            Err(error) => panic!("{error}"),
        }
    }

    /// The next message as JSON.
    pub fn receive(&mut self) -> Option<Value> {
        let raw = self.receive_raw()?;
        Some(serde_json::from_slice(&raw).expect("a control message"))
    }

    /// The blob that answers a request, and the control messages that came while it streamed.
    /// An error answer fails the test.
    pub fn blob(&mut self) -> (Blob, Vec<Map<String, Value>>) {
        let mut assembler = BlobAssembler::new();
        let mut controls = Vec::new();
        loop {
            let raw = self.receive_raw().expect("the blob's messages");
            match assembler.feed(decode(&raw).expect("a message")) {
                Ok(Some(Output::Blob(blob))) => return (blob, controls),
                Ok(Some(Output::Control(control))) => {
                    let fields = control.fields().clone();
                    assert_ne!(fields.get("ok"), Some(&json!(false)), "{fields:?}");
                    controls.push(fields);
                }
                Ok(Some(Output::BlobError(error))) => panic!("{error:?}"),
                Ok(None) => {}
                Err(error) => panic!("{error:?}"),
            }
        }
    }
}

/// The header of a read blob and its payload.
pub fn read_parts(blob: &Blob) -> (Map<String, Value>, &[u8]) {
    let line_end = blob
        .data
        .iter()
        .position(|&byte| byte == b'\n')
        .expect("a header line");
    let header: Value = serde_json::from_slice(&blob.data[..line_end]).expect("a JSON header");
    (
        header.as_object().cloned().unwrap_or_default(),
        &blob.data[line_end + 1..],
    )
}
