//! The recording ops: `start`, `stop`, `mark`, `event`, `metadata`, `events`, and `read` and
//! `watch`, which answer with a blob from a thread of their own.

use std::sync::Arc;
use std::sync::mpsc::Sender;
use std::thread;
use std::time::Duration;

use serde_json::{Map, Value, json};

use super::{Session, complete, object};
use crate::live::ReadSlot;
use crate::live::args::{
    EventArgs, EventEntry, EventTime, ReadArgs, WatchArgs, parse_event, parse_events, parse_mark,
    parse_owner, parse_read, parse_recording_id, parse_start, parse_watch,
};
use crate::live::read::{self, CONTENT_TYPE, Cancel};
use crate::live::recording::{Recording, size_json};
use crate::server::Daemon;
use crate::server::connection::{BlobStream, Outgoing};
use crate::server::response::{ErrorCode, Failure, Outcome};
use crate::server::stop::{Pending, StopSignal};
use crate::timeline::{Action, Entry};

/// Most bytes of events one `events` response carries, below the 64 KiB control limit.
pub const MAX_EVENTS_BYTES: usize = 48 * 1024;

enum ReadJob {
    Read(ReadArgs),
    Watch(WatchArgs),
}

impl Session {
    /// The `status` fields: the connection's, and the recording's when one runs. Otherwise
    /// `user_stop` names the recording a user stopped last, or `owner_left` the one stopped
    /// because the connection that started it ended.
    pub(super) fn status(&self) -> Outcome {
        let live = self.daemon.live();
        let mut fields = object(json!({
            "clients": self.daemon.client_count(),
            "pending": self.pending.len(),
            "reads": live.reads_running(),
            "recording": false,
        }));
        if let Some(recording) = live.current() {
            fields.extend(recording.status());
        } else if let Some(stop) = live.last_user_stop() {
            fields.insert(
                "user_stop".into(),
                json!({"recording_id": stop.recording_id, "trigger": stop.trigger.name()}),
            );
        } else if let Some(recording_id) = live.owner_left() {
            fields.insert("owner_left".into(), json!({"recording_id": recording_id}));
        }
        Ok(fields)
    }

    pub(super) fn start(&self, fields: &Map<String, Value>) -> Outcome {
        let args = parse_start(fields)?;
        let recording = self.daemon.live().start_on(&args, Some(self.connection))?;
        let mut answer = recording.identity();
        answer.insert("source_size".into(), size_json(recording.info.source_size));
        answer.insert("started_unix_ms".into(), json!(recording.started_unix_ms));
        let encoder = recording.status().remove("encoder").unwrap_or(Value::Null);
        answer.insert("encoder".into(), encoder);
        Ok(answer)
    }

    /// Stops the recording; with an `owner`, only a recording that owner started, and with a
    /// `recording_id`, only that recording.
    pub(super) fn stop(&self, fields: &Map<String, Value>) -> Outcome {
        let owner = parse_owner(fields)?;
        let recording_id = parse_recording_id(fields)?;
        let recording = self
            .daemon
            .live()
            .stop_named(owner.as_deref(), recording_id.as_deref())?;
        Ok(object(json!({
            "recording_id": recording.id,
            "duration_us": recording.now_us(),
        })))
    }

    pub(super) fn mark(&self, fields: &Map<String, Value>, op: &str) -> Outcome {
        let args = if op == "mark" {
            parse_mark(fields)?
        } else {
            parse_event(fields)?
        };
        let recording = self.recording(fields)?;
        let ended = |ended_us: u64| {
            Failure::new(
                ErrorCode::RecordingEnded,
                format!(
                    "recording {} ended at {ended_us} us; its timeline takes nothing more",
                    recording.id
                ),
            )
        };
        if let Some(ended_us) = recording.ended_us() {
            return Err(ended(ended_us));
        }
        let t_us = event_time(&recording, &args)?;
        let label = args.label.clone();
        let (entry, kind) = match args.entry {
            EventEntry::Mark => (Entry::Mark(label.clone().unwrap_or_default()), None),
            EventEntry::Action(edge, delivery) => {
                let action = Action {
                    edge,
                    label: label.clone(),
                    delivery,
                };
                (Entry::Action(action), Some(edge.name()))
            }
            EventEntry::CursorTaken => (Entry::CursorTaken(label.clone()), Some("cursor_taken")),
            EventEntry::AgentPaused(pause) => (
                Entry::AgentPaused(pause, label.clone()),
                Some("agent_paused"),
            ),
        };
        // An ended recording refuses before the time is checked. The timeline checks again
        // under the lock it adds the entry under, so an end set in between refuses it too.
        recording.timeline.add(t_us, entry).map_err(ended)?;
        let mut answer = object(json!({
            "recording_id": recording.id,
            "t_us": t_us,
            "label": label,
        }));
        if let Some(kind) = kind {
            answer.insert("kind".into(), json!(kind));
        }
        Ok(answer)
    }

    pub(super) fn metadata(&self, fields: &Map<String, Value>) -> Outcome {
        Ok(self.recording(fields)?.metadata())
    }

