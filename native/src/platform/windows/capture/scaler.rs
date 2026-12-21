//! Scaling on the GPU with `ID3D11VideoProcessor`: each captured picture becomes an NV12 picture
//! of the read size for the encoder, fitted with black around it, and a 64x36 BGRA thumbnail
//! that the CPU reads for the change score. No shader is involved. The windows of excluded apps
//! are cleared to black in both after scaling, before the encoder or the change score sees them.

use std::mem::ManuallyDrop;

use windows::Win32::Foundation::RECT;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, D3D11_TEX2D_VPIV, D3D11_TEX2D_VPOV,
    D3D11_VIDEO_COLOR, D3D11_VIDEO_COLOR_0, D3D11_VIDEO_COLOR_RGBA,
    D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE, D3D11_VIDEO_PROCESSOR_COLOR_SPACE,
    D3D11_VIDEO_PROCESSOR_CONTENT_DESC, D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC,
    D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0, D3D11_VIDEO_PROCESSOR_NOMINAL_RANGE_16_235,
    D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC, D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0,
    D3D11_VIDEO_PROCESSOR_STREAM, D3D11_VIDEO_USAGE_OPTIMAL_SPEED, D3D11_VPIV_DIMENSION_TEXTURE2D,
    D3D11_VPOV_DIMENSION_TEXTURE2D, ID3D11DeviceContext1, ID3D11Texture2D, ID3D11VideoContext,
    ID3D11VideoDevice, ID3D11VideoProcessor, ID3D11VideoProcessorEnumerator,
    ID3D11VideoProcessorOutputView,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_RATIONAL};
use windows::core::Interface;

use super::CaptureError;
use crate::change::{THUMB_HEIGHT, THUMB_WIDTH, Thumbnail, luma_from_bgra};
use crate::platform::windows::gpu::{Gpu, texture_size};
use crate::scale::{Rect, Size, fit_rect};

/// The captured pictures: RGB at full range, 0 to 255. Every other field is zero.
const FULL_RANGE_RGB: D3D11_VIDEO_PROCESSOR_COLOR_SPACE =
    D3D11_VIDEO_PROCESSOR_COLOR_SPACE { _bitfield: 0 };
/// The scaled pictures: BT.601 YCbCr at studio range (luma 16 to 235), what an H.264 stream
/// without colour information is taken to hold at this size and what reads convert to JPEG
/// from; RGB outputs stay at full range. Left to the driver, one was seen to write BT.709 at
/// full range. Nominal range sits in bits 4 and 5.
const STUDIO_BT601: D3D11_VIDEO_PROCESSOR_COLOR_SPACE = D3D11_VIDEO_PROCESSOR_COLOR_SPACE {
    _bitfield: (D3D11_VIDEO_PROCESSOR_NOMINAL_RANGE_16_235.0 as u32) << 4,
};

/// Where a blit draws: the rectangle the picture fills and the whole output texture, which is
/// black outside it.
struct Placement {
    target: RECT,
    output: RECT,
}

const THUMB_SIZE: Size = Size::new(THUMB_WIDTH as u32, THUMB_HEIGHT as u32);
/// The frame rate the processors are described with. It is a hint for the driver only.
const RATE_HINT: DXGI_RATIONAL = DXGI_RATIONAL {
    Numerator: 60,
    Denominator: 1,
};

/// One video processor for one input texture size and one output size.
struct Processor {
    enumerator: ID3D11VideoProcessorEnumerator,
    processor: ID3D11VideoProcessor,
}

/// The processors for the current input texture size and the output views made with them.
struct Processors {
    texture_size: Size,
    picture: Processor,
    thumbnail: Processor,
    /// One output view per pool slot, made with `picture`'s enumerator.
    slot_views: Vec<ID3D11VideoProcessorOutputView>,
    thumbnail_view: ID3D11VideoProcessorOutputView,
}

/// Scales captured BGRA textures to the read size and to the change-score thumbnail.
pub struct Scaler {
    video_device: ID3D11VideoDevice,
    video_context: ID3D11VideoContext,
    context: ID3D11DeviceContext1,
    output_size: Size,
    thumbnail_target: ID3D11Texture2D,
    thumbnail_staging: ID3D11Texture2D,
    processors: Option<Processors>,
}

