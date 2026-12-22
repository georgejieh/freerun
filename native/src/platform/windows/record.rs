//! A recording on Windows: capture of one target joined to an H.264 encoder, filling the hot
//! tier with access units stamped on the recording's clock.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, PoisonError};

use thiserror::Error;

use super::capture::{
    Capture, CaptureCounters, CaptureError, CaptureInfo, CaptureOptions, CaptureTarget, FrameSink,
    ScaledFrame,
};
use super::encode::{EncodeOptions, EncodedUnit, Encoder, EncoderCounters};
use super::gpu::Gpu;
use super::timer::qpc_now_hns;
use crate::capture::{CaptureEvent, CaptureEventKind, EndReason};
use crate::clock::RecordingClock;
use crate::encoder::{EncoderStatus, HOT_SECONDS, bitrate, ring_budget};
use crate::hot::{AccessUnit, HotRing, PushOutcome};
use crate::timeline::Timeline;

/// Encoder latencies kept for reports: the newest this many.
const LATENCIES_KEPT: usize = 4_096;

/// How a recording runs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordOptions {
    /// How capture runs.
    pub capture: CaptureOptions,
    /// How frames are encoded.
    pub encode: EncodeOptions,
    /// Seconds the hot tier is sized for.
    pub hot_seconds: u64,
}

impl Default for RecordOptions {
    fn default() -> Self {
        Self {
            capture: CaptureOptions::default(),
            encode: EncodeOptions::default(),
            hot_seconds: HOT_SECONDS,
        }
    }
}

/// What made a recording fail to start.
#[derive(Debug, Error)]
pub enum RecordError {
    /// Capture or the encoder could not start.
    #[error("{0}")]
    Capture(#[from] CaptureError),
}

/// What the recording's threads share.
struct Shared {
    clock: RecordingClock,
    timeline: Arc<Timeline>,
    ring: OnceLock<Arc<Mutex<HotRing>>>,
    status: OnceLock<Arc<Mutex<EncoderStatus>>>,
    counters: OnceLock<Arc<EncoderCounters>>,
    latencies_us: Mutex<VecDeque<u32>>,
    ring_refusals: AtomicU64,
    has_ended: AtomicBool,
}

impl Shared {
    fn push_event(&self, event: CaptureEvent) {
        self.timeline.capture_event(event);
    }

    /// Puts an access unit into the hot tier, tells the timeline, and notes how long it took
    /// from capture.
    fn keep(&self, ring: &Mutex<HotRing>, unit: EncodedUnit) {
        let latency_us =
            u32::try_from((qpc_now_hns() - unit.taken_hns).max(0) / 10).unwrap_or(u32::MAX);
        let (t_us, change_score) = (unit.t_us, unit.change_score);
        let pushed = ring.lock().map(|mut ring| {
            ring.push(AccessUnit {
                t_us,
                is_keyframe: unit.is_keyframe,
                change_score,
                data: unit.data,
            })
        });
        match pushed {
            Ok(Ok(PushOutcome::Stored)) => self.timeline.unit_stored(t_us, change_score),
            Ok(Ok(_)) => {}
            _ => {
                self.ring_refusals.fetch_add(1, Ordering::Relaxed);
            }
        }
        if let Ok(mut latencies) = self.latencies_us.lock() {
            if latencies.len() >= LATENCIES_KEPT {
                latencies.pop_front();
            }
            latencies.push_back(latency_us);
        }
    }
}

/// The capture sink of a recording: frames go to the encoder, events to the recording.
pub struct RecordSink {
    encoder: Encoder,
    shared: Arc<Shared>,
}

impl FrameSink for RecordSink {
    fn frame(&mut self, _gpu: &Gpu, frame: ScaledFrame<'_>) {
        self.encoder.encode(frame);
    }

    fn event(&mut self, event: CaptureEvent) {
        if matches!(event.kind, CaptureEventKind::Ended(_)) {
            self.shared.has_ended.store(true, Ordering::Release);
        }
        self.shared.push_event(event);
    }

