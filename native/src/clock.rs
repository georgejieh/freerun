//! The recording clock: microseconds since a recording started, read from one monotonic source
//! that video capture and audio share.

use std::time::{Duration, Instant};

/// A monotonic time source. The time it gives never goes backwards.
pub trait TimeSource {
    /// Time since the source's own origin.
    fn elapsed(&self) -> Duration;
}

/// The system's monotonic clock (`QueryPerformanceCounter` on Windows), counted from when the
/// source was made.
#[derive(Debug, Clone, Copy)]
pub struct SystemSource {
    origin: Instant,
}

impl SystemSource {
    /// A source whose origin is now.
    pub fn new() -> Self {
        Self {
            origin: Instant::now(),
        }
    }
}

impl Default for SystemSource {
    fn default() -> Self {
        Self::new()
    }
}

impl TimeSource for SystemSource {
    fn elapsed(&self) -> Duration {
        self.origin.elapsed()
    }
}

/// One recording's clock. Clones share the same start, so the capture and audio threads each
/// hold one and stamp their data on the same timeline.
#[derive(Debug, Clone)]
pub struct RecordingClock<S = SystemSource> {
    source: S,
    start: Duration,
}

impl RecordingClock<SystemSource> {
    /// A clock on the system's monotonic clock whose zero is now.
    pub fn start() -> Self {
        Self::start_on(SystemSource::new())
    }
}

impl<S: TimeSource> RecordingClock<S> {
    /// A clock whose zero is the source's current time.
    pub fn start_on(source: S) -> Self {
        let start = source.elapsed();
        Self { source, start }
    }

    /// Microseconds since the recording started.
    pub fn now_us(&self) -> u64 {
        self.us_at(self.source.elapsed())
    }

    /// The recording time, in microseconds, of `at`, a time on the source's own timeline such
    /// as a capture timestamp. A time before the start gives 0.
    pub fn us_at(&self, at: Duration) -> u64 {
        u64::try_from(at.saturating_sub(self.start).as_micros()).unwrap_or(u64::MAX)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicU64, Ordering};

    use super::*;

    /// A source the test moves by hand, in microseconds.
    #[derive(Debug, Clone, Default)]
    struct ManualSource {
        now_us: Arc<AtomicU64>,
    }

    impl ManualSource {
        fn set_us(&self, now_us: u64) {
            self.now_us.store(now_us, Ordering::SeqCst);
        }
    }

    impl TimeSource for ManualSource {
        fn elapsed(&self) -> Duration {
            Duration::from_micros(self.now_us.load(Ordering::SeqCst))
        }
    }

    #[test]
    fn now_us_counts_from_the_start() {
        let source = ManualSource::default();
        source.set_us(5_000_000);
        let clock = RecordingClock::start_on(source.clone());
        assert_eq!(clock.now_us(), 0);
        source.set_us(5_250_000);
        assert_eq!(clock.now_us(), 250_000);
    }

    #[test]
    fn clones_share_the_start() {
        let source = ManualSource::default();
        source.set_us(1_000);
        let capture_clock = RecordingClock::start_on(source.clone());
        let audio_clock = capture_clock.clone();
        source.set_us(41_000);
        assert_eq!(capture_clock.now_us(), audio_clock.now_us());
        assert_eq!(audio_clock.now_us(), 40_000);
    }

    #[test]
    fn us_at_maps_source_times_and_clamps_before_the_start() {
        let source = ManualSource::default();
        source.set_us(2_000_000);
        let clock = RecordingClock::start_on(source);
        assert_eq!(clock.us_at(Duration::from_micros(2_033_333)), 33_333);
        assert_eq!(clock.us_at(Duration::from_micros(1_000_000)), 0);
    }

    #[test]
    fn system_clock_does_not_go_backwards() {
        let clock = RecordingClock::start();
        let first_us = clock.now_us();
        let second_us = clock.now_us();
        assert!(second_us >= first_us);
    }
}
