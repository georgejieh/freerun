//! The JPEG frames of a read: a decoded NV12 picture encoded at quality 80 and base64-encoded,
//! the form the plugin puts in a data URL as it is.

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use libjpeg_turbo_rs::Subsampling;
use libjpeg_turbo_rs::yuv::compress_from_yuv_planes;
use thiserror::Error;

/// JPEG quality of every frame a read returns.
pub const JPEG_QUALITY: u8 = 80;

/// A picture as the decoder writes it: NV12, a luma plane of `height` rows, then a plane of
/// interleaved Cb and Cr samples at half the width and height, every row `pitch` bytes apart.
/// Samples are in the video range BT.601 uses (luma 16 to 235, chroma 16 to 240), as the GPU
/// converts captured pictures.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Nv12Picture {
    /// Width in pixels, even.
    pub width: u32,
    /// Height in pixels, even.
    pub height: u32,
    /// Bytes from the start of one row to the next, in both planes.
    pub pitch: usize,
    /// The luma plane, then the chroma plane.
    pub data: Vec<u8>,
}

impl Nv12Picture {
    /// A picture of `width` x `height` with rows packed, every pixel the colour `y`, `cb`, `cr`.
    pub fn solid(width: u32, height: u32, y: u8, cb: u8, cr: u8) -> Self {
        let luma = width as usize * height as usize;
        let mut data = vec![y; luma + luma / 2];
        for [blue, red] in data[luma..].as_chunks_mut::<2>().0 {
            *blue = cb;
            *red = cr;
        }
        Self {
            width,
            height,
            pitch: width as usize,
            data,
        }
    }

    /// Byte length the planes need at this size and pitch.
    pub fn needed_bytes(&self) -> usize {
        self.pitch * self.height as usize * 3 / 2
    }
}

/// Why a picture could not be encoded.
#[derive(Debug, Error)]
pub enum JpegError {
    /// The picture's size, pitch or byte length do not fit together.
    #[error("a {width}x{height} picture with pitch {pitch} does not fit {bytes} bytes")]
    BadPicture {
        /// Width in pixels.
        width: u32,
        /// Height in pixels.
        height: u32,
        /// Row pitch in bytes.
        pitch: usize,
        /// Bytes held.
        bytes: usize,
    },
    /// The encoder refused the planes.
    #[error("jpeg encoder: {0}")]
    Encoder(String),
}

/// Encodes NV12 pictures as base64 JPEG, keeping its plane buffers between pictures.
#[derive(Debug)]
pub struct JpegEncoder {
    luma_full: [u8; 256],
    chroma_full: [u8; 256],
    luma: Vec<u8>,
    blue: Vec<u8>,
    red: Vec<u8>,
}

impl Default for JpegEncoder {
    fn default() -> Self {
        Self::new()
    }
}

impl JpegEncoder {
    /// An encoder with empty buffers.
    pub fn new() -> Self {
        // JPEG (JFIF) stores BT.601 at full range, so video-range samples are stretched:
        // luma 16..235 to 0..255 and chroma 16..240 to 0..255 around 128.
        let luma_full = std::array::from_fn(|value| {
            ((value as f64 - 16.0) * 255.0 / 219.0)
                .round()
                .clamp(0.0, 255.0) as u8
        });
        let chroma_full = std::array::from_fn(|value| {
            ((value as f64 - 128.0) * 255.0 / 224.0 + 128.0)
                .round()
                .clamp(0.0, 255.0) as u8
        });
        Self {
            luma_full,
            chroma_full,
            luma: Vec::new(),
            blue: Vec::new(),
            red: Vec::new(),
        }
    }

    /// The picture as a JPEG at `JPEG_QUALITY` with 4:2:0 chroma, base64-encoded.
    pub fn encode_base64(&mut self, picture: &Nv12Picture) -> Result<String, JpegError> {
        Ok(STANDARD.encode(self.encode(picture)?))
    }

