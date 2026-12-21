//! The mono mix of a recording's audio sources at 16 kHz, and the onsets found in it as the
//! rings fill.

use std::sync::Mutex;

use super::onset::OnsetDetector;
use super::{AudioEvent, AudioEventKind, MIX_RATE, RING_RATE, ring_frame_at, ring_us_at};
use crate::hot::PcmRing;

/// Ring frames per sample of the mix.
const FRAMES_PER_MIX_SAMPLE: u64 = (RING_RATE / MIX_RATE) as u64;
/// Most ring frames mixed in one step: 1 s.
const MIX_CHUNK_FRAMES: u64 = RING_RATE as u64;

/// Folds summed stereo frames at 48 kHz into mono samples at 16 kHz: each output sample is the
/// mean of the six samples of three frames, which also filters out most of what lies above the
/// new rate's limit. Trailing frames short of three are left out.
pub fn mono_16k(stereo_48k: &[i32], out: &mut Vec<i16>) {
    let group = FRAMES_PER_MIX_SAMPLE as usize * 2;
    out.extend(stereo_48k.chunks_exact(group).map(|samples| {
        let total: i64 = samples.iter().copied().map(i64::from).sum();
        (total as f64 / group as f64)
            .round()
            .clamp(f64::from(i16::MIN), f64::from(i16::MAX)) as i16
    }));
}

/// Mixes the rings from a start time onwards and finds the onsets in the mix, a step at a time,
/// up to where every live source has audio.
#[derive(Debug)]
pub struct OnsetMix {
    /// Ring frame of the mix's first sample.
    start_frame: u64,
    /// Ring frame of the next sample to mix.
    next_frame: u64,
    detector: OnsetDetector,
    sum: Vec<i32>,
    mono: Vec<i16>,
    onsets: Vec<u64>,
}

impl OnsetMix {
    /// A mix that starts at `start_us`.
    pub fn new(start_us: u64) -> Self {
        let start_frame = ring_frame_at(start_us);
        Self {
            start_frame,
            next_frame: start_frame,
            detector: OnsetDetector::new(MIX_RATE),
            sum: Vec::new(),
            mono: Vec::new(),
            onsets: Vec::new(),
        }
    }

    /// Mixes what every live ring holds past the last step and appends an `audio_onset` event
    /// for each onset found. `rings` gives each source's ring and whether the source is live; a
    /// source that ended adds what it holds and does not hold the mix back.
    pub fn run(&mut self, rings: &[(&Mutex<PcmRing>, bool)], events: &mut Vec<AudioEvent>) {
        let mut ready_frame: Option<u64> = None;
        let mut oldest_frame: Option<u64> = None;
        for &(ring, is_live) in rings {
            let Some((start_us, end_us)) = ring.lock().ok().and_then(|ring| ring.span()) else {
                if is_live {
                    return;
                }
                continue;
            };
            if is_live {
                let end_frame = ring_frame_at(end_us);
                ready_frame = Some(ready_frame.map_or(end_frame, |ready| ready.min(end_frame)));
            }
            let start_frame = ring_frame_at(start_us);
            oldest_frame = Some(oldest_frame.map_or(start_frame, |oldest| oldest.min(start_frame)));
        }
        let (Some(ready_frame), Some(oldest_frame)) = (ready_frame, oldest_frame) else {
            return;
        };
        if self.next_frame < oldest_frame {
            // The rings no longer hold the audio after the last step, as after sleep: the mix
            // starts again where they do.
            *self = Self::new(ring_us_at(oldest_frame));
        }
        while self.next_frame + FRAMES_PER_MIX_SAMPLE <= ready_frame {
            let available = (ready_frame - self.next_frame).min(MIX_CHUNK_FRAMES);
            let count = available - available % FRAMES_PER_MIX_SAMPLE;
            self.step(rings, count, events);
        }
    }

