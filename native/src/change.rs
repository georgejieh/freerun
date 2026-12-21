//! Change scores: how much a captured picture differs from the one before, measured on a 64x36
//! luma thumbnail of each.

use thiserror::Error;

/// Width of the thumbnail a change score compares, in pixels.
pub const THUMB_WIDTH: usize = 64;
/// Height of the thumbnail a change score compares, in pixels.
pub const THUMB_HEIGHT: usize = 36;
/// Pixels in one thumbnail.
pub const THUMB_PIXELS: usize = THUMB_WIDTH * THUMB_HEIGHT;

/// Luma difference below which a thumbnail pixel counts as unchanged. The GPU scaler gives the
/// same thumbnail for the same picture, so this only absorbs rounding in its filter.
const NOISE_LUMA: u8 = 2;
/// Luma difference at which a thumbnail pixel counts as fully changed.
const FULL_CHANGE_LUMA: u8 = 64;

/// The luma of one thumbnail, one byte per pixel, row by row.
pub type Thumbnail = [u8; THUMB_PIXELS];

/// A thumbnail `luma_from_bgra` cannot read.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Error)]
pub enum ChangeError {
    /// The rows are shorter than a thumbnail row.
    #[error("row pitch {row_pitch} is shorter than a {THUMB_WIDTH}-pixel BGRA row")]
    ShortRows {
        /// The row pitch given, in bytes.
        row_pitch: usize,
    },
    /// The buffer holds fewer rows than a thumbnail.
    #[error("{bytes} bytes hold fewer than {THUMB_HEIGHT} rows of {row_pitch} bytes")]
    ShortBuffer {
        /// The buffer's length in bytes.
        bytes: usize,
        /// The row pitch given, in bytes.
        row_pitch: usize,
    },
}

/// Writes the luma of a `THUMB_WIDTH` x `THUMB_HEIGHT` BGRA picture, whose rows start
/// `row_pitch` bytes apart, into `out`. Luma uses the BT.601 weights on full-range values.
pub fn luma_from_bgra(
    bgra: &[u8],
    row_pitch: usize,
    out: &mut Thumbnail,
) -> Result<(), ChangeError> {
    let row_bytes = THUMB_WIDTH * 4;
    if row_pitch < row_bytes {
        return Err(ChangeError::ShortRows { row_pitch });
    }
    // The last row needs only its pixels, not the whole pitch.
    if bgra.len() < row_pitch * (THUMB_HEIGHT - 1) + row_bytes {
        return Err(ChangeError::ShortBuffer {
            bytes: bgra.len(),
            row_pitch,
        });
    }
    let (out_rows, _) = out.as_chunks_mut::<THUMB_WIDTH>();
    for (row, out_row) in bgra.chunks(row_pitch).zip(out_rows) {
        let (pixels, _) = row[..row_bytes].as_chunks::<4>();
        for (pixel, luma) in pixels.iter().zip(out_row) {
            // 0.114 B + 0.587 G + 0.299 R in 8.8 fixed point.
            let weighted =
                u32::from(pixel[0]) * 29 + u32::from(pixel[1]) * 150 + u32::from(pixel[2]) * 77;
            *luma = (weighted >> 8) as u8;
        }
    }
    Ok(())
}

