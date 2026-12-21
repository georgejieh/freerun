//! Clearing the windows of excluded apps to black in a scaled picture and its thumbnail.

use windows::Win32::Foundation::RECT;
use windows::Win32::Graphics::Direct3D11::ID3D11VideoProcessorOutputView;

use super::{CaptureError, Scaler, THUMB_SIZE, rect, whole_rect};
use crate::exclusion::map_outward;
use crate::scale::{Rect, Size, fit_rect};

/// Black in a studio-range NV12 view, which `ClearView` writes without conversion: luma 16,
/// both chroma samples 128.
const NV12_BLACK: [f32; 4] = [16.0, 128.0, 128.0, 0.0];
/// Black in a BGRA view.
const BGRA_BLACK: [f32; 4] = [0.0, 0.0, 0.0, 1.0];
/// Output pixels added around a blacked-out rectangle, so the scaler's filter carries none of
/// the window's pixels past it.
const BLACKOUT_MARGIN: u32 = 2;
/// NV12 holds one chroma sample per 2x2 pixels, so a blacked-out rectangle starts and ends on
/// even pixels.
const NV12_ALIGN: u32 = 2;

impl Scaler {
    /// Clears `blackout`, rectangles of a picture of `content` size, to black in the NV12 texture
    /// of `slot`, as when a picture is handed over again after the windows to black out moved.
    pub fn clear_slot(
        &self,
        slot: usize,
        content: Size,
        blackout: &[Rect],
    ) -> Result<(), CaptureError> {
        let Some(processors) = &self.processors else {
            return Ok(());
        };
        let view = processors
            .slot_views
            .get(slot)
            .ok_or(CaptureError::NoSlot(slot))?;
        self.clear(view, content, blackout);
        Ok(())
    }

    /// Clears `blackout`, rectangles of a picture of `content` size, to black in the NV12 `view`
    /// of a scaled picture, where the picture is fitted with black around it.
    pub(super) fn clear(
        &self,
        view: &ID3D11VideoProcessorOutputView,
        content: Size,
        blackout: &[Rect],
    ) {
        let target = fit_rect(content, self.output_size);
        let rects: Vec<RECT> = blackout
            .iter()
            .filter_map(|area| map_outward(*area, content, target, BLACKOUT_MARGIN, NV12_ALIGN))
            .map(rect)
            .collect();
        if !rects.is_empty() {
            // SAFETY: the view is live and the rectangles lie inside its texture.
            unsafe { self.context.ClearView(view, &NV12_BLACK, Some(&rects)) };
        }
    }

    /// Clears `blackout`, rectangles of a picture of `content` size, to black in the BGRA `view`
    /// of the thumbnail, which the picture fills.
    pub(super) fn clear_thumbnail(
        &self,
        view: &ID3D11VideoProcessorOutputView,
        content: Size,
        blackout: &[Rect],
    ) {
        let rects: Vec<RECT> = blackout
            .iter()
            .filter_map(|area| map_outward(*area, content, whole_rect(THUMB_SIZE), 1, 1))
            .map(rect)
            .collect();
        if !rects.is_empty() {
            // SAFETY: the view is live and the rectangles lie inside its texture.
            unsafe { self.context.ClearView(view, &BGRA_BLACK, Some(&rects)) };
        }
    }
}
