//! The capture state machine: what the capture loop observed at each tick in, events and a
//! decision to capture, pause or end out.

use crate::scale::Size;

/// Time a new picture size must hold before `capture_resized` reports it, in microseconds, so
/// dragging a window's edge gives one event, not one per frame.
pub const RESIZE_SETTLE_US: u64 = 500_000;

/// Why capture stopped taking pictures for a while. No picture of the paused stretch reaches
/// the recording, so a frozen or blank picture is never presented as live.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PauseReason {
    /// The target window is minimised.
    Minimised,
    /// The lock screen or a UAC prompt holds the screen (the secure desktop).
    SecureDesktop,
    /// The capture source was lost, as when a display changes mode, and is being reopened.
    DisplayChange,
    /// The target window asks to be left out of captures (`WDA_EXCLUDEFROMCAPTURE` or
    /// `WDA_MONITOR`), so capture would show black in its place.
    Excluded,
}

impl PauseReason {
    /// The reason's name on the timeline.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Minimised => "minimised",
            Self::SecureDesktop => "secure_desktop",
            Self::DisplayChange => "display_change",
            Self::Excluded => "excluded",
        }
    }
}

/// Why capture ended for good. Capture never moves on to another target after it ends.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EndReason {
    /// The target window closed or the target monitor was disconnected.
    TargetClosed,
    /// The target still exists but could not be captured again.
    SourceFailed,
    /// The encoder failed, so captured frames could no longer be kept.
    EncoderFailed,
    /// Capture stopped for another reason, such as its timer failing or its thread ending
    /// unexpectedly.
    CaptureFailed,
}

impl EndReason {
    /// The reason's name on the timeline.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::TargetClosed => "target_closed",
            Self::SourceFailed => "source_failed",
            Self::EncoderFailed => "encoder_failed",
            Self::CaptureFailed => "capture_failed",
        }
    }
}

/// What happened to capture.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaptureEventKind {
    /// Capture paused (`capture_paused`). A change of reason while paused is a new event.
    Paused(PauseReason),
    /// Capture took pictures again (`capture_resumed`).
    Resumed,
    /// Capture ended (`capture_ended`).
    Ended(EndReason),
    /// The target's picture changed size and kept the new size (`capture_resized`). Pictures
    /// keep the recording's size, with the target fitted inside it.
    Resized(Size),
    /// The number of windows on the target monitor that ask to be left out of captures changed
    /// (`capture_excluded`). Where they are, the recording shows what lies behind them, or
    /// black.
    ExcludedWindows(u32),
    /// The number of windows of excluded apps blacked out on the target monitor changed
    /// (`capture_blacked_out`).
    BlackedOut(u32),
}

impl CaptureEventKind {
    /// The event's kind on the timeline.
    pub fn name(&self) -> &'static str {
        match self {
            Self::Paused(_) => "capture_paused",
            Self::Resumed => "capture_resumed",
            Self::Ended(_) => "capture_ended",
            Self::Resized(_) => "capture_resized",
            Self::ExcludedWindows(_) => "capture_excluded",
            Self::BlackedOut(_) => "capture_blacked_out",
        }
    }
}

/// One event of a recording's capture.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CaptureEvent {
    /// When it was observed, on the recording clock.
    pub t_us: u64,
    /// What happened.
    pub kind: CaptureEventKind,
}

/// What the capture loop saw at one tick. Fields that do not apply to the target are false.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Observation {
    /// The target window closed, or the target monitor is gone.
    pub is_target_gone: bool,
    /// The source cannot be opened again although the target exists.
    pub has_source_failed: bool,
    /// The secure desktop (lock screen or UAC prompt) is showing.
    pub is_secure_desktop: bool,
    /// The source was lost and is being reopened.
    pub is_source_lost: bool,
    /// The target window is minimised.
    pub is_minimised: bool,
    /// The target window is excluded from capture.
    pub is_excluded: bool,
    /// Size of the newest picture the source delivered, if any.
    pub content_size: Option<Size>,
    /// Windows on the target monitor excluded from capture, when they were counted this tick.
    pub excluded_windows: Option<u32>,
    /// Windows of excluded apps blacked out on the target monitor, when counted this tick.
    pub blacked_out_windows: Option<u32>,
}

