//! One audio source's packets turned into ring audio: converted to 48 kHz stereo `i16`, placed
//! by time, with silence wherever no packet came.

use std::sync::{Arc, Mutex};

use super::engine::Packet;
use super::format::{Downmix, StreamFormat};
use super::resample::Resampler;
use super::{RING_CHANNELS, RING_RATE};
use crate::hot::{PcmError, PcmRing};

/// Largest distance, in microseconds, between a packet's time and where the stream's sample
/// count puts it at which the packet still continues the stream. Packet times jitter by up to
/// about 1 ms; a larger distance is a gap, a jump or drift of the device's clock against the
/// recording clock, and the packet is placed at its own time.
pub const RESYNC_US: u64 = 2_000;

/// How far behind the recording clock, in microseconds, silence is filled while no packets
/// come. Packets reach the reader about 10 to 30 ms after their time, so silence never covers
/// the time of a packet still on its way.
pub const SILENCE_HOLDBACK_US: u64 = 100_000;

/// A run of packets placed by sample count from the time of its first packet.
#[derive(Debug, Clone, Copy)]
struct Segment {
    start_us: u64,
}

/// One source's ring and the state that places its packets in it.
#[derive(Debug)]
pub struct Track {
    ring: Arc<Mutex<PcmRing>>,
    format: Option<StreamFormat>,
    downmix: Option<Downmix>,
    resampler: Resampler,
    segment: Option<Segment>,
    stereo: Vec<[f32; 2]>,
    resampled: Vec<[f32; 2]>,
    samples: Vec<i16>,
}

impl Track {
    /// A track whose ring holds `seconds` of audio and starts at `start_us`.
    pub fn new(seconds: u32, start_us: u64) -> Result<Self, PcmError> {
        let mut ring = PcmRing::new(seconds, RING_RATE, RING_CHANNELS)?;
        ring.push(start_us, &[])?;
        Ok(Self {
            ring: Arc::new(Mutex::new(ring)),
            format: None,
            downmix: None,
            resampler: Resampler::new(RING_RATE, RING_RATE),
            segment: None,
            stereo: Vec::new(),
            resampled: Vec::new(),
            samples: Vec::new(),
        })
    }

    /// The ring this track fills.
    pub fn ring(&self) -> &Arc<Mutex<PcmRing>> {
        &self.ring
    }

    /// Sets the format of the packets that follow, as after a stream is opened. The next
    /// packet is placed at its own time.
    pub fn set_format(&mut self, format: StreamFormat) {
        self.downmix = Some(Downmix::new(&format));
        self.resampler = Resampler::new(format.rate, RING_RATE);
        self.format = Some(format);
        self.segment = None;
    }

    /// Converts `packet` and places it in the ring. A packet without a time continues the
    /// stream, or starts at `now_us` when nothing came before it.
    pub fn take(&mut self, packet: &Packet<'_>, now_us: u64) {
        let (Some(format), Some(downmix)) = (self.format, self.downmix.as_ref()) else {
            return;
        };
        let expected_us = self.segment.map(|segment| {
            let offset_us = u128::from(self.resampler.consumed()) * 1_000_000
                / u128::from(self.resampler.in_rate());
            segment.start_us + offset_us as u64
        });
        let start_us = match (packet.t_us, expected_us) {
            (Some(t_us), Some(expected_us)) if t_us.abs_diff(expected_us) <= RESYNC_US => None,
            (Some(t_us), _) => Some(t_us),
            (None, Some(_)) => None,
            (None, None) => Some(now_us),
        };
        if let Some(start_us) = start_us {
            self.segment = Some(Segment { start_us });
            self.resampler.reset();
        }
        let Some(segment) = self.segment else {
            return;
        };
        self.stereo.clear();
        match packet.data {
            Some(bytes) => downmix.stereo(&format, bytes, &mut self.stereo),
            None => self
                .stereo
                .resize(usize::try_from(packet.frames).unwrap_or(0), [0.0; 2]),
        }
        let produced = self.resampler.produced();
        self.resampled.clear();
        self.resampler.push(&self.stereo, &mut self.resampled);
        self.samples.clear();
        self.samples.extend(
            self.resampled
                .iter()
                .flatten()
                .map(|&value| (value * 32_768.0).round().clamp(-32_768.0, 32_767.0) as i16),
        );
        let offset_us = (u128::from(produced) * 1_000_000 / u128::from(RING_RATE)) as u64;
        if let Ok(mut ring) = self.ring.lock() {
            let _ = ring.push(segment.start_us + offset_us, &self.samples);
        }
    }

