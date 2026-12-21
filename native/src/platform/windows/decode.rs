//! H.264 decoding for reads on Windows, with the system's H.264 decoder, a Media Foundation
//! transform.
//!
//! Each decode worker makes its own decoder on its own thread. The decoder decodes on the GPU
//! (DXVA) when it takes a Direct3D 11 device: decoded pictures stay in GPU memory and one copy
//! to a staging texture brings each requested picture back. Otherwise it decodes in software
//! into memory. Low-latency mode makes it return each picture as soon as its unit is decoded,
//! which needs a stream in capture order, as the encoder makes.

use windows::Win32::Graphics::Direct3D11::{
    D3D11_BOX, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, ID3D11Texture2D,
};
use windows::Win32::Media::MediaFoundation::{
    IMFDXGIBuffer, IMFDXGIDeviceManager, IMFSample, IMFTransform, MF_E_NOTACCEPTING,
    MF_E_TRANSFORM_NEED_MORE_INPUT, MF_E_TRANSFORM_STREAM_CHANGE, MF_MT_DEFAULT_STRIDE,
    MF_MT_FRAME_SIZE, MFCreateMemoryBuffer, MFCreateSample, MFSampleExtension_CleanPoint,
    MFT_MESSAGE_COMMAND_FLUSH, MFT_OUTPUT_DATA_BUFFER, MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES,
    MFT_OUTPUT_STREAM_PROVIDES_SAMPLES,
};
use windows::core::{Interface, Result};

mod setup;

use self::setup::{open, set_nv12_output};
use super::com::ComApartment;
use super::encode::{MediaFoundation, shut_down};
use super::gpu::Gpu;
use crate::h264::{NalKind, nal_units};
use crate::jpeg::Nv12Picture;
use crate::live::workers::{DecodeError, FrameDecoder};
use crate::scale::Size;

/// Time between units given to the decoder, in 100 ns units; only the order matters.
const UNIT_HNS: i64 = 333_333;
/// Most output types looked through for NV12.
const MAX_OUTPUT_TYPES: u32 = 64;
/// Most outputs pulled for one input before the decoder is taken to be stuck.
const MAX_PULLS: usize = 8;

/// Where decoding runs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DecodeMode {
    /// On the GPU, through DXVA.
    Hardware,
    /// On the CPU.
    Software,
}

impl DecodeMode {
    /// The mode's name in status reports.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Hardware => "dxva",
            Self::Software => "software",
        }
    }
}

/// The GPU side of a hardware decoder: its device, kept alive for the transform, and the
/// texture pictures are copied to for reading.
struct GpuOutput {
    gpu: Gpu,
    _manager: IMFDXGIDeviceManager,
    staging: ID3D11Texture2D,
}

/// One H.264 decoder on the thread that made it.
pub struct MediaDecoder {
    transform: IMFTransform,
    gpu: Option<GpuOutput>,
    size: Size,
    /// The output pictures' size, which may be padded past `size`, and their row pitch.
    frame_size: Size,
    stride: usize,
    provides_samples: bool,
    output_bytes: u32,
    // Fields drop in order: the transform and device before Media Foundation and COM.
    _media: MediaFoundation,
    _apartment: ComApartment,
}

impl MediaDecoder {
    /// A decoder for pictures of `size`, on the GPU unless `mode` is software or the GPU
    /// decoder does not start.
    pub fn new(size: Size, mode: DecodeMode) -> std::result::Result<Self, DecodeError> {
        let apartment = ComApartment::multithreaded().map_err(error)?;
        let media = MediaFoundation::start().map_err(error)?;
        let opened = match mode {
            DecodeMode::Hardware => open(size, true).or_else(|_| open(size, false)),
            DecodeMode::Software => open(size, false),
        };
        let (transform, gpu) = opened.map_err(error)?;
        let mut decoder = Self {
            transform,
            gpu,
            size,
            frame_size: size,
            stride: size.width as usize,
            provides_samples: false,
            output_bytes: 0,
            _media: media,
            _apartment: apartment,
        };
        decoder.read_output_format().map_err(error)?;
        Ok(decoder)
    }

    /// Where it decodes.
    pub fn mode(&self) -> DecodeMode {
        if self.gpu.is_some() {
            DecodeMode::Hardware
        } else {
            DecodeMode::Software
        }
    }

