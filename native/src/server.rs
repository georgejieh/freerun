//! The daemon's server: one instance per user, found through `daemon.json` in the runtime folder,
//! serving each client on its own connection after the attach handshake.
//!
//! The platform supplies the endpoint (a named pipe on Windows) through `Listen` and `Link`.
//! Everything else in this module is the same on every platform.

pub mod connection;
pub mod dedupe;
pub mod handshake;
pub mod ops;
pub mod response;
pub mod runtime;
pub mod stop;

use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread;
use std::time::{Duration, Instant};

use thiserror::Error;

use self::dedupe::Dedupe;
use self::handshake::Key;
use crate::live::Live;

/// Version of the wire protocol this build speaks. `hello` reports it.
pub const PROTOCOL_VERSION: u64 = 7;
/// Version of this build. `hello` reports it.
pub const BUILD_VERSION: &str = env!("CARGO_PKG_VERSION");
/// Exit code of a `serve` that finds another daemon holding the runtime folder's lock.
pub const LOCK_HELD_EXIT_CODE: u8 = 3;
/// How long the daemon stays up after the last client leaves.
pub const DEFAULT_IDLE: Duration = Duration::from_secs(10 * 60);
/// Completed non-idempotent requests remembered for deduplication.
const DEDUPE_CAPACITY: usize = 256;
/// How long one message may take to be written to a client. A client that reads less than one
/// 64 KiB chunk in this time has stopped reading, and its connection is closed.
pub const WRITE_LIMIT: Duration = Duration::from_secs(15);

/// Why `serve` could not run.
#[derive(Debug, Error)]
pub enum ServeError {
    /// This platform has no endpoint implementation yet.
    #[error("unsupported: freerund cannot serve on this platform yet")]
    Unsupported,
    /// The runtime folder, its lock or `daemon.json` could not be used.
    #[error("runtime folder {path}: {source}")]
    Runtime {
        /// The file or folder involved.
        path: PathBuf,
        /// The operating system's error.
        source: std::io::Error,
    },
    /// The operating system gave no random bytes for the key or a nonce.
    #[error("no random bytes from the operating system: {0}")]
    Random(#[from] getrandom::Error),
    /// The endpoint could not be created or stopped accepting clients.
    #[error("endpoint: {0}")]
    Endpoint(String),
}

/// Why a link ended or a message could not be moved over it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Error)]
pub enum LinkError {
    /// The client disconnected, or the link was closed on this side.
    #[error("the link is closed")]
    Closed,
    /// No message arrived before the deadline.
    #[error("no message before the deadline")]
    TimedOut,
    /// A message larger than the receive limit arrived; the link can no longer be read.
    #[error("a message over {0} bytes")]
    TooLarge(usize),
}

/// One connected client. Messages keep their boundaries. `receive` and `send` may run at the
/// same time on two threads; `close` from any thread ends both.
pub trait Link: Send + Sync + 'static {
    /// The next message, waiting until `deadline` when one is given.
    fn receive(&self, deadline: Option<Instant>) -> Result<Vec<u8>, LinkError>;
    /// Writes one message and returns once the endpoint has taken all of it, giving up at
    /// `deadline` when one is given. A link whose `send` timed out may have sent part of the
    /// message and must be closed.
    fn send(&self, message: &[u8], deadline: Option<Instant>) -> Result<(), LinkError>;
    /// Ends any pending `receive` or `send` and refuses new ones. Buffered messages already
    /// sent stay readable by the client.
    fn close(&self);
}

/// The endpoint clients connect to.
pub trait Listen: Send + 'static {
    /// The link type of one accepted client.
    type Link: Link;
    /// The next client. An error means the endpoint can accept no more clients.
    fn accept(&mut self) -> Result<Self::Link, String>;
}

/// What the connection threads tell the daemon's main loop.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DaemonEvent {
    /// A client connected.
    ClientArrived,
    /// A client released the daemon or disconnected.
    ClientLeft,
    /// A client asked the daemon to exit, and its reply has been sent.
    Shutdown,
    /// The endpoint stopped accepting clients.
    EndpointFailed(String),
}

/// Why the daemon's main loop ended without an error.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExitReason {
    /// No client was attached for the idle time.
    Idle,
    /// A client sent `shutdown`.
    Shutdown,
}