    pub(super) fn events(&self, fields: &Map<String, Value>) -> Outcome {
        let (start_us, end_us) = parse_events(fields)?;
        let recording = self.recording(fields)?;
        let all = recording.timeline.lock().events_in(start_us, end_us);
        let mut events = Vec::with_capacity(all.len());
        let mut bytes = 0;
        let mut is_truncated = false;
        for event in &all {
            let rendered = event.to_json();
            bytes += rendered.to_string().len() + 1;
            if bytes > MAX_EVENTS_BYTES {
                is_truncated = true;
                break;
            }
            events.push(rendered);
        }
        let next_us = is_truncated.then(|| all[events.len()].t_us);
        Ok(object(json!({
            "recording_id": recording.id,
            "events": events,
            "truncated": is_truncated,
            "next_start_us": next_us,
        })))
    }

    /// The running recording, which must be the one the request's `recording_id` names when it
    /// names one: `recording_changed` tells a client that a recording it was using has ended
    /// and another one runs.
    fn recording(&self, fields: &Map<String, Value>) -> Result<Arc<Recording>, Failure> {
        let recording = self.daemon.live().require()?;
        match fields.get("recording_id") {
            None | Some(Value::Null) => Ok(recording),
            Some(Value::String(id)) if *id == recording.id => Ok(recording),
            Some(Value::String(id)) => Err(Failure::new(
                ErrorCode::RecordingChanged,
                format!(
                    "recording {id} has ended; recording {} runs now",
                    recording.id
                ),
            )),
            Some(_) => Err(Failure::new(
                ErrorCode::BadRequest,
                "`recording_id` must be text",
            )),
        }
    }

    /// Starts a `read` or `watch` on a thread of its own, which answers with a blob or an
    /// error.
    pub(super) fn read(
        &self,
        id: u32,
        op: &str,
        fields: &Map<String, Value>,
        key: Option<&str>,
    ) -> Result<(), Failure> {
        let live = self.daemon.live();
        let recording = self.recording(fields)?;
        let long_edge = recording.info.size.width.max(recording.info.size.height);
        let job = if op == "read" {
            ReadJob::Read(parse_read(fields, long_edge)?)
        } else {
            ReadJob::Watch(parse_watch(fields, long_edge)?)
        };
        let task = ReadTask {
            id,
            job,
            recording,
            slot: live.read_slot()?,
            signal: self.begin(id)?,
            daemon: Arc::clone(&self.daemon),
            outbox: self.outbox.clone(),
            pending: self.pending.clone(),
            key: key.map(str::to_owned),
        };
        let spawned = thread::Builder::new()
            .name(op.into())
            .spawn(move || task.run());
        spawned.map(|_| ()).map_err(|error| {
            self.pending.finish(id);
            Failure::new(ErrorCode::Internal, format!("no {op} thread: {error}"))
        })
    }
}

/// A read or watch on its thread, with what it answers through.
struct ReadTask {
    id: u32,
    job: ReadJob,
    recording: Arc<Recording>,
    slot: ReadSlot,
    signal: StopSignal,
    daemon: Arc<Daemon>,
    outbox: Sender<Outgoing>,
    pending: Pending,
    key: Option<String>,
}

impl ReadTask {
    /// Runs the read and queues its blob, or its error.
    fn run(self) {
        let Self {
            id,
            job,
            recording,
            slot,
            signal,
            daemon,
            outbox,
            pending,
            key,
        } = self;
        let renewing = pending.clone();
        let mut renew = || renewing.renew(id).unwrap_or_else(stopped);
        let cancel = Cancel::new(signal, &mut renew);
        let result = match &job {
            ReadJob::Read(args) => read::read(&recording, args, cancel),
            ReadJob::Watch(args) => read::watch(&recording, args, cancel),
        };
        drop(recording);
        match result {
            Ok(output) => {
                // A repeat of a finished watch watches again; only a running one is busy.
                if let Some(key) = &key {
                    daemon.dedupe().forget(key);
                }
                // The blob keeps the read slot until it is sent, so blobs that wait for a slow
                // client count against the reads that may run at once.
                let stream = BlobStream::new(
                    id,
                    CONTENT_TYPE,
                    output.blob,
                    output.stop,
                    pending,
                    Duration::ZERO,
                )
                .holding(slot);
                let _ = outbox.send(Outgoing::Blob(stream));
            }
            Err(failure) => {
                drop(slot);
                pending.finish(id);
                complete(&daemon, &outbox, id, key.as_deref(), Err(failure));
            }
        }
    }
}

/// A signal that is already set, for a request whose connection has gone.
fn stopped() -> StopSignal {
    let signal = StopSignal::new();
    signal.stop();
    signal
}

/// The time of a mark or event: the one asked for, which may not lie in the future, a time
/// before now (at the recording's start at the earliest), or now.
fn event_time(recording: &Recording, args: &EventArgs) -> Result<u64, Failure> {
    let now_us = recording.clock.now_us();
    match args.time {
        EventTime::Now => Ok(now_us),
        EventTime::Ago(ago_us) => Ok(now_us.saturating_sub(ago_us)),
        EventTime::At(t_us) if t_us <= now_us => Ok(t_us),
        EventTime::At(t_us) => Err(Failure::new(
            ErrorCode::BadRequest,
            format!("`t_us` {t_us} lies in the future; the recording is at {now_us} us"),
        )),
    }
}