    fn read_output_format(&mut self) -> Result<()> {
        // SAFETY: reads the state of the live transform on its thread.
        unsafe {
            let current = self.transform.GetOutputCurrentType(0)?;
            let packed = current.GetUINT64(&MF_MT_FRAME_SIZE)?;
            self.frame_size = Size::new((packed >> 32) as u32, packed as u32);
            self.stride = current
                .GetUINT32(&MF_MT_DEFAULT_STRIDE)
                .map_or(self.frame_size.width as usize, |stride| stride as usize);
            let info = self.transform.GetOutputStreamInfo(0)?;
            let provides = (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES.0
                | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES.0) as u32;
            self.provides_samples = info.dwFlags & provides != 0;
            self.output_bytes = info.cbSize;
        }
        Ok(())
    }

    fn feed(&mut self, unit: &[u8], seq: u64) -> Result<()> {
        let length = u32::try_from(unit.len()).unwrap_or(u32::MAX);
        // SAFETY: the buffer is new and owned here, locked for exactly its length while the
        // unit is copied in, then handed to the transform on its thread.
        unsafe {
            let buffer = MFCreateMemoryBuffer(length)?;
            let mut data = std::ptr::null_mut();
            buffer.Lock(&mut data, None, None)?;
            std::ptr::copy_nonoverlapping(unit.as_ptr(), data, unit.len());
            buffer.Unlock()?;
            buffer.SetCurrentLength(length)?;
            let sample = MFCreateSample()?;
            sample.AddBuffer(&buffer)?;
            sample.SetSampleTime(seq as i64 * UNIT_HNS)?;
            sample.SetSampleDuration(UNIT_HNS)?;
            if is_idr(unit) {
                sample.SetUINT32(&MFSampleExtension_CleanPoint, 1)?;
            }
            match self.transform.ProcessInput(0, &sample, 0) {
                Err(failure) if failure.code() == MF_E_NOTACCEPTING => {
                    while self.pull()?.is_some() {}
                    self.transform.ProcessInput(0, &sample, 0)
                }
                result => result,
            }
        }
    }

    /// The next decoded picture, or `None` when the decoder needs more input.
    fn pull(&mut self) -> Result<Option<IMFSample>> {
        for _ in 0..MAX_PULLS {
            let offered = if self.provides_samples {
                None
            } else {
                // SAFETY: the sample and buffer are new and owned here.
                unsafe {
                    let sample = MFCreateSample()?;
                    let bytes = self.output_bytes.max(self.frame_bytes());
                    sample.AddBuffer(&MFCreateMemoryBuffer(bytes)?)?;
                    Some(sample)
                }
            };
            let mut buffers = [MFT_OUTPUT_DATA_BUFFER {
                dwStreamID: 0,
                pSample: std::mem::ManuallyDrop::new(offered),
                dwStatus: 0,
                pEvents: std::mem::ManuallyDrop::new(None),
            }];
            let mut status = 0u32;
            // SAFETY: the output structure is a valid local. Whatever the call returns, its
            // sample and events fields each hold at most one reference, offered here or made
            // by the decoder, and both are taken back below.
            let result = unsafe { self.transform.ProcessOutput(0, &mut buffers, &mut status) };
            let [buffer] = buffers;
            let sample = std::mem::ManuallyDrop::into_inner(buffer.pSample);
            drop(std::mem::ManuallyDrop::into_inner(buffer.pEvents));
            match result {
                Ok(()) => return Ok(sample),
                Err(failure) if failure.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => {
                    return Ok(None);
                }
                Err(failure) if failure.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                    set_nv12_output(&self.transform)?;
                    self.read_output_format()?;
                }
                Err(failure) => return Err(failure),
            }
        }
        Ok(None)
    }

    fn frame_bytes(&self) -> u32 {
        let bytes = self.stride * self.frame_size.height as usize * 3 / 2;
        u32::try_from(bytes).unwrap_or(u32::MAX)
    }

    /// Copies the picture in `sample` into `picture`, cropped to the decoder's size.
    fn read_picture(&self, sample: &IMFSample, picture: &mut Nv12Picture) -> Result<()> {
        // SAFETY: the sample is live and owned here; its first buffer is read once.
        let buffer = unsafe { sample.GetBufferByIndex(0) }?;
        match (&self.gpu, buffer.cast::<IMFDXGIBuffer>()) {
            (Some(output), Ok(dxgi)) => self.read_texture(output, &dxgi, picture),
            _ => {
                // SAFETY: the buffer is locked for reading and unlocked before return; the
                // copy reads at most its current length.
                unsafe {
                    let mut data = std::ptr::null_mut();
                    let mut length = 0u32;
                    buffer.Lock(&mut data, None, Some(&mut length))?;
                    let bytes = std::slice::from_raw_parts(data, length as usize);
                    copy_planes(
                        bytes,
                        self.stride,
                        self.frame_size.height,
                        self.size,
                        picture,
                    );
                    buffer.Unlock()?;
                }
                Ok(())
            }
        }
    }

    fn read_texture(
        &self,
        output: &GpuOutput,
        dxgi: &IMFDXGIBuffer,
        picture: &mut Nv12Picture,
    ) -> Result<()> {
        let context = output.gpu.context();
        // SAFETY: the decoder's texture and the staging texture are live on the same device;
        // the box lies inside both, at even coordinates as NV12 needs; the staging texture is
        // mapped for reading, read within its rows and unmapped before return.
        unsafe {
            let mut texture: Option<ID3D11Texture2D> = None;
            dxgi.GetResource(&ID3D11Texture2D::IID, (&raw mut texture).cast())?;
            let texture = texture
                .ok_or_else(|| windows::core::Error::from(windows::Win32::Foundation::E_POINTER))?;
            let index = dxgi.GetSubresourceIndex()?;
            let region = D3D11_BOX {
                left: 0,
                top: 0,
                front: 0,
                right: self.size.width,
                bottom: self.size.height,
                back: 1,
            };
            context.CopySubresourceRegion(
                &output.staging,
                0,
                0,
                0,
                0,
                &texture,
                index,
                Some(&region),
            );
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            context.Map(&output.staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
            let pitch = mapped.RowPitch as usize;
            let length = pitch * self.size.height as usize * 3 / 2;
            let bytes = std::slice::from_raw_parts(mapped.pData.cast::<u8>(), length);
            copy_planes(bytes, pitch, self.size.height, self.size, picture);
            context.Unmap(&output.staging, 0);
        }
        Ok(())
    }
}

