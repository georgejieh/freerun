//! The sample formats capture streams deliver and their conversion to stereo `f32` frames.

/// How one sample is stored.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SampleFormat {
    /// 32-bit IEEE float, full scale at 1.0.
    F32,
    /// 16-bit signed integer.
    I16,
    /// 24-bit signed integer in three bytes.
    I24,
    /// Signed integer in four bytes, its valid bits at the top, as 24-bit audio in a 32-bit
    /// container is stored.
    I32,
}

impl SampleFormat {
    /// Bytes one sample takes.
    pub fn bytes(self) -> usize {
        match self {
            Self::I16 => 2,
            Self::I24 => 3,
            Self::F32 | Self::I32 => 4,
        }
    }

    /// The sample at the start of `bytes`, little-endian, scaled to full scale at 1.0.
    fn read(self, bytes: &[u8]) -> f32 {
        match self {
            Self::F32 => f32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]),
            Self::I16 => f32::from(i16::from_le_bytes([bytes[0], bytes[1]])) / 32_768.0,
            Self::I24 => {
                let value = i32::from_le_bytes([0, bytes[0], bytes[1], bytes[2]]) >> 8;
                value as f32 / 8_388_608.0
            }
            Self::I32 => {
                let value = i32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]);
                (f64::from(value) / 2_147_483_648.0) as f32
            }
        }
    }
}

/// The format of a capture stream's packets: interleaved frames of `channels` samples.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StreamFormat {
    /// Frames per second.
    pub rate: u32,
    /// Samples per frame.
    pub channels: u16,
    /// How each sample is stored.
    pub sample: SampleFormat,
    /// Which speaker each channel feeds, as the bits of a `WAVEFORMATEXTENSIBLE` channel mask
    /// in channel order; 0 when the stream does not say.
    pub channel_mask: u32,
}

impl StreamFormat {
    /// Bytes one frame takes.
    pub fn frame_bytes(&self) -> usize {
        self.sample.bytes() * usize::from(self.channels)
    }
}

// Speaker bits of a channel mask, as `ksmedia.h` defines them.
const FRONT_LEFT: u32 = 0x1;
const FRONT_RIGHT: u32 = 0x2;
const FRONT_CENTER: u32 = 0x4;
const LOW_FREQUENCY: u32 = 0x8;
const BACK_LEFT: u32 = 0x10;
const BACK_RIGHT: u32 = 0x20;
const FRONT_LEFT_OF_CENTER: u32 = 0x40;
const FRONT_RIGHT_OF_CENTER: u32 = 0x80;
const BACK_CENTER: u32 = 0x100;
const SIDE_LEFT: u32 = 0x200;
const SIDE_RIGHT: u32 = 0x400;
const TOP_CENTER: u32 = 0x800;
const TOP_FRONT_LEFT: u32 = 0x1000;
const TOP_FRONT_CENTER: u32 = 0x2000;
const TOP_FRONT_RIGHT: u32 = 0x4000;
const TOP_BACK_LEFT: u32 = 0x8000;
const TOP_BACK_CENTER: u32 = 0x1_0000;
const TOP_BACK_RIGHT: u32 = 0x2_0000;
const LEFT_SPEAKERS: u32 =
    FRONT_LEFT | BACK_LEFT | FRONT_LEFT_OF_CENTER | SIDE_LEFT | TOP_FRONT_LEFT | TOP_BACK_LEFT;
const RIGHT_SPEAKERS: u32 = FRONT_RIGHT
    | BACK_RIGHT
    | FRONT_RIGHT_OF_CENTER
    | SIDE_RIGHT
    | TOP_FRONT_RIGHT
    | TOP_BACK_RIGHT;
const CENTER_SPEAKERS: u32 =
    FRONT_CENTER | BACK_CENTER | TOP_CENTER | TOP_FRONT_CENTER | TOP_BACK_CENTER;
/// Gain of a centre channel in each of left and right: -3 dB, so its power is kept.
const CENTER_GAIN: f32 = std::f32::consts::FRAC_1_SQRT_2;

/// Weights that fold a stream's channels into left and right.
///
/// Mono feeds both sides and stereo passes through. With more channels, each left speaker feeds
/// the left, each right speaker the right, each centre speaker both at -3 dB, and the
/// low-frequency channel neither; channels the mask does not name go left and right in turn. The
/// weights are scaled down so a full-scale signal on every channel stays within full scale.
#[derive(Debug, Clone, PartialEq)]
pub struct Downmix {
    /// Weight of each channel in the left and in the right output.
    weights: Vec<(f32, f32)>,
}

