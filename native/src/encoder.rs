//! How captured frames are encoded for the hot tier, apart from any one encoder: when to force a
//! keyframe, what bitrate and keyframe backstop to ask for, which frames a slower encoder takes,
//! and how the encoder in use is reported.

/// Time between keyframes of the hot tier, in microseconds. Keyframes are forced by capture time,
/// not by frame count, so a read lands near one whatever the frame rate.
pub const KEYFRAME_INTERVAL_US: u64 = 500_000;
/// The longest gap between keyframes an encoder is asked to keep on its own, in seconds, as a
/// backstop should a forced keyframe be ignored.
pub const KEYFRAME_BACKSTOP_SECONDS: u32 = 2;
/// Bitrate at the default read size, 768x432 at 30 fps, in bits per second.
pub const REFERENCE_BITRATE: u32 = 2_000_000;
const REFERENCE_PIXELS: u64 = 768 * 432;
const REFERENCE_FPS: u64 = 30;
const MIN_BITRATE: u32 = 250_000;
const MAX_BITRATE: u32 = 12_000_000;
/// Frame rate of the software encoder, which costs several times more per frame than hardware.
pub const SOFTWARE_FPS: u32 = 15;
/// Seconds the hot tier holds by default.
pub const HOT_SECONDS: u64 = 60;

/// The bitrate for pictures of `width` x `height` at `fps`: the reference bitrate scaled by
/// pixels per second, kept within sane bounds.
pub fn bitrate(width: u32, height: u32, fps: u32) -> u32 {
    let pixels_per_second = u64::from(width) * u64::from(height) * u64::from(fps);
    let scaled =
        u64::from(REFERENCE_BITRATE) * pixels_per_second / (REFERENCE_PIXELS * REFERENCE_FPS);
    u32::try_from(scaled)
        .unwrap_or(MAX_BITRATE)
        .clamp(MIN_BITRATE, MAX_BITRATE)
}

/// The keyframe backstop in frames at `fps`.
pub fn backstop_frames(fps: u32) -> u32 {
    fps.saturating_mul(KEYFRAME_BACKSTOP_SECONDS).max(1)
}

/// A byte budget for `seconds` of the hot tier at `bitrate`, with room for the keyframes the
/// encoder adds to a busy stretch above its average.
pub fn ring_budget(bitrate: u32, seconds: u64) -> usize {
    let bytes = u64::from(bitrate) / 8 * seconds * 3 / 2;
    usize::try_from(bytes).unwrap_or(usize::MAX)
}

/// Decides, frame by frame in capture order, when to force a keyframe.
#[derive(Debug, Clone)]
pub struct KeyframeSchedule {
    interval_us: u64,
    /// Half a frame, so a frame that lands a little before the interval is due still counts.
    slack_us: u64,
    last_keyframe_us: Option<u64>,
}

impl KeyframeSchedule {
    /// A schedule forcing a keyframe every `interval_us` for frames `frame_us` apart.
    pub fn new(interval_us: u64, frame_us: u64) -> Self {
        Self {
            interval_us,
            slack_us: frame_us / 2,
            last_keyframe_us: None,
        }
    }

    /// The schedule of the hot tier at `fps`.
    pub fn for_fps(fps: u32) -> Self {
        Self::new(KEYFRAME_INTERVAL_US, 1_000_000 / u64::from(fps.max(1)))
    }

    /// Whether the frame at `t_us` must be a keyframe: the first frame, the first after a
    /// pause or a lost source, or one at least the interval after the last keyframe. A yes is
    /// taken as that frame being a keyframe.
    pub fn is_due(&mut self, t_us: u64, is_restart: bool) -> bool {
        let is_due = is_restart
            || self
                .last_keyframe_us
                .is_none_or(|last| t_us.saturating_sub(last) + self.slack_us >= self.interval_us);
        if is_due {
            self.last_keyframe_us = Some(t_us);
        }
        is_due
    }

    /// Forgets the last keyframe, so the next frame is due, as when a forced keyframe did not
    /// reach the encoder.
    pub fn reset(&mut self) {
        self.last_keyframe_us = None;
    }