    /// The picture as a JPEG at `JPEG_QUALITY` with 4:2:0 chroma.
    pub fn encode(&mut self, picture: &Nv12Picture) -> Result<Vec<u8>, JpegError> {
        let width = picture.width as usize;
        let height = picture.height as usize;
        let is_valid = width > 0
            && height > 0
            && width.is_multiple_of(2)
            && height.is_multiple_of(2)
            && picture.pitch >= width
            && picture.data.len() >= picture.needed_bytes();
        if !is_valid {
            return Err(JpegError::BadPicture {
                width: picture.width,
                height: picture.height,
                pitch: picture.pitch,
                bytes: picture.data.len(),
            });
        }
        let (luma_plane, chroma_plane) = picture.data.split_at(picture.pitch * height);
        self.luma.clear();
        for row in luma_plane.chunks(picture.pitch).take(height) {
            self.luma.extend(
                row[..width]
                    .iter()
                    .map(|&value| self.luma_full[usize::from(value)]),
            );
        }
        self.blue.clear();
        self.red.clear();
        for row in chroma_plane.chunks(picture.pitch).take(height / 2) {
            for &[blue, red] in row[..width].as_chunks::<2>().0 {
                self.blue.push(self.chroma_full[usize::from(blue)]);
                self.red.push(self.chroma_full[usize::from(red)]);
            }
        }
        compress_from_yuv_planes(
            &[&self.luma, &self.blue, &self.red],
            width,
            height,
            Subsampling::S420,
            JPEG_QUALITY,
        )
        .map_err(|error| JpegError::Encoder(error.to_string()))
    }
}

/// `bytes` base64-encoded with the standard alphabet and padding.
pub fn to_base64(bytes: &[u8]) -> String {
    STANDARD.encode(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_solid_picture_decodes_to_its_colour() {
        // Video-range BT.601 for RGB (128, 96, 64).
        let picture = Nv12Picture::solid(64, 36, 104, 109, 144);
        let jpeg = JpegEncoder::new().encode(&picture).unwrap();
        let mut decoder = zune_jpeg::JpegDecoder::new(std::io::Cursor::new(jpeg));
        let pixels = decoder.decode().unwrap();
        let info = decoder.info().unwrap();
        assert_eq!((info.width, info.height), (64, 36));
        let centre = (18 * 64 + 32) * 3;
        let rgb = &pixels[centre..centre + 3];
        for (got, want) in rgb.iter().zip([128u8, 96, 64]) {
            assert!(got.abs_diff(want) <= 4, "{rgb:?}");
        }
    }

    #[test]
    fn a_padded_pitch_is_read_row_by_row() {
        let packed = Nv12Picture::solid(16, 8, 180, 90, 200);
        let mut padded = Nv12Picture {
            width: 16,
            height: 8,
            pitch: 32,
            data: vec![0; 32 * 12],
        };
        for row in 0..12 {
            padded.data[row * 32..row * 32 + 16].copy_from_slice(&packed.data[row * 16..][..16]);
        }
        let mut encoder = JpegEncoder::new();
        assert_eq!(
            encoder.encode(&packed).unwrap(),
            encoder.encode(&padded).unwrap()
        );
    }

    #[test]
    fn odd_or_short_pictures_are_refused() {
        let mut encoder = JpegEncoder::new();
        let mut odd = Nv12Picture::solid(16, 8, 16, 128, 128);
        odd.width = 15;
        assert!(matches!(
            encoder.encode(&odd),
            Err(JpegError::BadPicture { .. })
        ));
        let mut short = Nv12Picture::solid(16, 8, 16, 128, 128);
        short.data.truncate(100);
        assert!(encoder.encode(&short).is_err());
    }

    #[test]
    fn base64_has_the_standard_alphabet_and_padding() {
        assert_eq!(to_base64(b"freerun"), "ZnJlZXJ1bg==");
    }
}