impl Downmix {
    /// The weights for `format`.
    pub fn new(format: &StreamFormat) -> Self {
        let channels = usize::from(format.channels);
        if channels == 1 {
            return Self {
                weights: vec![(1.0, 1.0)],
            };
        }
        if channels == 2 {
            return Self {
                weights: vec![(1.0, 0.0), (0.0, 1.0)],
            };
        }
        let mut speakers = (0..32)
            .map(|bit| 1u32 << bit)
            .filter(|bit| format.channel_mask & bit != 0);
        let mut weights: Vec<(f32, f32)> = (0..channels)
            .map(|index| match speakers.next() {
                Some(bit) if bit & LEFT_SPEAKERS != 0 => (1.0, 0.0),
                Some(bit) if bit & RIGHT_SPEAKERS != 0 => (0.0, 1.0),
                Some(bit) if bit & CENTER_SPEAKERS != 0 => (CENTER_GAIN, CENTER_GAIN),
                Some(LOW_FREQUENCY) => (0.0, 0.0),
                _ if index % 2 == 0 => (1.0, 0.0),
                _ => (0.0, 1.0),
            })
            .collect();
        let left: f32 = weights.iter().map(|weight| weight.0).sum();
        let right: f32 = weights.iter().map(|weight| weight.1).sum();
        let total = left.max(right);
        if total > 1.0 {
            for weight in &mut weights {
                weight.0 /= total;
                weight.1 /= total;
            }
        }
        Self { weights }
    }

    /// Appends the stereo frames of `bytes`, whole frames of `format`, to `out`. A partial
    /// frame at the end is left out.
    pub fn stereo(&self, format: &StreamFormat, bytes: &[u8], out: &mut Vec<[f32; 2]>) {
        let sample_bytes = format.sample.bytes();
        let frame_bytes = format.frame_bytes();
        out.reserve(bytes.len() / frame_bytes.max(1));
        for frame in bytes.chunks_exact(frame_bytes.max(1)) {
            let mut left = 0.0;
            let mut right = 0.0;
            for (sample, weight) in frame.chunks_exact(sample_bytes).zip(&self.weights) {
                let value = format.sample.read(sample);
                left += value * weight.0;
                right += value * weight.1;
            }
            out.push([left, right]);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn format(sample: SampleFormat, channels: u16, channel_mask: u32) -> StreamFormat {
        StreamFormat {
            rate: 48_000,
            channels,
            sample,
            channel_mask,
        }
    }

    fn stereo_of(format: &StreamFormat, bytes: &[u8]) -> Vec<[f32; 2]> {
        let mut out = Vec::new();
        Downmix::new(format).stereo(format, bytes, &mut out);
        out
    }

    #[test]
    fn each_sample_format_reads_to_the_same_scale() {
        let half = 0.5f32;
        let cases: [(SampleFormat, Vec<u8>); 4] = [
            (SampleFormat::F32, half.to_le_bytes().to_vec()),
            (SampleFormat::I16, 16_384i16.to_le_bytes().to_vec()),
            (
                SampleFormat::I24,
                (4_194_304i32).to_le_bytes()[..3].to_vec(),
            ),
            (SampleFormat::I32, (1_073_741_824i32).to_le_bytes().to_vec()),
        ];
        for (sample, bytes) in cases {
            let frames = stereo_of(&format(sample, 1, 0), &bytes);
            assert_eq!(frames, [[half, half]], "{sample:?}");
        }
    }

    #[test]
    fn negative_24_bit_samples_keep_their_sign() {
        let bytes = (-4_194_304i32).to_le_bytes()[..3].to_vec();
        let frames = stereo_of(&format(SampleFormat::I24, 1, 0), &bytes);
        assert_eq!(frames, [[-0.5, -0.5]]);
    }

    #[test]
    fn stereo_passes_through() {
        let bytes: Vec<u8> = [0.25f32, -0.75]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        assert_eq!(
            stereo_of(&format(SampleFormat::F32, 2, 0x3), &bytes),
            [[0.25, -0.75]]
        );
    }

    #[test]
    fn surround_folds_into_stereo_within_full_scale() {
        // 5.1: front left, front right, centre, low frequency, back left, back right.
        let mask = 0x3f;
        let bytes: Vec<u8> = [1.0f32; 6].iter().flat_map(|v| v.to_le_bytes()).collect();
        let frames = stereo_of(&format(SampleFormat::F32, 6, mask), &bytes);
        assert!((frames[0][0] - 1.0).abs() < 1e-6, "{frames:?}");
        assert!((frames[0][1] - 1.0).abs() < 1e-6, "{frames:?}");
        // Only the low-frequency channel: it is left out.
        let lfe_only: Vec<u8> = [0.0f32, 0.0, 0.0, 1.0, 0.0, 0.0]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        assert_eq!(
            stereo_of(&format(SampleFormat::F32, 6, mask), &lfe_only),
            [[0.0, 0.0]]
        );
    }

    #[test]
    fn channels_without_a_mask_alternate_sides() {
        let bytes: Vec<u8> = [0.5f32, 0.0, 0.5, 0.0]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        let frames = stereo_of(&format(SampleFormat::F32, 4, 0), &bytes);
        assert!((frames[0][0] - 0.5).abs() < 1e-6, "{frames:?}");
        assert_eq!(frames[0][1], 0.0);
    }

    #[test]
    fn a_partial_frame_is_left_out() {
        let bytes = [0u8; 5];
        assert_eq!(stereo_of(&format(SampleFormat::I16, 2, 0), &bytes).len(), 1);
    }
}
