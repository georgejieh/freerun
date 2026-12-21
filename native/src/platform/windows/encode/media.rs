//! Media Foundation pieces both encoders use: the runtime, finding encoders, media types, codec
//! settings and reading encoded samples.

use std::mem::ManuallyDrop;

use windows::Win32::Foundation::LUID;
use windows::Win32::Media::MediaFoundation::{
    CODECAPI_AVEncCommonMeanBitRate, CODECAPI_AVEncCommonRateControlMode,
    CODECAPI_AVEncMPVDefaultBPictureCount, CODECAPI_AVEncMPVGOPSize,
    CODECAPI_AVEncVideoForceKeyFrame, CODECAPI_AVLowLatencyMode, ICodecAPI, IMFActivate,
    IMFAttributes, IMFMediaType, IMFSample, IMFShutdown, IMFTransform,
    MF_E_TRANSFORM_NEED_MORE_INPUT, MF_E_TRANSFORM_STREAM_CHANGE, MF_MT_AVG_BITRATE,
    MF_MT_FRAME_RATE, MF_MT_FRAME_SIZE, MF_MT_INTERLACE_MODE, MF_MT_MAJOR_TYPE,
    MF_MT_MPEG_SEQUENCE_HEADER, MF_MT_MPEG2_PROFILE, MF_MT_PIXEL_ASPECT_RATIO, MF_MT_SUBTYPE,
    MF_VERSION, MFCreateAlignedMemoryBuffer, MFCreateAttributes, MFCreateMediaType,
    MFCreateMemoryBuffer, MFCreateSample, MFMediaType_Video, MFSTARTUP_FULL, MFShutdown, MFStartup,
    MFT_CATEGORY_VIDEO_ENCODER, MFT_ENUM_ADAPTER_LUID, MFT_ENUM_FLAG, MFT_ENUM_FLAG_HARDWARE,
    MFT_ENUM_FLAG_SORTANDFILTER, MFT_FRIENDLY_NAME_Attribute, MFT_OUTPUT_DATA_BUFFER,
    MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES, MFT_OUTPUT_STREAM_PROVIDES_SAMPLES,
    MFT_REGISTER_TYPE_INFO, MFTEnum2, MFTEnumEx, MFVideoFormat_H264, MFVideoFormat_NV12,
    MFVideoInterlace_Progressive, eAVEncCommonRateControlMode_CBR, eAVEncH264VProfile_High,
};
use windows::Win32::System::Com::CoTaskMemFree;
use windows::Win32::System::Variant::VARIANT;
use windows::core::{GUID, Interface, PWSTR, Result};

use crate::scale::Size;

/// Smallest output buffer offered to an encoder that does not provide its own samples.
const MIN_OUTPUT_BYTES: u32 = 1 << 20;
/// Most output types looked through for one with the subtype in use.
const MAX_OUTPUT_TYPES: u32 = 64;

/// Media Foundation started on this thread, shut down when dropped.
pub(in crate::platform::windows) struct MediaFoundation(());

impl MediaFoundation {
    pub(in crate::platform::windows) fn start() -> Result<Self> {
        // SAFETY: no pointers; a success is balanced by MFShutdown in Drop.
        unsafe { MFStartup(MF_VERSION, MFSTARTUP_FULL) }?;
        Ok(Self(()))
    }
}

impl Drop for MediaFoundation {
    fn drop(&mut self) {
        // SAFETY: balances the successful MFStartup of `start`.
        let _ = unsafe { MFShutdown() };
    }
}

/// One encoder the system lists.
pub(super) struct EncoderEntry {
    pub(super) activate: IMFActivate,
    pub(super) name: String,
}

/// The hardware H.264 encoders for NV12 input, those on the adapter `luid` when it is given.
pub(super) fn hardware_encoders(luid: Option<LUID>) -> Vec<EncoderEntry> {
    let flags = MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SORTANDFILTER;
    let listed = luid
        .and_then(|luid| enumerate(flags, Some(luid)).ok())
        .filter(|entries| !entries.is_empty());
    match listed {
        Some(entries) => entries,
        None => enumerate(flags, None).unwrap_or_default(),
    }
}

