//! Tests of the hot tier: frame picking, eviction by bytes and the audio ring.

use freerund::hot::{
    AccessUnit, HotError, HotRing, PcmError, PcmRing, PushOutcome, STEP_TOLERANCE_US, SkippedSpan,
};

/// 30 fps in whole microseconds.
const FRAME_US: u64 = 33_333;
/// A keyframe every 0.5 s at 30 fps.
const KEYFRAME_EVERY: u64 = 15;
const KEYFRAME_BYTES: usize = 1_000;
const DELTA_BYTES: usize = 100;

fn unit(index: u64, change_score: f32) -> AccessUnit {
    let is_keyframe = index.is_multiple_of(KEYFRAME_EVERY);
    AccessUnit {
        t_us: index * FRAME_US,
        is_keyframe,
        change_score,
        data: vec![
            0;
            if is_keyframe {
                KEYFRAME_BYTES
            } else {
                DELTA_BYTES
            }
        ],
    }
}

/// A ring with no byte limit holding `count` units at 30 fps, all scored `change_score`.
fn filled_ring(count: u64, change_score: f32) -> HotRing {
    let mut ring = HotRing::new(usize::MAX);
    for index in 0..count {
        assert_eq!(
            ring.push(unit(index, change_score)),
            Ok(PushOutcome::Stored)
        );
    }
    ring
}

/// Every unit the ring holds, through a select at a rate above the capture rate.
fn every_unit(ring: &HotRing) -> freerund::hot::Selection {
    let (first_us, last_us) = ring.span().unwrap_or_default();
    ring.select(first_us, last_us + STEP_TOLERANCE_US + 1, 1_000.0, false)
        .unwrap()
}

#[test]
fn two_fps_over_ten_seconds_picks_the_first_unit_of_each_step() {
    let ring = filled_ring(20 * 30, 0.5);
    let selection = ring.select(0, 10_000_000, 2.0, false).unwrap();
    assert_eq!(selection.plans.len(), 20);
    for (step, plan) in selection.plans.iter().enumerate() {
        let target_us = step as u64 * 500_000;
        assert_eq!(plan.target_us, target_us);
        let first = (target_us.saturating_sub(STEP_TOLERANCE_US)).div_ceil(FRAME_US);
        assert_eq!(plan.seq, first);
        assert_eq!(plan.t_us, first * FRAME_US);
    }
    assert!(selection.skipped.is_empty());
}

#[test]
fn a_unit_just_before_a_step_counts_in_it_and_an_empty_step_gives_no_pick() {
    let mut ring = HotRing::new(usize::MAX);
    // Keyframes at 0 and 0.999 s, then nothing until 2.5 s.
    for t_us in [0, 400_000, 999_200, 1_100_000, 2_500_000] {
        let unit = AccessUnit {
            t_us,
            is_keyframe: t_us != 400_000 && t_us != 1_100_000,
            change_score: 0.5,
            data: vec![0; 10],
        };
        assert_eq!(ring.push(unit), Ok(PushOutcome::Stored));
    }
    let picked: Vec<u64> = ring
        .select(0, 3_000_000, 1.0, false)
        .unwrap()
        .plans
        .iter()
        .map(|plan| plan.t_us)
        .collect();
    assert_eq!(picked, [0, 999_200, 2_500_000]);
}

#[test]
fn a_pick_carries_the_change_since_the_previous_pick() {
    let ring = filled_ring(60, 0.01);
    let selection = ring.select(0, 2_000_000, 2.0, false).unwrap();
    let scores: Vec<f64> = selection
        .plans
        .iter()
        .map(|plan| plan.change_score)
        .collect();
    assert_eq!(scores.len(), 4);
    assert!((scores[0] - 0.01).abs() < 1e-9, "{scores:?}");
    for score in &scores[1..] {
        assert!((score - 0.15).abs() < 1e-6, "{scores:?}");
    }
}

#[test]
fn a_pick_on_a_keyframe_needs_no_other_unit() {
    let ring = filled_ring(60, 0.5);
    let selection = ring.select(0, 2_000_000, 2.0, false).unwrap();
    assert!(!selection.plans.is_empty());
    for plan in &selection.plans {
        assert_eq!(plan.seq, plan.keyframe_seq);
        assert_eq!(plan.units.len(), 1);
        assert_eq!(plan.units[0].len(), KEYFRAME_BYTES);
    }
}

