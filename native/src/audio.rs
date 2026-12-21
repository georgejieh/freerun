//! Audio on every platform: the audio sources a recording takes, the events audio puts on the
//! timeline, and the rules that turn packets from a capture stream into PCM on the recording
//! clock.
//!
//! The platform modules open streams and read packets; this module converts them to the ring's
//! format, places them by time, fills silence while no packets come, reopens lost streams and
//! finds the times sounds begin, so these rules are tested without a sound device.

mod engine;
mod format;
mod mix;
mod onset;
mod resample;
mod track;

pub use engine::{AudioEngine, AudioStream, Packet, StartError, StreamFault, StreamOpener};
pub use format::{SampleFormat, StreamFormat};
pub use mix::mono_16k;
pub use onset::OnsetDetector;
pub use track::{RESYNC_US, SILENCE_HOLDBACK_US};

/// Frames per second of every audio ring.
pub const RING_RATE: u32 = 48_000;
/// Samples per frame of every audio ring: left and right.
pub const RING_CHANNELS: u16 = 2;
/// Samples per second of the mono mix the onset detector reads.
pub const MIX_RATE: u32 = 16_000;

/// Where a recording's audio comes from.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum AudioSource {
    /// The sound of one process and its child processes.
    App,
    /// Everything the default output device plays.
    System,
    /// The default input device.
    Mic,
}

impl AudioSource {
    /// Every source, in the order a recording opens them.
    pub const ALL: [Self; 3] = [Self::App, Self::System, Self::Mic];

    /// The source's name in `audio_sources` and on the timeline.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::App => "app",
            Self::System => "system",
            Self::Mic => "mic",
        }
    }

    /// The source with this name, if any.
    pub fn parse(name: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|source| source.as_str() == name)
    }
}

impl std::fmt::Display for AudioSource {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.as_str())
    }
}

/// Why an audio source stopped delivering for a while. Its ring holds silence until it is
/// reopened.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LossReason {
    /// The default output or input device changed, so the stream moves to the new one.
    DeviceChanged,
    /// The device was removed or stopped working.
    DeviceLost,
    /// The computer woke from sleep, which leaves streams opened before it unusable.
    Resumed,
}

impl LossReason {
    /// The reason's name on the timeline.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::DeviceChanged => "device_changed",
            Self::DeviceLost => "device_lost",
            Self::Resumed => "resumed",
        }
    }
}

/// What happened to a recording's audio.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AudioEventKind {
    /// A sound began in the mix of the recording's sources (`audio_onset`).
    Onset,
    /// A source stopped delivering (`audio_lost`).
    Lost(AudioSource, LossReason),
    /// A lost source was opened again (`audio_reopened`).
    Reopened(AudioSource),
    /// The device reported a gap in a source's audio (`audio_discontinuity`).
    Discontinuity(AudioSource),
    /// A source ended for good because its target process exited (`audio_ended`). Its audio is
    /// never taken from another source in its place.
    Ended(AudioSource),
}

impl AudioEventKind {
    /// The event's kind on the timeline.
    pub fn name(&self) -> &'static str {
        match self {
            Self::Onset => "audio_onset",
            Self::Lost(..) => "audio_lost",
            Self::Reopened(_) => "audio_reopened",
            Self::Discontinuity(_) => "audio_discontinuity",
            Self::Ended(_) => "audio_ended",
        }
    }

    /// The source the event is about, or `None` for an onset in the mix.
    pub fn audio_source(&self) -> Option<AudioSource> {
        match *self {
            Self::Onset => None,
            Self::Lost(audio_source, _)
            | Self::Reopened(audio_source)
            | Self::Discontinuity(audio_source)
            | Self::Ended(audio_source) => Some(audio_source),
        }
    }
}

/// One audio event of a recording.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AudioEvent {
    /// When it happened, on the recording clock.
    pub t_us: u64,
    /// What happened.
    pub kind: AudioEventKind,
}

/// The ring frame, counted from time 0, that holds the audio of `t_us`.
pub fn ring_frame_at(t_us: u64) -> u64 {
    let frame = u128::from(t_us) * u128::from(RING_RATE) / 1_000_000;
    u64::try_from(frame).unwrap_or(u64::MAX)
}

/// The first whole microsecond at or after the start of ring frame `frame`, so `ring_frame_at`
/// maps it back to the same frame.
pub fn ring_us_at(frame: u64) -> u64 {
    let t_us = (u128::from(frame) * 1_000_000).div_ceil(u128::from(RING_RATE));
    u64::try_from(t_us).unwrap_or(u64::MAX)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn source_names_round_trip() {
        for audio_source in AudioSource::ALL {
            assert_eq!(
                AudioSource::parse(audio_source.as_str()),
                Some(audio_source)
            );
        }
        assert_eq!(AudioSource::parse("speakers"), None);
    }

    #[test]
    fn event_names_match_the_timeline() {
        let app = AudioSource::App;
        assert_eq!(AudioEventKind::Onset.name(), "audio_onset");
        assert_eq!(
            AudioEventKind::Lost(app, LossReason::DeviceLost).name(),
            "audio_lost"
        );
        assert_eq!(AudioEventKind::Reopened(app).name(), "audio_reopened");
        assert_eq!(
            AudioEventKind::Discontinuity(app).name(),
            "audio_discontinuity"
        );
        assert_eq!(AudioEventKind::Ended(app).name(), "audio_ended");
        assert_eq!(LossReason::DeviceChanged.as_str(), "device_changed");
        assert_eq!(LossReason::DeviceLost.as_str(), "device_lost");
        assert_eq!(LossReason::Resumed.as_str(), "resumed");
    }

    #[test]
    fn ring_times_and_frames_round_trip() {
        for frame in [0, 1, 2, 47, 48, 12_345, 48_000 * 3_600] {
            assert_eq!(ring_frame_at(ring_us_at(frame)), frame);
        }
        assert_eq!(ring_us_at(48_000), 1_000_000);
    }
}
