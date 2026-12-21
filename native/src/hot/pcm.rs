//! One audio source's PCM samples for the newest part of a recording, placed by time.

use thiserror::Error;

/// Largest distance, in microseconds, between a packet's time and the end of the audio already
/// held at which the packet still counts as continuing it. Packet times rounded to whole
/// microseconds land a sample early or late; this keeps such rounding from adding silence.
pub const PCM_JITTER_US: u64 = 1_000;

/// An audio ring shape or push the hot tier refuses.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum PcmError {
    /// A zero length, rate or channel count, or a ring too large to allocate.
    #[error("audio ring of {seconds} s at {rate} Hz with {channels} channels has no valid size")]
    InvalidShape {
        /// Requested length in seconds.
        seconds: u32,
        /// Requested sample rate in Hz.
        rate: u32,
        /// Requested channel count.
        channels: u16,
    },
    /// Interleaved samples that do not fill whole frames.
    #[error("{samples} samples do not divide into frames of {channels} channels")]
    PartialFrame {
        /// Number of samples pushed.
        samples: usize,
        /// Channels per frame.
        channels: u16,
    },
}

/// Interleaved `i16` audio of one source for the newest `seconds` of a recording, placed by time
/// so that stretches with no packets still advance as silence.
#[derive(Debug)]
pub struct PcmRing {
    rate: u32,
    channels: u16,
    capacity_frames: u64,
    samples: Vec<i16>,
    /// Frame number, counted from time 0, just after the newest frame held; `None` before the
    /// first push.
    end_frame: Option<u64>,
    stored_frames: u64,
}

impl PcmRing {
    /// An empty ring of `seconds` of audio at `rate` frames per second and `channels` samples
    /// per frame.
    pub fn new(seconds: u32, rate: u32, channels: u16) -> Result<Self, PcmError> {
        let invalid = PcmError::InvalidShape {
            seconds,
            rate,
            channels,
        };
        let capacity_frames = u64::from(seconds) * u64::from(rate);
        let sample_count = usize::try_from(capacity_frames)
            .ok()
            .and_then(|frames| frames.checked_mul(usize::from(channels)))
            .filter(|&count| count > 0)
            .ok_or(invalid)?;
        Ok(Self {
            rate,
            channels,
            capacity_frames,
            samples: vec![0; sample_count],
            end_frame: None,
            stored_frames: 0,
        })
    }

    /// Places interleaved `samples` starting at `t_us`.
    ///
    /// The first push sets where the ring starts; an empty push there only sets that start, and
    /// an empty push later advances the end to `t_us` with silence. A packet that starts more
    /// than `PCM_JITTER_US` after the end of the audio held is preceded by silence up to its
    /// start. One that starts within `PCM_JITTER_US` of that end, either side, continues it. One
    /// that starts earlier overlaps audio already held: the audio held is kept, the samples
    /// before its end are dropped, and the rest are added after it. Audio older than the ring's
    /// length is overwritten.
    pub fn push(&mut self, t_us: u64, samples: &[i16]) -> Result<(), PcmError> {
        let channels = usize::from(self.channels);
        if !samples.len().is_multiple_of(channels) {
            return Err(PcmError::PartialFrame {
                samples: samples.len(),
                channels: self.channels,
            });
        }
        let start_frame = self.frame_at(t_us);
        let end_frame = *self.end_frame.get_or_insert(start_frame);
        let jitter_frames = self.frame_at(PCM_JITTER_US);
        if start_frame > end_frame + jitter_frames {
            self.write_silence(start_frame - end_frame);
            self.write_frames(samples);
        } else if start_frame + jitter_frames >= end_frame {
            self.write_frames(samples);
        } else {
            let overlap_samples = (end_frame - start_frame) as usize * channels;
            self.write_frames(samples.get(overlap_samples..).unwrap_or_default());
        }
        Ok(())
    }

    /// Times of the oldest frame held and just after the newest, or `None` when the ring holds
    /// no audio.
    pub fn span(&self) -> Option<(u64, u64)> {
        let end_frame = self.end_frame.filter(|_| self.stored_frames > 0)?;
        Some((
            self.us_at(end_frame - self.stored_frames),
            self.us_at(end_frame),
        ))
    }

    /// The interleaved samples of `[start_us, end_us)` narrowed to the audio held, continuous
    /// across the ring's wrap. A range outside it gives no samples.
    pub fn slice(&self, start_us: u64, end_us: u64) -> Vec<i16> {
        let Some(end_frame) = self.end_frame else {
            return Vec::new();
        };
        let from_frame = self.frame_at(start_us).max(end_frame - self.stored_frames);
        let to_frame = self.frame_at(end_us).min(end_frame);
        if from_frame >= to_frame {
            return Vec::new();
        }
        let channels = usize::from(self.channels);
        let mut out = Vec::with_capacity((to_frame - from_frame) as usize * channels);
        let start = self.position(from_frame);
        let frames = (to_frame - from_frame) as usize;
        let first_frames = frames.min(self.capacity_frames as usize - start);
        out.extend_from_slice(&self.samples[start * channels..(start + first_frames) * channels]);
        out.extend_from_slice(&self.samples[..(frames - first_frames) * channels]);
        out
    }

    fn frame_at(&self, t_us: u64) -> u64 {
        let frame = u128::from(t_us) * u128::from(self.rate) / 1_000_000;
        u64::try_from(frame).unwrap_or(u64::MAX)
    }

    /// The first whole microsecond at or after the start of `frame`, so `frame_at` maps it back
    /// to the same frame.
    fn us_at(&self, frame: u64) -> u64 {
        let t_us = (u128::from(frame) * 1_000_000).div_ceil(u128::from(self.rate));
        u64::try_from(t_us).unwrap_or(u64::MAX)
    }

    fn position(&self, frame: u64) -> usize {
        (frame % self.capacity_frames) as usize
    }

    fn write_silence(&mut self, frames: u64) {
        let written = frames.min(self.capacity_frames) as usize;
        let start = self.advance(frames, written);
        self.fill_from(start, written, |slot| slot.fill(0));
    }

    fn write_frames(&mut self, samples: &[i16]) {
        let channels = usize::from(self.channels);
        let frames = samples.len() / channels;
        let written = frames.min(self.capacity_frames as usize);
        let tail = &samples[(frames - written) * channels..];
        let mut offset = 0;
        let start = self.advance(frames as u64, written);
        self.fill_from(start, written, |slot| {
            slot.copy_from_slice(&tail[offset..offset + slot.len()]);
            offset += slot.len();
        });
    }

    /// Moves the end forward by `frames`, of which the last `written` are about to be written,
    /// and returns the ring position where the written frames start.
    fn advance(&mut self, frames: u64, written: usize) -> usize {
        let end_frame = self.end_frame.unwrap_or(0) + frames;
        self.end_frame = Some(end_frame);
        self.stored_frames = (self.stored_frames + frames).min(self.capacity_frames);
        self.position(end_frame - written as u64)
    }

    /// Calls `fill` on the samples of `frames` frames from ring position `start`, in at most two
    /// parts split at the wrap.
    fn fill_from(&mut self, start: usize, frames: usize, mut fill: impl FnMut(&mut [i16])) {
        let channels = usize::from(self.channels);
        let first_frames = frames.min(self.capacity_frames as usize - start);
        fill(&mut self.samples[start * channels..(start + first_frames) * channels]);
        fill(&mut self.samples[..(frames - first_frames) * channels]);
    }
}
