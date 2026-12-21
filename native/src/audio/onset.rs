//! Finds the times sounds begin in 16-bit mono PCM, fed in pieces as it is recorded.
//!
//! This is the detector of `plugin/onsets.py` and gives the same onsets for the same samples:
//! both read the fixture in `tests/fixtures/onsets/`.

use std::collections::VecDeque;

/// Length of the windows whose level is measured, in seconds.
const ONSET_WINDOW_S: f64 = 0.01;
/// Span of the earlier windows whose median level is the floor, in seconds.
const ONSET_FLOOR_SPAN_S: f64 = 0.5;
/// How far above the floor a window's level must be to start a sound.
const ONSET_FACTOR: f64 = 3.0;
/// Lowest root-mean-square level, in 16-bit sample units, that can start a sound.
const ONSET_MIN_LEVEL: f64 = 500.0;
/// Shortest time between two onsets, in seconds.
const ONSET_REFRACTORY_S: f64 = 0.1;

/// Finds onsets in a stream of samples, one window of 10 ms at a time.
///
/// A window is an onset when its root-mean-square level passes both `ONSET_MIN_LEVEL` and
/// three times the median level of the previous 500 ms, the window before was not already above
/// that bar, and 100 ms have passed since the last onset. A sound present from the stream's
/// first window is not an onset.
#[derive(Debug, Clone)]
pub struct OnsetDetector {
    window: usize,
    floor_windows: usize,
    refractory_windows: u64,
    /// Samples of the window being filled.
    pending: Vec<i16>,
    /// Levels of the newest windows, oldest first, at most `floor_windows`.
    recent: VecDeque<f64>,
    /// The same levels, ascending.
    ordered: Vec<f64>,
    is_loud: bool,
    /// Index of the next window.
    index: u64,
    /// Index of the last onset; `None` before the first.
    last_onset: Option<u64>,
}

impl OnsetDetector {
    /// A detector for audio at `rate` samples per second.
    pub fn new(rate: u32) -> Self {
        let window = ((f64::from(rate) * ONSET_WINDOW_S).round_ties_even() as usize).max(1);
        Self {
            window,
            floor_windows: (ONSET_FLOOR_SPAN_S / ONSET_WINDOW_S).round_ties_even() as usize,
            refractory_windows: (ONSET_REFRACTORY_S / ONSET_WINDOW_S).round_ties_even() as u64,
            pending: Vec::with_capacity(window),
            recent: VecDeque::new(),
            ordered: Vec::new(),
            is_loud: false,
            index: 0,
            last_onset: None,
        }
    }

    /// Samples per window.
    pub fn window(&self) -> usize {
        self.window
    }

    /// Takes the next `samples` and appends the index of each window that is an onset, counted
    /// from the stream's first window, to `onsets`.
    pub fn push(&mut self, samples: &[i16], onsets: &mut Vec<u64>) {
        let mut rest = samples;
        while !rest.is_empty() {
            let wanted = self.window - self.pending.len();
            let (taken, after) = rest.split_at(wanted.min(rest.len()));
            self.pending.extend_from_slice(taken);
            rest = after;
            if self.pending.len() == self.window {
                let level = rms(&self.pending);
                self.pending.clear();
                if self.measure(level) {
                    onsets.push(self.index);
                }
                self.index += 1;
            }
        }
    }

    /// Adds one window's level and says whether that window is an onset.
    fn measure(&mut self, level: f64) -> bool {
        let mut is_onset = false;
        let is_rising = if self.ordered.is_empty() {
            level > ONSET_MIN_LEVEL
        } else {
            let median = self.ordered[self.ordered.len() / 2];
            let bar = (median * ONSET_FACTOR).max(ONSET_MIN_LEVEL);
            let is_rising = level > bar;
            let is_clear = self
                .last_onset
                .is_none_or(|last| self.index - last >= self.refractory_windows);
            if is_rising && !self.is_loud && is_clear {
                is_onset = true;
                self.last_onset = Some(self.index);
            }
            is_rising
        };
        self.is_loud = is_rising;
        self.recent.push_back(level);
        let at = self.ordered.partition_point(|&held| held <= level);
        self.ordered.insert(at, level);
        if self.recent.len() > self.floor_windows
            && let Some(oldest) = self.recent.pop_front()
        {
            let at = self.ordered.partition_point(|&held| held < oldest);
            self.ordered.remove(at);
        }
        is_onset
    }
}

