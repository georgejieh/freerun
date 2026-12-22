//! The hot tier: the newest encoded video and PCM audio of a recording, held in memory for reads.
//!
//! `HotRing` holds H.264 access units in capture order with an index of their keyframes. A read
//! asks it with `select` which units to decode, decodes outside any lock from the shared bytes
//! the returned plans hold, and drops the selection when it is done. `PcmRing` holds one audio
//! source's samples, placed by time.

use std::collections::VecDeque;
use std::ops::Deref;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use thiserror::Error;

mod pcm;

pub use pcm::{PCM_JITTER_US, PcmError, PcmRing};

/// Accumulated change score below which `select` with `skip_unchanged` drops a pick. It is the
/// sum of the change scores of the units after the previous kept pick, up to and including this
/// one, so slow change that adds up across a gap still keeps a frame.
///
/// On a 1080p screen a blinking caret scores up to about 0.00003 per blink, a typed word about
/// 0.0009 and a line of text about 0.006, so this keeps a typed word and skips a still screen
/// with a blinking caret for several seconds at a time. A still screen scores 0.
pub const UNCHANGED_SCORE: f64 = 0.0002;

/// How far before a step's start, in microseconds, a unit still counts as in that step. The
/// file reader uses the same 1 ms.
pub const STEP_TOLERANCE_US: u64 = 1_000;

/// Whether a selection of a range that ends at `end_us` can pick a unit stored at `unit_us`.
/// `HotRing::select` leaves out a unit within `STEP_TOLERANCE_US` of the end, since it counts
/// in the step that starts at the end, so whatever reports a readable range uses this test.
pub fn can_pick_before(unit_us: u64, end_us: u64) -> bool {
    unit_us.saturating_add(STEP_TOLERANCE_US) < end_us
}

const US_PER_SECOND: f64 = 1_000_000.0;

/// The `1 / fps` steps of a selection, counted from its start.
#[derive(Debug, Clone, Copy)]
struct Steps {
    start_us: u64,
    fps: f64,
}

impl Steps {
    /// The step that `t_us` falls in; a time before the first step counts as in it.
    fn of(self, t_us: u64) -> u64 {
        let offset_us = (t_us + STEP_TOLERANCE_US).saturating_sub(self.start_us);
        // A float-to-integer cast saturates, so a huge offset gives the last step.
        (offset_us as f64 * self.fps / US_PER_SECOND).floor() as u64
    }

    /// The start of `step`, rounded to a microsecond.
    fn start_of(self, step: u64) -> u64 {
        let offset_us = (step as f64 * US_PER_SECOND / self.fps).round() as u64;
        self.start_us.saturating_add(offset_us)
    }
}

/// A push or select the hot tier refuses.
#[derive(Debug, Clone, PartialEq, Error)]
pub enum HotError {
    /// A unit is older than the unit pushed before it.
    #[error("access unit at {t_us} us is older than the previous one at {last_t_us} us")]
    OutOfOrder {
        /// Time of the refused unit.
        t_us: u64,
        /// Time of the unit pushed before it.
        last_t_us: u64,
    },
    /// A frame rate that is not a positive finite number.
    #[error("frame rate {0} is not a positive number")]
    InvalidFps(f64),
}

/// One encoded H.264 access unit as the encoder hands it over.
#[derive(Debug, Clone)]
pub struct AccessUnit {
    /// Capture time on the recording clock.
    pub t_us: u64,
    /// Whether the unit decodes without any earlier unit (an IDR picture).
    pub is_keyframe: bool,
    /// How much the picture differs from the previous unit's, from 0.0 to 1.0. A value that is
    /// not a number counts as 1.0, so a bad score never hides a change.
    pub change_score: f32,
    /// The encoded bytes.
    pub data: Vec<u8>,
}

/// What `HotRing::push` did with a unit it accepted.
#[must_use]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PushOutcome {
    /// The unit is in the ring.
    Stored,
    /// The unit was dropped because the keyframe it depends on is not in the ring, as for the
    /// first units of a stream or after eviction emptied the ring.
    DroppedWithoutKeyframe,
    /// The unit was dropped because it does not fit the byte budget even in an empty ring.
    DroppedOverBudget,
}

/// The bytes of one stored access unit, shared by the ring and the reads that hold it. Once the
/// ring evicts it, its length counts as in-flight bytes until the last read drops it.
#[derive(Debug)]
pub struct UnitBytes {
    data: Vec<u8>,
    is_evicted: AtomicBool,
    in_flight_bytes: Arc<AtomicUsize>,
}

impl Deref for UnitBytes {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        &self.data
    }
}

impl Drop for UnitBytes {
    fn drop(&mut self) {
        if *self.is_evicted.get_mut() {
            self.in_flight_bytes
                .fetch_sub(self.data.len(), Ordering::AcqRel);
        }
    }
}