#[test]
fn a_pick_between_keyframes_lists_the_keyframe_and_the_units_after_it() {
    let ring = filled_ring(60, 0.5);
    let selection = ring
        .select(20 * FRAME_US, 21 * FRAME_US, 30.0, false)
        .unwrap();
    assert_eq!(selection.plans.len(), 1);
    let plan = &selection.plans[0];
    assert_eq!((plan.keyframe_seq, plan.seq), (15, 20));
    let sizes: Vec<usize> = plan.units.iter().map(|bytes| bytes.len()).collect();
    assert_eq!(sizes, [KEYFRAME_BYTES, 100, 100, 100, 100, 100]);
}

#[test]
fn plans_in_one_gop_share_their_keyframe_and_extend_each_other() {
    let ring = filled_ring(30, 0.5);
    let selection = ring.select(0, 15 * FRAME_US, 6.0, false).unwrap();
    let plans = &selection.plans;
    assert!(plans.len() > 1);
    for pair in plans.windows(2) {
        assert_eq!(pair[0].keyframe_seq, pair[1].keyframe_seq);
        assert!(pair[1].units.len() > pair[0].units.len());
        for (earlier, later) in pair[0].units.iter().zip(&pair[1].units) {
            assert!(std::sync::Arc::ptr_eq(earlier, later));
        }
    }
}

#[test]
fn picks_are_never_repeated_when_fps_exceeds_the_capture_rate() {
    let ring = filled_ring(90, 0.5);
    let selection = ring.select(0, 3_000_000, 120.0, false).unwrap();
    let seqs: Vec<u64> = selection.plans.iter().map(|plan| plan.seq).collect();
    assert_eq!(seqs, (0..90).collect::<Vec<u64>>());
}

#[test]
fn skip_unchanged_drops_low_score_picks_and_reports_the_span() {
    let mut ring = HotRing::new(usize::MAX);
    // Still for the first 2 s, then every unit changes.
    for index in 0..120 {
        let change_score = if index < 60 { 0.0 } else { 0.5 };
        assert_eq!(
            ring.push(unit(index, change_score)),
            Ok(PushOutcome::Stored)
        );
    }
    let selection = ring.select(0, 4_000_000, 2.0, true).unwrap();
    let kept: Vec<u64> = selection.plans.iter().map(|plan| plan.seq).collect();
    assert_eq!(kept, [0, 60, 75, 90, 105]);
    assert_eq!(
        selection.skipped,
        [SkippedSpan {
            start_us: 15 * FRAME_US,
            end_us: 45 * FRAME_US,
            picks: 3,
        }]
    );
}

#[test]
fn skip_unchanged_keeps_a_pick_once_small_changes_add_up() {
    // 0.00001 per unit: 0.00015 between picks 0.5 s apart, 0.0003 across two.
    let ring = filled_ring(61, 0.000_01);
    let end_us = 60 * FRAME_US + STEP_TOLERANCE_US + 1;
    let selection = ring.select(0, end_us, 2.0, true).unwrap();
    let kept: Vec<u64> = selection.plans.iter().map(|plan| plan.seq).collect();
    assert_eq!(kept, [0, 30, 60]);
    assert_eq!(selection.skipped.len(), 2);
    assert!(selection.skipped.iter().all(|span| span.picks == 1));
}

#[test]
fn skip_unchanged_reports_dropped_picks_at_the_end_of_the_range() {
    let ring = filled_ring(60, 0.0);
    let selection = ring.select(0, 2_000_000, 2.0, true).unwrap();
    assert_eq!(selection.plans.len(), 1);
    assert_eq!(
        selection.skipped,
        [SkippedSpan {
            start_us: 15 * FRAME_US,
            end_us: 45 * FRAME_US,
            picks: 3,
        }]
    );
}

#[test]
fn eviction_keeps_the_budget_with_reads_in_flight_and_every_unit_keeps_its_keyframe() {
    let gop_bytes = KEYFRAME_BYTES + (KEYFRAME_EVERY as usize - 1) * DELTA_BYTES;
    let budget = 4 * gop_bytes + 300;
    let mut ring = HotRing::new(budget);
    let mut held = Vec::new();
    for index in 0..600 {
        assert_eq!(ring.push(unit(index, 0.5)), Ok(PushOutcome::Stored));
        assert!(ring.ring_bytes() + ring.in_flight_bytes() <= budget);
        let selection = every_unit(&ring);
        let oldest = &selection.plans[0];
        assert_eq!(oldest.seq, oldest.keyframe_seq);
        for plan in &selection.plans {
            assert_eq!(plan.units.len() as u64, plan.seq - plan.keyframe_seq + 1);
        }
        // A read holds the ring's oldest GOP for a while, as a decode in progress does.
        if index % 100 == 50 {
            let (first_us, _) = ring.span().unwrap();
            held.push(
                ring.select(first_us, first_us + FRAME_US, 30.0, false)
                    .unwrap(),
            );
        }
        if index % 100 == 99 {
            held.clear();
            assert_eq!(ring.in_flight_bytes(), 0);
        }
    }
}