impl Drop for MediaDecoder {
    fn drop(&mut self) {
        shut_down(&self.transform);
    }
}

impl FrameDecoder for MediaDecoder {
    fn reset(&mut self) -> std::result::Result<(), DecodeError> {
        // SAFETY: a flush of the live transform on its thread drops the units it holds.
        unsafe { self.transform.ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0) }.map_err(error)
    }

    fn decode(
        &mut self,
        unit: &[u8],
        seq: u64,
        picture: Option<&mut Nv12Picture>,
    ) -> std::result::Result<(), DecodeError> {
        self.feed(unit, seq).map_err(error)?;
        let wanted = seq as i64 * UNIT_HNS;
        let mut found = None;
        while let Some(sample) = self.pull().map_err(error)? {
            // SAFETY: reads the time of a live sample.
            if unsafe { sample.GetSampleTime() }.ok() == Some(wanted) {
                found = Some(sample);
            }
        }
        match (picture, found) {
            (None, _) => Ok(()),
            (Some(picture), Some(sample)) => self.read_picture(&sample, picture).map_err(error),
            (Some(_), None) => Err(DecodeError(format!(
                "the decoder returned no picture for unit {seq}"
            ))),
        }
    }
}

fn error(failure: windows::core::Error) -> DecodeError {
    DecodeError(format!("windows: {failure}"))
}

/// Whether an access unit holds an IDR slice.
fn is_idr(unit: &[u8]) -> bool {
    nal_units(unit).any(|nal| {
        nal.first()
            .is_some_and(|&header| NalKind::from_header(header) == NalKind::IdrSlice)
    })
}

/// Copies the NV12 planes in `bytes`, rows `pitch` apart and the chroma plane after `rows` luma
/// rows, into `picture` at `size` with packed rows.
fn copy_planes(bytes: &[u8], pitch: usize, rows: u32, size: Size, picture: &mut Nv12Picture) {
    let width = size.width as usize;
    let height = size.height as usize;
    picture.width = size.width;
    picture.height = size.height;
    picture.pitch = width;
    picture.data.clear();
    let chroma_start = pitch * rows as usize;
    let luma = (0..height).map(|row| row * pitch);
    let chroma = (0..height / 2).map(|row| chroma_start + row * pitch);
    for start in luma.chain(chroma) {
        match bytes.get(start..start + width) {
            Some(row) => picture.data.extend_from_slice(row),
            None => picture.data.resize(picture.data.len() + width, 0),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn planes_are_cropped_to_the_picture_and_packed() {
        // A 4x2 picture in a decoder frame of pitch 6 and 4 rows.
        let mut bytes = vec![0u8; 6 * 4 * 3 / 2];
        for (index, byte) in bytes.iter_mut().enumerate() {
            *byte = index as u8;
        }
        let mut picture = Nv12Picture::default();
        copy_planes(&bytes, 6, 4, Size::new(4, 2), &mut picture);
        assert_eq!((picture.width, picture.height, picture.pitch), (4, 2, 4));
        assert_eq!(picture.data, [0, 1, 2, 3, 6, 7, 8, 9, 24, 25, 26, 27]);
    }
}
