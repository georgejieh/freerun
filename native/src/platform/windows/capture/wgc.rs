//! Windows Graphics Capture: one window's own picture, which no other window covers, or one
//! monitor.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use windows::Foundation::Metadata::ApiInformation;
use windows::Foundation::TypedEventHandler;
use windows::Graphics::Capture::{
    Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{E_INVALIDARG, HWND};
use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::Graphics::Gdi::HMONITOR;
use windows::Win32::System::WinRT::Direct3D11::{
    CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess,
};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::WindowsAndMessaging::IsWindow;
use windows::core::{HSTRING, IInspectable, Interface};

use super::{FrameHold, FrameSource, SourceError, SourceFrame};
use crate::platform::windows::gpu::{Gpu, texture_size};
use crate::scale::Size;

/// Longest wait for Windows to accept a new window for capture.
const NEW_WINDOW_WAIT: Duration = Duration::from_secs(2);
/// Time between attempts to open a new window.
const NEW_WINDOW_RETRY: Duration = Duration::from_millis(25);
/// Buffers in the frame pool. Two let capture deliver one picture while the next is drawn.
const BUFFERS: i32 = 2;
const PIXEL_FORMAT: DirectXPixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;

/// A running capture session of one window or monitor.
pub struct WgcSource {
    item: GraphicsCaptureItem,
    device: IDirect3DDevice,
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    pool_size: SizeInt32,
    is_closed: Arc<AtomicBool>,
    closed_token: i64,
}

impl WgcSource {
    /// Whether this Windows has the setting that asks it to capture without drawing a border
    /// around the target (`GraphicsCaptureSession.IsBorderRequired`, build 20348 and later).
    /// Windows may still ignore the request.
    pub fn has_border_setting() -> bool {
        ApiInformation::IsPropertyPresent(
            &HSTRING::from("Windows.Graphics.Capture.GraphicsCaptureSession"),
            &HSTRING::from("IsBorderRequired"),
        )
        .unwrap_or(false)
    }

    /// Captures `window`. Windows draws its capture border around it.
    ///
    /// On Windows 10 19045, `CreateForWindow` was seen to fail with `E_INVALIDARG` for a few
    /// hundred milliseconds after a program showed a new window, likely until Windows had
    /// composed it, so that refusal is retried for up to `NEW_WINDOW_WAIT` while the window
    /// exists.
    pub fn for_window(gpu: &Gpu, window: HWND) -> windows::core::Result<Self> {
        let interop = windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()?;
        let deadline = Instant::now() + NEW_WINDOW_WAIT;
        let item = loop {
            // SAFETY: CreateForWindow only reads the handle's value. A handle Windows reused
            // names another window; the capture loop's `WindowProbe` keeps the handle with the
            // process id it had at start and ends capture when they no longer match.
            match unsafe { interop.CreateForWindow::<GraphicsCaptureItem>(window) } {
                Ok(item) => break item,
                Err(error)
                    if error.code() == E_INVALIDARG
                        && Instant::now() < deadline
                        // SAFETY: IsWindow only reads the handle's value.
                        && unsafe { IsWindow(Some(window)) }.as_bool() =>
                {
                    std::thread::sleep(NEW_WINDOW_RETRY);
                }
                Err(error) => return Err(error),
            }
        };
        Self::open(gpu, item, false)
    }

    /// Captures `monitor`, asking Windows to leave out the capture border where
    /// `has_border_setting` says it can be asked.
    pub fn for_monitor(gpu: &Gpu, monitor: HMONITOR) -> windows::core::Result<Self> {
        let interop = windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()?;
        // SAFETY: CreateForMonitor only reads the handle's value.
        let item = unsafe { interop.CreateForMonitor::<GraphicsCaptureItem>(monitor) }?;
        Self::open(gpu, item, true)
    }

    fn open(
        gpu: &Gpu,
        item: GraphicsCaptureItem,
        hide_border: bool,
    ) -> windows::core::Result<Self> {
        let dxgi_device: IDXGIDevice = gpu.device().cast()?;
        // SAFETY: the DXGI device is live; the call wraps it for WinRT.
        let inspectable: IInspectable =
            unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi_device) }?;
        let device: IDirect3DDevice = inspectable.cast()?;
        let pool_size = item.Size()?;
        let pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
            &device,
            PIXEL_FORMAT,
            BUFFERS,
            pool_size,
        )?;
        let session = pool.CreateCaptureSession(&item)?;
        if hide_border && Self::has_border_setting() {
            // Windows may refuse or ignore the request; the border then stays, which costs
            // nothing but its look.
            let _ = session.SetIsBorderRequired(false);
        }
        let is_closed = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&is_closed);
        let closed_token = item.Closed(
            &TypedEventHandler::<GraphicsCaptureItem, IInspectable>::new(move |_, _| {
                flag.store(true, Ordering::Release);
                Ok(())
            }),
        )?;
        session.StartCapture()?;
        Ok(Self {
            item,
            device,
            pool,
            session,
            pool_size,
            is_closed,
            closed_token,
        })
    }

    /// Takes the newest frame in the pool, closing older ones, or `None` when the pool is empty.
    fn newest_frame(
        &self,
    ) -> Result<Option<windows::Graphics::Capture::Direct3D11CaptureFrame>, SourceError> {
        let mut newest = None;
        loop {
            match self.pool.TryGetNextFrame() {
                Ok(frame) => {
                    if let Some(older) = newest.replace(frame) {
                        let _ = older.Close();
                    }
                }
                // A null frame, reported as an error with no code, means the pool is empty.
                Err(error) if error.code().is_ok() => return Ok(newest),
                Err(error) => return Err(SourceError::Lost(error)),
            }
        }
    }
}

