//! One client connection: the handshake, then a reader thread that handles requests and a
//! writer thread that sends responses and blob chunks.
//!
//! The writer sends every queued control message before the next chunk of a blob, and checks
//! the blob's stop signal between chunks, so `status` and `cancel` never wait behind a blob.
//! On a broken message the reader queues an error and closes; the writer sends what is queued
//! first, so the client reads the error before the connection ends. A client that stops
//! reading has its connection closed once one message has waited `Daemon::write_limit` to be
//! written, so the blobs queued for it free their read slots.

use std::collections::VecDeque;
use std::sync::Arc;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use super::handshake;
use super::ops::{Flow, Session};
use super::stop::{Pending, StopSignal};
use super::{Daemon, Link, LinkError};
use crate::live::ReadSlot;
use crate::wire::{CHUNK_HEADER_BYTES, MAX_CHUNK_DATA_BYTES, write_chunk};

/// How long a client has to answer the handshake challenge.
pub const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);

/// What the reader and the request threads hand to the writer.
#[derive(Debug)]
pub enum Outgoing {
    /// One encoded control message.
    Control(Vec<u8>),
    /// A blob to stream after the ones already queued.
    Blob(BlobStream),
    /// Tell the daemon to exit; queued after the `shutdown` reply so the reply goes first.
    Shutdown,
    /// Stop writing; the connection closes.
    Close,
}

/// A blob response on its way to the client: its data, how far it has got, and its stop signal.
#[derive(Debug)]
pub struct BlobStream {
    id: u32,
    content_type: &'static str,
    data: Vec<u8>,
    bytes_sent: usize,
    sequence: u32,
    stop: StopSignal,
    pending: Pending,
    pause: Duration,
    next_chunk_at: Instant,
    /// The read slot of the read that made the blob, held until the blob is sent or dropped, so
    /// the blobs waiting to be sent count against the reads that may run at once.
    slot: Option<ReadSlot>,
}

impl BlobStream {
    /// A stream for request `id`, registered in `pending` under `stop`. `pause` is the wait
    /// between chunks, zero outside tests.
    pub fn new(
        id: u32,
        content_type: &'static str,
        data: Vec<u8>,
        stop: StopSignal,
        pending: Pending,
        pause: Duration,
    ) -> Self {
        Self {
            id,
            content_type,
            data,
            bytes_sent: 0,
            sequence: 0,
            stop,
            pending,
            pause,
            next_chunk_at: Instant::now(),
            slot: None,
        }
    }

    /// The stream, holding `slot` until it is sent or dropped.
    pub fn holding(mut self, slot: ReadSlot) -> Self {
        self.slot = Some(slot);
        self
    }

    fn header(&self) -> Vec<u8> {
        let chunks = self.data.len().div_ceil(MAX_CHUNK_DATA_BYTES);
        control(json!({
            "v": 1, "id": self.id, "ok": true, "total_bytes": self.data.len(),
            "chunks": chunks, "content_type": self.content_type,
        }))
    }

    fn trailer(&self) -> Vec<u8> {
        control(json!({
            "v": 1, "id": self.id, "end": true, "bytes_sent": self.bytes_sent,
            "stopped": self.bytes_sent < self.data.len(),
        }))
    }

    /// How long to wait for other messages before the next chunk is due.
    fn wait(&self) -> Duration {
        if self.stop.is_stopped() {
            return Duration::ZERO;
        }
        self.next_chunk_at.saturating_duration_since(Instant::now())
    }

    fn is_finished(&self) -> bool {
        self.bytes_sent >= self.data.len() || self.stop.is_stopped()
    }

    /// Writes the next chunk into `out`.
    fn next_chunk(&mut self, out: &mut Vec<u8>) {
        let end = (self.bytes_sent + MAX_CHUNK_DATA_BYTES).min(self.data.len());
        // The slice is at most MAX_CHUNK_DATA_BYTES, so writing it cannot fail.
        let _ = write_chunk(
            out,
            self.id,
            self.sequence,
            &self.data[self.bytes_sent..end],
        );
        self.bytes_sent = end;
        self.sequence += 1;
        self.next_chunk_at = Instant::now() + self.pause;
    }
}

fn control(value: serde_json::Value) -> Vec<u8> {
    // Headers and trailers are under 200 bytes, far below the control-message limit.
    serde_json::to_vec(&value).unwrap_or_default()
}

/// Serves `link` on a thread of its own. When no thread can be started, the link is dropped,
/// which closes it.
pub fn spawn<L: Link>(link: L, daemon: Arc<Daemon>) {
    let link = Arc::new(link);
    let _ = thread::Builder::new()
        .name("connection".into())
        .spawn(move || run(&link, &daemon));
}