/// One picked frame and the units a decoder needs for it, in decode order: the keyframe at or
/// before the pick, the units between, and the picked unit last. A pick on a keyframe has only
/// that unit. Plans with the same `keyframe_seq` come one after another, and the units of each
/// extend those of the one before, so decoding the last plan of a group once yields every pick
/// of the group on the way.
#[derive(Debug, Clone)]
pub struct DecodePlan {
    /// The time the pick was made for, on the recording clock.
    pub target_us: u64,
    /// Capture time of the picked unit.
    pub t_us: u64,
    /// How much the picked unit differs from the previous kept pick: the sum of the change
    /// scores of the units after that pick up to and including this one, at most 1.0. The first
    /// pick of a selection carries its own unit's score.
    pub change_score: f64,
    /// Sequence number of the picked unit, counted from the first unit the ring stored.
    pub seq: u64,
    /// Sequence number of the keyframe the decode starts from.
    pub keyframe_seq: u64,
    /// The bytes of the units from `keyframe_seq` to `seq`, inclusive.
    pub units: Vec<Arc<UnitBytes>>,
}

/// Picks that `skip_unchanged` dropped one after another, by the capture times of the first and
/// last dropped unit, so a read can say the screen did not change between them.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SkippedSpan {
    /// Capture time of the first dropped pick.
    pub start_us: u64,
    /// Capture time of the last dropped pick.
    pub end_us: u64,
    /// Number of picks dropped.
    pub picks: usize,
}

/// The answer to `HotRing::select`: the plans to decode, in time order, and the spans of picks
/// dropped as unchanged. Holding it keeps the units' bytes alive.
#[derive(Debug, Clone, Default)]
pub struct Selection {
    /// One plan per kept pick.
    pub plans: Vec<DecodePlan>,
    /// The dropped picks, in time order.
    pub skipped: Vec<SkippedSpan>,
}

#[derive(Debug)]
struct Slot {
    t_us: u64,
    /// The unit's own change score, from 0.0 to 1.0.
    change_score: f64,
    /// Sum of the change scores of every unit stored up to and including this one.
    cumulative_score: f64,
    bytes: Arc<UnitBytes>,
}

/// Encoded video of the newest part of a recording, evicted by bytes a whole GOP at a time from
/// the front, so every unit it holds has its keyframe. The budget covers the units it holds and
/// the bytes of evicted units that reads still hold.
#[derive(Debug)]
pub struct HotRing {
    byte_budget: usize,
    slots: VecDeque<Slot>,
    /// Sequence number of `slots[0]`.
    first_seq: u64,
    /// Sequence numbers of the keyframes held, ascending; the first is `first_seq`.
    keyframe_seqs: VecDeque<u64>,
    ring_bytes: usize,
    in_flight_bytes: Arc<AtomicUsize>,
    last_t_us: Option<u64>,
}

impl HotRing {
    /// An empty ring that holds at most `byte_budget` bytes of encoded data.
    pub fn new(byte_budget: usize) -> Self {
        Self {
            byte_budget,
            slots: VecDeque::new(),
            first_seq: 0,
            keyframe_seqs: VecDeque::new(),
            ring_bytes: 0,
            in_flight_bytes: Arc::new(AtomicUsize::new(0)),
            last_t_us: None,
        }
    }

    /// Adds a unit at the end, evicting the oldest GOPs first while the unit would not fit.
    /// Units must arrive in nondecreasing `t_us`; an older one is refused and leaves the ring as
    /// it was.
    pub fn push(&mut self, unit: AccessUnit) -> Result<PushOutcome, HotError> {
        if let Some(last_t_us) = self.last_t_us
            && unit.t_us < last_t_us
        {
            return Err(HotError::OutOfOrder {
                t_us: unit.t_us,
                last_t_us,
            });
        }
        self.last_t_us = Some(unit.t_us);
        let unit_bytes = unit.data.len();
        while !self.slots.is_empty() && !self.fits(unit_bytes) {
            self.evict_front_gop();
        }
        if self.slots.is_empty() && !unit.is_keyframe {
            return Ok(PushOutcome::DroppedWithoutKeyframe);
        }
        if !self.fits(unit_bytes) {
            return Ok(PushOutcome::DroppedOverBudget);
        }
        let change_score = if unit.change_score.is_nan() {
            1.0
        } else {
            f64::from(unit.change_score.clamp(0.0, 1.0))
        };
        let cumulative_score =
            self.slots.back().map_or(0.0, |slot| slot.cumulative_score) + change_score;
        if unit.is_keyframe {
            self.keyframe_seqs.push_back(self.next_seq());
        }
        self.ring_bytes += unit_bytes;
        self.slots.push_back(Slot {
            t_us: unit.t_us,
            change_score,
            cumulative_score,
            bytes: Arc::new(UnitBytes {
                data: unit.data,
                is_evicted: AtomicBool::new(false),
                in_flight_bytes: Arc::clone(&self.in_flight_bytes),
            }),
        });
        Ok(PushOutcome::Stored)
    }

