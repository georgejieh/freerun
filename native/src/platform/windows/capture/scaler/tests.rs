//! The blackout path on the GPU: a red picture scaled with a rectangle cleared to black.

use windows::Win32::Graphics::Direct3D11::{
    D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, ID3D11RenderTargetView,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_NV12};

use super::*;
use crate::change::THUMB_PIXELS;
use crate::platform::windows::capture::pool::SlotPool;

const SOURCE: Size = Size::new(1280, 720);
const OUTPUT: Size = Size::new(640, 360);

/// A BGRA texture of `SOURCE` size filled with pure red.
fn red_source(gpu: &Gpu) -> ID3D11Texture2D {
    let texture = gpu
        .render_target(SOURCE, DXGI_FORMAT_B8G8R8A8_UNORM)
        .unwrap();
    let mut view: Option<ID3D11RenderTargetView> = None;
    // SAFETY: the texture is a live render target; the view is released when dropped.
    unsafe {
        gpu.device()
            .CreateRenderTargetView(&texture, None, Some(&mut view))
            .unwrap();
        gpu.context()
            .ClearRenderTargetView(view.as_ref().unwrap(), &[1.0, 0.0, 0.0, 1.0]);
    }
    texture
}

/// The luma and interleaved chroma planes of an NV12 texture of `OUTPUT` size.
fn read_nv12(gpu: &Gpu, texture: &ID3D11Texture2D) -> (Vec<u8>, Vec<u8>) {
    let staging = gpu.staging(OUTPUT, DXGI_FORMAT_NV12).unwrap();
    let width = OUTPUT.width as usize;
    let height = OUTPUT.height as usize;
    let mut luma = vec![0; width * height];
    let mut chroma = vec![0; width * height / 2];
    // SAFETY: both textures are live NV12 textures of `OUTPUT`; a mapped NV12 texture holds
    // `height` luma rows and then `height / 2` chroma rows, each `RowPitch` bytes apart, and
    // they are read only while mapped.
    unsafe {
        gpu.context().CopyResource(&staging, texture);
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        gpu.context()
            .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
            .unwrap();
        let base = mapped.pData.cast::<u8>();
        let pitch = mapped.RowPitch as usize;
        for (row, out) in luma.chunks_exact_mut(width).enumerate() {
            out.copy_from_slice(std::slice::from_raw_parts(base.add(row * pitch), width));
        }
        let chroma_base = base.add(pitch * height);
        for (row, out) in chroma.chunks_exact_mut(width).enumerate() {
            out.copy_from_slice(std::slice::from_raw_parts(
                chroma_base.add(row * pitch),
                width,
            ));
        }
        gpu.context().Unmap(&staging, 0);
    }
    (luma, chroma)
}

#[test]
#[ignore = "needs a GPU"]
fn a_blacked_out_rectangle_is_black_in_the_picture_and_the_thumbnail() {
    let gpu = Gpu::new(None).unwrap();
    let source = red_source(&gpu);
    let pool = SlotPool::new(&gpu, OUTPUT).unwrap();
    let mut scaler = Scaler::new(&gpu, OUTPUT).unwrap();
    // The middle quarter of the source: 160..320 by 90..180 in the output.
    let window = Rect {
        left: 320,
        top: 180,
        width: 320,
        height: 180,
    };
    scaler
        .scale(&gpu, &source, SOURCE, pool.textures(), 0, &[window])
        .unwrap();
    let mut thumbnail = [0u8; THUMB_PIXELS];
    scaler.read_thumbnail(&gpu, &mut thumbnail).unwrap();
    let (luma, chroma) = read_nv12(&gpu, &pool.textures()[0]);
    let width = OUTPUT.width as usize;
    let y_at = |x: usize, y: usize| luma[y * width + x];
    let uv_at = |x: usize, y: usize| {
        (
            chroma[y / 2 * width + x / 2 * 2],
            chroma[y / 2 * width + x / 2 * 2 + 1],
        )
    };
    for (x, y) in [(160, 90), (240, 135), (319, 179), (158, 88), (321, 181)] {
        assert_eq!(y_at(x, y), 16, "luma inside at {x},{y}");
        assert_eq!(uv_at(x, y), (128, 128), "chroma inside at {x},{y}");
    }
    for (x, y) in [(20, 20), (600, 340), (150, 135), (330, 135)] {
        assert!(
            y_at(x, y) > 60,
            "red luma outside at {x},{y}: {}",
            y_at(x, y)
        );
        let (u, v) = uv_at(x, y);
        assert!(v > 200 && u < 128, "red chroma outside at {x},{y}: {u},{v}");
    }
    let thumb_at = |x: usize, y: usize| thumbnail[y * THUMB_WIDTH + x];
    assert_eq!(thumb_at(24, 13), 0, "thumbnail inside");
    assert!(thumb_at(2, 2) > 40, "thumbnail outside: {}", thumb_at(2, 2));

    // A repeated picture is cleared again in its own slot.
    // SAFETY: both textures are live NV12 textures of the same size; neither is mapped.
    unsafe {
        gpu.context()
            .CopyResource(&pool.textures()[1], &pool.textures()[0]);
    }
    let moved = Rect {
        left: 0,
        top: 0,
        width: 128,
        height: 72,
    };
    scaler.clear_slot(1, SOURCE, &[moved]).unwrap();
    let (luma, _) = read_nv12(&gpu, &pool.textures()[1]);
    assert_eq!(luma[10 * width + 10], 16, "the moved window is black");
    assert_eq!(
        luma[135 * width + 240],
        16,
        "the earlier rectangle stays black"
    );
    assert!(luma[300 * width + 500] > 60, "the rest stays red");
}
