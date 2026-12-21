//! Deduplication of non-idempotent requests by the `request_key` the client sends with them.
//!
//! A client that is unsure whether a request reached the daemon, for example after a
//! reconnect, can send it again with the same key. The daemon then answers with the first
//! request's result instead of acting twice. Keys are shared by all connections, because a
//! repeat arrives on a new connection. The oldest keys are forgotten first.

use std::collections::{HashMap, VecDeque};

use serde_json::{Map, Value};

/// Longest `request_key` accepted, in bytes.
pub const MAX_KEY_BYTES: usize = 128;

/// What the record knows about a key.
#[derive(Debug, Clone, PartialEq)]
pub enum Seen {
    /// The key is new; the request runs and the key is now recorded as running.
    New,
    /// A request with this key is still running.
    Running,
    /// A request with this key finished with these response fields (without `id`).
    Done(Map<String, Value>),
}

/// Request keys and the responses they produced, up to a fixed number of keys.
#[derive(Debug)]
pub struct Dedupe {
    capacity: usize,
    order: VecDeque<String>,
    responses: HashMap<String, Option<Map<String, Value>>>,
}

impl Dedupe {
    /// A record that remembers at most `capacity` keys.
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity,
            order: VecDeque::with_capacity(capacity),
            responses: HashMap::with_capacity(capacity),
        }
    }

    /// Looks `key` up, and records it as running when it is new.
    pub fn begin(&mut self, key: &str) -> Seen {
        match self.responses.get(key) {
            Some(Some(response)) => return Seen::Done(response.clone()),
            Some(None) => return Seen::Running,
            None => {}
        }
        if self.order.len() >= self.capacity
            && let Some(oldest) = self.order.pop_front()
        {
            self.responses.remove(&oldest);
        }
        self.order.push_back(key.to_owned());
        self.responses.insert(key.to_owned(), None);
        Seen::New
    }

    /// Records the response of the request with `key`. The `id` field is left out, because a
    /// repeat is answered under its own id.
    pub fn finish(&mut self, key: &str, mut response: Map<String, Value>) {
        response.remove("id");
        if let Some(slot) = self.responses.get_mut(key) {
            *slot = Some(response);
        }
    }

    /// Forgets `key`, for a request that failed before it acted, so a repeat runs again.
    pub fn forget(&mut self, key: &str) {
        if self.responses.remove(key).is_some() {
            self.order.retain(|recorded| recorded != key);
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn response(value: Value) -> Map<String, Value> {
        value.as_object().cloned().unwrap()
    }

    #[test]
    fn first_request_runs_and_a_repeat_waits_for_it() {
        let mut dedupe = Dedupe::new(4);
        assert_eq!(dedupe.begin("a-1"), Seen::New);
        assert_eq!(dedupe.begin("a-1"), Seen::Running);
    }

    #[test]
    fn repeat_after_finish_gets_the_first_response_without_its_id() {
        let mut dedupe = Dedupe::new(4);
        dedupe.begin("a-1");
        dedupe.finish("a-1", response(json!({"v": 1, "id": 7, "ok": true})));
        assert_eq!(
            dedupe.begin("a-1"),
            Seen::Done(response(json!({"v": 1, "ok": true})))
        );
    }

    #[test]
    fn oldest_key_is_forgotten_at_capacity() {
        let mut dedupe = Dedupe::new(2);
        dedupe.begin("a-1");
        dedupe.begin("a-2");
        dedupe.begin("a-3");
        assert_eq!(dedupe.begin("a-1"), Seen::New);
        assert_eq!(dedupe.begin("a-3"), Seen::Running);
    }

    #[test]
    fn forgotten_key_runs_again() {
        let mut dedupe = Dedupe::new(4);
        dedupe.begin("a-1");
        dedupe.forget("a-1");
        assert_eq!(dedupe.begin("a-1"), Seen::New);
    }

    #[test]
    fn finish_of_an_evicted_key_records_nothing() {
        let mut dedupe = Dedupe::new(1);
        dedupe.begin("a-1");
        dedupe.begin("a-2");
        dedupe.finish("a-1", response(json!({"ok": true})));
        assert_eq!(dedupe.begin("a-2"), Seen::Running);
    }
}
