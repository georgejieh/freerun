//! Activation of a process loopback client: the sound of one process and its child processes,
//! through the virtual device Windows offers for it.

use std::mem::ManuallyDrop;
use std::sync::{Mutex, mpsc};
use std::time::Duration;

use windows::Win32::Media::Audio::{
    AUDIOCLIENT_ACTIVATION_PARAMS, AUDIOCLIENT_ACTIVATION_PARAMS_0,
    AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK, AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS,
    ActivateAudioInterfaceAsync, IActivateAudioInterfaceAsyncOperation,
    IActivateAudioInterfaceCompletionHandler, IActivateAudioInterfaceCompletionHandler_Impl,
    IAudioClient, PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
    VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
};
use windows::Win32::System::Com::BLOB;
use windows::Win32::System::Com::StructuredStorage::{
    PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0, PROPVARIANT_0_0_0,
};
use windows::Win32::System::Variant::VT_BLOB;
use windows::core::{HRESULT, IUnknown, Interface, Ref, implement};

use super::AudioError;

/// Longest wait for Windows to finish an activation.
const ACTIVATION_TIMEOUT: Duration = Duration::from_secs(10);

/// Tells the waiting thread that an activation finished, and owns the parameters Windows reads
/// for it, so they live as long as Windows holds the handler.
#[implement(IActivateAudioInterfaceCompletionHandler)]
struct Completion {
    finished: Mutex<Option<mpsc::Sender<()>>>,
    _parameters: Parameters,
}

/// The activation parameters and the variant that points at them, each on the heap so the
/// pointers stay valid wherever the boxes move.
struct Parameters {
    _activation: Box<AUDIOCLIENT_ACTIVATION_PARAMS>,
    // PROPVARIANT's Drop clears it, which would free the blob, memory it does not own.
    variant: Box<ManuallyDrop<PROPVARIANT>>,
}

impl Parameters {
    fn new(pid: u32) -> Self {
        let mut activation = Box::new(AUDIOCLIENT_ACTIVATION_PARAMS {
            ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
                ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                    TargetProcessId: pid,
                    ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
                },
            },
        });
        let variant = Box::new(ManuallyDrop::new(PROPVARIANT {
            Anonymous: PROPVARIANT_0 {
                Anonymous: ManuallyDrop::new(PROPVARIANT_0_0 {
                    vt: VT_BLOB,
                    wReserved1: 0,
                    wReserved2: 0,
                    wReserved3: 0,
                    Anonymous: PROPVARIANT_0_0_0 {
                        blob: BLOB {
                            cbSize: size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>() as u32,
                            pBlobData: (&raw mut *activation).cast::<u8>(),
                        },
                    },
                }),
            },
        }));
        Self {
            _activation: activation,
            variant,
        }
    }
}

impl IActivateAudioInterfaceCompletionHandler_Impl for Completion_Impl {
    fn ActivateCompleted(
        &self,
        _operation: Ref<IActivateAudioInterfaceAsyncOperation>,
    ) -> windows::core::Result<()> {
        if let Some(finished) = self.finished.lock().ok().and_then(|mut held| held.take()) {
            let _ = finished.send(());
        }
        Ok(())
    }
}

/// A process loopback client, not yet initialised, for process `pid` and every process it
/// starts, including the ones those start.
pub(super) fn process_loopback_client(pid: u32) -> Result<IAudioClient, AudioError> {
    let failed = |step: &'static str, code: HRESULT| AudioError::ProcessLoopback {
        pid,
        step,
        code: code.0 as u32,
        message: code.message(),
    };
    let parameters = Parameters::new(pid);
    let variant: *const PROPVARIANT = &raw const **parameters.variant;
    let (finished, wait) = mpsc::channel();
    let completion: IActivateAudioInterfaceCompletionHandler = Completion {
        finished: Mutex::new(Some(finished)),
        _parameters: parameters,
    }
    .into();
    // SAFETY: the variant and the parameters it points at are owned by the handler, which this
    // function keeps alive until the activation finishes, and forever when it does not finish in
    // time; the device path is a static wide string.
    let operation = unsafe {
        ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            &IAudioClient::IID,
            Some(variant),
            &completion,
        )
    }
    .map_err(|error| failed("ActivateAudioInterfaceAsync", error.code()))?;
    if wait.recv_timeout(ACTIVATION_TIMEOUT).is_err() {
        // Windows may still read the parameters, so the handler that owns them is never freed.
        std::mem::forget(completion);
        return Err(AudioError::ActivationTimeout { pid });
    }
    let mut result = HRESULT(0);
    let mut activated: Option<IUnknown> = None;
    // SAFETY: both out pointers are valid locals, and the operation has completed.
    unsafe { operation.GetActivateResult(&mut result, &mut activated) }
        .map_err(|error| failed("GetActivateResult", error.code()))?;
    if result.is_err() {
        return Err(failed("activation", result));
    }
    let activated = activated.ok_or_else(|| failed("activation", HRESULT(0)))?;
    activated
        .cast::<IAudioClient>()
        .map_err(|error| failed("activation", error.code()))
}
