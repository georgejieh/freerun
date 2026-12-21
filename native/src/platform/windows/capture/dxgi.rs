//! DXGI Desktop Duplication of one monitor.
//!
//! `AcquireNextFrame` is only called with a timeout of 0, and the capture loop's own timer does
//! the waiting. On Windows 10 19045 a call that waited was seen to hold the device's
//! multithread lock, which the encoder needs on the same device, and the encoder fell to half
//! the frame rate.
//!
//! Duplication reports the mouse pointer apart from the desktop picture, so the source keeps
//! its own copy of the picture and draws the pointer into it. A frame that only moved the
//! pointer can come without a picture, and is drawn on the copy kept from the frame before.
//! The pointer is drawn on the CPU: the few pixels under it are read back, combined with the
//! shape, and written into the copy, after what was under the pointer drawn before is put back.

use windows::Win32::Foundation::POINT;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_BOX, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM;
use windows::Win32::Graphics::Dxgi::{
    DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO, DXGI_OUTDUPL_POINTER_SHAPE_INFO,
    IDXGIOutput1, IDXGIOutputDuplication,
};
use windows::core::Interface;

use super::pointer::{Clip, PointerShape, clip};
use super::{FrameHold, FrameSource, SourceError, SourceFrame};
use crate::platform::windows::gpu::{Gpu, texture_size};
use crate::platform::windows::timer::{qpc_now_hns, qpc_ticks_to_hns};
use crate::scale::Size;

/// A duplication of one monitor's desktop picture.
pub struct DxgiSource {
    duplication: IDXGIOutputDuplication,
    gpu: Gpu,
    size: Size,
    /// The newest desktop picture, with the pointer drawn as `drawn` says.
    desktop: Option<ID3D11Texture2D>,
    pointer: Pointer,
}

/// The pointer as duplication last reported it, and what of it is drawn in the copy.
#[derive(Default)]
struct Pointer {
    position: POINT,
    is_visible: bool,
    shape: Option<PointerShape>,
    /// Counts the shapes received, so a new shape of the same size tells as a change.
    shape_number: u64,
    buffer: Vec<u8>,
    /// A CPU-readable texture of the shape's size, for the pixels under the pointer.
    staging: Option<(Size, ID3D11Texture2D)>,
    drawn: Option<Drawn>,
}