/// State every connection of one daemon shares.
#[derive(Debug)]
pub struct Daemon {
    key: Key,
    events: Sender<DaemonEvent>,
    clients: AtomicUsize,
    connections: AtomicU64,
    dedupe: Mutex<Dedupe>,
    live: Live,
    /// How long one message may take to be written to a client before its connection ends.
    write_limit: Duration,
}

impl Daemon {
    /// A daemon that authenticates clients with `key`, reports to `events` and records on
    /// this platform.
    pub fn new(key: Key, events: Sender<DaemonEvent>) -> Self {
        Self {
            key,
            events,
            clients: AtomicUsize::new(0),
            connections: AtomicU64::new(0),
            dedupe: Mutex::new(Dedupe::new(DEDUPE_CAPACITY)),
            live: Live::default(),
            write_limit: WRITE_LIMIT,
        }
    }

    /// The daemon with `limit` as the time one message may take to be written.
    #[cfg(test)]
    pub fn with_write_limit(mut self, limit: Duration) -> Self {
        self.write_limit = limit;
        self
    }

    /// The daemon recording through `backend` for every target but the test pattern.
    #[cfg(test)]
    pub fn with_backend(mut self, backend: Box<dyn crate::live::recording::Backend>) -> Self {
        self.live = Live::new(backend);
        self
    }

    /// How long one message may take to be written to a client before its connection ends.
    pub fn write_limit(&self) -> Duration {
        self.write_limit
    }

    /// The recording and its reads.
    pub fn live(&self) -> &Live {
        &self.live
    }

    /// The attach key.
    pub fn key(&self) -> &Key {
        &self.key
    }

    /// Clients connected and not released.
    pub fn client_count(&self) -> usize {
        self.clients.load(Ordering::SeqCst)
    }

    /// A number no other connection of this daemon has.
    pub fn next_connection(&self) -> u64 {
        self.connections.fetch_add(1, Ordering::Relaxed)
    }

    /// The deduplication record of non-idempotent requests.
    pub fn dedupe(&self) -> std::sync::MutexGuard<'_, Dedupe> {
        self.dedupe.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Counts a new client.
    pub fn client_arrived(&self) {
        self.clients.fetch_add(1, Ordering::SeqCst);
        self.report(DaemonEvent::ClientArrived);
    }

    /// Counts a client that released the daemon or disconnected.
    pub fn client_left(&self) {
        self.clients.fetch_sub(1, Ordering::SeqCst);
        self.report(DaemonEvent::ClientLeft);
    }

    /// Asks the main loop to exit.
    pub fn request_shutdown(&self) {
        self.report(DaemonEvent::Shutdown);
    }

    fn report(&self, event: DaemonEvent) {
        // The main loop has ended when sending fails, so there is nobody left to tell.
        let _ = self.events.send(event);
    }
}

/// Runs the daemon in `runtime_dir` until it has been idle for `idle` or a client asks it to
/// exit. Returns the process exit code: 0, or `LOCK_HELD_EXIT_CODE` when another daemon holds
/// the folder.
#[cfg(windows)]
pub fn serve(runtime_dir: &Path, idle: Duration) -> Result<ExitCode, ServeError> {
    use crate::platform::windows::pipe::{PipeListener, endpoint_name};

    // Attempt per-monitor awareness and ignore a failure: awareness set before, as by a
    // manifest, is kept, and coordinates are then in whatever units that awareness gives.
    let _ = crate::platform::windows::capture::use_physical_pixels();

    let Some(folder) = runtime::RuntimeFolder::acquire(runtime_dir)? else {
        return Ok(ExitCode::from(LOCK_HELD_EXIT_CODE));
    };
    let key: Key = handshake::random_bytes()?;
    let token: [u8; 16] = handshake::random_bytes()?;
    let endpoint = endpoint_name(&handshake::to_hex(&token));
    let listener =
        PipeListener::bind(&endpoint).map_err(|error| ServeError::Endpoint(error.to_string()))?;
    folder.publish(&runtime::DaemonInfo::new(endpoint, &key))?;
    runtime::announce_ready();
    let result = run_daemon(listener, key, idle);
    folder.withdraw();
    result.map(|_| ExitCode::SUCCESS)
}