#[test]
fn bytes_a_read_holds_count_once_evicted_and_are_released_when_dropped() {
    let gop_bytes = KEYFRAME_BYTES + (KEYFRAME_EVERY as usize - 1) * DELTA_BYTES;
    let mut ring = HotRing::new(3 * gop_bytes);
    for index in 0..45 {
        assert_eq!(ring.push(unit(index, 0.5)), Ok(PushOutcome::Stored));
    }
    let read = ring.select(0, FRAME_US, 30.0, false).unwrap();
    assert_eq!(ring.in_flight_bytes(), 0);
    assert_eq!(ring.push(unit(45, 0.5)), Ok(PushOutcome::Stored));
    assert_eq!(ring.in_flight_bytes(), KEYFRAME_BYTES);
    assert_eq!(
        ring.span().map(|(first_us, _)| first_us),
        Some(15 * FRAME_US)
    );
    drop(read);
    assert_eq!(ring.in_flight_bytes(), 0);
}

#[test]
fn a_unit_larger_than_the_budget_is_dropped_and_the_next_delta_waits_for_a_keyframe() {
    let mut ring = HotRing::new(KEYFRAME_BYTES - 1);
    assert_eq!(ring.push(unit(0, 0.5)), Ok(PushOutcome::DroppedOverBudget));
    assert_eq!(
        ring.push(unit(1, 0.5)),
        Ok(PushOutcome::DroppedWithoutKeyframe)
    );
    assert_eq!(ring.span(), None);
}

#[test]
fn units_before_the_first_keyframe_are_dropped() {
    let mut ring = HotRing::new(usize::MAX);
    assert_eq!(
        ring.push(unit(1, 0.5)),
        Ok(PushOutcome::DroppedWithoutKeyframe)
    );
    assert_eq!(ring.push(unit(15, 0.5)), Ok(PushOutcome::Stored));
    assert_eq!(ring.push(unit(16, 0.5)), Ok(PushOutcome::Stored));
    assert_eq!(ring.span(), Some((15 * FRAME_US, 16 * FRAME_US)));
}

#[test]
fn an_out_of_order_unit_is_refused_and_changes_nothing() {
    let mut ring = filled_ring(3, 0.5);
    let late = AccessUnit {
        t_us: FRAME_US,
        ..unit(3, 0.5)
    };
    assert_eq!(
        ring.push(late),
        Err(HotError::OutOfOrder {
            t_us: FRAME_US,
            last_t_us: 2 * FRAME_US,
        })
    );
    assert_eq!(ring.span(), Some((0, 2 * FRAME_US)));
    assert_eq!(ring.push(unit(3, 0.5)), Ok(PushOutcome::Stored));
}

#[test]
fn an_empty_ring_and_ranges_outside_it_give_empty_selections() {
    let empty = HotRing::new(usize::MAX);
    assert_eq!(empty.span(), None);
    assert!(
        empty
            .select(0, 10_000_000, 2.0, true)
            .unwrap()
            .plans
            .is_empty()
    );
    let ring = filled_ring(30, 0.5);
    for (start_us, end_us) in [
        (2_000_000, 3_000_000),
        (500_000, 500_000),
        (600_000, 100_000),
    ] {
        let selection = ring.select(start_us, end_us, 2.0, true).unwrap();
        assert!(selection.plans.is_empty());
        assert!(selection.skipped.is_empty());
    }
    let between_units = ring
        .select(FRAME_US + STEP_TOLERANCE_US + 1, 2 * FRAME_US, 30.0, false)
        .unwrap();
    assert!(between_units.plans.is_empty());
}

#[test]
fn a_range_reaching_before_the_ring_starts_from_its_first_unit() {
    let mut ring = HotRing::new(usize::MAX);
    for index in 30..60 {
        assert_eq!(ring.push(unit(index, 0.5)), Ok(PushOutcome::Stored));
    }
    let selection = ring.select(0, 2_000_000, 2.0, false).unwrap();
    let seqs: Vec<u64> = selection
        .plans
        .iter()
        .map(|plan| plan.t_us / FRAME_US)
        .collect();
    assert_eq!(seqs, [30, 45]);
}

#[test]
fn select_refuses_a_rate_that_is_not_positive() {
    let ring = filled_ring(30, 0.5);
    for fps in [0.0, -2.0, f64::NAN, f64::INFINITY] {
        assert!(matches!(
            ring.select(0, 1_000_000, fps, false),
            Err(HotError::InvalidFps(_))
        ));
    }
}