impl Scaler {
    /// A scaler to NV12 pictures of `output_size`.
    pub fn new(gpu: &Gpu, output_size: Size) -> Result<Self, CaptureError> {
        Ok(Self {
            video_device: gpu.device().cast()?,
            video_context: gpu.context().cast()?,
            context: gpu.context().cast()?,
            output_size,
            thumbnail_target: gpu.render_target(THUMB_SIZE, DXGI_FORMAT_B8G8R8A8_UNORM)?,
            thumbnail_staging: gpu.staging(THUMB_SIZE, DXGI_FORMAT_B8G8R8A8_UNORM)?,
            processors: None,
        })
    }

    /// Scales the top-left `content` of `source` into the NV12 texture `slots[slot]`, fitted with
    /// black around it, and into the thumbnail, then clears `blackout`, rectangles of the
    /// content, to black in both. The work is queued on the GPU; `read_thumbnail` waits for it.
    pub fn scale(
        &mut self,
        gpu: &Gpu,
        source: &ID3D11Texture2D,
        content: Size,
        slots: &[ID3D11Texture2D],
        slot: usize,
        blackout: &[Rect],
    ) -> Result<(), CaptureError> {
        let source_size = texture_size(source);
        let content = Size::new(
            content.width.min(source_size.width),
            content.height.min(source_size.height),
        );
        if self
            .processors
            .as_ref()
            .is_none_or(|processors| processors.texture_size != source_size)
        {
            self.processors = Some(self.build(source_size, slots)?);
        }
        let Some(processors) = &self.processors else {
            return Ok(());
        };
        let Some(slot_view) = processors.slot_views.get(slot) else {
            return Err(CaptureError::NoSlot(slot));
        };
        let whole = |size: Size| rect(whole_rect(size));
        let source_rect = whole(content);
        let picture = Placement {
            target: rect(fit_rect(content, self.output_size)),
            output: whole(self.output_size),
        };
        let thumbnail = Placement {
            target: whole(THUMB_SIZE),
            output: whole(THUMB_SIZE),
        };
        self.blit(
            &processors.picture,
            source,
            &source_rect,
            &picture,
            slot_view,
        )?;
        self.blit(
            &processors.thumbnail,
            source,
            &source_rect,
            &thumbnail,
            &processors.thumbnail_view,
        )?;
        if !blackout.is_empty() {
            self.clear(slot_view, content, blackout);
            self.clear_thumbnail(&processors.thumbnail_view, content, blackout);
        }
        // SAFETY: both textures are live, of the same size and format, and not mapped.
        unsafe {
            gpu.context()
                .CopyResource(&self.thumbnail_staging, &self.thumbnail_target);
        }
        Ok(())
    }

    /// Waits for the last `scale` and writes its thumbnail's luma into `out`.
    pub fn read_thumbnail(&self, gpu: &Gpu, out: &mut Thumbnail) -> Result<(), CaptureError> {
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        // SAFETY: the staging texture is CPU-readable and not mapped elsewhere.
        unsafe {
            gpu.context().Map(
                &self.thumbnail_staging,
                0,
                D3D11_MAP_READ,
                0,
                Some(&mut mapped),
            )?;
        }
        let row_pitch = mapped.RowPitch as usize;
        let length = row_pitch * (THUMB_HEIGHT - 1) + THUMB_WIDTH * 4;
        // SAFETY: a mapped THUMB_WIDTH x THUMB_HEIGHT BGRA texture holds THUMB_HEIGHT rows of
        // RowPitch bytes, the last of which has at least THUMB_WIDTH * 4 bytes; the slice is
        // dropped before Unmap.
        let result = unsafe {
            let bgra = std::slice::from_raw_parts(mapped.pData.cast::<u8>(), length);
            luma_from_bgra(bgra, row_pitch, out)
        };
        // SAFETY: the texture was mapped above.
        unsafe { gpu.context().Unmap(&self.thumbnail_staging, 0) };
        Ok(result?)
    }

    fn build(
        &self,
        texture_size: Size,
        slots: &[ID3D11Texture2D],
    ) -> Result<Processors, CaptureError> {
        let picture = self.processor(texture_size, self.output_size)?;
        let thumbnail = self.processor(texture_size, THUMB_SIZE)?;
        let slot_views = slots
            .iter()
            .map(|texture| self.output_view(&picture, texture))
            .collect::<Result<Vec<_>, _>>()?;
        let thumbnail_view = self.output_view(&thumbnail, &self.thumbnail_target)?;
        Ok(Processors {
            texture_size,
            picture,
            thumbnail,
            slot_views,
            thumbnail_view,
        })
    }