fn enumerate(flags: MFT_ENUM_FLAG, luid: Option<LUID>) -> Result<Vec<EncoderEntry>> {
    let input = MFT_REGISTER_TYPE_INFO {
        guidMajorType: MFMediaType_Video,
        guidSubtype: MFVideoFormat_NV12,
    };
    let output = MFT_REGISTER_TYPE_INFO {
        guidMajorType: MFMediaType_Video,
        guidSubtype: MFVideoFormat_H264,
    };
    let mut activates: *mut Option<IMFActivate> = std::ptr::null_mut();
    let mut count = 0u32;
    // SAFETY: the type infos are valid locals; the out pointers receive an array that is freed
    // below with CoTaskMemFree after each entry is taken.
    unsafe {
        match luid {
            Some(luid) => {
                let mut attributes = None;
                MFCreateAttributes(&mut attributes, 1)?;
                let attributes: IMFAttributes = attributes.ok_or_else(|| {
                    windows::core::Error::from(windows::Win32::Foundation::E_POINTER)
                })?;
                let bytes = std::slice::from_raw_parts(
                    (&luid as *const LUID).cast::<u8>(),
                    std::mem::size_of::<LUID>(),
                );
                attributes.SetBlob(&MFT_ENUM_ADAPTER_LUID, bytes)?;
                MFTEnum2(
                    MFT_CATEGORY_VIDEO_ENCODER,
                    flags,
                    Some(&input),
                    Some(&output),
                    &attributes,
                    &mut activates,
                    &mut count,
                )?;
            }
            None => MFTEnumEx(
                MFT_CATEGORY_VIDEO_ENCODER,
                flags,
                Some(&input),
                Some(&output),
                &mut activates,
                &mut count,
            )?,
        }
        if activates.is_null() {
            return Ok(Vec::new());
        }
        let listed = std::slice::from_raw_parts_mut(activates, count as usize);
        let entries = listed
            .iter_mut()
            .filter_map(Option::take)
            .map(|activate| {
                let name = activate
                    .cast::<IMFAttributes>()
                    .map(|attributes| string(&attributes, &MFT_FRIENDLY_NAME_Attribute))
                    .unwrap_or_default();
                EncoderEntry { activate, name }
            })
            .collect();
        CoTaskMemFree(Some(activates as *const _));
        Ok(entries)
    }
}

fn string(attributes: &IMFAttributes, key: &GUID) -> String {
    let mut value = PWSTR::null();
    let mut length = 0u32;
    // SAFETY: on success the string is allocated for the caller, read once and freed.
    unsafe {
        if attributes
            .GetAllocatedString(key, &mut value, &mut length)
            .is_err()
        {
            return String::new();
        }
        let text = value.to_string().unwrap_or_default();
        CoTaskMemFree(Some(value.0 as *const _));
        text
    }
}

/// What the encoder is asked for.
#[derive(Debug, Clone, Copy)]
pub(super) struct Settings {
    pub(super) size: Size,
    pub(super) fps: u32,
    pub(super) bitrate: u32,
    pub(super) backstop_frames: u32,
}

fn packed(high: u32, low: u32) -> u64 {
    (u64::from(high) << 32) | u64::from(low)
}

fn video_type(subtype: &GUID, settings: &Settings) -> Result<IMFMediaType> {
    // SAFETY: the type is new and owned here; each call stores a value.
    unsafe {
        let media_type = MFCreateMediaType()?;
        media_type.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
        media_type.SetGUID(&MF_MT_SUBTYPE, subtype)?;
        media_type.SetUINT64(
            &MF_MT_FRAME_SIZE,
            packed(settings.size.width, settings.size.height),
        )?;
        media_type.SetUINT64(&MF_MT_FRAME_RATE, packed(settings.fps, 1))?;
        media_type.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, packed(1, 1))?;
        media_type.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
        Ok(media_type)
    }
}

/// H.264 High profile output at the settings' size, rate and bitrate.
pub(super) fn output_type(settings: &Settings) -> Result<IMFMediaType> {
    let media_type = video_type(&MFVideoFormat_H264, settings)?;
    // SAFETY: the type is owned here; each call stores a value.
    unsafe {
        media_type.SetUINT32(&MF_MT_AVG_BITRATE, settings.bitrate)?;
        media_type.SetUINT32(&MF_MT_MPEG2_PROFILE, eAVEncH264VProfile_High.0 as u32)?;
    }
    Ok(media_type)
}

/// NV12 input at the settings' size and rate.
pub(super) fn input_type(settings: &Settings) -> Result<IMFMediaType> {
    video_type(&MFVideoFormat_NV12, settings)
}