/// Root-mean-square level of `samples`, in sample units. The sum of squares is exact, as in
/// the Python detector, so both round the same way.
fn rms(samples: &[i16]) -> f64 {
    let sum: i64 = samples
        .iter()
        .map(|&sample| i64::from(sample) * i64::from(sample))
        .sum();
    (sum as f64 / samples.len() as f64).sqrt()
}

#[cfg(test)]
mod tests {
    use super::*;

    const RATE: u32 = 16_000;

    fn tone(seconds: f64, amplitude: f64) -> Vec<i16> {
        let count = (seconds * f64::from(RATE)).round() as usize;
        (0..count)
            .map(|index| {
                let phase = 2.0 * std::f64::consts::PI * 1_000.0 * index as f64 / f64::from(RATE);
                (amplitude * 32_767.0 * phase.sin()).round() as i16
            })
            .collect()
    }

    fn silence(seconds: f64) -> Vec<i16> {
        vec![0; (seconds * f64::from(RATE)).round() as usize]
    }

    fn onset_seconds(samples: &[i16], piece: usize) -> Vec<f64> {
        let mut detector = OnsetDetector::new(RATE);
        let mut onsets = Vec::new();
        for chunk in samples.chunks(piece) {
            detector.push(chunk, &mut onsets);
        }
        onsets
            .iter()
            .map(|&index| index as f64 * detector.window() as f64 / f64::from(RATE))
            .collect()
    }

    #[test]
    fn each_tone_burst_after_silence_is_an_onset() {
        let samples = [
            silence(1.0),
            tone(0.2, 0.5),
            silence(0.5),
            tone(0.2, 0.5),
            silence(0.5),
        ]
        .concat();
        let onsets = onset_seconds(&samples, 333);
        assert_eq!(onsets.len(), 2, "{onsets:?}");
        assert!((onsets[0] - 1.0).abs() < 0.01 && (onsets[1] - 1.7).abs() < 0.01);
    }

    #[test]
    fn pieces_of_any_size_give_the_same_onsets() {
        let samples = [silence(0.3), tone(0.1, 0.3), silence(0.4), tone(0.2, 0.6)].concat();
        let whole = onset_seconds(&samples, samples.len());
        assert_eq!(onset_seconds(&samples, 1), whole);
        assert_eq!(onset_seconds(&samples, 159), whole);
    }

    #[test]
    fn sound_present_from_the_start_is_not_an_onset() {
        let samples = [tone(2.0, 0.5), silence(1.0)].concat();
        assert!(onset_seconds(&samples, 160).is_empty());
    }

    #[test]
    fn the_onsets_planted_in_the_shared_fixture_are_found() {
        let folder = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("tests")
            .join("fixtures")
            .join("onsets");
        let planted: serde_json::Value =
            serde_json::from_slice(&std::fs::read(folder.join("planted.json")).unwrap()).unwrap();
        let rate = u32::try_from(planted["rate_hz"].as_u64().unwrap()).unwrap();
        assert_eq!(rate, RATE);
        let expected: Vec<f64> = planted["onsets_s"]
            .as_array()
            .unwrap()
            .iter()
            .map(|value| value.as_f64().unwrap())
            .collect();
        let tolerance_s = planted["tolerance_s"].as_f64().unwrap();
        let bytes = std::fs::read(folder.join("planted.pcm")).unwrap();
        let samples: Vec<i16> = bytes
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&pair| i16::from_le_bytes(pair))
            .collect();
        let found = onset_seconds(&samples, 1_024);
        assert_eq!(found.len(), expected.len(), "{found:?}");
        for (found_s, expected_s) in found.iter().zip(&expected) {
            assert!(
                (found_s - expected_s).abs() <= tolerance_s,
                "{found:?} against {expected:?}"
            );
        }
    }

    #[test]
    fn sound_below_the_minimum_level_is_not_an_onset() {
        let samples = [silence(0.5), tone(0.5, 0.005)].concat();
        assert!(onset_seconds(&samples, 160).is_empty());
    }
}