    /// Mixes `count` frames from `next_frame` and finds their onsets.
    fn step(
        &mut self,
        rings: &[(&Mutex<PcmRing>, bool)],
        count: u64,
        events: &mut Vec<AudioEvent>,
    ) {
        let from_frame = self.next_frame;
        let to_frame = from_frame + count;
        self.sum.clear();
        self.sum.resize(count as usize * 2, 0);
        for &(ring, _) in rings {
            let Ok(ring) = ring.lock() else {
                continue;
            };
            let Some((start_us, end_us)) = ring.span() else {
                continue;
            };
            let low = from_frame.max(ring_frame_at(start_us));
            let high = to_frame.min(ring_frame_at(end_us));
            if low >= high {
                continue;
            }
            let samples = ring.slice(ring_us_at(low), ring_us_at(high));
            let offset = (low - from_frame) as usize * 2;
            for (total, &sample) in self.sum[offset..].iter_mut().zip(&samples) {
                *total += i32::from(sample);
            }
        }
        self.mono.clear();
        mono_16k(&self.sum, &mut self.mono);
        self.onsets.clear();
        self.detector.push(&self.mono, &mut self.onsets);
        let frames_per_window = self.detector.window() as u64 * FRAMES_PER_MIX_SAMPLE;
        for &index in &self.onsets {
            events.push(AudioEvent {
                t_us: ring_us_at(self.start_frame + index * frames_per_window),
                kind: AudioEventKind::Onset,
            });
        }
        self.next_frame = to_frame;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::RING_CHANNELS;

    fn ring_with(start_us: u64, frames: &[i16]) -> Mutex<PcmRing> {
        let mut ring = PcmRing::new(10, RING_RATE, RING_CHANNELS).unwrap();
        let samples: Vec<i16> = frames.iter().flat_map(|&value| [value, value]).collect();
        ring.push(start_us, &samples).unwrap();
        Mutex::new(ring)
    }

    #[test]
    fn mono_16k_averages_three_stereo_frames() {
        let mut out = Vec::new();
        mono_16k(&[3, 3, 6, 6, 9, 9, 100, 100], &mut out);
        assert_eq!(out, [6]);
        out.clear();
        mono_16k(&[40_000; 6], &mut out);
        assert_eq!(out, [i16::MAX]);
    }

    #[test]
    fn an_onset_in_one_source_is_found_at_its_ring_time() {
        // 1 s of silence, then a 1 kHz tone, in one source; silence in another.
        let mut frames = vec![0i16; 48_000];
        frames.extend((0..9_600).map(|index| {
            let phase = 2.0 * std::f64::consts::PI * 1_000.0 * index as f64 / 48_000.0;
            (8_000.0 * phase.sin()) as i16
        }));
        let start_us = 2_000_000;
        let tone = ring_with(start_us, &frames);
        let quiet = ring_with(start_us, &vec![0; frames.len()]);
        let mut mix = OnsetMix::new(start_us);
        let mut events = Vec::new();
        mix.run(&[(&tone, true), (&quiet, true)], &mut events);
        assert_eq!(events.len(), 1, "{events:?}");
        assert_eq!(events[0].kind, AudioEventKind::Onset);
        assert!(events[0].t_us.abs_diff(start_us + 1_000_000) <= 10_000);
    }

    #[test]
    fn the_mix_waits_for_the_live_source_that_lags() {
        let ahead = ring_with(0, &vec![0; 48_000]);
        let behind = ring_with(0, &vec![0; 4_800]);
        let mut mix = OnsetMix::new(0);
        mix.run(&[(&ahead, true), (&behind, true)], &mut Vec::new());
        assert_eq!(mix.next_frame, 4_800);
        mix.run(&[(&ahead, true), (&behind, false)], &mut Vec::new());
        assert_eq!(mix.next_frame, 48_000);
        assert_eq!(ring_us_at(mix.next_frame), 1_000_000);
    }
}