/// Settings an encoder refused, by name. An encoder may refuse one and still behave as asked,
/// which the stream itself shows.
pub(super) fn apply_codec_settings(codec: &ICodecAPI, settings: &Settings) -> Vec<&'static str> {
    let values: [(&'static str, GUID, VARIANT); 5] = [
        (
            "low_latency",
            CODECAPI_AVLowLatencyMode,
            VARIANT::from(true),
        ),
        (
            "rate_control",
            CODECAPI_AVEncCommonRateControlMode,
            VARIANT::from(eAVEncCommonRateControlMode_CBR.0 as u32),
        ),
        (
            "mean_bitrate",
            CODECAPI_AVEncCommonMeanBitRate,
            VARIANT::from(settings.bitrate),
        ),
        (
            "gop_size",
            CODECAPI_AVEncMPVGOPSize,
            VARIANT::from(settings.backstop_frames),
        ),
        (
            "b_frames",
            CODECAPI_AVEncMPVDefaultBPictureCount,
            VARIANT::from(0u32),
        ),
    ];
    values
        .iter()
        // SAFETY: the GUID and the value are valid locals for the call.
        .filter(|(_, api, value)| unsafe { codec.SetValue(api, value) }.is_err())
        .map(|(name, _, _)| *name)
        .collect()
}

/// Asks the encoder to encode the next input frame as a keyframe. An encoder may not honour
/// it, so the output stage reads each unit to see whether it is an IDR picture.
pub(super) fn force_keyframe(codec: &ICodecAPI) -> Result<()> {
    let value = VARIANT::from(1u32);
    // SAFETY: the GUID and the value are valid locals for the call.
    unsafe { codec.SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &value) }
}

/// How an encoder hands out output.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct OutputStream {
    /// Whether it provides its own samples.
    provides_samples: bool,
    /// The size of the buffer to offer when it does not.
    buffer_bytes: u32,
    /// The alignment, in bytes, that an offered buffer needs; 0 or 1 when any will do.
    alignment: u32,
}

/// How `transform` hands out output now.
pub(super) fn output_stream(transform: &IMFTransform) -> Result<OutputStream> {
    // SAFETY: reads stream information of a live transform.
    let info = unsafe { transform.GetOutputStreamInfo(0) }?;
    let provides =
        (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES.0 | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES.0) as u32;
    Ok(OutputStream {
        provides_samples: info.dwFlags & provides != 0,
        buffer_bytes: info.cbSize.max(MIN_OUTPUT_BYTES),
        alignment: info.cbAlignment,
    })
}

/// A new sample with one memory buffer as `stream` asks for.
fn output_sample(stream: &OutputStream) -> Result<IMFSample> {
    // SAFETY: the sample and buffer are new and owned here.
    unsafe {
        let sample = MFCreateSample()?;
        let buffer = if stream.alignment > 1 {
            // The call takes the alignment less one, as the MF_*_BYTE_ALIGNMENT values are.
            MFCreateAlignedMemoryBuffer(stream.buffer_bytes, stream.alignment - 1)?
        } else {
            MFCreateMemoryBuffer(stream.buffer_bytes)?
        };
        sample.AddBuffer(&buffer)?;
        Ok(sample)
    }
}

/// One encoded sample, or `None` when the encoder needs more input. A change of output format
/// is accepted, `stream` is read again and the call is tried again.
pub(super) fn pull_output(
    transform: &IMFTransform,
    stream: &mut OutputStream,
) -> Result<Option<IMFSample>> {
    for _ in 0..4 {
        let offered = if stream.provides_samples {
            None
        } else {
            Some(output_sample(stream)?)
        };
        let mut buffers = [MFT_OUTPUT_DATA_BUFFER {
            dwStreamID: 0,
            pSample: ManuallyDrop::new(offered),
            dwStatus: 0,
            pEvents: ManuallyDrop::new(None),
        }];
        let mut status = 0u32;
        // SAFETY: the output structure is a valid local. Whatever the call returns, its sample
        // and events fields each hold at most one reference, offered here or made by the
        // encoder, and both are taken back below.
        let result = unsafe { transform.ProcessOutput(0, &mut buffers, &mut status) };
        let [buffer] = buffers;
        let sample = ManuallyDrop::into_inner(buffer.pSample);
        drop(ManuallyDrop::into_inner(buffer.pEvents));
        match result {
            Ok(()) => return Ok(sample),
            Err(error) if error.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => return Ok(None),
            Err(error) if error.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                drop(sample);
                choose_output_type(transform)?;
                *stream = output_stream(transform)?;
            }
            Err(error) => return Err(error),
        }
    }
    Ok(None)
}

