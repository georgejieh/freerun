//! A sink that records what capture hands it, for tests to wait on and inspect.

use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use std::sync::atomic::{AtomicBool, Ordering};

use freerund::capture::CaptureEvent;
use freerund::platform::windows::capture::{FrameSink, ScaledFrame, SlotLease};
use freerund::platform::windows::gpu::Gpu;
use freerund::scale::Size;
use windows::Win32::Graphics::Direct3D11::{D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_NV12;

/// What the sink kept of one picture.
#[derive(Debug, Clone)]
pub struct FrameRecord {
    pub t_us: u64,
    pub size: Size,
    pub source_size: Size,
    pub change_score: f32,
    pub is_repeat: bool,
    pub is_restart: bool,
    pub thumbnail: Vec<u8>,
    /// The NV12 luma plane, row by row without padding, when the sink reads pictures back.
    pub luma: Option<Vec<u8>>,
}

/// Everything recorded so far.
#[derive(Debug, Default)]
pub struct Recorded {
    pub frames: Vec<FrameRecord>,
    pub events: Vec<CaptureEvent>,
}

/// The shared record and the condition tests wait on.
#[derive(Debug, Default)]
pub struct Recording {
    recorded: Mutex<Recorded>,
    changed: Condvar,
}

impl Recording {
    /// The record as it stands.
    pub fn lock(&self) -> MutexGuard<'_, Recorded> {
        self.recorded.lock().expect("the record lock")
    }

    /// Waits until `check` returns `Some`, or panics naming `what` after `timeout`.
    pub fn wait_for<T>(
        &self,
        what: &str,
        timeout: Duration,
        mut check: impl FnMut(&Recorded) -> Option<T>,
    ) -> T {
        let deadline = Instant::now() + timeout;
        let mut recorded = self.lock();
        loop {
            if let Some(value) = check(&recorded) {
                return value;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            assert!(
                !remaining.is_zero(),
                "timed out waiting for {what}: {:?}",
                recorded.events
            );
            recorded = self
                .changed
                .wait_timeout(recorded, remaining)
                .expect("the record lock")
                .0;
        }
    }
}

/// The leases of the pictures a sink keeps while `hold` is set, as an encoder that falls behind
/// keeps them.
#[derive(Debug, Default)]
pub struct Holding {
    pub hold: AtomicBool,
    pub leases: Mutex<Vec<SlotLease>>,
}

/// A sink that records pictures and events into a shared `Recording`.
pub struct RecordingSink {
    recording: Arc<Recording>,
    reads_luma: bool,
    holding: Option<Arc<Holding>>,
}

impl RecordingSink {
    /// A sink and the record it writes. With `reads_luma`, each picture's luma plane is read
    /// back from the GPU.
    pub fn new(reads_luma: bool) -> (Self, Arc<Recording>) {
        let recording = Arc::new(Recording::default());
        (
            Self {
                recording: Arc::clone(&recording),
                reads_luma,
                holding: None,
            },
            recording,
        )
    }

    /// The sink, keeping the leases of its pictures in `holding` while it says so.
    pub fn holding(mut self, holding: Arc<Holding>) -> Self {
        self.holding = Some(holding);
        self
    }
}

impl FrameSink for RecordingSink {
    fn frame(&mut self, gpu: &Gpu, frame: ScaledFrame<'_>) {
        let luma = self
            .reads_luma
            .then(|| read_luma(gpu, frame.texture, frame.size));
        let record = FrameRecord {
            t_us: frame.t_us,
            size: frame.size,
            source_size: frame.source_size,
            change_score: frame.change_score,
            is_repeat: frame.is_repeat,
            is_restart: frame.is_restart,
            thumbnail: frame.thumbnail.to_vec(),
            luma,
        };
        if let Some(holding) = &self.holding
            && holding.hold.load(Ordering::Acquire)
        {
            holding
                .leases
                .lock()
                .expect("the lease lock")
                .push(frame.lease);
        }
        self.recording.lock().frames.push(record);
        self.recording.changed.notify_all();
    }

    fn event(&mut self, event: CaptureEvent) {
        self.recording.lock().events.push(event);
        self.recording.changed.notify_all();
    }
}

/// Copies an NV12 texture to the CPU and returns its luma plane.
fn read_luma(
    gpu: &Gpu,
    texture: &windows::Win32::Graphics::Direct3D11::ID3D11Texture2D,
    size: Size,
) -> Vec<u8> {
    let staging = gpu
        .staging(size, DXGI_FORMAT_NV12)
        .expect("a staging texture");
    let width = size.width as usize;
    let height = size.height as usize;
    let mut luma = vec![0; width * height];
    // SAFETY: both textures are live NV12 textures of `size`; the mapped rows are read only
    // up to `width` bytes and only while mapped.
    unsafe {
        gpu.context().CopyResource(&staging, texture);
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        gpu.context()
            .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
            .expect("the staging texture maps");
        let base = mapped.pData.cast::<u8>();
        for (row, out) in luma.chunks_exact_mut(width).enumerate() {
            let line = std::slice::from_raw_parts(base.add(row * mapped.RowPitch as usize), width);
            out.copy_from_slice(line);
        }
        gpu.context().Unmap(&staging, 0);
    }
    luma
}
