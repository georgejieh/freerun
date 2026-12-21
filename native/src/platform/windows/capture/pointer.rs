//! The mouse pointer that DXGI Desktop Duplication reports apart from the desktop picture:
//! decoding its shape and drawing it over BGRA pixels, as Microsoft's Desktop Duplication
//! documentation ("Updating the desktop pointer") describes for each shape type.

use windows::Win32::Graphics::Dxgi::{
    DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR, DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR,
    DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME,
};

use crate::scale::{Rect, Size};

/// How one pointer pixel combines with the desktop pixel under it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum PixelOp {
    /// Blends `bgra` over the desktop pixel by its alpha, which is not premultiplied.
    Blend([u8; 4]),
    /// XORs the desktop pixel's colour with `bgr`.
    Xor([u8; 3]),
}

const TRANSPARENT: PixelOp = PixelOp::Blend([0, 0, 0, 0]);
const BLACK: PixelOp = PixelOp::Blend([0, 0, 0, 255]);
const WHITE: PixelOp = PixelOp::Blend([255, 255, 255, 255]);
const INVERT: PixelOp = PixelOp::Xor([255, 255, 255]);

impl PixelOp {
    /// The desktop pixel `under` with this pointer pixel drawn over it. The result is opaque.
    pub(super) fn apply(self, under: [u8; 4]) -> [u8; 4] {
        match self {
            Self::Blend([blue, green, red, alpha]) => {
                let alpha = u32::from(alpha);
                let mix = |over: u8, under: u8| {
                    let value =
                        (u32::from(over) * alpha + u32::from(under) * (255 - alpha) + 127) / 255;
                    u8::try_from(value).unwrap_or(u8::MAX)
                };
                [
                    mix(blue, under[0]),
                    mix(green, under[1]),
                    mix(red, under[2]),
                    255,
                ]
            }
            Self::Xor([blue, green, red]) => {
                [under[0] ^ blue, under[1] ^ green, under[2] ^ red, 255]
            }
        }
    }
}

/// A decoded pointer shape: one operation per pixel, row by row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct PointerShape {
    pub size: Size,
    pub pixels: Vec<PixelOp>,
}

impl PointerShape {
    /// Decodes the buffer `GetFramePointerShape` filled, described by its shape type, width,
    /// height and row pitch in bytes. Returns `None` for an unknown type or a short buffer.
    pub(super) fn decode(
        kind: u32,
        width: u32,
        height: u32,
        pitch: u32,
        buffer: &[u8],
    ) -> Option<Self> {
        let kind = i32::try_from(kind).ok()?;
        let columns = usize::try_from(width).ok()?;
        let pitch = usize::try_from(pitch).ok()?;
        if kind == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME.0 {
            // The AND mask's rows come first, then the XOR mask's, one bit per pixel with the
            // leftmost pixel in the highest bit.
            let rows = usize::try_from(height / 2).ok()?;
            if pitch < columns.div_ceil(8) || buffer.len() < pitch * rows * 2 {
                return None;
            }
            let bit = |row: usize, column: usize| {
                buffer[row * pitch + column / 8] & (0x80 >> (column % 8)) != 0
            };
            let pixels = (0..rows)
                .flat_map(|row| (0..columns).map(move |column| (row, column)))
                .map(
                    |(row, column)| match (bit(row, column), bit(rows + row, column)) {
                        (true, false) => TRANSPARENT,
                        (false, false) => BLACK,
                        (false, true) => WHITE,
                        (true, true) => INVERT,
                    },
                )
                .collect();
            return Some(Self {
                size: Size::new(width, height / 2),
                pixels,
            });
        }
        let is_masked = if kind == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR.0 {
            false
        } else if kind == DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR.0 {
            true
        } else {
            return None;
        };
        let rows = usize::try_from(height).ok()?;
        if rows > 0 && (pitch < columns * 4 || buffer.len() < pitch * (rows - 1) + columns * 4) {
            return None;
        }
        let pixels = (0..rows)
            .flat_map(|row| (0..columns).map(move |column| row * pitch + column * 4))
            .map(|at| {
                let [blue, green, red, alpha] =
                    [buffer[at], buffer[at + 1], buffer[at + 2], buffer[at + 3]];
                match (is_masked, alpha) {
                    (false, _) => PixelOp::Blend([blue, green, red, alpha]),
                    // A masked colour pixel replaces the desktop where its mask (the alpha
                    // byte) is clear and is XORed with it where the mask is set.
                    (true, 0) => PixelOp::Blend([blue, green, red, 255]),
                    (true, _) => PixelOp::Xor([blue, green, red]),
                }
            })
            .collect();
        Some(Self {
            size: Size::new(width, height),
            pixels,
        })
    }