/// A pointer drawn in the desktop copy, and the pixels it covers.
struct Drawn {
    position: POINT,
    shape_number: u64,
    clip: Clip,
    /// The covered pixels as they were, `clip.on_output.width * 4` bytes per row.
    under: Vec<u8>,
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
            gpu: gpu.clone(),
            size: Size::new(description.ModeDesc.Width, description.ModeDesc.Height),
            desktop: None,
            pointer: Pointer::default(),
        })
    }

    /// Reads the pointer's state from a frame, before the frame is released.
    fn read_pointer(&mut self, info: &DXGI_OUTDUPL_FRAME_INFO) {
        if info.LastMouseUpdateTime != 0 {
            self.pointer.position = info.PointerPosition.Position;
            self.pointer.is_visible = info.PointerPosition.Visible.as_bool();
        }
        let length = info.PointerShapeBufferSize;
        if length == 0 {
            return;
        }
        let buffer = &mut self.pointer.buffer;
        buffer.resize(length as usize, 0);
        let mut required = 0;
        let mut shape_info = DXGI_OUTDUPL_POINTER_SHAPE_INFO::default();
        // SAFETY: the buffer holds `length` writable bytes; the frame is still acquired.
        let read = unsafe {
            self.duplication.GetFramePointerShape(
                length,
                buffer.as_mut_ptr().cast(),
                &mut required,
                &mut shape_info,
            )
        };
        // A shape that cannot be read leaves the pointer undrawn rather than drawn stale.
        self.pointer.shape = read.ok().and_then(|()| {
            PointerShape::decode(
                shape_info.Type,
                shape_info.Width,
                shape_info.Height,
                shape_info.Pitch,
                buffer,
            )
        });
        self.pointer.shape_number += 1;
    }

    /// The desktop copy for a new picture of `size`, made again when the size changed.
    fn desktop_for(&mut self, size: Size) -> windows::core::Result<ID3D11Texture2D> {
        if let Some(desktop) = self
            .desktop
            .as_ref()
            .filter(|desktop| texture_size(desktop) == size)
        {
            return Ok(desktop.clone());
        }
        // Duplication always delivers B8G8R8A8_UNORM pictures.
        let desktop = self.gpu.render_target(size, DXGI_FORMAT_B8G8R8A8_UNORM)?;
        self.desktop = Some(desktop.clone());
        Ok(desktop)
    }

    /// Where the pointer should be drawn now, or `None` when it should not be.
    fn wanted(&self, output: Size) -> Option<(Clip, POINT, u64)> {
        let pointer = &self.pointer;
        let shape = pointer.shape.as_ref().filter(|_| pointer.is_visible)?;
        let position = pointer.position;
        let clip = clip((position.x, position.y), shape.size, output)?;
        Some((clip, position, pointer.shape_number))
    }

    /// Puts back the pixels under the pointer drawn before, if any.
    fn erase(&mut self, desktop: &ID3D11Texture2D) {
        if let Some(drawn) = self.pointer.drawn.take() {
            write_region(&self.gpu, desktop, &drawn.clip, &drawn.under);
        }
    }

    /// Draws the pointer into `desktop`, which must show no pointer, at `clip`.
    fn draw(
        &mut self,
        desktop: &ID3D11Texture2D,
        clip: Clip,
        position: POINT,
        shape_number: u64,
    ) -> windows::core::Result<()> {
        let Some(shape) = &self.pointer.shape else {
            return Ok(());
        };
        let staging = match &self.pointer.staging {
            Some((size, staging)) if *size == shape.size => staging.clone(),
            _ => {
                let staging = self.gpu.staging(shape.size, DXGI_FORMAT_B8G8R8A8_UNORM)?;
                self.pointer.staging = Some((shape.size, staging.clone()));
                staging
            }
        };
        let area = region_box(&clip);
        let context = self.gpu.context();
        let row_bytes = clip.on_output.width as usize * 4;
        let rows = clip.on_output.height as usize;
        let mut under = vec![0; row_bytes * rows];
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        // SAFETY: both textures are live BGRA textures; the box lies inside the desktop copy
        // and its size fits the staging texture, which is the shape's size; the staging texture
        // is mapped only here, and each row read lies inside the mapped rows.
        unsafe {
            context.CopySubresourceRegion(&staging, 0, 0, 0, 0, desktop, 0, Some(&area));
            context.Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
            let base = mapped.pData.cast::<u8>().cast_const();
            for (row, out) in under.chunks_exact_mut(row_bytes).enumerate() {
                let line =
                    std::slice::from_raw_parts(base.add(row * mapped.RowPitch as usize), row_bytes);
                out.copy_from_slice(line);
            }
            context.Unmap(&staging, 0);
        }
        let mut drawn = under.clone();
        shape.draw(&clip, &mut drawn, row_bytes);
        write_region(&self.gpu, desktop, &clip, &drawn);
        self.pointer.drawn = Some(Drawn {
            position,
            shape_number,
            clip,
            under,
        });
        Ok(())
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
        self.read_pointer(&info);
        // A frame with no present time carries only a mouse pointer update.
        let picture = match resource.filter(|_| info.LastPresentTime != 0) {
            Some(resource) => Some(
                resource
                    .cast::<ID3D11Texture2D>()
                    .map_err(SourceError::Lost)?,
            ),
            None => None,
        };
        let desktop = match &picture {
            Some(picture) => {
                let desktop = self
                    .desktop_for(texture_size(picture))
                    .map_err(SourceError::Lost)?;
                // SAFETY: both textures are live BGRA textures of the same size; neither is
                // mapped.
                unsafe { self.gpu.context().CopyResource(&desktop, picture) };
                // The new picture has no pointer drawn in it.
                self.pointer.drawn = None;
                desktop
            }
            None => match &self.desktop {
                Some(desktop) => desktop.clone(),
                None => return Ok(None),
            },
        };
        let content = texture_size(&desktop);
        let wanted = self.wanted(content);
        let drawn = self
            .pointer
            .drawn
            .as_ref()
            .map(|drawn| (drawn.position, drawn.shape_number));
        let present_hns = if picture.is_some() {
            qpc_ticks_to_hns(info.LastPresentTime)
        } else if drawn == wanted.map(|(_, position, number)| (position, number)) {
            // The pointer moved where it is not drawn, or not at all.
            return Ok(None);
        } else if info.LastMouseUpdateTime != 0 {
            qpc_ticks_to_hns(info.LastMouseUpdateTime)
        } else {
            qpc_now_hns()
        };
        self.erase(&desktop);
        if let Some((clip, position, shape_number)) = wanted {
            self.draw(&desktop, clip, position, shape_number)
                .map_err(SourceError::Lost)?;
        }
        Ok(Some(SourceFrame {
            texture: desktop,
            content,
            present_hns,
            _hold: hold,
        }))
    }

    fn discard(&mut self) {
        let _ = self.acquire();
    }
}

/// The box of the desktop copy that `clip` covers.
fn region_box(clip: &Clip) -> D3D11_BOX {
    let rect = clip.on_output;
    D3D11_BOX {
        left: rect.left,
        top: rect.top,
        front: 0,
        right: rect.left + rect.width,
        bottom: rect.top + rect.height,
        back: 1,
    }
}

/// Writes `pixels`, `clip.on_output.width * 4` bytes per row, into `desktop` at `clip`.
fn write_region(gpu: &Gpu, desktop: &ID3D11Texture2D, clip: &Clip, pixels: &[u8]) {
    let area = region_box(clip);
    // SAFETY: the box lies inside the live desktop copy; `pixels` holds one row of the stated
    // pitch for each row of the box, and the call copies them before it returns.
    unsafe {
        gpu.context().UpdateSubresource(
            desktop,
            0,
            Some(&area),
            pixels.as_ptr().cast(),
            clip.on_output.width * 4,
            0,
        );
    }
}
