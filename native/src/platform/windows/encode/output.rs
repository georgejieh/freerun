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

/// An encoded sample came back no later than the one before it: the encoder reorders frames.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct OutOfOrder;

pub(super) struct OutputStage {
    schedule: KeyframeSchedule,
    carry: ScoreCarry,
    sets: ParameterSets,
    in_flight: VecDeque<InFlight>,
    /// The capture time of the newest unit handed on.
    last_t_us: Option<u64>,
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
            last_t_us: None,
            output,
            counters,
        }
    }

    /// The output, for an encoder that takes over from this one.
    pub(super) fn into_output(self) -> UnitOutput {
        self.output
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

    /// Hands an encoded sample of capture time `t_us` on as an access unit. The hot tier needs
    /// units in capture order, so a sample no later than the last one handed on is refused: the
    /// encoder reorders frames. A frame before `t_us` that never came back adds its change
    /// score to this one.
    pub(super) fn emit(&mut self, t_us: u64, data: Vec<u8>) -> Result<(), OutOfOrder> {
        if self.last_t_us.is_some_and(|last| t_us <= last) {
            return Err(OutOfOrder);
        }
        self.last_t_us = Some(t_us);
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
        Ok(())
    }

    /// Frames the encoder has and has not returned.
    pub(super) fn in_flight(&self) -> usize {
        self.in_flight.len()
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Mutex;

    use super::*;

    /// Slices that use picture parameter set 0, after a four-byte start code.
    const IDR: [u8; 7] = [0, 0, 0, 1, 0x65, 0x88, 0x80];
    const P: [u8; 6] = [0, 0, 0, 1, 0x41, 0x9a];
    const B: [u8; 6] = [0, 0, 0, 1, 0x01, 0x9e];

    fn stage() -> (
        OutputStage,
        Arc<Mutex<Vec<EncodedUnit>>>,
        Arc<EncoderCounters>,
    ) {
        let units = Arc::new(Mutex::new(Vec::new()));
        let counters = Arc::new(EncoderCounters::default());
        let output: UnitOutput = Box::new({
            let units = Arc::clone(&units);
            move |unit| units.lock().expect("the units lock").push(unit)
        });
        (
            OutputStage::new(30, output, Arc::clone(&counters)),
            units,
            counters,
        )
    }

    fn accept(stage: &mut OutputStage, t_us: u64, change_score: f32) {
        let decision = Decision {
            force_keyframe: false,
            change_score,
        };
        stage.accepted(t_us, 0, decision, None);
    }

    fn times(units: &Mutex<Vec<EncodedUnit>>) -> Vec<u64> {
        let units = units.lock().expect("the units lock");
        units.iter().map(|unit| unit.t_us).collect()
    }

    #[test]
    fn units_in_capture_order_are_handed_on() {
        let (mut stage, units, counters) = stage();
        for t_us in [0, 33_333, 66_666] {
            accept(&mut stage, t_us, 0.25);
        }
        assert_eq!(stage.emit(0, IDR.to_vec()), Ok(()));
        // The frame at 33 333 us never came back, so its score rides on the next unit.
        assert_eq!(stage.emit(66_666, P.to_vec()), Ok(()));
        assert_eq!(times(&units), [0, 66_666]);
        let handed = units.lock().expect("the units lock");
        assert!(handed[0].is_keyframe && !handed[1].is_keyframe);
        assert!((handed[1].change_score - 0.5).abs() < 1e-6);
        assert_eq!(stage.in_flight(), 0);
        assert_eq!(counters.encoded.load(Ordering::Relaxed), 2);
        assert_eq!(counters.keyframes.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn a_unit_no_later_than_the_last_one_is_refused() {
        let (mut stage, units, counters) = stage();
        for t_us in [0, 33_333, 66_666, 100_000] {
            accept(&mut stage, t_us, 0.0);
        }
        assert_eq!(stage.emit(0, IDR.to_vec()), Ok(()));
        assert_eq!(stage.emit(100_000, P.to_vec()), Ok(()));
        assert_eq!(stage.emit(33_333, B.to_vec()), Err(OutOfOrder));
        assert_eq!(stage.emit(100_000, P.to_vec()), Err(OutOfOrder));
        assert_eq!(times(&units), [0, 100_000]);
        assert_eq!(counters.encoded.load(Ordering::Relaxed), 2);
        assert_eq!(counters.b_units.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn a_b_slice_in_capture_order_is_handed_on_and_counted() {
        let (mut stage, units, counters) = stage();
        for t_us in [0, 33_333] {
            accept(&mut stage, t_us, 0.0);
        }
        assert_eq!(stage.emit(0, IDR.to_vec()), Ok(()));
        assert_eq!(stage.emit(33_333, B.to_vec()), Ok(()));
        assert_eq!(times(&units), [0, 33_333]);
        assert_eq!(counters.b_units.load(Ordering::Relaxed), 1);
    }
}
