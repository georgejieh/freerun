//! DXGI Desktop Duplication of one monitor.
//!
//! `AcquireNextFrame` is only called with a timeout of 0, and the capture loop's own timer does
//! the waiting. On Windows 10 19045 a call that waited was seen to hold the device's
//! multithread lock, which the encoder needs on the same device, and the encoder fell to half
//! the frame rate.

use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::Win32::Graphics::Dxgi::{
    DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO, IDXGIOutput1, IDXGIOutputDuplication,
};
use windows::core::Interface;

use super::{FrameHold, FrameSource, SourceError, SourceFrame};
use crate::platform::windows::gpu::{Gpu, texture_size};
use crate::platform::windows::timer::qpc_ticks_to_hns;
use crate::scale::Size;

/// A duplication of one monitor's desktop picture.
pub struct DxgiSource {
    duplication: IDXGIOutputDuplication,
    size: Size,
}

impl DxgiSource {
    /// Duplicates `output` on `gpu`, which must run on the output's adapter.
    pub fn open(gpu: &Gpu, output: &IDXGIOutput1) -> windows::core::Result<Self> {
        // SAFETY: the output and device are live; the duplication is released when dropped.
        let duplication = unsafe { output.DuplicateOutput(gpu.device()) }?;
        // SAFETY: GetDesc only reads the live duplication.
        let description = unsafe { duplication.GetDesc() };
        Ok(Self {
            duplication,
            size: Size::new(description.ModeDesc.Width, description.ModeDesc.Height),
        })
    }
}

impl FrameSource for DxgiSource {
    fn size(&self) -> Size {
        self.size
    }

    fn acquire(&mut self) -> Result<Option<SourceFrame>, SourceError> {
        let mut info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource = None;
        // SAFETY: the out pointers are valid locals; a timeout of 0 never waits; the previous
        // frame was released when its `SourceFrame` was dropped.
        match unsafe {
            self.duplication
                .AcquireNextFrame(0, &mut info, &mut resource)
        } {
            Ok(()) => {}
            Err(error) if error.code() == DXGI_ERROR_WAIT_TIMEOUT => return Ok(None),
            Err(error) => return Err(SourceError::Lost(error)),
        }
        // From here the frame is released when `hold` is dropped.
        let hold = FrameHold::Dxgi(self.duplication.clone());
        // A frame with no present time carries only a mouse pointer update.
        let Some(resource) = resource.filter(|_| info.LastPresentTime != 0) else {
            return Ok(None);
        };
        let texture: ID3D11Texture2D = resource.cast().map_err(SourceError::Lost)?;
        let content = texture_size(&texture);
        Ok(Some(SourceFrame {
            texture,
            content,
            present_hns: qpc_ticks_to_hns(info.LastPresentTime),
            _hold: hold,
        }))
    }

    fn discard(&mut self) {
        let _ = self.acquire();
    }
}
