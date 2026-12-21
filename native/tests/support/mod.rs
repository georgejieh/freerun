//! Helpers for the Windows capture, encoder and audio tests: test windows, a sink that records
//! what capture hands it, ways to start a capture into it and wait on what it records, and tone
//! bursts played through the default output device.

#![allow(dead_code)]

pub mod pipe;
pub mod sink;
pub mod tone;
pub mod window;

use std::sync::Arc;
use std::time::Duration;

use freerund::capture::CaptureEventKind;
use freerund::clock::RecordingClock;
use freerund::platform::windows::capture::{Capture, CaptureOptions, CaptureTarget};
use sink::{Recorded, Recording, RecordingSink};
use window::{TestWindow, WindowSpec};

/// Longest wait for capture to deliver what a test expects.
pub const WAIT: Duration = Duration::from_secs(5);

pub fn start(
    target: CaptureTarget,
    options: CaptureOptions,
    reads_luma: bool,
) -> (Capture<RecordingSink>, Arc<Recording>) {
    let (sink, recording) = RecordingSink::new(reads_luma);
    let capture = Capture::start(target, options, RecordingClock::start(), move |_, _| {
        Ok(sink)
    })
    .expect("capture starts");
    (capture, recording)
}

pub fn window(left: i32, top: i32, width: i32, height: i32, color: u32) -> TestWindow {
    TestWindow::open(WindowSpec {
        left,
        top,
        width,
        height,
        color,
        is_topmost: false,
    })
}

pub fn frames_after(recorded: &Recorded, count: usize) -> Option<usize> {
    (recorded.frames.len() >= count).then_some(recorded.frames.len())
}

pub fn event_time(recorded: &Recorded, kind: CaptureEventKind) -> Option<u64> {
    recorded
        .events
        .iter()
        .find(|event| event.kind == kind)
        .map(|event| event.t_us)
}
