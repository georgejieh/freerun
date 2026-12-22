//! Runs the `freerund` binary: the single-instance lock, idle exit, `daemon.json`, and the
//! attach handshake over the real pipe on Windows.

use std::path::{Path, PathBuf};
use std::process::Command;

const BINARY: &str = env!("CARGO_BIN_EXE_freerund");

fn runtime_dir(name: &str) -> PathBuf {
    let path = std::env::temp_dir().join(format!("freerund-attach-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&path);
    path
}

fn serve(dir: &Path, arguments: &[&str]) -> Command {
    let mut command = Command::new(BINARY);
    command
        .arg("serve")
        .arg("--runtime-dir")
        .arg(dir)
        .args(arguments);
    command
}

#[test]
fn bad_command_lines_exit_with_2() {
    for arguments in [
        vec!["serve"],
        vec!["serve", "--runtime-dir"],
        vec!["serve", "--runtime-dir", "x", "--idle-s", "0"],
        vec!["serve", "--runtime-dir", "x", "--idle-s", "NaN"],
        vec!["serve", "--runtime-dir", "x", "--fast"],
    ] {
        let status = Command::new(BINARY).args(&arguments).status().unwrap();
        assert_eq!(status.code(), Some(2), "{arguments:?}");
    }
}

#[cfg(not(windows))]
#[test]
fn serve_is_unsupported_off_windows() {
    let dir = runtime_dir("unsupported");
    let output = serve(&dir, &[]).output().unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("unsupported"));
}

#[cfg(windows)]
mod on_windows {
    use std::fs::{File, OpenOptions};
    use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
    use std::os::windows::io::AsRawHandle;
    use std::process::{Child, Stdio};
    use std::time::{Duration, Instant};

    use freerund::server::handshake::{client_proof, from_hex, server_proof, to_hex};
    use serde_json::{Value, json};
    use windows::Win32::Foundation::HANDLE;
    use windows::Win32::System::Pipes::{PIPE_READMODE_MESSAGE, SetNamedPipeHandleState};

    use super::*;

    const WAIT: Duration = Duration::from_secs(10);

    /// Waits for `child` to exit within `limit`; kills it and fails the test otherwise.
    fn exit_code_within(child: &mut Child, limit: Duration) -> i32 {
        let deadline = Instant::now() + limit;
        loop {
            if let Some(status) = child.try_wait().unwrap() {
                return status.code().unwrap();
            }
            if Instant::now() >= deadline {
                child.kill().unwrap();
                panic!("freerund did not exit within {limit:?}");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// A daemon started for one test, killed if the test ends with it still running.
    struct Daemon {
        child: Child,
        dir: PathBuf,
    }

    impl Daemon {
        fn start(name: &str, arguments: &[&str]) -> Self {
            let dir = runtime_dir(name);
            let mut child = serve(&dir, arguments)
                .stdout(Stdio::piped())
                .spawn()
                .unwrap();
            let mut line = String::new();
            BufReader::new(child.stdout.take().unwrap())
                .read_line(&mut line)
                .unwrap();
            assert_eq!(line.trim(), "ready");
            Self { child, dir }
        }

        fn info(&self) -> Value {
            let text = std::fs::read_to_string(self.dir.join("daemon.json")).unwrap();
            serde_json::from_str(&text).unwrap()
        }

        fn key(&self) -> [u8; 32] {
            from_hex(self.info()["key"].as_str().unwrap()).unwrap()
        }

        fn connect(&self) -> Pipe {
            Pipe::open(self.info()["endpoint"].as_str().unwrap())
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
    struct Pipe(File);

    impl Pipe {
        fn open(endpoint: &str) -> Self {
            let file = OpenOptions::new()
                .read(true)
                .write(true)
                .open(endpoint)
                .unwrap();
            let mode = PIPE_READMODE_MESSAGE;
            // SAFETY: the handle belongs to `file`, which outlives the call.
            unsafe {
                SetNamedPipeHandleState(HANDLE(file.as_raw_handle()), Some(&mode), None, None)
            }
            .unwrap();
            Self(file)
        }

        fn send(&mut self, value: &Value) {
            self.0
                .write_all(&serde_json::to_vec(value).unwrap())
                .unwrap();
        }

        /// The next message, or None once the daemon has closed the pipe.
        fn receive(&mut self) -> Option<Value> {
            let mut buffer = vec![0; 300_000];
            match self.0.read(&mut buffer) {
                Ok(0) => None,
                Ok(length) => Some(serde_json::from_slice(&buffer[..length]).unwrap()),
                Err(error) if error.kind() == ErrorKind::BrokenPipe => None,
                Err(error) => panic!("{error}"),
            }
        }

        /// Answers the challenge with `key`; returns the server's nonce and the client's.
        fn answer(&mut self, key: &[u8; 32]) -> ([u8; 32], [u8; 32]) {
            let challenge = self.receive().unwrap();
            assert_eq!(challenge["op"], "challenge");
            let server_nonce = from_hex(challenge["nonce"].as_str().unwrap()).unwrap();
            let client_nonce = [4; 32];
            self.send(&json!({
                "v": 1, "id": 0, "op": "answer", "nonce": to_hex(&client_nonce),
                "proof": to_hex(&client_proof(key, &server_nonce, &client_nonce)),
            }));
            (server_nonce, client_nonce)
        }
    }

    #[test]
    fn serve_publishes_daemon_json_and_a_second_serve_exits_3() {
        let daemon = Daemon::start("second", &[]);
        let info = daemon.info();
        assert_eq!(info["pid"], daemon.child.id());
        assert_eq!(info["protocol"], 4);
        assert!(
            info["endpoint"]
                .as_str()
                .unwrap()
                .starts_with(r"\\.\pipe\freerun-")
        );
        let mut second = serve(&daemon.dir, &[]).spawn().unwrap();
        assert_eq!(exit_code_within(&mut second, WAIT), 3);
    }

    #[test]
    fn each_start_has_a_new_endpoint_and_key() {
        let first = Daemon::start("fresh-a", &[]);
        let second = Daemon::start("fresh-b", &[]);
        assert_ne!(first.info()["endpoint"], second.info()["endpoint"]);
        assert_ne!(first.info()["key"], second.info()["key"]);
    }

    #[test]
    fn idle_daemon_exits_and_deletes_daemon_json() {
        let mut daemon = Daemon::start("idle", &["--idle-s", "0.3"]);
        assert_eq!(exit_code_within(&mut daemon.child, WAIT), 0);
        assert!(!daemon.dir.join("daemon.json").exists());
    }

    #[test]
    fn handshake_then_hello_and_shutdown_over_the_pipe() {
        let mut daemon = Daemon::start("hello", &[]);
        let key = daemon.key();
        let mut pipe = daemon.connect();
        let (server_nonce, client_nonce) = pipe.answer(&key);
        let accepted = pipe.receive().unwrap();
        assert_eq!(accepted["ok"], true);
        let expected = server_proof(&key, &server_nonce, &client_nonce);
        assert_eq!(accepted["proof"], to_hex(&expected));
        pipe.send(&json!({"v": 1, "id": 1, "op": "hello"}));
        let hello = pipe.receive().unwrap();
        assert_eq!(
            (hello["id"].clone(), hello["protocol"].clone()),
            (json!(1), json!(4))
        );
        pipe.send(&json!({"v": 1, "id": 2, "op": "shutdown"}));
        assert_eq!(pipe.receive().unwrap()["ok"], true);
        assert_eq!(exit_code_within(&mut daemon.child, WAIT), 0);
        assert!(!daemon.dir.join("daemon.json").exists());
    }

    #[test]
    fn wrong_proof_gets_an_error_and_the_pipe_closes() {
        let daemon = Daemon::start("wrong", &[]);
        let mut pipe = daemon.connect();
        pipe.answer(&[0; 32]);
        pipe.send(&json!({"v": 1, "id": 1, "op": "hello"}));
        let refusal = pipe.receive().unwrap();
        assert_eq!(refusal["id"], 0);
        assert_eq!(refusal["error"]["code"], "bad_request");
        assert!(pipe.receive().is_none());
    }

    #[test]
    fn silent_client_is_dropped_after_the_handshake_timeout() {
        let daemon = Daemon::start("silent", &[]);
        let mut pipe = daemon.connect();
        assert_eq!(pipe.receive().unwrap()["op"], "challenge");
        let started = Instant::now();
        assert!(pipe.receive().is_none());
        assert!(started.elapsed() >= Duration::from_secs(4));
    }
}