/// A ring of 1 s at 1 kHz, one channel, so one frame is 1 ms.
fn small_pcm_ring() -> PcmRing {
    PcmRing::new(1, 1_000, 1).unwrap()
}

#[test]
fn a_gap_before_a_packet_is_filled_with_silence() {
    let mut ring = small_pcm_ring();
    ring.push(0, &[1, 2, 3]).unwrap();
    ring.push(10_000, &[4, 5]).unwrap();
    assert_eq!(ring.span(), Some((0, 12_000)));
    assert_eq!(ring.slice(0, 12_000), [1, 2, 3, 0, 0, 0, 0, 0, 0, 0, 4, 5]);
}

#[test]
fn an_empty_push_advances_the_end_with_silence() {
    let mut ring = small_pcm_ring();
    ring.push(0, &[7]).unwrap();
    ring.push(5_000, &[]).unwrap();
    assert_eq!(ring.slice(0, 5_000), [7, 0, 0, 0, 0]);
}

#[test]
fn a_slice_across_the_wrap_is_continuous() {
    let mut ring = small_pcm_ring();
    let samples: Vec<i16> = (0..1_500).map(|value| value as i16).collect();
    for (packet, chunk) in samples.chunks(100).enumerate() {
        ring.push(packet as u64 * 100_000, chunk).unwrap();
    }
    assert_eq!(ring.span(), Some((500_000, 1_500_000)));
    let expected: Vec<i16> = (900..1_200).map(|value| value as i16).collect();
    assert_eq!(ring.slice(900_000, 1_200_000), expected);
    assert_eq!(ring.slice(0, 2_000_000), samples[500..]);
}

#[test]
fn overlapping_samples_keep_the_audio_held_and_late_packets_are_dropped() {
    let mut ring = small_pcm_ring();
    ring.push(0, &[1; 10]).unwrap();
    // Starts 5 ms before the end: the first 5 samples overlap and are dropped.
    ring.push(5_000, &[2, 2, 2, 2, 2, 3, 3]).unwrap();
    assert_eq!(ring.slice(8_000, 12_000), [1, 1, 3, 3]);
    ring.push(0, &[9; 4]).unwrap();
    assert_eq!(ring.span(), Some((0, 12_000)));
    assert_eq!(ring.slice(0, 2_000), [1, 1]);
}

#[test]
fn a_packet_within_the_jitter_continues_the_audio_held() {
    let mut ring = PcmRing::new(1, 48_000, 2).unwrap();
    ring.push(0, &[1; 96]).unwrap();
    // 48 frames end at 1000 us; this packet is stamped one frame late.
    ring.push(1_021, &[2; 4]).unwrap();
    assert_eq!(ring.slice(0, 2_000).len(), 100);
}

#[test]
fn a_ring_longer_than_its_capacity_keeps_the_newest_audio() {
    let mut ring = small_pcm_ring();
    let samples: Vec<i16> = (0..2_500).map(|value| value as i16).collect();
    ring.push(0, &samples).unwrap();
    assert_eq!(ring.span(), Some((1_500_000, 2_500_000)));
    assert_eq!(ring.slice(1_500_000, 1_503_000), [1_500, 1_501, 1_502]);
    ring.push(10_000_000, &[5]).unwrap();
    assert_eq!(ring.span(), Some((9_001_000, 10_001_000)));
    assert_eq!(ring.slice(9_998_000, 10_001_000), [0, 0, 5]);
}

#[test]
fn an_empty_pcm_ring_and_ranges_outside_it_give_no_samples() {
    let mut ring = small_pcm_ring();
    assert_eq!(ring.span(), None);
    assert!(ring.slice(0, 1_000_000).is_empty());
    ring.push(2_000_000, &[1, 2]).unwrap();
    assert!(ring.slice(0, 1_000_000).is_empty());
    assert!(ring.slice(5_000_000, 6_000_000).is_empty());
    assert!(ring.slice(2_001_000, 2_000_000).is_empty());
}

#[test]
fn pcm_ring_refuses_a_zero_shape_and_partial_frames() {
    assert!(matches!(
        PcmRing::new(0, 48_000, 2),
        Err(PcmError::InvalidShape { .. })
    ));
    assert!(matches!(
        PcmRing::new(60, 48_000, 0),
        Err(PcmError::InvalidShape { .. })
    ));
    let mut ring = PcmRing::new(1, 48_000, 2).unwrap();
    assert_eq!(
        ring.push(0, &[1, 2, 3]),
        Err(PcmError::PartialFrame {
            samples: 3,
            channels: 2,
        })
    );
}
