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
    MF_VERSION, MFCreateAttributes, MFCreateMediaType, MFCreateMemoryBuffer, MFCreateSample,
    MFMediaType_Video, MFSTARTUP_FULL, MFShutdown, MFStartup, MFT_CATEGORY_VIDEO_ENCODER,
    MFT_ENUM_ADAPTER_LUID, MFT_ENUM_FLAG, MFT_ENUM_FLAG_HARDWARE, MFT_ENUM_FLAG_SORTANDFILTER,
    MFT_FRIENDLY_NAME_Attribute, MFT_OUTPUT_DATA_BUFFER, MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES,
    MFT_OUTPUT_STREAM_PROVIDES_SAMPLES, MFT_REGISTER_TYPE_INFO, MFTEnum2, MFTEnumEx,
    MFVideoFormat_H264, MFVideoFormat_NV12, MFVideoInterlace_Progressive,
    eAVEncCommonRateControlMode_CBR, eAVEncH264VProfile_High,
};
use windows::Win32::System::Com::CoTaskMemFree;
use windows::Win32::System::Variant::VARIANT;
use windows::core::{GUID, Interface, PWSTR, Result};

use crate::scale::Size;

/// Smallest output buffer offered to an encoder that does not provide its own samples.
const MIN_OUTPUT_BYTES: u32 = 1 << 20;

/// Media Foundation started on this thread, shut down when dropped.
pub(super) struct MediaFoundation(());

impl MediaFoundation {
    pub(super) fn start() -> Result<Self> {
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

/// Asks the encoder to make its next input a keyframe.
pub(super) fn force_keyframe(codec: &ICodecAPI) -> Result<()> {
    let value = VARIANT::from(1u32);
    // SAFETY: the GUID and the value are valid locals for the call.
    unsafe { codec.SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &value) }
}

/// How the encoder hands out output: whether it provides its own samples, and the buffer size
/// to offer when it does not.
pub(super) fn output_stream(transform: &IMFTransform) -> Result<(bool, u32)> {
    // SAFETY: reads stream information of a live transform.
    let info = unsafe { transform.GetOutputStreamInfo(0) }?;
    let provides = info.dwFlags
        & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES.0 | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES.0) as u32
        != 0;
    Ok((provides, info.cbSize.max(MIN_OUTPUT_BYTES)))
}

/// One encoded sample, or `None` when the encoder needs more input. A change of output format
/// is accepted and tried again.
pub(super) fn pull_output(
    transform: &IMFTransform,
    provides: bool,
    buffer_bytes: u32,
) -> Result<Option<IMFSample>> {
    for _ in 0..4 {
        // SAFETY: an offered sample is new and owned here; the output structure is a valid
        // local whose sample and event references are taken back after the call.
        let result = unsafe {
            let offered = if provides {
                None
            } else {
                let sample = MFCreateSample()?;
                sample.AddBuffer(&MFCreateMemoryBuffer(buffer_bytes)?)?;
                Some(sample)
            };
            let mut buffers = [MFT_OUTPUT_DATA_BUFFER {
                dwStreamID: 0,
                pSample: ManuallyDrop::new(offered),
                dwStatus: 0,
                pEvents: ManuallyDrop::new(None),
            }];
            let mut status = 0u32;
            let result = transform.ProcessOutput(0, &mut buffers, &mut status);
            let [buffer] = buffers;
            drop(ManuallyDrop::into_inner(buffer.pEvents));
            result.map(|()| ManuallyDrop::into_inner(buffer.pSample))
        };
        match result {
            Ok(sample) => return Ok(sample),
            Err(error) if error.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => return Ok(None),
            Err(error) if error.code() == MF_E_TRANSFORM_STREAM_CHANGE => {
                // SAFETY: reads and sets types of a live transform.
                unsafe {
                    let changed = transform.GetOutputAvailableType(0, 0)?;
                    transform.SetOutputType(0, &changed, 0)?;
                }
            }
            Err(error) => return Err(error),
        }
    }
    Ok(None)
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
pub(super) fn shut_down(transform: &IMFTransform) {
    if let Ok(shutdown) = transform.cast::<IMFShutdown>() {
        // SAFETY: shutting down a live transform has no other precondition.
        let _ = unsafe { shutdown.Shutdown() };
    }
}