    /// Capture times of the oldest and newest unit held, or `None` when the ring is empty.
    pub fn span(&self) -> Option<(u64, u64)> {
        Some((self.slots.front()?.t_us, self.slots.back()?.t_us))
    }

    /// Bytes of encoded data the ring holds.
    pub fn ring_bytes(&self) -> usize {
        self.ring_bytes
    }

    /// Bytes of evicted units that reads still hold.
    pub fn in_flight_bytes(&self) -> usize {
        self.in_flight_bytes.load(Ordering::Acquire)
    }

    /// The byte budget the ring was made with.
    pub fn byte_budget(&self) -> usize {
        self.byte_budget
    }

    /// Picks frames at `fps` over `[start_us, end_us)` and returns what to decode for them.
    ///
    /// The range is cut into steps of `1 / fps` from `start_us`, and the first unit held in
    /// each step is picked; a step with no unit gives no pick. A unit up to
    /// `STEP_TOLERANCE_US` before a step's start counts as in that step, as in the file reader
    /// (`plugin/frames.py`), so capture jitter does not move a pick to the next unit. With
    /// `skip_unchanged`, a pick whose accumulated change score since the previous kept pick is
    /// below `UNCHANGED_SCORE` is dropped and recorded in a `SkippedSpan`; the first pick is
    /// always kept. A range with no unit gives an empty selection.
    pub fn select(
        &self,
        start_us: u64,
        end_us: u64,
        fps: f64,
        skip_unchanged: bool,
    ) -> Result<Selection, HotError> {
        if !(fps.is_finite() && fps > 0.0) {
            return Err(HotError::InvalidFps(fps));
        }
        let steps = Steps { start_us, fps };
        let mut selection = Selection::default();
        let lower_us = start_us.saturating_sub(STEP_TOLERANCE_US);
        let upper_us = end_us.saturating_sub(STEP_TOLERANCE_US);
        let mut index = self.slots.partition_point(|slot| slot.t_us < lower_us);
        let end_index = self.slots.partition_point(|slot| slot.t_us < upper_us);
        let mut skipped: Option<SkippedSpan> = None;
        let mut kept_index: Option<usize> = None;
        while index < end_index {
            let step = steps.of(self.slots[index].t_us);
            let carried = kept_index.map_or(self.slots[index].change_score, |kept| {
                self.slots[index].cumulative_score - self.slots[kept].cumulative_score
            });
            if skip_unchanged && kept_index.is_some() && carried < UNCHANGED_SCORE {
                let t_us = self.slots[index].t_us;
                let span = skipped.get_or_insert(SkippedSpan {
                    start_us: t_us,
                    end_us: t_us,
                    picks: 0,
                });
                span.end_us = t_us;
                span.picks += 1;
            } else {
                selection.skipped.extend(skipped.take());
                kept_index = Some(index);
                let target_us = steps.start_of(step);
                selection
                    .plans
                    .push(self.plan(index, target_us, carried.min(1.0)));
            }
            // On to the first unit of the next step.
            let next_index = self
                .slots
                .partition_point(|slot| steps.of(slot.t_us) <= step);
            index = next_index.max(index + 1);
        }
        selection.skipped.extend(skipped);
        Ok(selection)
    }

    fn fits(&self, unit_bytes: usize) -> bool {
        self.ring_bytes + self.in_flight_bytes() + unit_bytes <= self.byte_budget
    }

    fn next_seq(&self) -> u64 {
        self.first_seq + self.slots.len() as u64
    }

    /// Removes the oldest GOP. Bytes a read still holds move to the in-flight count.
    fn evict_front_gop(&mut self) {
        self.keyframe_seqs.pop_front();
        let end_seq = self
            .keyframe_seqs
            .front()
            .copied()
            .unwrap_or_else(|| self.next_seq());
        while self.first_seq < end_seq {
            let Some(slot) = self.slots.pop_front() else {
                break;
            };
            self.first_seq += 1;
            self.ring_bytes -= slot.bytes.len();
            self.in_flight_bytes
                .fetch_add(slot.bytes.len(), Ordering::AcqRel);
            slot.bytes.is_evicted.store(true, Ordering::Release);
        }
    }

    fn plan(&self, index: usize, target_us: u64, change_score: f64) -> DecodePlan {
        let seq = self.first_seq + index as u64;
        let keyframe_position = self
            .keyframe_seqs
            .partition_point(|&keyframe_seq| keyframe_seq <= seq);
        // The ring starts with a keyframe, so one always lies at or before `seq`.
        let keyframe_seq = keyframe_position
            .checked_sub(1)
            .and_then(|position| self.keyframe_seqs.get(position).copied())
            .unwrap_or(self.first_seq);
        let keyframe_index = (keyframe_seq - self.first_seq) as usize;
        DecodePlan {
            target_us,
            t_us: self.slots[index].t_us,
            change_score,
            seq,
            keyframe_seq,
            units: self
                .slots
                .range(keyframe_index..=index)
                .map(|slot| Arc::clone(&slot.bytes))
                .collect(),
        }
    }
}