    fn processor(&self, input: Size, output: Size) -> Result<Processor, CaptureError> {
        let content = D3D11_VIDEO_PROCESSOR_CONTENT_DESC {
            InputFrameFormat: D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
            InputFrameRate: RATE_HINT,
            InputWidth: input.width,
            InputHeight: input.height,
            OutputFrameRate: RATE_HINT,
            OutputWidth: output.width,
            OutputHeight: output.height,
            Usage: D3D11_VIDEO_USAGE_OPTIMAL_SPEED,
        };
        let black = D3D11_VIDEO_COLOR {
            Anonymous: D3D11_VIDEO_COLOR_0 {
                RGBA: D3D11_VIDEO_COLOR_RGBA {
                    R: 0.0,
                    G: 0.0,
                    B: 0.0,
                    A: 1.0,
                },
            },
        };
        // SAFETY: the description and colour are valid locals; the processor is used on the
        // device it was made on.
        unsafe {
            let enumerator = self.video_device.CreateVideoProcessorEnumerator(&content)?;
            let processor = self.video_device.CreateVideoProcessor(&enumerator, 0)?;
            let context = &self.video_context;
            context.VideoProcessorSetStreamFrameFormat(
                &processor,
                0,
                D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
            );
            context.VideoProcessorSetStreamAutoProcessingMode(&processor, 0, false);
            context.VideoProcessorSetOutputBackgroundColor(&processor, false, &black);
            context.VideoProcessorSetStreamColorSpace(&processor, 0, &FULL_RANGE_RGB);
            context.VideoProcessorSetOutputColorSpace(&processor, &STUDIO_BT601);
            Ok(Processor {
                enumerator,
                processor,
            })
        }
    }

    fn output_view(
        &self,
        processor: &Processor,
        texture: &ID3D11Texture2D,
    ) -> Result<ID3D11VideoProcessorOutputView, CaptureError> {
        let description = D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC {
            ViewDimension: D3D11_VPOV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0 {
                Texture2D: D3D11_TEX2D_VPOV { MipSlice: 0 },
            },
        };
        let mut view = None;
        // SAFETY: the texture and enumerator are live; the out pointer is a valid local.
        unsafe {
            self.video_device.CreateVideoProcessorOutputView(
                texture,
                &processor.enumerator,
                &description,
                Some(&mut view),
            )?;
        }
        view.ok_or(CaptureError::NoView)
    }

    fn blit(
        &self,
        processor: &Processor,
        source: &ID3D11Texture2D,
        source_rect: &RECT,
        placement: &Placement,
        output: &ID3D11VideoProcessorOutputView,
    ) -> Result<(), CaptureError> {
        let description = D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC {
            FourCC: 0,
            ViewDimension: D3D11_VPIV_DIMENSION_TEXTURE2D,
            Anonymous: D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0 {
                Texture2D: D3D11_TEX2D_VPIV {
                    MipSlice: 0,
                    ArraySlice: 0,
                },
            },
        };
        let context = &self.video_context;
        let mut input = None;
        // SAFETY: the source texture, enumerator and processor are live; the rectangles lie
        // inside the input and output textures.
        unsafe {
            self.video_device.CreateVideoProcessorInputView(
                source,
                &processor.enumerator,
                &description,
                Some(&mut input),
            )?;
            let processor = &processor.processor;
            context.VideoProcessorSetStreamSourceRect(processor, 0, true, Some(source_rect));
            context.VideoProcessorSetStreamDestRect(processor, 0, true, Some(&placement.target));
            context.VideoProcessorSetOutputTargetRect(processor, true, Some(&placement.output));
        }
        let streams = [D3D11_VIDEO_PROCESSOR_STREAM {
            Enable: true.into(),
            pInputSurface: ManuallyDrop::new(input),
            ..Default::default()
        }];
        // SAFETY: the stream holds a live input view; the output view belongs to the same
        // enumerator as the processor.
        let result =
            unsafe { context.VideoProcessorBlt(&processor.processor, output, 0, &streams) };
        let [stream] = streams;
        drop(ManuallyDrop::into_inner(stream.pInputSurface));
        result.map_err(CaptureError::from)
    }
}

fn whole_rect(size: Size) -> Rect {
    Rect {
        left: 0,
        top: 0,
        width: size.width,
        height: size.height,
    }
}

fn rect(rect: Rect) -> RECT {
    let to_i32 = |value: u32| i32::try_from(value).unwrap_or(i32::MAX);
    RECT {
        left: to_i32(rect.left),
        top: to_i32(rect.top),
        right: to_i32(rect.left.saturating_add(rect.width)),
        bottom: to_i32(rect.top.saturating_add(rect.height)),
    }
}

mod clear;
#[cfg(test)]
mod tests;
