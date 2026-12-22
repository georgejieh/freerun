//! Screen and window capture on Windows.
//!
//! A capture thread takes a picture at each tick of its frame rate from a `FrameSource`
//! (Windows Graphics Capture or DXGI Desktop Duplication), scales it on the GPU to an NV12
//! picture of the read size and a 64x36 thumbnail, scores the change against the picture before,
//! and hands both to a `FrameSink` with the capture events of `crate::capture`. When the source
//! delivered nothing new since the last tick, the screen did not change, and the last picture is
//! handed over again, so the recording advances at a steady rate.

mod blackout;
mod dxgi;
mod pointer;
mod pool;
mod probe;
mod run;
mod scaler;
mod target;
mod wgc;

use std::ffi::c_void;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc;
use std::thread::JoinHandle;

use thiserror::Error;
use windows::Graphics::Capture::Direct3D11CaptureFrame;
use windows::Win32::Foundation::{HWND, RECT};
use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::Win32::Graphics::Dxgi::IDXGIOutputDuplication;
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext,
};

pub use blackout::{RESCAN_INTERVAL, process_image_name, window_image_name};
pub use pool::{POOL_SLOTS, SlotLease};

use super::gpu::Gpu;
use super::timer::StopSignal;
use crate::capture::{CaptureEvent, SourceMethod};
use crate::change::{ChangeError, Thumbnail};
use crate::clock::RecordingClock;
use crate::exclusion::ExcludedApps;
use crate::scale::{READ_LONG_EDGE, ScaleError, Size};
use crate::screen::{AreaKind, ScreenArea};

/// The default capture rate, in pictures per second.
pub const DEFAULT_FPS: u32 = 30;

/// What a recording captures.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaptureTarget {
    /// A monitor: 0 is the primary monitor, the others follow in the order DXGI lists them.
    Monitor(usize),
    /// A window, by its handle's value.
    Window(isize),
}

/// How a capture runs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CaptureOptions {
    /// Pictures per second.
    pub fps: u32,
    /// Long edge of the scaled pictures, in pixels.
    pub long_edge: u32,
    /// The only method to use, or `None` for the target's methods in order.
    pub method: Option<SourceMethod>,
    /// The apps whose windows a monitor capture blacks out.
    pub excluded_apps: Arc<ExcludedApps>,
}

impl Default for CaptureOptions {
    fn default() -> Self {
        Self {
            fps: DEFAULT_FPS,
            long_edge: READ_LONG_EDGE,
            method: None,
            excluded_apps: Arc::default(),
        }
    }
}

/// What a capture opened.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CaptureInfo {
    /// The method in use when capture started.
    pub method: SourceMethod,
    /// Size of the target's picture when capture started.
    pub source_size: Size,
    /// Size of the scaled pictures.
    pub read_size: Size,
    /// Pictures per second.
    pub fps: u32,
}

/// Counts of pictures since capture started.
#[derive(Debug, Default)]
pub struct CaptureCounters {
    /// New pictures handed to the sink.
    pub captured: AtomicU64,
    /// Pictures handed over again because the screen did not change.
    pub repeated: AtomicU64,
    /// Pictures dropped because every NV12 slot was held.
    pub dropped: AtomicU64,
    /// Pictures handed over with windows of excluded apps blacked out.
    pub blacked_out: AtomicU64,
    /// Windows of excluded apps blacked out in the newest picture.
    pub blacked_out_windows: AtomicU64,
}

impl CaptureCounters {
    fn add(counter: &AtomicU64) {
        counter.fetch_add(1, Ordering::Relaxed);
    }
}

/// One picture scaled for the encoder, lent to the sink on the capture thread.
#[derive(Debug)]
pub struct ScaledFrame<'a> {
    /// Capture time on the recording clock: when the picture was presented, or the tick time
    /// for a repeated picture.
    pub t_us: u64,
    /// The performance counter, in 100 ns units, when the capture loop took the picture.
    pub taken_hns: i64,
    /// The NV12 texture holding the picture, of `size`.
    pub texture: &'a ID3D11Texture2D,
    /// The slot of `texture`; it stays out of use until the lease is dropped.
    pub lease: SlotLease,
    /// Size of the scaled picture.
    pub size: Size,
    /// Size of the target's picture it was scaled from.
    pub source_size: Size,
    /// Change score against the picture handed over before it.
    pub change_score: f32,
    /// Whether the picture repeats the one before because the screen did not change.
    pub is_repeat: bool,
    /// Whether the picture is the first after a pause, or the first of the capture.
    pub is_restart: bool,
    /// Luma of the picture's 64x36 thumbnail.
    pub thumbnail: &'a Thumbnail,
}

