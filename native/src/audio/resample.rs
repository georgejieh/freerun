//! A streaming change of sample rate for stereo frames that keeps the audio's duration.

/// Converts stereo frames from one rate to another by linear interpolation, across any number
/// of pushes.
///
/// Output frame `n` lies at input position `n * in_rate / out_rate`, counted from the first
/// frame since the last reset, so after `count` input frames the output holds
/// `count * out_rate / in_rate` frames, less the few that lie after the newest input frame and
/// wait for the next one: the duration is kept, and nothing drifts over a long stream. Equal
/// rates pass frames through unchanged.
#[derive(Debug, Clone)]
pub struct Resampler {
    in_rate: u32,
    out_rate: u32,
    /// Input frames received since the last reset.
    consumed: u64,
    /// Output frames given since the last reset.
    produced: u64,
    /// The newest input frame of the push before, which the next output may lie after.
    last: [f32; 2],
}

impl Resampler {
    /// A resampler from `in_rate` to `out_rate` frames per second. Both are above zero.
    pub fn new(in_rate: u32, out_rate: u32) -> Self {
        Self {
            in_rate: in_rate.max(1),
            out_rate: out_rate.max(1),
            consumed: 0,
            produced: 0,
            last: [0.0; 2],
        }
    }

    /// Input frames per second.
    pub fn in_rate(&self) -> u32 {
        self.in_rate
    }

    /// Output frames given since the last reset.
    pub fn produced(&self) -> u64 {
        self.produced
    }

    /// Input frames received since the last reset.
    pub fn consumed(&self) -> u64 {
        self.consumed
    }

    /// Starts a new stream: the next input frame is position 0 again.
    pub fn reset(&mut self) {
        self.consumed = 0;
        self.produced = 0;
        self.last = [0.0; 2];
    }

    /// Takes `input` and appends every output frame it completes to `out`.
    pub fn push(&mut self, input: &[[f32; 2]], out: &mut Vec<[f32; 2]>) {
        if input.is_empty() {
            return;
        }
        let first = self.consumed;
        let end = first + input.len() as u64;
        if self.in_rate == self.out_rate {
            out.extend_from_slice(input);
            self.produced += input.len() as u64;
        } else {
            let in_rate = u128::from(self.in_rate);
            let out_rate = u128::from(self.out_rate);
            let last = self.last;
            // Frames before this push are never needed except the newest, since every output
            // made before it lay at or before that frame.
            let frame = |index: u64| -> [f32; 2] {
                index
                    .checked_sub(first)
                    .map_or(last, |offset| input[offset as usize])
            };
            loop {
                let position = u128::from(self.produced) * in_rate;
                let index = (position / out_rate) as u64;
                let remainder = (position % out_rate) as u64;
                // The frame after `index` is needed unless the output falls exactly on it.
                let needed = if remainder == 0 { index } else { index + 1 };
                if needed >= end {
                    break;
                }
                let before = frame(index);
                let value = if remainder == 0 {
                    before
                } else {
                    let after = frame(index + 1);
                    let fraction = remainder as f32 / self.out_rate as f32;
                    [
                        before[0] + (after[0] - before[0]) * fraction,
                        before[1] + (after[1] - before[1]) * fraction,
                    ]
                };
                out.push(value);
                self.produced += 1;
            }
        }
        self.consumed = end;
        self.last = input[input.len() - 1];
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Pushes `seconds` of a ramp at `in_rate` in packets of `packet` frames and returns the
    /// output.
    fn run(in_rate: u32, out_rate: u32, seconds: u32, packet: usize) -> Vec<[f32; 2]> {
        let total = (in_rate * seconds) as usize;
        let input: Vec<[f32; 2]> = (0..total)
            .map(|index| {
                let value = index as f32 / total as f32;
                [value, -value]
            })
            .collect();
        let mut resampler = Resampler::new(in_rate, out_rate);
        let mut out = Vec::new();
        for chunk in input.chunks(packet) {
            resampler.push(chunk, &mut out);
        }
        out
    }

    #[test]
    fn the_resampler_keeps_duration() {
        for (in_rate, out_rate) in [(44_100, 48_000), (96_000, 48_000), (16_000, 48_000)] {
            for packet in [1, 441, 480, 1_000] {
                let out = run(in_rate, out_rate, 10, packet);
                let expected = (out_rate * 10) as usize;
                // Outputs after the last input frame wait for the next one.
                let waiting = out_rate.div_ceil(in_rate) as usize;
                assert!(
                    out.len() <= expected && expected - out.len() <= waiting,
                    "{in_rate} to {out_rate} in packets of {packet}: {} frames",
                    out.len()
                );
            }
        }
    }

    #[test]
    fn the_output_does_not_depend_on_packet_sizes() {
        let whole = run(44_100, 48_000, 1, 44_100);
        let pieces = run(44_100, 48_000, 1, 7);
        assert_eq!(whole, pieces);
    }

    #[test]
    fn the_resampler_interpolates_between_frames() {
        let mut resampler = Resampler::new(1, 2);
        let mut out = Vec::new();
        resampler.push(&[[0.0, 0.0], [1.0, -1.0]], &mut out);
        assert_eq!(out, [[0.0, 0.0], [0.5, -0.5], [1.0, -1.0]]);
    }

    #[test]
    fn equal_rates_pass_frames_through() {
        let mut resampler = Resampler::new(48_000, 48_000);
        let mut out = Vec::new();
        resampler.push(&[[0.25, 0.5]], &mut out);
        assert_eq!(out, [[0.25, 0.5]]);
        assert_eq!(resampler.produced(), 1);
    }

    #[test]
    fn a_reset_starts_counting_again() {
        let mut resampler = Resampler::new(44_100, 48_000);
        let mut out = Vec::new();
        resampler.push(&[[0.5, 0.5]; 100], &mut out);
        resampler.reset();
        assert_eq!((resampler.consumed(), resampler.produced()), (0, 0));
    }
}
