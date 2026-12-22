//! The runtime folder: `daemon.lock`, which one daemon at a time holds, and `daemon.json`, which
//! tells clients where that daemon listens and which key it expects.
//!
//! `daemon.json` is readable by its owner only and is replaced in one rename, so a client never
//! reads half of it. The daemon deletes it on a clean exit. A daemon that was killed leaves it
//! behind; its endpoint is gone, so a client that cannot connect starts a new daemon, which
//! overwrites it.

use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{self, Write};
use std::path::{Path, PathBuf};

use serde_json::json;

use super::handshake::{Key, to_hex};
use super::{BUILD_VERSION, PROTOCOL_VERSION, ServeError};

/// File one daemon holds a lock on while it runs.
pub const LOCK_FILE: &str = "daemon.lock";
/// File that tells clients the daemon's endpoint and key.
pub const INFO_FILE: &str = "daemon.json";
/// Line the daemon prints on standard output once `daemon.json` is in place.
pub const READY_LINE: &str = "ready";

/// What `daemon.json` holds.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DaemonInfo {
    /// The daemon's process id.
    pub pid: u32,
    /// Where clients connect, such as `\\.\pipe\freerun-<random>`.
    pub endpoint: String,
    /// The attach key as 64 hex digits.
    pub key_hex: String,
}

impl DaemonInfo {
    /// The info for this process.
    pub fn new(endpoint: String, key: &Key) -> Self {
        Self {
            pid: std::process::id(),
            endpoint,
            key_hex: to_hex(key),
        }
    }

    /// The JSON text of `daemon.json`.
    pub fn to_json(&self) -> Vec<u8> {
        let info = json!({
            "build": BUILD_VERSION,
            "endpoint": self.endpoint,
            "key": self.key_hex,
            "pid": self.pid,
            "protocol": PROTOCOL_VERSION,
        });
        serde_json::to_vec(&info).unwrap_or_default()
    }
}

/// A runtime folder whose lock this process holds. Dropping it releases the lock.
#[derive(Debug)]
pub struct RuntimeFolder {
    path: PathBuf,
    _lock: File,
}

impl RuntimeFolder {
    /// Creates the folder if needed and takes its lock; None when another process holds it.
    pub fn acquire(path: &Path) -> Result<Option<Self>, ServeError> {
        fs::create_dir_all(path).map_err(|source| runtime_error(path, source))?;
        let lock_path = path.join(LOCK_FILE);
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&lock_path)
            .map_err(|source| runtime_error(&lock_path, source))?;
        match lock.try_lock() {
            Ok(()) => Ok(Some(Self {
                path: path.to_owned(),
                _lock: lock,
            })),
            Err(TryLockError::WouldBlock) => Ok(None),
            Err(TryLockError::Error(source)) => Err(runtime_error(&lock_path, source)),
        }
    }

    /// Writes `daemon.json` readable by its owner only, replacing any earlier one in one rename.
    pub fn publish(&self, info: &DaemonInfo) -> Result<(), ServeError> {
        let staged = self.path.join(format!("{INFO_FILE}.{}.tmp", info.pid));
        let final_path = self.path.join(INFO_FILE);
        let written =
            write_private(&staged, &info.to_json()).and_then(|()| fs::rename(&staged, &final_path));
        written.map_err(|source| {
            let _ = fs::remove_file(&staged);
            runtime_error(&final_path, source)
        })
    }

    /// Deletes `daemon.json`, for a daemon that is exiting.
    pub fn withdraw(&self) {
        let _ = fs::remove_file(self.path.join(INFO_FILE));
    }
}

fn runtime_error(path: &Path, source: io::Error) -> ServeError {
    ServeError::Runtime {
        path: path.to_owned(),
        source,
    }
}

/// Writes `contents` to a new file at `path` that only the current user can open. A file left
/// at `path` by an earlier process is removed first, so the new one gets the new permissions.
fn write_private(path: &Path, contents: &[u8]) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
        _ => {}
    }
    let mut file = create_private(path)?;
    file.write_all(contents)?;
    file.sync_all()
}

#[cfg(windows)]
fn create_private(path: &Path) -> io::Result<File> {
    crate::platform::windows::security::create_private_file(path)
}

#[cfg(unix)]
fn create_private(path: &Path) -> io::Result<File> {
    use std::os::unix::fs::OpenOptionsExt;
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
}

#[cfg(not(any(windows, unix)))]
fn create_private(path: &Path) -> io::Result<File> {
    OpenOptions::new().write(true).create_new(true).open(path)
}

/// Tells the process that started the daemon that `daemon.json` is in place. Standard output
/// may be closed or absent, so a failed write is ignored; nothing else is ever printed there.
pub fn announce_ready() {
    let mut output = io::stdout().lock();
    let _ = writeln!(output, "{READY_LINE}");
    let _ = output.flush();
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    use super::*;

    fn temporary_folder(name: &str) -> PathBuf {
        let path =
            std::env::temp_dir().join(format!("freerund-runtime-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&path);
        path
    }

    #[test]
    fn second_acquire_finds_the_lock_held_until_the_first_is_dropped() {
        let path = temporary_folder("lock");
        let first = RuntimeFolder::acquire(&path).unwrap().unwrap();
        assert!(RuntimeFolder::acquire(&path).unwrap().is_none());
        drop(first);
        assert!(RuntimeFolder::acquire(&path).unwrap().is_some());
        let _ = fs::remove_dir_all(&path);
    }

    #[test]
    fn publish_writes_daemon_json_and_withdraw_deletes_it() {
        let path = temporary_folder("info");
        let folder = RuntimeFolder::acquire(&path).unwrap().unwrap();
        let info = DaemonInfo::new(r"\\.\pipe\freerun-test".into(), &[0xab; 32]);
        folder.publish(&info).unwrap();
        folder.publish(&info).unwrap();
        let text = fs::read_to_string(path.join(INFO_FILE)).unwrap();
        let written: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(written["endpoint"], r"\\.\pipe\freerun-test");
        assert_eq!(written["key"], "ab".repeat(32));
        assert_eq!(written["pid"], std::process::id());
        assert_eq!(written["protocol"], 4);
        let leftovers: Vec<_> = fs::read_dir(&path)
            .unwrap()
            .map(|entry| entry.unwrap().file_name())
            .filter(|name| name.to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty(), "{leftovers:?}");
        folder.withdraw();
        assert!(!path.join(INFO_FILE).exists());
        drop(folder);
        let _ = fs::remove_dir_all(&path);
    }

    #[cfg(unix)]
    #[test]
    fn daemon_json_is_readable_by_its_owner_only() {
        use std::os::unix::fs::PermissionsExt;
        let path = temporary_folder("mode");
        let folder = RuntimeFolder::acquire(&path).unwrap().unwrap();
        folder
            .publish(&DaemonInfo::new("x".into(), &[1; 32]))
            .unwrap();
        let mode = fs::metadata(path.join(INFO_FILE))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o600);
        drop(folder);
        let _ = fs::remove_dir_all(&path);
    }
}