    fn is_closed(&self) -> bool {
        if self.encoder.failure().is_none() {
            return false;
        }
        if !self.shared.has_ended.swap(true, Ordering::AcqRel) {
            self.shared.push_event(CaptureEvent {
                t_us: self.shared.clock.now_us(),
                kind: CaptureEventKind::Ended(EndReason::EncoderFailed),
            });
        }
        true
    }
}

/// A running recording. Dropping it stops capture and the encoder.
pub struct Recorder {
    capture: Capture<RecordSink>,
    shared: Arc<Shared>,
    ring: Arc<Mutex<HotRing>>,
}

impl Recorder {
    /// Starts recording `target`, stamping frames with `clock` and reporting stored units and
    /// capture events to `timeline`.
    pub fn start(
        target: CaptureTarget,
        options: RecordOptions,
        clock: RecordingClock,
        timeline: Arc<Timeline>,
    ) -> Result<Self, RecordError> {
        let shared = Arc::new(Shared {
            clock: clock.clone(),
            timeline,
            ring: OnceLock::new(),
            status: OnceLock::new(),
            counters: OnceLock::new(),
            latencies_us: Mutex::new(VecDeque::new()),
            ring_refusals: AtomicU64::new(0),
            has_ended: AtomicBool::new(false),
        });
        let capture = Capture::start(target, options.capture.clone(), clock, {
            let shared = Arc::clone(&shared);
            move |gpu: &Gpu, info: &CaptureInfo| make_sink(gpu, info, options, shared)
        })?;
        let ring = shared
            .ring
            .get()
            .cloned()
            .ok_or(RecordError::Capture(CaptureError::ThreadLost))?;
        Ok(Self {
            capture,
            shared,
            ring,
        })
    }

    /// What capture opened.
    pub fn capture_info(&self) -> &CaptureInfo {
        self.capture.info()
    }

    /// Capture's counts so far.
    pub fn capture_counters(&self) -> &CaptureCounters {
        self.capture.counters()
    }

    /// The hot tier the recording fills.
    pub fn ring(&self) -> &Arc<Mutex<HotRing>> {
        &self.ring
    }

    /// The encoder in use. It changes to software when the hardware encoder returns frames out
    /// of capture order.
    pub fn encoder_status(&self) -> Option<EncoderStatus> {
        let status = self.shared.status.get()?;
        Some(
            status
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .clone(),
        )
    }

    /// The encoder's counts so far.
    pub fn encoder_counters(&self) -> Option<&EncoderCounters> {
        self.shared.counters.get().map(Arc::as_ref)
    }

    /// The capture events so far, as the timeline keeps them.
    pub fn events(&self) -> Vec<CaptureEvent> {
        self.shared
            .timeline
            .lock()
            .capture_events()
            .copied()
            .collect()
    }

    /// The time from capture taking each of the newest frames to its access unit entering the
    /// hot tier, in microseconds.
    pub fn latencies_us(&self) -> Vec<u32> {
        self.shared
            .latencies_us
            .lock()
            .map(|latencies| latencies.iter().copied().collect())
            .unwrap_or_default()
    }

    /// Access units the hot tier refused.
    pub fn ring_refusals(&self) -> u64 {
        self.shared.ring_refusals.load(Ordering::Relaxed)
    }

    /// Whether the recording has ended by itself.
    pub fn is_finished(&self) -> bool {
        self.capture.is_finished()
    }

    /// Asks capture to stop taking pictures, without waiting for it.
    pub fn signal_stop(&self) {
        self.capture.signal_stop();
    }

    /// Stops capture, then the encoder once it has returned the frames it holds.
    pub fn stop(self) -> Result<(), RecordError> {
        self.stop_capture()?.finish();
        Ok(())
    }

    /// Stops capture and returns the encoder, which still holds frames to encode.
    pub fn stop_capture(self) -> Result<Draining, RecordError> {
        let sink = self.capture.stop()?;
        Ok(Draining(sink.encoder))
    }
}

/// The encoder of a recording whose capture has stopped.
pub struct Draining(Encoder);

impl Draining {
    /// Stops the encoder once it has returned the frames it holds.
    pub fn finish(self) {
        self.0.stop();
    }
}

fn make_sink(
    gpu: &Gpu,
    info: &CaptureInfo,
    options: RecordOptions,
    shared: Arc<Shared>,
) -> Result<RecordSink, CaptureError> {
    let size = info.read_size;
    let budget = ring_budget(
        bitrate(size.width, size.height, info.fps),
        options.hot_seconds,
    );
    let ring = Arc::new(Mutex::new(HotRing::new(budget)));
    let _ = shared.ring.set(Arc::clone(&ring));
    let output = {
        let shared = Arc::clone(&shared);
        Box::new(move |unit: EncodedUnit| shared.keep(&ring, unit))
    };
    let encoder = Encoder::start(gpu, size, info.fps, options.encode, output)
        .map_err(|error| CaptureError::Sink(error.to_string()))?;
    let _ = shared.status.set(encoder.status_handle());
    let _ = shared.counters.set(encoder.counters_handle());
    Ok(RecordSink { encoder, shared })
}
