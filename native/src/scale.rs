//! Sizes for scaling captured pictures to the read size, and where a picture lands inside it.

use thiserror::Error;

/// Long edge of the hot tier's pictures, in pixels: the default read size.
pub const READ_LONG_EDGE: u32 = 768;
/// Shortest side a scaled picture has, in pixels. A thinner source is letterboxed into it, so
/// the encoder is never given a picture smaller than it accepts.
pub const MIN_SIDE: u32 = 64;

/// A width and a height in pixels.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Size {
    /// Width in pixels.
    pub width: u32,
    /// Height in pixels.
    pub height: u32,
}

impl Size {
    /// A size of `width` by `height` pixels.
    pub const fn new(width: u32, height: u32) -> Self {
        Self { width, height }
    }
}

/// A rectangle in pixels, from its top-left corner.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rect {
    /// Distance from the left edge, in pixels.
    pub left: u32,
    /// Distance from the top edge, in pixels.
    pub top: u32,
    /// Width in pixels.
    pub width: u32,
    /// Height in pixels.
    pub height: u32,
}

/// A size `read_size` refuses.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Error)]
pub enum ScaleError {
    /// The source has no pixels.
    #[error("source size {0:?} has a zero side")]
    EmptySource(Size),
    /// The requested long edge is shorter than the shortest side a picture may have.
    #[error("long edge {long_edge} is below the minimum side of {MIN_SIDE} pixels")]
    LongEdgeTooShort {
        /// The long edge asked for.
        long_edge: u32,
    },
}

/// The size a `source` picture is scaled to for a long edge of `long_edge` pixels.
///
/// The long edge is `long_edge`, or the source's own long edge when that is shorter, since a
/// picture is never scaled up. The aspect is kept to within rounding, each side is even (NV12
/// stores colour for each 2x2 block) and at least `MIN_SIDE`.
pub fn read_size(source: Size, long_edge: u32) -> Result<Size, ScaleError> {
    if source.width == 0 || source.height == 0 {
        return Err(ScaleError::EmptySource(source));
    }
    if long_edge < MIN_SIDE {
        return Err(ScaleError::LongEdgeTooShort { long_edge });
    }
    let is_landscape = source.width >= source.height;
    let (source_long, source_short) = if is_landscape {
        (source.width, source.height)
    } else {
        (source.height, source.width)
    };
    let long = even_floor(long_edge.min(source_long)).max(MIN_SIDE);
    let short_exact = f64::from(long) * f64::from(source_short) / f64::from(source_long);
    let short = even_round(short_exact).clamp(MIN_SIDE, long);
    Ok(if is_landscape {
        Size::new(long, short)
    } else {
        Size::new(short, long)
    })
}

/// Where a `source` picture lands inside a `target` picture: the largest rectangle with the
/// source's aspect, centred. The rest of the target is black.
pub fn fit_rect(source: Size, target: Size) -> Rect {
    if source.width == 0 || source.height == 0 {
        return Rect {
            left: 0,
            top: 0,
            width: target.width,
            height: target.height,
        };
    }
    // Compare width / height ratios without division: source wider than target means the
    // width fills the target and the height is reduced.
    let source_wider = u64::from(source.width) * u64::from(target.height)
        >= u64::from(target.width) * u64::from(source.height);
    let (width, height) = if source_wider {
        let height = f64::from(target.width) * f64::from(source.height) / f64::from(source.width);
        (
            target.width,
            (height.round() as u32).clamp(1, target.height),
        )
    } else {
        let width = f64::from(target.height) * f64::from(source.width) / f64::from(source.height);
        ((width.round() as u32).clamp(1, target.width), target.height)
    };
    Rect {
        left: (target.width - width) / 2,
        top: (target.height - height) / 2,
        width,
        height,
    }
}

fn even_floor(value: u32) -> u32 {
    value & !1
}

fn even_round(value: f64) -> u32 {
    ((value / 2.0).round() as u32) * 2
}

#[cfg(test)]
mod tests {
    use super::*;

    fn aspect(size: Size) -> f64 {
        f64::from(size.width) / f64::from(size.height)
    }

    #[test]
    fn full_hd_scales_to_768_by_432() {
        assert_eq!(
            read_size(Size::new(1920, 1080), READ_LONG_EDGE),
            Ok(Size::new(768, 432))
        );
    }

    #[test]
    fn portrait_keeps_the_long_edge_on_the_height() {
        assert_eq!(
            read_size(Size::new(1080, 1920), READ_LONG_EDGE),
            Ok(Size::new(432, 768))
        );
    }

    #[test]
    fn aspect_is_kept_within_rounding_for_odd_sources() {
        for source in [
            Size::new(1920, 1082),
            Size::new(2560, 1440),
            Size::new(1366, 768),
            Size::new(1001, 751),
            Size::new(3440, 1440),
            Size::new(800, 1281),
        ] {
            let scaled = read_size(source, READ_LONG_EDGE).unwrap();
            assert_eq!(
                scaled.width.max(scaled.height),
                READ_LONG_EDGE,
                "{source:?}"
            );
            assert_eq!(scaled.width % 2, 0);
            assert_eq!(scaled.height % 2, 0);
            // One pixel of rounding on each side of the short edge at most.
            let short = f64::from(scaled.width.min(scaled.height));
            let tolerance = 2.0 / short;
            assert!(
                (aspect(scaled) / aspect(source) - 1.0).abs() <= tolerance,
                "{source:?} -> {scaled:?}"
            );
        }
    }

    #[test]
    fn small_sources_are_not_scaled_up() {
        assert_eq!(
            read_size(Size::new(400, 300), READ_LONG_EDGE),
            Ok(Size::new(400, 300))
        );
        assert_eq!(
            read_size(Size::new(401, 301), READ_LONG_EDGE),
            Ok(Size::new(400, 300))
        );
    }

    #[test]
    fn thin_sources_get_the_minimum_side() {
        assert_eq!(
            read_size(Size::new(2000, 20), READ_LONG_EDGE),
            Ok(Size::new(768, MIN_SIDE))
        );
        assert_eq!(
            read_size(Size::new(10, 10), READ_LONG_EDGE),
            Ok(Size::new(MIN_SIDE, MIN_SIDE))
        );
    }

    #[test]
    fn other_long_edges_are_honoured() {
        assert_eq!(
            read_size(Size::new(1920, 1080), 1280),
            Ok(Size::new(1280, 720))
        );
    }

    #[test]
    fn empty_sources_and_short_long_edges_are_refused() {
        assert_eq!(
            read_size(Size::new(0, 1080), READ_LONG_EDGE),
            Err(ScaleError::EmptySource(Size::new(0, 1080)))
        );
        assert_eq!(
            read_size(Size::new(1920, 1080), 32),
            Err(ScaleError::LongEdgeTooShort { long_edge: 32 })
        );
    }

    #[test]
    fn fit_rect_fills_a_target_of_the_same_aspect() {
        let target = Size::new(768, 432);
        assert_eq!(
            fit_rect(Size::new(1920, 1080), target),
            Rect {
                left: 0,
                top: 0,
                width: 768,
                height: 432
            }
        );
    }

    #[test]
    fn fit_rect_letterboxes_a_wider_source_and_pillarboxes_a_taller_one() {
        let target = Size::new(768, 432);
        assert_eq!(
            fit_rect(Size::new(2000, 20), target),
            Rect {
                left: 0,
                top: 212,
                width: 768,
                height: 8
            }
        );
        assert_eq!(
            fit_rect(Size::new(1000, 1000), target),
            Rect {
                left: 168,
                top: 0,
                width: 432,
                height: 432
            }
        );
    }
}
