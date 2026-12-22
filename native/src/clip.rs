//! The clip of a read: the audio of its range from the requested sources, mixed to 16 kHz mono
//! and written as a WAV file.

use std::sync::{Mutex, PoisonError};

use crate::audio::{MIX_RATE, mono_16k, ring_frame_at, ring_us_at};
use crate::hot::PcmRing;

/// Bytes of the WAV header `wav_clip` writes.
pub const WAV_HEADER_BYTES: usize = 44;
/// Ring frames per sample of the clip: 48 kHz to 16 kHz.
const FRAMES_PER_SAMPLE: u64 = 3;
/// Ring frames mixed at a time: one second, a whole number of clip samples, so the memory a
/// mix takes beside the clip does not grow with the clip's length.
const CHUNK_FRAMES: u64 = 48_000;

/// A 16 kHz mono 16-bit WAV of `[start_us, end_us)`: the sum of the rings' audio, silence where
/// no ring holds any. Its length is whole samples of the clip rate, rounded down.
pub fn wav_clip(rings: &[&Mutex<PcmRing>], start_us: u64, end_us: u64) -> Vec<u8> {
    let from_frame = ring_frame_at(start_us);
    let to_frame = ring_frame_at(end_us).max(from_frame);
    let count = (to_frame - from_frame) / FRAMES_PER_SAMPLE * FRAMES_PER_SAMPLE;
    let end_frame = from_frame + count;
    let mut mono = Vec::with_capacity((count / FRAMES_PER_SAMPLE) as usize);
    let mut sum = Vec::new();
    let mut chunk_start = from_frame;
    while chunk_start < end_frame {
        let chunk_end = (chunk_start + CHUNK_FRAMES).min(end_frame);
        sum.clear();
        sum.resize((chunk_end - chunk_start) as usize * 2, 0i32);
        for ring in rings {
            let ring = ring.lock().unwrap_or_else(PoisonError::into_inner);
            let Some((held_start_us, held_end_us)) = ring.span() else {
                continue;
            };
            let low = chunk_start.max(ring_frame_at(held_start_us));
            let high = chunk_end.min(ring_frame_at(held_end_us));
            if low >= high {
                continue;
            }
            let samples = ring.slice(ring_us_at(low), ring_us_at(high));
            let offset = (low - chunk_start) as usize * 2;
            for (total, &sample) in sum[offset..].iter_mut().zip(&samples) {
                *total += i32::from(sample);
            }
        }
        mono_16k(&sum, &mut mono);
        chunk_start = chunk_end;
    }
    wav(&mono)
}

/// A WAV file of 16-bit mono `samples` at the clip rate.
pub fn wav(samples: &[i16]) -> Vec<u8> {
    let data_bytes = u32::try_from(samples.len() * 2).unwrap_or(u32::MAX);
    let mut out = Vec::with_capacity(WAV_HEADER_BYTES + samples.len() * 2);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + data_bytes).to_le_bytes());
    out.extend_from_slice(b"WAVEfmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    // PCM, one channel.
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&MIX_RATE.to_le_bytes());
    out.extend_from_slice(&(MIX_RATE * 2).to_le_bytes());
    // Two bytes per sample frame, 16 bits per sample.
    out.extend_from_slice(&2u16.to_le_bytes());
    out.extend_from_slice(&16u16.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_bytes.to_le_bytes());
    for sample in samples {
        out.extend_from_slice(&sample.to_le_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::{RING_CHANNELS, RING_RATE};

    fn ring_with(start_us: u64, frames: &[i16]) -> Mutex<PcmRing> {
        let mut ring = PcmRing::new(10, RING_RATE, RING_CHANNELS).unwrap();
        let samples: Vec<i16> = frames.iter().flat_map(|&value| [value, value]).collect();
        ring.push(start_us, &samples).unwrap();
        Mutex::new(ring)
    }

    fn samples(wav: &[u8]) -> Vec<i16> {
        wav[WAV_HEADER_BYTES..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&pair| i16::from_le_bytes(pair))
            .collect()
    }

    #[test]
    fn the_header_describes_16_khz_mono_pcm() {
        let wav = wav(&[1, -1]);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(u32::from_le_bytes(wav[4..8].try_into().unwrap()), 40);
        assert_eq!(u16::from_le_bytes(wav[22..24].try_into().unwrap()), 1);
        assert_eq!(u32::from_le_bytes(wav[24..28].try_into().unwrap()), 16_000);
        assert_eq!(u32::from_le_bytes(wav[40..44].try_into().unwrap()), 4);
        assert_eq!(samples(&wav), [1, -1]);
    }

    #[test]
    fn sources_add_up_and_missing_audio_is_silence() {
        // One source from 0.5 s, the other from 0; the clip covers 0 to 1 s.
        let late = ring_with(500_000, &vec![1_000; 48_000]);
        let early = ring_with(0, &vec![200; 48_000]);
        let wav = wav_clip(&[&late, &early], 0, 1_000_000);
        let clip = samples(&wav);
        assert_eq!(clip.len(), 16_000);
        assert_eq!(clip[0], 200);
        assert_eq!(clip[7_999], 200);
        assert_eq!(clip[8_000], 1_200);
        assert_eq!(clip[15_999], 1_200);
    }

    #[test]
    fn a_clip_longer_than_a_chunk_mixes_every_chunk() {
        // One source from 0.7 s to 2.2 s, the other from 0 to 2.5 s; the clip covers 0.1 to
        // 2.4 s, so both cross the one-second chunks.
        let late = ring_with(700_000, &vec![1_000; 72_000]);
        let early = ring_with(0, &vec![200; 120_000]);
        let clip = samples(&wav_clip(&[&late, &early], 100_000, 2_400_000));
        assert_eq!(clip.len(), 36_800);
        let at = |t_us: usize| clip[(t_us - 100_000) * 16 / 1_000];
        assert_eq!(at(100_000), 200);
        assert_eq!(at(699_900), 200);
        assert_eq!(at(700_000), 1_200);
        assert_eq!(at(1_100_000), 1_200);
        assert_eq!(at(2_199_900), 1_200);
        assert_eq!(at(2_200_000), 200);
        assert_eq!(*clip.last().unwrap(), 200);
    }

    #[test]
    fn a_clip_outside_every_ring_is_silent_and_a_reversed_range_is_empty() {
        let ring = ring_with(0, &vec![500; 4_800]);
        let clip = samples(&wav_clip(&[&ring], 2_000_000, 2_100_000));
        assert_eq!(clip.len(), 1_600);
        assert!(clip.iter().all(|&sample| sample == 0));
        assert!(samples(&wav_clip(&[&ring], 100, 50)).is_empty());
    }
}
