//! Making the decoder: its types, low-latency mode and, on the GPU, its Direct3D device.

use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_NV12;
use windows::Win32::Media::MediaFoundation::{
    CLSID_MSH264DecoderMFT, IMFDXGIDeviceManager, IMFMediaType, IMFTransform,
    MF_E_INVALIDMEDIATYPE, MF_LOW_LATENCY, MF_MT_FRAME_RATE, MF_MT_FRAME_SIZE, MF_MT_MAJOR_TYPE,
    MF_MT_SUBTYPE, MF_SA_D3D11_AWARE, MFCreateDXGIDeviceManager, MFCreateMediaType,
    MFMediaType_Video, MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, MFT_MESSAGE_NOTIFY_START_OF_STREAM,
    MFT_MESSAGE_SET_D3D_MANAGER, MFVideoFormat_H264, MFVideoFormat_NV12,
};
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::core::{Interface, Result};

use super::{GpuOutput, MAX_OUTPUT_TYPES};
use crate::platform::windows::encode::shut_down;
use crate::platform::windows::gpu::Gpu;
use crate::scale::Size;

/// The decoder, with its input and output types set and streaming begun, and its GPU output
/// when `on_gpu`.
pub(super) fn open(size: Size, on_gpu: bool) -> Result<(IMFTransform, Option<GpuOutput>)> {
    // SAFETY: the transform is new and configured on this thread.
    let transform: IMFTransform =
        unsafe { CoCreateInstance(&CLSID_MSH264DecoderMFT, None, CLSCTX_INPROC_SERVER) }?;
    let opened = (|| -> Result<Option<GpuOutput>> {
        // SAFETY: every call configures the new transform or the new device on this thread;
        // the device manager outlives the transform's use of it, as both are kept together.
        unsafe {
            let attributes = transform.GetAttributes()?;
            attributes.SetUINT32(&MF_LOW_LATENCY, 1)?;
            let gpu = if on_gpu {
                if attributes.GetUINT32(&MF_SA_D3D11_AWARE).unwrap_or(0) == 0 {
                    return Err(windows::core::Error::from(
                        windows::Win32::Foundation::E_NOTIMPL,
                    ));
                }
                let gpu = Gpu::new(None)?;
                let mut token = 0u32;
                let mut manager = None;
                MFCreateDXGIDeviceManager(&mut token, &mut manager)?;
                let manager: IMFDXGIDeviceManager = manager.ok_or_else(|| {
                    windows::core::Error::from(windows::Win32::Foundation::E_POINTER)
                })?;
                manager.ResetDevice(gpu.device(), token)?;
                transform.ProcessMessage(MFT_MESSAGE_SET_D3D_MANAGER, manager.as_raw() as usize)?;
                let staging = gpu.staging(size, DXGI_FORMAT_NV12)?;
                Some(GpuOutput {
                    gpu,
                    _manager: manager,
                    staging,
                })
            } else {
                None
            };
            transform.SetInputType(0, &h264_type(size)?, 0)?;
            set_nv12_output(&transform)?;
            transform.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)?;
            transform.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)?;
            Ok(gpu)
        }
    })();
    match opened {
        Ok(gpu) => Ok((transform, gpu)),
        Err(failure) => {
            shut_down(&transform);
            Err(failure)
        }
    }
}

fn h264_type(size: Size) -> Result<IMFMediaType> {
    // SAFETY: the type is new and owned here; each call stores a value.
    unsafe {
        let media_type = MFCreateMediaType()?;
        media_type.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
        media_type.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_H264)?;
        media_type.SetUINT64(
            &MF_MT_FRAME_SIZE,
            (u64::from(size.width) << 32) | u64::from(size.height),
        )?;
        media_type.SetUINT64(&MF_MT_FRAME_RATE, (30u64 << 32) | 1)?;
        Ok(media_type)
    }
}

/// Sets the first NV12 output type the decoder offers.
pub(super) fn set_nv12_output(transform: &IMFTransform) -> Result<()> {
    for index in 0..MAX_OUTPUT_TYPES {
        // SAFETY: reads and sets types of the live transform on its thread.
        unsafe {
            let offered = transform.GetOutputAvailableType(0, index)?;
            if offered.GetGUID(&MF_MT_SUBTYPE)? == MFVideoFormat_NV12 {
                return transform.SetOutputType(0, &offered, 0);
            }
        }
    }
    Err(windows::core::Error::from(MF_E_INVALIDMEDIATYPE))
}