    /// Notes that the encoder made the frame at `t_us` a keyframe without being asked.
    pub fn note_keyframe(&mut self, t_us: u64) {
        if self.last_keyframe_us.is_none_or(|last| t_us > last) {
            self.last_keyframe_us = Some(t_us);
        }
    }
}

/// Picks the frames an encoder slower than capture takes: one per period of its frame rate.
#[derive(Debug, Clone)]
pub struct FramePacer {
    period_us: u64,
    slack_us: u64,
    next_us: Option<u64>,
}

impl FramePacer {
    /// A pacer taking `fps` frames a second out of frames `frame_us` apart.
    pub fn new(fps: u32, frame_us: u64) -> Self {
        Self {
            period_us: 1_000_000 / u64::from(fps.max(1)),
            slack_us: frame_us / 2,
            next_us: None,
        }
    }

    /// Whether to take the frame at `t_us`. A restart is always taken.
    pub fn admit(&mut self, t_us: u64, is_restart: bool) -> bool {
        let is_due = is_restart || self.next_us.is_none_or(|next| t_us + self.slack_us >= next);
        if is_due {
            self.next_us = Some(t_us + self.period_us);
        }
        is_due
    }
}

/// Adds up the change scores of frames that were not encoded, so the next encoded frame carries
/// them and the hot tier's running total stays whole.
#[derive(Debug, Clone, Copy, Default)]
pub struct ScoreCarry {
    carried: f32,
}

impl ScoreCarry {
    /// Keeps the score of a frame that was not encoded.
    pub fn skip(&mut self, change_score: f32) {
        self.carried += sane(change_score);
    }

    /// The score for an encoded frame: its own plus what was carried, at most 1.0.
    pub fn take(&mut self, change_score: f32) -> f32 {
        (std::mem::take(&mut self.carried) + sane(change_score)).min(1.0)
    }
}

/// A score within 0.0 to 1.0; an unknown score counts as a full change, as the hot tier takes it.
fn sane(change_score: f32) -> f32 {
    if change_score.is_nan() {
        1.0
    } else {
        change_score.clamp(0.0, 1.0)
    }
}

/// Which kind of encoder a recording uses.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EncoderKind {
    /// A GPU encoder, fed GPU textures.
    Hardware,
    /// The CPU encoder of the operating system, at `SOFTWARE_FPS`.
    Software,
}

impl EncoderKind {
    /// The kind's name in status reports.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Hardware => "hardware",
            Self::Software => "software",
        }
    }
}

/// Why a recording encodes in software.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FallbackReason {
    /// No hardware H.264 encoder is listed for the GPU.
    NoHardwareEncoder,
    /// The hardware encoder refused a new session, with the code NVIDIA's encoder gives when
    /// every session it allows is in use, while this process already held one: probably every
    /// session it allows is in use, by freerun or other programs.
    SessionLimit,
    /// The hardware encoder refused to start, with this error code.
    HardwareRefused(i32),
    /// The hardware encoder does not take Direct3D 11 textures.
    NotD3d11Aware,
    /// The hardware encoder returned frames out of capture order, so the recording switched to
    /// software after it started.
    ReorderedOutput,
    /// Software encoding was asked for.
    Forced,
}

impl FallbackReason {
    /// The reason's name in status reports.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::NoHardwareEncoder => "no_hardware_encoder",
            Self::SessionLimit => "session_limit",
            Self::HardwareRefused(_) => "hardware_refused",
            Self::NotD3d11Aware => "not_d3d11_aware",
            Self::ReorderedOutput => "reordered_output",
            Self::Forced => "forced",
        }
    }
}

/// The encoder a recording uses, for status reports.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EncoderStatus {
    /// Hardware or software.
    pub kind: EncoderKind,
    /// The encoder's name as the system lists it.
    pub name: String,
    /// Frames per second it encodes.
    pub fps: u32,
    /// Bits per second it aims for.
    pub bitrate: u32,
    /// Why it is software, when it is.
    pub fallback: Option<FallbackReason>,
    /// Settings the encoder refused, such as `b_frames`. The stream shows whether it behaves as
    /// asked anyway.
    pub refused_settings: Vec<String>,
}

#[cfg(test)]
mod tests;