/// Sets the output type after the encoder changed its output format: the first type it offers
/// with the H.264 subtype in use, or its first offer when none has it.
fn choose_output_type(transform: &IMFTransform) -> Result<()> {
    // SAFETY: reads and sets types of a live transform.
    unsafe {
        let first = transform.GetOutputAvailableType(0, 0)?;
        let mut chosen = None;
        for index in 0..MAX_OUTPUT_TYPES {
            let Ok(offered) = transform.GetOutputAvailableType(0, index) else {
                break;
            };
            if offered
                .GetGUID(&MF_MT_SUBTYPE)
                .is_ok_and(|subtype| subtype == MFVideoFormat_H264)
            {
                chosen = Some(offered);
                break;
            }
        }
        transform.SetOutputType(0, chosen.as_ref().unwrap_or(&first), 0)
    }
}

/// The bytes of a sample.
pub(super) fn sample_bytes(sample: &IMFSample) -> Result<Vec<u8>> {
    // SAFETY: the buffer is locked while its bytes are copied and unlocked after.
    unsafe {
        let buffer = sample.ConvertToContiguousBuffer()?;
        let mut data: *mut u8 = std::ptr::null_mut();
        let mut length = 0u32;
        buffer.Lock(&mut data, None, Some(&mut length))?;
        let bytes = if data.is_null() {
            Vec::new()
        } else {
            std::slice::from_raw_parts(data, length as usize).to_vec()
        };
        buffer.Unlock()?;
        Ok(bytes)
    }
}

/// The sample's time in microseconds.
pub(super) fn sample_time_us(sample: &IMFSample) -> Option<u64> {
    // SAFETY: reads an attribute of a live sample.
    let hns = unsafe { sample.GetSampleTime() }.ok()?;
    u64::try_from(hns / 10).ok()
}

/// The sequence header (parameter sets) the encoder reports on its output type, if any.
pub(super) fn sequence_header(transform: &IMFTransform) -> Vec<u8> {
    // SAFETY: the blob is allocated for the caller, copied once and freed.
    unsafe {
        let Ok(media_type) = transform.GetOutputCurrentType(0) else {
            return Vec::new();
        };
        let mut data: *mut u8 = std::ptr::null_mut();
        let mut length = 0u32;
        if media_type
            .GetAllocatedBlob(&MF_MT_MPEG_SEQUENCE_HEADER, &mut data, &mut length)
            .is_err()
            || data.is_null()
        {
            return Vec::new();
        }
        let header = std::slice::from_raw_parts(data, length as usize).to_vec();
        CoTaskMemFree(Some(data as *const _));
        header
    }
}

/// Shuts a transform down, releasing its hardware session at once.
pub(in crate::platform::windows) fn shut_down(transform: &IMFTransform) {
    if let Ok(shutdown) = transform.cast::<IMFShutdown>() {
        // SAFETY: shutting down a live transform has no other precondition.
        let _ = unsafe { shutdown.Shutdown() };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_offered_buffer_has_the_size_and_alignment_the_stream_asks_for() {
        let _runtime = MediaFoundation::start().expect("Media Foundation starts");
        for alignment in [0, 1, 16, 64, 512] {
            let stream = OutputStream {
                provides_samples: false,
                buffer_bytes: 4096,
                alignment,
            };
            let sample = output_sample(&stream).expect("a sample");
            let mut data: *mut u8 = std::ptr::null_mut();
            let mut capacity = 0u32;
            // SAFETY: the buffer is live; it is locked only to read where its memory lies.
            unsafe {
                let buffer = sample.GetBufferByIndex(0).expect("a buffer");
                buffer
                    .Lock(&mut data, Some(&mut capacity), None)
                    .expect("the buffer locks");
                buffer.Unlock().expect("the buffer unlocks");
            }
            assert!(capacity >= 4096, "{capacity} bytes");
            if alignment > 1 {
                assert_eq!(data as usize % alignment as usize, 0, "at {data:p}");
            }
        }
    }
}