/// Serves one client until it releases the daemon, disconnects or breaks the protocol. The
/// client counts as attached from the moment it connects, so the daemon does not go idle
/// while a client is still in the handshake.
pub fn run<L: Link>(link: &Arc<L>, daemon: &Arc<Daemon>) {
    daemon.client_arrived();
    let deadline = Instant::now() + HANDSHAKE_TIMEOUT;
    if handshake::serve(link.as_ref(), daemon.key(), deadline).is_ok() {
        serve_requests(link, daemon);
    } else {
        daemon.client_left();
    }
    link.close();
}

fn serve_requests<L: Link>(link: &Arc<L>, daemon: &Arc<Daemon>) {
    let (outbox, queued) = mpsc::channel();
    let mut session = Session::new(Arc::clone(daemon), outbox.clone());
    let writing = Arc::clone(link);
    let writer_daemon = Arc::clone(daemon);
    let writer = thread::Builder::new()
        .name("writer".into())
        .spawn(move || write_loop(writing.as_ref(), &queued, &writer_daemon));
    if let Ok(writer) = writer {
        loop {
            let flow = match link.receive(None) {
                Ok(raw) => session.handle(&raw),
                Err(LinkError::TooLarge(limit)) => {
                    session.refuse(&format!("a control message is over {limit} bytes"))
                }
                Err(LinkError::Closed | LinkError::TimedOut) => Flow::Close,
            };
            if flow == Flow::Close {
                break;
            }
        }
        session.end();
        let _ = outbox.send(Outgoing::Close);
        let _ = writer.join();
    } else {
        session.end();
    }
}

enum Step {
    Item(Outgoing),
    Chunk,
    End,
}

/// Writes queued messages in order, and blob chunks whenever nothing else is queued.
fn write_loop<L: Link>(link: &L, queued: &Receiver<Outgoing>, daemon: &Daemon) {
    let mut streams: VecDeque<BlobStream> = VecDeque::new();
    let mut chunk = Vec::with_capacity(CHUNK_HEADER_BYTES + MAX_CHUNK_DATA_BYTES);
    let link = Limited {
        link,
        limit: daemon.write_limit(),
    };
    loop {
        let step = match streams.front() {
            None => queued.recv().map_or(Step::End, Step::Item),
            Some(stream) => match queued.recv_timeout(stream.wait()) {
                Ok(item) => Step::Item(item),
                Err(RecvTimeoutError::Timeout) => Step::Chunk,
                Err(RecvTimeoutError::Disconnected) => Step::End,
            },
        };
        let written = match step {
            Step::Item(Outgoing::Control(message)) => link.send(&message),
            Step::Item(Outgoing::Blob(stream)) => {
                let header = stream.header();
                streams.push_back(stream);
                if streams.len() == 1 {
                    link.send(&header)
                } else {
                    Ok(())
                }
            }
            Step::Item(Outgoing::Shutdown) => {
                daemon.request_shutdown();
                Ok(())
            }
            Step::Item(Outgoing::Close) | Step::End => break,
            Step::Chunk => advance(&link, &mut streams, &mut chunk),
        };
        if written.is_err() {
            // The client is gone or stopped reading. Closing the link ends the reader too, and
            // the connection with it; the blobs still queued are dropped with their read slots.
            link.link.close();
            break;
        }
    }
    for stream in streams {
        stream.pending.finish(stream.id);
    }
}

/// A link whose every write gives up after `limit`.
struct Limited<'a, L: Link> {
    link: &'a L,
    limit: Duration,
}

impl<L: Link> Limited<'_, L> {
    fn send(&self, message: &[u8]) -> Result<(), LinkError> {
        self.link.send(message, Some(Instant::now() + self.limit))
    }
}

/// Sends the front stream's next chunk, or its trailer and the next stream's header.
fn advance<L: Link>(
    link: &Limited<'_, L>,
    streams: &mut VecDeque<BlobStream>,
    chunk: &mut Vec<u8>,
) -> Result<(), LinkError> {
    let Some(stream) = streams.front_mut() else {
        return Ok(());
    };
    if !stream.is_finished() {
        stream.next_chunk(chunk);
        return link.send(chunk);
    }
    let sent = link.send(&stream.trailer());
    stream.pending.finish(stream.id);
    streams.pop_front();
    sent?;
    match streams.front() {
        Some(next) => link.send(&next.header()),
        None => Ok(()),
    }
}

#[cfg(test)]
#[path = "connection_tests.rs"]
mod tests;