/// Serving needs a platform endpoint, which only Windows has so far.
#[cfg(not(windows))]
pub fn serve(_runtime_dir: &Path, _idle: Duration) -> Result<ExitCode, ServeError> {
    Err(ServeError::Unsupported)
}

/// Accepts clients from `listener` on a thread of its own and serves each on its own thread,
/// until the daemon has been idle for `idle` or a client asks it to exit.
pub fn run_daemon<L: Listen>(
    mut listener: L,
    key: Key,
    idle: Duration,
) -> Result<ExitReason, ServeError> {
    let (events, received) = mpsc::channel();
    let daemon = Arc::new(Daemon::new(key, events));
    let accepting = Arc::clone(&daemon);
    thread::Builder::new()
        .name("accept".into())
        .spawn(move || {
            loop {
                match listener.accept() {
                    Ok(link) => connection::spawn(link, Arc::clone(&accepting)),
                    Err(error) => {
                        accepting.report(DaemonEvent::EndpointFailed(error));
                        return;
                    }
                }
            }
        })
        .map_err(|error| ServeError::Endpoint(format!("no accept thread: {error}")))?;
    wait_for_exit(&received, idle)
}

/// Follows the daemon's events until it should exit: after `idle` with no client, or on
/// `shutdown`. The idle time starts when the loop starts and again when the last client leaves.
pub fn wait_for_exit(
    events: &Receiver<DaemonEvent>,
    idle: Duration,
) -> Result<ExitReason, ServeError> {
    let mut clients: usize = 0;
    let mut idle_since = Instant::now();
    loop {
        let event = if clients == 0 {
            let remaining = idle.saturating_sub(idle_since.elapsed());
            match events.recv_timeout(remaining) {
                Ok(event) => event,
                Err(RecvTimeoutError::Timeout) => return Ok(ExitReason::Idle),
                Err(RecvTimeoutError::Disconnected) => return Ok(ExitReason::Shutdown),
            }
        } else {
            match events.recv() {
                Ok(event) => event,
                Err(_) => return Ok(ExitReason::Shutdown),
            }
        };
        match event {
            DaemonEvent::ClientArrived => clients += 1,
            DaemonEvent::ClientLeft => {
                clients = clients.saturating_sub(1);
                if clients == 0 {
                    idle_since = Instant::now();
                }
            }
            DaemonEvent::Shutdown => return Ok(ExitReason::Shutdown),
            DaemonEvent::EndpointFailed(error) => return Err(ServeError::Endpoint(error)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SHORT: Duration = Duration::from_millis(50);

    #[test]
    fn idle_daemon_exits_after_the_idle_time() {
        let (_events, received) = mpsc::channel();
        let started = Instant::now();
        assert_eq!(wait_for_exit(&received, SHORT).unwrap(), ExitReason::Idle);
        assert!(started.elapsed() >= SHORT);
    }

    #[test]
    fn attached_client_keeps_the_daemon_until_it_leaves() {
        let (events, received) = mpsc::channel();
        events.send(DaemonEvent::ClientArrived).unwrap();
        let waiter = thread::spawn(move || {
            let started = Instant::now();
            (wait_for_exit(&received, SHORT).unwrap(), started.elapsed())
        });
        thread::sleep(SHORT * 3);
        events.send(DaemonEvent::ClientLeft).unwrap();
        let (reason, elapsed) = waiter.join().unwrap();
        assert_eq!(reason, ExitReason::Idle);
        assert!(elapsed >= SHORT * 4, "exited after {elapsed:?}");
    }

    #[test]
    fn shutdown_ends_the_loop_with_clients_attached() {
        let (events, received) = mpsc::channel();
        events.send(DaemonEvent::ClientArrived).unwrap();
        events.send(DaemonEvent::Shutdown).unwrap();
        assert_eq!(
            wait_for_exit(&received, Duration::from_secs(60)).unwrap(),
            ExitReason::Shutdown
        );
    }

    #[test]
    fn endpoint_failure_is_an_error() {
        let (events, received) = mpsc::channel();
        events
            .send(DaemonEvent::EndpointFailed("gone".into()))
            .unwrap();
        assert!(matches!(
            wait_for_exit(&received, SHORT),
            Err(ServeError::Endpoint(message)) if message == "gone"
        ));
    }
}