/// What the capture loop does after an observation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Verdict {
    /// Take a picture.
    Capture,
    /// Take no picture this tick.
    Pause,
    /// Stop capturing for good.
    End,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum State {
    Live,
    Paused(PauseReason),
    Ended,
}

/// Turns observations into events and verdicts. A pause lasts until every reason for it is
/// gone; an end is final.
#[derive(Debug)]
pub struct CaptureTracker {
    state: State,
    reported_size: Option<Size>,
    pending_size: Option<(Size, u64)>,
    excluded_windows: u32,
    blacked_out_windows: u32,
}

impl Default for CaptureTracker {
    fn default() -> Self {
        Self::new()
    }
}

impl CaptureTracker {
    /// A tracker for capture that has just started and is live.
    pub fn new() -> Self {
        Self {
            state: State::Live,
            reported_size: None,
            pending_size: None,
            excluded_windows: 0,
            blacked_out_windows: 0,
        }
    }

    /// Records what was seen at `t_us`, appends the events it causes to `events` and says what
    /// to do this tick.
    pub fn observe(
        &mut self,
        t_us: u64,
        observation: &Observation,
        events: &mut Vec<CaptureEvent>,
    ) -> Verdict {
        if self.state == State::Ended {
            return Verdict::End;
        }
        let mut push = |kind| events.push(CaptureEvent { t_us, kind });
        let end_reason = if observation.is_target_gone {
            Some(EndReason::TargetClosed)
        } else if observation.has_source_failed {
            Some(EndReason::SourceFailed)
        } else {
            None
        };
        if let Some(reason) = end_reason {
            self.state = State::Ended;
            push(CaptureEventKind::Ended(reason));
            return Verdict::End;
        }
        if let Some(count) = observation.excluded_windows
            && count != self.excluded_windows
        {
            self.excluded_windows = count;
            push(CaptureEventKind::ExcludedWindows(count));
        }
        if let Some(count) = observation.blacked_out_windows
            && count != self.blacked_out_windows
        {
            self.blacked_out_windows = count;
            push(CaptureEventKind::BlackedOut(count));
        }
        match (self.state, pause_reason(observation)) {
            (State::Paused(current), Some(reason)) => {
                if reason != current {
                    self.state = State::Paused(reason);
                    push(CaptureEventKind::Paused(reason));
                }
                return Verdict::Pause;
            }
            (_, Some(reason)) => {
                self.state = State::Paused(reason);
                self.pending_size = None;
                push(CaptureEventKind::Paused(reason));
                return Verdict::Pause;
            }
            (State::Paused(_), None) => {
                self.state = State::Live;
                push(CaptureEventKind::Resumed);
            }
            (_, None) => {}
        }
        if let Some(size) = observation.content_size
            && let Some(resized) = self.track_size(t_us, size)
        {
            push(CaptureEventKind::Resized(resized));
        }
        Verdict::Capture
    }

    /// Returns the new size once a change has held for `RESIZE_SETTLE_US`.
    fn track_size(&mut self, t_us: u64, size: Size) -> Option<Size> {
        let Some(reported) = self.reported_size else {
            self.reported_size = Some(size);
            return None;
        };
        if size == reported {
            self.pending_size = None;
            return None;
        }
        match self.pending_size {
            Some((pending, since_us)) if pending == size => {
                if t_us.saturating_sub(since_us) < RESIZE_SETTLE_US {
                    return None;
                }
                self.reported_size = Some(size);
                self.pending_size = None;
                Some(size)
            }
            _ => {
                self.pending_size = Some((size, t_us));
                None
            }
        }
    }
}

/// The reason to pause, the most specific first: the secure desktop hides everything, a lost
/// source gives no pictures, and a minimised or excluded window gives no useful ones.
fn pause_reason(observation: &Observation) -> Option<PauseReason> {
    if observation.is_secure_desktop {
        Some(PauseReason::SecureDesktop)
    } else if observation.is_source_lost {
        Some(PauseReason::DisplayChange)
    } else if observation.is_minimised {
        Some(PauseReason::Minimised)
    } else if observation.is_excluded {
        Some(PauseReason::Excluded)
    } else {
        None
    }
}

#[cfg(test)]
mod tests;
