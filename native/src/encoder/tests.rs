//! Unit tests of the encoding policy.

use super::*;

const FRAME_US: u64 = 33_333;

#[test]
fn the_reference_size_gets_the_reference_bitrate() {
    assert_eq!(bitrate(768, 432, 30), REFERENCE_BITRATE);
    assert_eq!(bitrate(768, 432, 15), REFERENCE_BITRATE / 2);
    assert_eq!(bitrate(384, 216, 30), REFERENCE_BITRATE / 4);
}

#[test]
fn bitrates_stay_within_bounds() {
    assert_eq!(bitrate(64, 64, 1), MIN_BITRATE);
    assert_eq!(bitrate(7680, 4320, 240), MAX_BITRATE);
    assert_eq!(bitrate(0, 0, 0), MIN_BITRATE);
}

#[test]
fn the_backstop_is_two_seconds_of_frames() {
    assert_eq!(backstop_frames(30), 60);
    assert_eq!(backstop_frames(15), 30);
    assert_eq!(backstop_frames(0), 1);
}

#[test]
fn the_ring_budget_holds_the_bitrate_with_room() {
    // 2 Mbit/s for 60 s is 15 MB; the budget leaves half again for busy stretches.
    assert_eq!(ring_budget(REFERENCE_BITRATE, HOT_SECONDS), 22_500_000);
}

/// The times, in frames, at which a schedule forces keyframes over `frames` frames.
fn forced_frames(schedule: &mut KeyframeSchedule, frames: u64, frame_us: u64) -> Vec<u64> {
    (0..frames)
        .filter(|&index| schedule.is_due(index * frame_us, false))
        .collect()
}

#[test]
fn keyframes_are_forced_every_half_second_at_30_fps() {
    let mut schedule = KeyframeSchedule::for_fps(30);
    // 15 frames of 33,333 us fall 5 us short of 0.5 s; the half-frame slack takes them.
    assert_eq!(
        forced_frames(&mut schedule, 61, FRAME_US),
        [0, 15, 30, 45, 60]
    );
}

#[test]
fn keyframes_follow_time_not_frame_count() {
    let mut schedule = KeyframeSchedule::for_fps(30);
    // Frames 100 ms apart, as when the screen repeats slowly: every fifth frame is due.
    assert_eq!(forced_frames(&mut schedule, 11, 100_000), [0, 5, 10]);
    // An uneven gap: the first frame at or past the interval is the keyframe.
    let mut schedule = KeyframeSchedule::for_fps(30);
    let times = [0, 200_000, 450_000, 520_000, 700_000, 1_030_000];
    let forced: Vec<u64> = times
        .iter()
        .copied()
        .filter(|&t_us| schedule.is_due(t_us, false))
        .collect();
    assert_eq!(forced, [0, 520_000, 1_030_000]);
}

#[test]
fn a_restart_forces_a_keyframe_and_restarts_the_interval() {
    let mut schedule = KeyframeSchedule::for_fps(30);
    assert!(schedule.is_due(0, false));
    assert!(!schedule.is_due(100_000, false));
    assert!(schedule.is_due(200_000, true));
    assert!(!schedule.is_due(600_000, false));
    assert!(schedule.is_due(700_000, false));
}

#[test]
fn a_keyframe_the_encoder_made_restarts_the_interval() {
    let mut schedule = KeyframeSchedule::for_fps(30);
    assert!(schedule.is_due(0, false));
    schedule.note_keyframe(300_000);
    assert!(!schedule.is_due(600_000, false));
    assert!(schedule.is_due(800_000, false));
    // An older keyframe changes nothing.
    schedule.note_keyframe(100_000);
    assert!(!schedule.is_due(1_200_000, false));
}

#[test]
fn a_reset_makes_the_next_frame_due() {
    let mut schedule = KeyframeSchedule::for_fps(30);
    assert!(schedule.is_due(0, false));
    schedule.reset();
    assert!(schedule.is_due(FRAME_US, false));
    assert!(!schedule.is_due(2 * FRAME_US, false));
}

#[test]
fn the_pacer_takes_every_other_frame_for_half_the_rate() {
    let mut pacer = FramePacer::new(15, FRAME_US);
    let taken: Vec<u64> = (0..10)
        .filter(|&index| pacer.admit(index * FRAME_US, false))
        .collect();
    assert_eq!(taken, [0, 2, 4, 6, 8]);
}

#[test]
fn the_pacer_takes_a_restart_and_counts_from_it() {
    let mut pacer = FramePacer::new(15, FRAME_US);
    assert!(pacer.admit(0, false));
    assert!(!pacer.admit(FRAME_US, false));
    assert!(pacer.admit(FRAME_US + 1, true));
    assert!(!pacer.admit(2 * FRAME_US + 1, false));
    assert!(pacer.admit(3 * FRAME_US + 1, false));
}

#[test]
fn skipped_scores_ride_on_the_next_encoded_frame() {
    let mut carry = ScoreCarry::default();
    assert_eq!(carry.take(0.1), 0.1);
    carry.skip(0.2);
    carry.skip(0.3);
    assert!((carry.take(0.1) - 0.6).abs() < 1e-6);
    assert_eq!(carry.take(0.0), 0.0);
    carry.skip(0.9);
    assert_eq!(carry.take(0.5), 1.0);
    carry.skip(f32::NAN);
    assert_eq!(carry.take(0.0), 1.0);
}

#[test]
fn names_are_stable() {
    assert_eq!(EncoderKind::Hardware.as_str(), "hardware");
    assert_eq!(EncoderKind::Software.as_str(), "software");
    assert_eq!(
        FallbackReason::NoHardwareEncoder.as_str(),
        "no_hardware_encoder"
    );
    assert_eq!(FallbackReason::SessionLimit.as_str(), "session_limit");
    assert_eq!(
        FallbackReason::HardwareRefused(-1).as_str(),
        "hardware_refused"
    );
    assert_eq!(FallbackReason::NotD3d11Aware.as_str(), "not_d3d11_aware");
    assert_eq!(FallbackReason::ReorderedOutput.as_str(), "reordered_output");
    assert_eq!(FallbackReason::Forced.as_str(), "forced");
}
