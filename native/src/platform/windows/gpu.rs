//! The Direct3D 11 device that capture, scaling and the encoder of one recording share.

use windows::Win32::Foundation::{HMODULE, LUID};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_UNKNOWN};
use windows::Win32::Graphics::Direct3D11::{
    D3D11_BIND_FLAG, D3D11_BIND_RENDER_TARGET, D3D11_CPU_ACCESS_READ,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_CREATE_DEVICE_VIDEO_SUPPORT, D3D11_SDK_VERSION,
    D3D11_TEXTURE2D_DESC, D3D11_USAGE, D3D11_USAGE_DEFAULT, D3D11_USAGE_STAGING, D3D11CreateDevice,
    ID3D11Device, ID3D11DeviceContext, ID3D11Multithread, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::{IDXGIAdapter, IDXGIAdapter1, IDXGIDevice};
use windows::core::{Interface, Result};

use crate::scale::Size;

/// A Direct3D 11 device with video support and its immediate context. The context is
/// multithread-protected, because Media Foundation uses the device from its own threads.
#[derive(Debug, Clone)]
pub struct Gpu {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
}

impl Gpu {
    /// A device on `adapter`, or on the default hardware adapter when `None`.
    pub fn new(adapter: Option<&IDXGIAdapter1>) -> Result<Self> {
        let adapter: Option<IDXGIAdapter> = adapter.map(Interface::cast).transpose()?;
        // An explicit adapter needs the unknown driver type; the default needs hardware.
        let driver_type = if adapter.is_some() {
            D3D_DRIVER_TYPE_UNKNOWN
        } else {
            D3D_DRIVER_TYPE_HARDWARE
        };
        let mut device = None;
        let mut context = None;
        // SAFETY: the out pointers are valid locals; the adapter, when given, is a live
        // interface.
        unsafe {
            D3D11CreateDevice(
                adapter.as_ref(),
                driver_type,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )?;
        }
        let (Some(device), Some(context)) = (device, context) else {
            return Err(windows::core::Error::from(
                windows::Win32::Foundation::E_POINTER,
            ));
        };
        let multithread: ID3D11Multithread = context.cast()?;
        // SAFETY: the context is live; turning protection on has no other precondition.
        unsafe {
            let _ = multithread.SetMultithreadProtected(true);
        }
        Ok(Self { device, context })
    }

    /// The device.
    pub fn device(&self) -> &ID3D11Device {
        &self.device
    }

    /// The immediate context.
    pub fn context(&self) -> &ID3D11DeviceContext {
        &self.context
    }

    /// The locally unique id of the adapter the device runs on.
    pub fn adapter_luid(&self) -> Result<LUID> {
        let dxgi_device: IDXGIDevice = self.device.cast()?;
        // SAFETY: both calls only read from live interfaces.
        let description = unsafe { dxgi_device.GetAdapter()?.GetDesc()? };
        Ok(description.AdapterLuid)
    }

    /// A texture the GPU writes to through a render target or video processor output view.
    pub fn render_target(&self, size: Size, format: DXGI_FORMAT) -> Result<ID3D11Texture2D> {
        self.texture(
            size,
            format,
            D3D11_USAGE_DEFAULT,
            D3D11_BIND_RENDER_TARGET,
            0,
        )
    }

    /// A texture the CPU reads after copying a GPU texture into it.
    pub fn staging(&self, size: Size, format: DXGI_FORMAT) -> Result<ID3D11Texture2D> {
        self.texture(
            size,
            format,
            D3D11_USAGE_STAGING,
            D3D11_BIND_FLAG(0),
            D3D11_CPU_ACCESS_READ.0 as u32,
        )
    }

    fn texture(
        &self,
        size: Size,
        format: DXGI_FORMAT,
        usage: D3D11_USAGE,
        bind: D3D11_BIND_FLAG,
        cpu_access: u32,
    ) -> Result<ID3D11Texture2D> {
        let description = D3D11_TEXTURE2D_DESC {
            Width: size.width,
            Height: size.height,
            MipLevels: 1,
            ArraySize: 1,
            Format: format,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: usage,
            BindFlags: bind.0 as u32,
            CPUAccessFlags: cpu_access,
            MiscFlags: 0,
        };
        let mut texture = None;
        // SAFETY: the description and the out pointer are valid locals.
        unsafe {
            self.device
                .CreateTexture2D(&description, None, Some(&mut texture))?;
        }
        texture.ok_or_else(|| windows::core::Error::from(windows::Win32::Foundation::E_POINTER))
    }
}

/// The size of a 2D texture.
pub fn texture_size(texture: &ID3D11Texture2D) -> Size {
    let mut description = D3D11_TEXTURE2D_DESC::default();
    // SAFETY: GetDesc writes the description into a valid local.
    unsafe { texture.GetDesc(&mut description) };
    Size::new(description.Width, description.Height)
}