    /// Advances the ring with silence to `now_us - SILENCE_HOLDBACK_US` when it ends before
    /// that, so time with no packets still passes in the ring.
    pub fn fill_silence(&mut self, now_us: u64) {
        let until_us = now_us.saturating_sub(SILENCE_HOLDBACK_US);
        if let Ok(mut ring) = self.ring.lock()
            && ring.span().is_none_or(|(_, end_us)| end_us < until_us)
        {
            let _ = ring.push(until_us, &[]);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::SampleFormat;

    const MONO_48K: StreamFormat = StreamFormat {
        rate: 48_000,
        channels: 1,
        sample: SampleFormat::I16,
        channel_mask: 0,
    };

    fn bytes_of(samples: &[i16]) -> Vec<u8> {
        samples
            .iter()
            .flat_map(|sample| sample.to_le_bytes())
            .collect()
    }

    fn packet(t_us: Option<u64>, data: &[u8]) -> Packet<'_> {
        Packet {
            t_us,
            frames: (data.len() / 2) as u32,
            data: Some(data),
            is_discontinuity: false,
        }
    }

    fn track() -> Track {
        let mut track = Track::new(2, 0).unwrap();
        track.set_format(MONO_48K);
        track
    }

    #[test]
    fn silence_fill_advances_the_ring_with_no_packets() {
        let mut track = Track::new(2, 0).unwrap();
        track.fill_silence(1_000_000);
        let ring = track.ring().lock().unwrap();
        assert_eq!(ring.span(), Some((0, 1_000_000 - SILENCE_HOLDBACK_US)));
        assert!(ring.slice(0, 900_000).iter().all(|&sample| sample == 0));
    }

    #[test]
    fn packets_are_placed_at_their_time_after_silence() {
        let mut track = track();
        let data = bytes_of(&[1_000; 480]);
        track.take(&packet(Some(500_000), &data), 520_000);
        let ring = track.ring().lock().unwrap();
        assert_eq!(ring.span(), Some((0, 510_000)));
        let samples = ring.slice(0, 510_000);
        assert!(samples[..48_000].iter().all(|&sample| sample == 0));
        assert!(samples[48_000..].iter().all(|&sample| sample == 1_000));
    }

    #[test]
    fn packets_that_jitter_continue_the_stream() {
        let mut track = track();
        let data = bytes_of(&[7; 480]);
        track.take(&packet(Some(0), &data), 10_000);
        track.take(&packet(Some(10_900), &data), 20_000);
        track.take(&packet(Some(19_200), &data), 30_000);
        let ring = track.ring().lock().unwrap();
        assert_eq!(ring.span(), Some((0, 30_000)));
        assert!(ring.slice(0, 30_000).iter().all(|&sample| sample == 7));
    }

    #[test]
    fn a_packet_far_from_the_count_starts_a_new_segment() {
        let mut track = track();
        let data = bytes_of(&[7; 480]);
        track.take(&packet(Some(0), &data), 10_000);
        track.take(&packet(Some(50_000), &data), 60_000);
        let ring = track.ring().lock().unwrap();
        assert_eq!(ring.span(), Some((0, 60_000)));
        let samples = ring.slice(10_000, 50_000);
        assert!(samples.iter().all(|&sample| sample == 0));
    }

    #[test]
    fn silent_packets_become_zeros() {
        let mut track = track();
        let data = bytes_of(&[7; 480]);
        track.take(&packet(Some(0), &data), 10_000);
        let silent = Packet {
            t_us: Some(10_000),
            frames: 480,
            data: None,
            is_discontinuity: false,
        };
        track.take(&silent, 20_000);
        let ring = track.ring().lock().unwrap();
        assert_eq!(ring.span(), Some((0, 20_000)));
        assert!(ring.slice(10_000, 20_000).iter().all(|&sample| sample == 0));
    }

    #[test]
    fn a_44_khz_stream_fills_the_ring_at_48_khz_for_the_same_time() {
        let mut track = Track::new(2, 0).unwrap();
        track.set_format(StreamFormat {
            rate: 44_100,
            ..MONO_48K
        });
        let data = bytes_of(&[100; 441]);
        for index in 0..100u64 {
            track.take(
                &packet(Some(index * 10_000), &data),
                index * 10_000 + 10_000,
            );
        }
        let (start_us, end_us) = track.ring().lock().unwrap().span().unwrap();
        assert_eq!(start_us, 0);
        assert!(end_us.abs_diff(1_000_000) <= 50, "{end_us}");
    }
}