/// How much `next` differs from `prev`, from 0.0 (the same) to 1.0 (every pixel moved by at
/// least `FULL_CHANGE_LUMA`, as when a picture far from mid-grey is inverted).
///
/// Each pixel counts in proportion to how far its luma moved, from nothing below `NOISE_LUMA`
/// to fully at `FULL_CHANGE_LUMA`; the score is the mean over the thumbnail. It never falls when
/// a pixel moves further or another pixel changes.
pub fn change_score(prev: &Thumbnail, next: &Thumbnail) -> f32 {
    let total: u32 = prev
        .iter()
        .zip(next)
        .map(|(&before, &after)| {
            let moved = before.abs_diff(after);
            if moved < NOISE_LUMA {
                0
            } else {
                u32::from(moved.min(FULL_CHANGE_LUMA))
            }
        })
        .sum();
    total as f32 / (THUMB_PIXELS as f32 * f32::from(FULL_CHANGE_LUMA))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A thumbnail of a fixed xorshift pattern with every value away from mid-grey.
    fn pattern() -> Thumbnail {
        let mut seed: u32 = 0x9e37_79b9;
        let mut thumbnail = [0; THUMB_PIXELS];
        for luma in &mut thumbnail {
            seed ^= seed << 13;
            seed ^= seed >> 17;
            seed ^= seed << 5;
            let value = (seed % 96) as u8;
            *luma = if seed & 1 == 0 { value } else { 255 - value };
        }
        thumbnail
    }

    #[test]
    fn identical_thumbnails_score_zero() {
        let thumbnail = pattern();
        assert_eq!(change_score(&thumbnail, &thumbnail), 0.0);
    }

    #[test]
    fn an_inverted_thumbnail_scores_one() {
        let thumbnail = pattern();
        let inverted = thumbnail.map(|luma| 255 - luma);
        assert_eq!(change_score(&thumbnail, &inverted), 1.0);
        let black = [0; THUMB_PIXELS];
        let white = [255; THUMB_PIXELS];
        assert_eq!(change_score(&black, &white), 1.0);
    }

    #[test]
    fn score_rises_with_the_area_that_changes() {
        let before = [16; THUMB_PIXELS];
        let mut previous_score = 0.0;
        for changed in [1, 2, 10, 100, 1000, THUMB_PIXELS] {
            let mut after = before;
            after[..changed].fill(200);
            let score = change_score(&before, &after);
            assert!(score > previous_score, "{changed} pixels: {score}");
            previous_score = score;
        }
        assert_eq!(previous_score, 1.0);
    }

    #[test]
    fn score_rises_with_how_far_pixels_move_until_full_change() {
        let before = [100; THUMB_PIXELS];
        let mut previous_score = 0.0;
        for step in [2, 3, 8, 30, 63, 64] {
            let mut after = before;
            after[..500].fill(100 + step);
            let score = change_score(&before, &after);
            assert!(score > previous_score, "step {step}: {score}");
            previous_score = score;
        }
        let mut further = before;
        further[..500].fill(250);
        assert_eq!(change_score(&before, &further), previous_score);
    }

    #[test]
    fn one_level_of_noise_scores_zero() {
        let before = pattern();
        let after = before.map(|luma| if luma < 128 { luma + 1 } else { luma - 1 });
        assert_eq!(change_score(&before, &after), 0.0);
    }

    #[test]
    fn score_is_symmetric() {
        let before = pattern();
        let mut after = before;
        after[..700].fill(30);
        assert_eq!(change_score(&before, &after), change_score(&after, &before));
    }

    #[test]
    fn luma_reads_bgra_rows_with_padding() {
        let row_pitch = THUMB_WIDTH * 4 + 16;
        let mut bgra = vec![0u8; row_pitch * THUMB_HEIGHT];
        // Pure white in the first pixel, pure green in the last pixel of the last row.
        bgra[..4].copy_from_slice(&[255, 255, 255, 255]);
        let last = row_pitch * (THUMB_HEIGHT - 1) + (THUMB_WIDTH - 1) * 4;
        bgra[last..last + 4].copy_from_slice(&[0, 255, 0, 255]);
        let mut luma = [0; THUMB_PIXELS];
        luma_from_bgra(&bgra, row_pitch, &mut luma).unwrap();
        assert_eq!(luma[0], 255);
        assert_eq!(luma[THUMB_PIXELS - 1], 149);
        assert_eq!(luma[1], 0);
    }

    #[test]
    fn luma_refuses_short_rows_and_buffers() {
        let mut luma = [0; THUMB_PIXELS];
        assert_eq!(
            luma_from_bgra(&[0; 64], 8, &mut luma),
            Err(ChangeError::ShortRows { row_pitch: 8 })
        );
        let row_pitch = THUMB_WIDTH * 4;
        assert_eq!(
            luma_from_bgra(&[0; 64], row_pitch, &mut luma),
            Err(ChangeError::ShortBuffer {
                bytes: 64,
                row_pitch
            })
        );
    }
}
