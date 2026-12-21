//! What both encoders do around the encoder itself: decide at input which frames are forced
//! keyframes and what change score each carries, and turn encoded samples into access units.

use std::collections::VecDeque;
use std::sync::Arc;
use std::sync::atomic::Ordering;

use super::{EncodedUnit, EncoderCounters, FrameInput, UnitOutput};
use crate::encoder::{KeyframeSchedule, ScoreCarry};
use crate::h264::{ParameterSets, inspect};
use crate::platform::windows::capture::SlotLease;
use crate::platform::windows::timer::qpc_now_hns;

/// What was decided for one frame at input.
#[derive(Debug, Clone, Copy)]
pub(super) struct Decision {
    pub(super) force_keyframe: bool,
    pub(super) change_score: f32,
}

/// A frame the encoder took and has not yet returned.
struct InFlight {
    t_us: u64,
    taken_hns: i64,
    change_score: f32,
    /// Held while the encoder reads the frame's texture.
    _lease: Option<SlotLease>,
}

pub(super) struct OutputStage {
    schedule: KeyframeSchedule,
    carry: ScoreCarry,
    sets: ParameterSets,
    in_flight: VecDeque<InFlight>,
    output: UnitOutput,
    counters: Arc<EncoderCounters>,
}

impl OutputStage {
    pub(super) fn new(fps: u32, output: UnitOutput, counters: Arc<EncoderCounters>) -> Self {
        Self {
            schedule: KeyframeSchedule::for_fps(fps),
            carry: ScoreCarry::default(),
            sets: ParameterSets::new(),
            in_flight: VecDeque::new(),
            output,
            counters,
        }
    }

    /// Decides for a frame about to be given to the encoder.
    pub(super) fn decide(&mut self, frame: &FrameInput) -> Decision {
        Decision {
            force_keyframe: self.schedule.is_due(frame.t_us, frame.is_restart),
            change_score: self.carry.take(frame.change_score),
        }
    }

    /// Takes back a decision for a frame the encoder did not accept.
    pub(super) fn undo(&mut self, decision: Decision) {
        self.carry.skip(decision.change_score);
        if decision.force_keyframe {
            self.schedule.reset();
        }
    }

    /// Records a frame of capture time `t_us`, taken at `taken_hns`, that the encoder accepted.
    /// `lease` keeps its texture until the encoder returns it.
    pub(super) fn accepted(
        &mut self,
        t_us: u64,
        taken_hns: i64,
        decision: Decision,
        lease: Option<SlotLease>,
    ) {
        self.in_flight.push_back(InFlight {
            t_us,
            taken_hns,
            change_score: decision.change_score,
            _lease: lease,
        });
    }

    /// Drops a frame without encoding it; its change score rides on the next encoded frame.
    pub(super) fn skip(&mut self, frame: FrameInput) {
        self.carry.skip(frame.change_score);
        self.counters.skipped.fetch_add(1, Ordering::Relaxed);
    }

    /// Keeps the parameter sets the encoder reports apart from the stream.
    pub(super) fn remember_header(&mut self, header: &[u8]) {
        self.sets.remember_header(header);
    }

    /// Hands an encoded sample of capture time `t_us` on as an access unit. Frames come back in
    /// the order they went in, since no frame is reordered; a frame before `t_us` that never
    /// came back adds its change score to this one.
    pub(super) fn emit(&mut self, t_us: u64, data: Vec<u8>) {
        let mut change_score = 0.0;
        let mut taken_hns = None;
        while let Some(front) = self.in_flight.front() {
            if front.t_us > t_us {
                break;
            }
            if let Some(entry) = self.in_flight.pop_front() {
                change_score += entry.change_score;
                if entry.t_us == t_us {
                    taken_hns = Some(entry.taken_hns);
                }
            }
        }
        let data = self.sets.complete(data);
        let info = inspect(&data);
        if info.is_idr {
            self.schedule.note_keyframe(t_us);
            self.counters.keyframes.fetch_add(1, Ordering::Relaxed);
        }
        if info.has_b_slice() {
            self.counters.b_units.fetch_add(1, Ordering::Relaxed);
        }
        self.counters.encoded.fetch_add(1, Ordering::Relaxed);
        (self.output)(EncodedUnit {
            t_us,
            is_keyframe: info.is_idr,
            change_score: change_score.min(1.0),
            data,
            taken_hns: taken_hns.unwrap_or_else(qpc_now_hns),
        });
    }

    /// Frames the encoder has and has not returned.
    pub(super) fn in_flight(&self) -> usize {
        self.in_flight.len()
    }
}
