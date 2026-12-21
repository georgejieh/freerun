//! Stop signals for long requests, and each connection's table of pending requests by id.
//!
//! `cancel {request_id}` looks the id up in its own connection's table only, so stops are keyed
//! by connection and id; when a connection ends, every request still pending on it is stopped.

use std::collections::HashMap;
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use thiserror::Error;

/// Requests one connection may have pending at once.
pub const MAX_PENDING: usize = 32;

#[derive(Debug, Default)]
struct StopState {
    is_stopped: Mutex<bool>,
    changed: Condvar,
}

/// A flag a long request checks or waits on, set once by `cancel` or by the connection ending.
#[derive(Debug, Clone, Default)]
pub struct StopSignal(Arc<StopState>);

impl StopSignal {
    /// A signal that is not set.
    pub fn new() -> Self {
        Self::default()
    }

    fn flag(&self) -> MutexGuard<'_, bool> {
        self.0
            .is_stopped
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
    }

    /// Sets the signal and wakes every waiter.
    pub fn stop(&self) {
        *self.flag() = true;
        self.0.changed.notify_all();
    }

    /// Whether the signal is set.
    pub fn is_stopped(&self) -> bool {
        *self.flag()
    }

    /// Waits until the signal is set or `timeout` passes; returns whether it was set.
    pub fn wait_for(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut is_stopped = self.flag();
        while !*is_stopped {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            is_stopped = self
                .0
                .changed
                .wait_timeout(is_stopped, remaining)
                .unwrap_or_else(PoisonError::into_inner)
                .0;
        }
        *is_stopped
    }
}

/// Why a request could not be registered as pending.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Error)]
pub enum PendingError {
    /// Another request with the same id is still pending on this connection.
    #[error("request id {0} is already pending on this connection")]
    DuplicateId(u32),
    /// The connection already has `MAX_PENDING` requests pending.
    #[error("{MAX_PENDING} requests are already pending on this connection")]
    Full,
}

/// One connection's pending requests by id. Clones share the same table.
#[derive(Debug, Clone, Default)]
pub struct Pending(Arc<Mutex<HashMap<u32, StopSignal>>>);

impl Pending {
    /// An empty table.
    pub fn new() -> Self {
        Self::default()
    }

    fn table(&self) -> MutexGuard<'_, HashMap<u32, StopSignal>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Registers request `id` and returns the signal that stops it.
    pub fn begin(&self, id: u32) -> Result<StopSignal, PendingError> {
        let mut table = self.table();
        if table.contains_key(&id) {
            return Err(PendingError::DuplicateId(id));
        }
        if table.len() >= MAX_PENDING {
            return Err(PendingError::Full);
        }
        let signal = StopSignal::new();
        table.insert(id, signal.clone());
        Ok(signal)
    }

    /// Stops request `id`; returns whether it was pending.
    pub fn cancel(&self, id: u32) -> bool {
        match self.table().get(&id) {
            Some(signal) => {
                signal.stop();
                true
            }
            None => false,
        }
    }

    /// Removes request `id` once it has answered.
    pub fn finish(&self, id: u32) {
        self.table().remove(&id);
    }

    /// Requests still pending.
    pub fn len(&self) -> usize {
        self.table().len()
    }

    /// Whether no request is pending.
    pub fn is_empty(&self) -> bool {
        self.table().is_empty()
    }

    /// Stops every pending request, for a connection that is ending.
    pub fn stop_all(&self) {
        for signal in self.table().values() {
            signal.stop();
        }
    }
}

#[cfg(test)]
mod tests {
    use std::thread;

    use super::*;

    #[test]
    fn wait_ends_early_when_stopped() {
        let signal = StopSignal::new();
        let stopper = signal.clone();
        let waiter = thread::spawn(move || {
            let started = Instant::now();
            (signal.wait_for(Duration::from_secs(30)), started.elapsed())
        });
        stopper.stop();
        let (was_stopped, waited) = waiter.join().unwrap();
        assert!(was_stopped);
        assert!(waited < Duration::from_secs(5), "waited {waited:?}");
    }

    #[test]
    fn wait_times_out_when_not_stopped() {
        let timeout = Duration::from_millis(30);
        let started = Instant::now();
        assert!(!StopSignal::new().wait_for(timeout));
        assert!(started.elapsed() >= timeout);
    }

    #[test]
    fn cancel_reaches_only_the_named_pending_request() {
        let pending = Pending::new();
        let first = pending.begin(1).unwrap();
        let second = pending.begin(2).unwrap();
        assert!(pending.cancel(2));
        assert!(second.is_stopped());
        assert!(!first.is_stopped());
        assert!(!pending.cancel(3));
    }

    #[test]
    fn tables_of_two_connections_are_separate() {
        let first_connection = Pending::new();
        let second_connection = Pending::new();
        let signal = first_connection.begin(5).unwrap();
        assert!(!second_connection.cancel(5));
        assert!(!signal.is_stopped());
    }

    #[test]
    fn duplicate_ids_and_a_full_table_are_refused() {
        let pending = Pending::new();
        pending.begin(1).unwrap();
        assert_eq!(pending.begin(1).unwrap_err(), PendingError::DuplicateId(1));
        for id in 2..=u32::try_from(MAX_PENDING).unwrap() {
            pending.begin(id).unwrap();
        }
        assert_eq!(pending.begin(1000).unwrap_err(), PendingError::Full);
        pending.finish(1);
        assert!(pending.begin(1000).is_ok());
    }

    #[test]
    fn stop_all_stops_every_pending_request() {
        let pending = Pending::new();
        let signals: Vec<StopSignal> = (0..3).map(|id| pending.begin(id).unwrap()).collect();
        pending.stop_all();
        assert!(signals.iter().all(StopSignal::is_stopped));
    }
}