/// Where scaled pictures and capture events go. Every call comes from the capture thread.
pub trait FrameSink {
    /// Takes one picture. Keeping `frame.lease` keeps the texture unchanged.
    fn frame(&mut self, gpu: &Gpu, frame: ScaledFrame<'_>);
    /// Takes one capture event.
    fn event(&mut self, event: CaptureEvent);
    /// Whether the sink can take no more frames, as when its encoder failed. Capture then ends
    /// at the next tick; the sink reports why.
    fn is_closed(&self) -> bool {
        false
    }
}

/// What a capture failed at.
#[derive(Debug, Error)]
pub enum CaptureError {
    /// A Windows call failed.
    #[error("windows: {0}")]
    Windows(#[from] windows::core::Error),
    /// A thread or timer could not be made.
    #[error("system: {0}")]
    Io(#[from] std::io::Error),
    /// The target's size cannot be scaled.
    #[error("scale: {0}")]
    Scale(#[from] ScaleError),
    /// A thumbnail could not be read.
    #[error("thumbnail: {0}")]
    Thumbnail(#[from] ChangeError),
    /// The frame rate is zero or above the highest accepted.
    #[error("frame rate {0} is out of range")]
    InvalidFps(u32),
    /// No monitor has this index.
    #[error("no monitor {0}")]
    NoMonitor(usize),
    /// The window does not exist.
    #[error("no window {0:#x}")]
    NoWindow(isize),
    /// The method cannot capture this kind of target.
    #[error("{0} cannot capture a single window")]
    MethodNotForWindows(&'static str),
    /// Every method failed to open the target.
    #[error("the target could not be captured: {0}")]
    Unavailable(String),
    /// A pool slot has no output view.
    #[error("no output view for slot {0}")]
    NoSlot(usize),
    /// The video processor gave no view.
    #[error("the video processor gave no view")]
    NoView,
    /// The sink could not be made.
    #[error("sink: {0}")]
    Sink(String),
    /// The capture thread ended without a result.
    #[error("the capture thread stopped unexpectedly")]
    ThreadLost,
}

/// A source failure.
#[derive(Debug, Error)]
pub enum SourceError {
    /// The source stopped delivering and has to be opened again.
    #[error("capture source lost: {0}")]
    Lost(windows::core::Error),
}

/// What keeps a source's picture valid; dropping it gives the picture back to the source.
enum FrameHold {
    Wgc(Direct3D11CaptureFrame),
    Dxgi(IDXGIOutputDuplication),
}

impl Drop for FrameHold {
    fn drop(&mut self) {
        match self {
            Self::Wgc(frame) => {
                let _ = frame.Close();
            }
            // SAFETY: a Dxgi hold is made only after a successful AcquireNextFrame, so this
            // releases exactly that frame.
            Self::Dxgi(duplication) => unsafe {
                let _ = duplication.ReleaseFrame();
            },
        }
    }
}

/// One picture from a source: the top-left `content` of `texture`, valid until dropped.
pub struct SourceFrame {
    texture: ID3D11Texture2D,
    content: Size,
    /// When the picture was presented, on the performance counter in 100 ns units.
    present_hns: i64,
    // Declared last so the texture reference is released before the frame is given back.
    _hold: FrameHold,
}

/// A way of taking pictures of one target.
pub trait FrameSource {
    /// Size of the target's picture.
    fn size(&self) -> Size;
    /// Whether the source reported that its target closed.
    fn is_closed(&self) -> bool {
        false
    }
    /// The newest picture delivered since the last call, or `None` when nothing changed.
    fn acquire(&mut self) -> Result<Option<SourceFrame>, SourceError>;
    /// Gives back any delivered picture unread, so a paused capture shows nothing stale later.
    fn discard(&mut self);
}

/// A running capture. Dropping it stops the capture thread.
pub struct Capture<S: FrameSink + Send + 'static> {
    info: CaptureInfo,
    counters: Arc<CaptureCounters>,
    stop: Arc<StopSignal>,
    thread: Option<JoinHandle<Option<S>>>,
}

impl<S: FrameSink + Send + 'static> Capture<S> {
    /// Opens `target` and starts capturing it on a new thread, stamping pictures with `clock`.
    ///
    /// `make_sink` runs on the capture thread once the target is open, with the device and the
    /// sizes, and returns the sink. This call returns once capture runs or has failed to start.
    pub fn start<F>(
        target: CaptureTarget,
        options: CaptureOptions,
        clock: RecordingClock,
        make_sink: F,
    ) -> Result<Self, CaptureError>
    where
        F: FnOnce(&Gpu, &CaptureInfo) -> Result<S, CaptureError> + Send + 'static,
    {
        let stop = Arc::new(StopSignal::new()?);
        let counters = Arc::new(CaptureCounters::default());
        let (started_sender, started) = mpsc::sync_channel(1);
        let thread = std::thread::Builder::new()
            .name("freerund-capture".into())
            .spawn({
                let stop = Arc::clone(&stop);
                let counters = Arc::clone(&counters);
                move || {
                    run::capture_thread(
                        target,
                        options,
                        clock,
                        make_sink,
                        &stop,
                        counters,
                        &started_sender,
                    )
                }
            })?;
        match started.recv() {
            Ok(Ok(info)) => Ok(Self {
                info,
                counters,
                stop,
                thread: Some(thread),
            }),
            Ok(Err(error)) => {
                let _ = thread.join();
                Err(error)
            }
            Err(_) => {
                let _ = thread.join();
                Err(CaptureError::ThreadLost)
            }
        }
    }

    /// What the capture opened.
    pub fn info(&self) -> &CaptureInfo {
        &self.info
    }

    /// Counts of pictures so far.
    pub fn counters(&self) -> &CaptureCounters {
        &self.counters
    }

    /// Whether capture has ended by itself, as when the target closed.
    pub fn is_finished(&self) -> bool {
        self.thread.as_ref().is_none_or(JoinHandle::is_finished)
    }

    /// Asks the capture thread to stop taking pictures, without waiting for it.
    pub fn signal_stop(&self) {
        self.stop.stop();
    }

    /// Stops capture and returns the sink.
    pub fn stop(mut self) -> Result<S, CaptureError> {
        self.stop.stop();
        let thread = self.thread.take().ok_or(CaptureError::ThreadLost)?;
        thread.join().ok().flatten().ok_or(CaptureError::ThreadLost)
    }
}

impl<S: FrameSink + Send + 'static> Drop for Capture<S> {
    fn drop(&mut self) {
        self.stop.stop();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

/// Asks for per-monitor (v2) DPI awareness. Desktop coordinates are physical pixels, the
/// pixels capture takes, only when the process is per-monitor aware. The call fails when the
/// awareness was set before, for example by a manifest, and the process keeps what it had.
/// Scaling other than 100% is untested.
pub fn use_physical_pixels() -> windows::core::Result<()> {
    // SAFETY: the context is one of the predefined values.
    unsafe { SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) }
}

/// The area monitor `index` covers on the desktop.
pub fn monitor_area(index: usize) -> Result<ScreenArea, CaptureError> {
    let monitor = probe::monitors()?
        .into_iter()
        .nth(index)
        .ok_or(CaptureError::NoMonitor(index))?;
    Ok(area_of(AreaKind::Monitor, monitor.rect))
}

/// The area window `handle`'s frame covers now (`DWMWA_EXTENDED_FRAME_BOUNDS`), or `None`
/// when Windows does not say. That these bounds equal what Windows Graphics Capture takes is
/// an assumption of the mapping, checked only for a borderless test window.
pub fn window_area(handle: isize) -> Option<ScreenArea> {
    probe::window_frame(HWND(handle as *mut c_void))
        .map(|rect| area_of(AreaKind::WindowFrame, rect))
}

fn area_of(kind: AreaKind, rect: RECT) -> ScreenArea {
    ScreenArea {
        kind,
        x: rect.left,
        y: rect.top,
        width: rect.right.saturating_sub(rect.left).max(0) as u32,
        height: rect.bottom.saturating_sub(rect.top).max(0) as u32,
    }
}

/// The monitors capture can open, by `CaptureTarget::Monitor` index: their device names.
pub fn monitor_names() -> Result<Vec<String>, CaptureError> {
    Ok(probe::monitors()?
        .into_iter()
        .map(|monitor| monitor.device_name)
        .collect())
}