impl FrameSource for WgcSource {
    fn size(&self) -> Size {
        size_of(self.pool_size)
    }

    fn is_closed(&self) -> bool {
        self.is_closed.load(Ordering::Acquire)
    }

    fn acquire(&mut self) -> Result<Option<SourceFrame>, SourceError> {
        let Some(frame) = self.newest_frame()? else {
            return Ok(None);
        };
        let content = frame.ContentSize().map_err(SourceError::Lost)?;
        let present_hns = frame
            .SystemRelativeTime()
            .map_err(SourceError::Lost)?
            .Duration;
        let access: IDirect3DDxgiInterfaceAccess = frame
            .Surface()
            .and_then(|surface| surface.cast())
            .map_err(SourceError::Lost)?;
        // SAFETY: the surface of a live frame wraps a D3D11 texture.
        let texture: ID3D11Texture2D =
            unsafe { access.GetInterface() }.map_err(SourceError::Lost)?;
        if content != self.pool_size && content.Width > 0 && content.Height > 0 {
            // Later frames get buffers of the new size; this one is cut to what it holds.
            self.pool
                .Recreate(&self.device, PIXEL_FORMAT, BUFFERS, content)
                .map_err(SourceError::Lost)?;
            self.pool_size = content;
        }
        let surface = texture_size(&texture);
        let content = size_of(content);
        Ok(Some(SourceFrame {
            texture,
            content: Size::new(
                content.width.min(surface.width),
                content.height.min(surface.height),
            ),
            present_hns,
            _hold: FrameHold::Wgc(frame),
        }))
    }

    fn discard(&mut self) {
        if let Ok(Some(frame)) = self.newest_frame() {
            let _ = frame.Close();
        }
    }
}

impl Drop for WgcSource {
    fn drop(&mut self) {
        let _ = self.item.RemoveClosed(self.closed_token);
        let _ = self.session.Close();
        let _ = self.pool.Close();
    }
}

fn size_of(size: SizeInt32) -> Size {
    Size::new(
        u32::try_from(size.Width).unwrap_or(0),
        u32::try_from(size.Height).unwrap_or(0),
    )
}