    /// Draws the part `clip` of the shape over `region`, which holds the desktop's BGRA pixels
    /// of `clip.on_output`, `row_pitch` bytes per row.
    pub(super) fn draw(&self, clip: &Clip, region: &mut [u8], row_pitch: usize) {
        let columns = clip.on_output.width as usize;
        let shape_width = self.size.width as usize;
        for row in 0..clip.on_output.height as usize {
            let shape_row = (clip.in_shape_top as usize + row) * shape_width;
            for column in 0..columns {
                let Some(op) = self
                    .pixels
                    .get(shape_row + clip.in_shape_left as usize + column)
                else {
                    return;
                };
                let at = row * row_pitch + column * 4;
                let Some(pixel) = region.get_mut(at..at + 4) else {
                    return;
                };
                let under = [pixel[0], pixel[1], pixel[2], pixel[3]];
                pixel.copy_from_slice(&op.apply(under));
            }
        }
    }
}

/// The part of a pointer that lies on the output.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct Clip {
    /// Where the visible part lies on the output.
    pub on_output: Rect,
    /// Column of the shape drawn at `on_output.left`.
    pub in_shape_left: u32,
    /// Row of the shape drawn at `on_output.top`.
    pub in_shape_top: u32,
}

/// The visible part of a pointer of `shape` size whose top-left corner is at `position`,
/// relative to the output's top-left corner, on an output of `output` size; `None` when no
/// part of it is on the output.
pub(super) fn clip(position: (i32, i32), shape: Size, output: Size) -> Option<Clip> {
    let axis = |at: i32, length: u32, limit: u32| -> Option<(u32, u32, u32)> {
        let start = i64::from(at).max(0);
        let end = (i64::from(at) + i64::from(length)).min(i64::from(limit));
        (end > start).then(|| {
            let skipped = start - i64::from(at);
            (
                u32::try_from(start).unwrap_or(0),
                u32::try_from(skipped).unwrap_or(0),
                u32::try_from(end - start).unwrap_or(0),
            )
        })
    };
    let (left, in_shape_left, width) = axis(position.0, shape.width, output.width)?;
    let (top, in_shape_top, height) = axis(position.1, shape.height, output.height)?;
    Some(Clip {
        on_output: Rect {
            left,
            top,
            width,
            height,
        },
        in_shape_left,
        in_shape_top,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const MONOCHROME: u32 = DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MONOCHROME.0 as u32;
    const COLOR: u32 = DXGI_OUTDUPL_POINTER_SHAPE_TYPE_COLOR.0 as u32;
    const MASKED_COLOR: u32 = DXGI_OUTDUPL_POINTER_SHAPE_TYPE_MASKED_COLOR.0 as u32;
    const GREY: [u8; 4] = [0x40, 0x80, 0xc0, 0x00];

    #[test]
    fn a_monochrome_shape_reads_its_and_and_xor_masks() {
        // 10 pixels wide, so each mask row takes two bytes, padded to a pitch of 4.
        // AND row 0: 1010 0000 11; XOR row 0: 1100 0000 01.
        let buffer = [
            0b1010_0000,
            0b1100_0000,
            0,
            0,
            0b1100_0000,
            0b0100_0000,
            0,
            0,
        ];
        let shape = PointerShape::decode(MONOCHROME, 10, 2, 4, &buffer).unwrap();
        assert_eq!(shape.size, Size::new(10, 1));
        let expected = [
            INVERT,      // AND 1, XOR 1
            WHITE,       // AND 0, XOR 1
            TRANSPARENT, // AND 1, XOR 0
            BLACK,       // AND 0, XOR 0
            BLACK,
            BLACK,
            BLACK,
            BLACK,
            TRANSPARENT,
            INVERT,
        ];
        assert_eq!(shape.pixels, expected);
    }

    #[test]
    fn monochrome_operations_follow_the_and_then_xor_rule() {
        // (desktop AND and-mask) XOR xor-mask, with each mask bit spread over the colour.
        assert_eq!(TRANSPARENT.apply(GREY), [0x40, 0x80, 0xc0, 255]);
        assert_eq!(BLACK.apply(GREY), [0, 0, 0, 255]);
        assert_eq!(WHITE.apply(GREY), [255, 255, 255, 255]);
        assert_eq!(INVERT.apply(GREY), [0xbf, 0x7f, 0x3f, 255]);
    }

    #[test]
    fn a_color_shape_blends_by_its_alpha() {
        // Two pixels, BGRA, with a pitch of 12 to show that padding is skipped.
        let buffer = [
            0, 0, 255, 255, 255, 0, 0, 128, 9, 9, 9, 9, //
            10, 20, 30, 0, 0, 0, 0, 255, 9, 9, 9, 9,
        ];
        let shape = PointerShape::decode(COLOR, 2, 2, 12, &buffer).unwrap();
        assert_eq!(
            shape.pixels,
            [
                PixelOp::Blend([0, 0, 255, 255]),
                PixelOp::Blend([255, 0, 0, 128]),
                PixelOp::Blend([10, 20, 30, 0]),
                PixelOp::Blend([0, 0, 0, 255]),
            ]
        );
        let under = [0, 0, 0, 255];
        assert_eq!(shape.pixels[0].apply(under), [0, 0, 255, 255]);
        assert_eq!(shape.pixels[1].apply(under), [128, 0, 0, 255]);
        assert_eq!(shape.pixels[2].apply(GREY), [0x40, 0x80, 0xc0, 255]);
    }

    #[test]
    fn a_masked_color_shape_xors_where_its_mask_is_set() {
        let buffer = [0x10, 0x20, 0x30, 0x00, 0xff, 0xff, 0xff, 0xff];
        let shape = PointerShape::decode(MASKED_COLOR, 2, 1, 8, &buffer).unwrap();
        assert_eq!(
            shape.pixels,
            [
                PixelOp::Blend([0x10, 0x20, 0x30, 255]),
                PixelOp::Xor([0xff, 0xff, 0xff]),
            ]
        );
        assert_eq!(shape.pixels[0].apply(GREY), [0x10, 0x20, 0x30, 255]);
        assert_eq!(shape.pixels[1].apply(GREY), [0xbf, 0x7f, 0x3f, 255]);
        assert_eq!(PixelOp::Xor([0, 0, 0]).apply(GREY), [0x40, 0x80, 0xc0, 255]);
    }

    #[test]
    fn short_buffers_and_unknown_types_are_refused() {
        assert!(PointerShape::decode(MONOCHROME, 8, 2, 1, &[0]).is_none());
        assert!(PointerShape::decode(MONOCHROME, 16, 2, 1, &[0, 0]).is_none());
        assert!(PointerShape::decode(COLOR, 2, 1, 8, &[0; 7]).is_none());
        assert!(PointerShape::decode(COLOR, 2, 1, 4, &[0; 8]).is_none());
        assert!(PointerShape::decode(3, 1, 1, 4, &[0; 4]).is_none());
    }

    #[test]
    fn a_pointer_inside_the_output_is_kept_whole() {
        let clip = clip((10, 20), Size::new(32, 32), Size::new(1920, 1080)).unwrap();
        assert_eq!(
            clip,
            Clip {
                on_output: Rect {
                    left: 10,
                    top: 20,
                    width: 32,
                    height: 32
                },
                in_shape_left: 0,
                in_shape_top: 0,
            }
        );
    }

    #[test]
    fn a_pointer_over_the_edges_is_clipped() {
        let output = Size::new(1920, 1080);
        let shape = Size::new(32, 48);
        let top_left = clip((-5, -40), shape, output).unwrap();
        assert_eq!(
            top_left,
            Clip {
                on_output: Rect {
                    left: 0,
                    top: 0,
                    width: 27,
                    height: 8
                },
                in_shape_left: 5,
                in_shape_top: 40,
            }
        );
        let bottom_right = clip((1900, 1070), shape, output).unwrap();
        assert_eq!(
            bottom_right,
            Clip {
                on_output: Rect {
                    left: 1900,
                    top: 1070,
                    width: 20,
                    height: 10
                },
                in_shape_left: 0,
                in_shape_top: 0,
            }
        );
    }

    #[test]
    fn a_pointer_off_the_output_is_not_drawn() {
        let output = Size::new(1920, 1080);
        let shape = Size::new(32, 32);
        assert!(clip((-32, 0), shape, output).is_none());
        assert!(clip((1920, 0), shape, output).is_none());
        assert!(clip((0, -32), shape, output).is_none());
        assert!(clip((0, 1080), shape, output).is_none());
        assert!(clip((i32::MIN, i32::MAX), shape, output).is_none());
        assert!(clip((0, 0), Size::new(0, 32), output).is_none());
    }

    #[test]
    fn drawing_touches_only_the_clipped_part() {
        // A 2x2 shape: black, white, invert, transparent, clipped to its right column.
        let shape = PointerShape {
            size: Size::new(2, 2),
            pixels: vec![BLACK, WHITE, INVERT, TRANSPARENT],
        };
        let clip = clip((-1, 0), shape.size, Size::new(4, 4)).unwrap();
        // One column of two rows, with a row pitch of 8 bytes.
        let mut region = [
            0x40, 0x80, 0xc0, 0, 1, 1, 1, 1, //
            0x40, 0x80, 0xc0, 0, 1, 1, 1, 1,
        ];
        shape.draw(&clip, &mut region, 8);
        assert_eq!(
            region,
            [
                255, 255, 255, 255, 1, 1, 1, 1, //
                0x40, 0x80, 0xc0, 255, 1, 1, 1, 1,
            ]
        );
    }
}
