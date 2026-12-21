//! Notices the audio thread acts on that come from Windows' own threads: a change of the default
//! output or input device, and the computer waking from sleep.

use std::ffi::c_void;
use std::io;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};

use windows::Win32::Foundation::{HANDLE, PROPERTYKEY, WIN32_ERROR};
use windows::Win32::Media::Audio::{
    DEVICE_STATE, EDataFlow, ERole, IMMDeviceEnumerator, IMMNotificationClient,
    IMMNotificationClient_Impl, eCapture, eConsole, eRender,
};
use windows::Win32::System::Power::{
    DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS, HPOWERNOTIFY, PowerRegisterSuspendResumeNotification,
    PowerUnregisterSuspendResumeNotification,
};
use windows::Win32::System::Threading::{CreateEventW, SetEvent};
use windows::Win32::UI::WindowsAndMessaging::{DEVICE_NOTIFY_CALLBACK, PBT_APMRESUMEAUTOMATIC};
use windows::core::{PCWSTR, implement};

/// The default output device changed.
pub const SYSTEM_DEVICE_CHANGED: u32 = 1;
/// The default input device changed.
pub const MIC_DEVICE_CHANGED: u32 = 2;
/// The computer woke from sleep.
pub const RESUMED: u32 = 4;

/// Notices posted and not yet taken, with an event that wakes the audio thread.
#[derive(Debug)]
pub struct Notices {
    pending: AtomicU32,
    wake: OwnedHandle,
}

impl Notices {
    /// No notices yet.
    pub fn new() -> io::Result<Arc<Self>> {
        // SAFETY: CreateEventW returns a new auto-reset event handle or an error.
        let event = unsafe { CreateEventW(None, false, false, PCWSTR::null()) }?;
        Ok(Arc::new(Self {
            pending: AtomicU32::new(0),
            // SAFETY: the handle was just created and nothing else owns it.
            wake: unsafe { OwnedHandle::from_raw_handle(event.0) },
        }))
    }

    /// The event set whenever a notice is posted.
    pub fn wake(&self) -> HANDLE {
        HANDLE(self.wake.as_raw_handle())
    }

    /// Adds the notices in `bits` and wakes the audio thread.
    pub fn post(&self, bits: u32) {
        self.pending.fetch_or(bits, Ordering::AcqRel);
        // SAFETY: the event handle is live for as long as `self`.
        unsafe {
            let _ = SetEvent(self.wake());
        }
    }

    /// The notices posted since the last call.
    pub fn take(&self) -> u32 {
        self.pending.swap(0, Ordering::AcqRel)
    }
}

/// Posts a notice when the default console device for output or input changes. Windows calls
/// it on its own threads; it only posts.
#[implement(IMMNotificationClient)]
struct DeviceListener {
    notices: Arc<Notices>,
}

impl IMMNotificationClient_Impl for DeviceListener_Impl {
    fn OnDeviceStateChanged(
        &self,
        _device_id: &PCWSTR,
        _state: DEVICE_STATE,
    ) -> windows::core::Result<()> {
        Ok(())
    }

    fn OnDeviceAdded(&self, _device_id: &PCWSTR) -> windows::core::Result<()> {
        Ok(())
    }

    fn OnDeviceRemoved(&self, _device_id: &PCWSTR) -> windows::core::Result<()> {
        Ok(())
    }

    fn OnDefaultDeviceChanged(
        &self,
        flow: EDataFlow,
        role: ERole,
        _device_id: &PCWSTR,
    ) -> windows::core::Result<()> {
        if role == eConsole {
            if flow == eRender {
                self.notices.post(SYSTEM_DEVICE_CHANGED);
            } else if flow == eCapture {
                self.notices.post(MIC_DEVICE_CHANGED);
            }
        }
        Ok(())
    }

    fn OnPropertyValueChanged(
        &self,
        _device_id: &PCWSTR,
        _key: &PROPERTYKEY,
    ) -> windows::core::Result<()> {
        Ok(())
    }
}

/// Posts `RESUMED` when the computer wakes from sleep. Windows calls it on its own thread with
/// the `Notices` the registration holds.
unsafe extern "system" fn power_changed(
    context: *const c_void,
    kind: u32,
    _setting: *const c_void,
) -> u32 {
    if kind == PBT_APMRESUMEAUTOMATIC && !context.is_null() {
        // SAFETY: the context is the `Notices` a live `Watch` keeps alive until it unregisters
        // this callback.
        let notices = unsafe { &*context.cast::<Notices>() };
        notices.post(RESUMED);
    }
    0
}

/// The registrations that post notices, removed when dropped.
pub struct Watch {
    enumerator: IMMDeviceEnumerator,
    listener: IMMNotificationClient,
    power: Option<HPOWERNOTIFY>,
    // Kept alive while registered: the callback reads them.
    _parameters: Box<DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS>,
    _notices: Arc<Notices>,
}

impl Watch {
    /// Registers for default-device changes on `enumerator` and for waking from sleep. Waking
    /// is left out, without an error, where Windows refuses that registration.
    pub fn register(
        enumerator: &IMMDeviceEnumerator,
        notices: &Arc<Notices>,
    ) -> windows::core::Result<Self> {
        let listener: IMMNotificationClient = DeviceListener {
            notices: Arc::clone(notices),
        }
        .into();
        // SAFETY: the listener is a live COM object; it is unregistered in Drop.
        unsafe { enumerator.RegisterEndpointNotificationCallback(&listener) }?;
        let mut parameters = Box::new(DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS {
            Callback: Some(power_changed),
            Context: Arc::as_ptr(notices).cast_mut().cast(),
        });
        let mut handle: *mut c_void = std::ptr::null_mut();
        // SAFETY: with DEVICE_NOTIFY_CALLBACK the recipient is a pointer to the parameters,
        // which the box keeps at one address until Drop unregisters them.
        let result = unsafe {
            PowerRegisterSuspendResumeNotification(
                DEVICE_NOTIFY_CALLBACK,
                HANDLE((&raw mut *parameters).cast()),
                &mut handle,
            )
        };
        let power = (result == WIN32_ERROR(0)).then_some(HPOWERNOTIFY(handle as isize));
        Ok(Self {
            enumerator: enumerator.clone(),
            listener,
            power,
            _parameters: parameters,
            _notices: Arc::clone(notices),
        })
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        // SAFETY: both registrations were made in `register` and are removed once.
        unsafe {
            let _ = self
                .enumerator
                .UnregisterEndpointNotificationCallback(&self.listener);
            if let Some(handle) = self.power.take() {
                let _ = PowerUnregisterSuspendResumeNotification(handle);
            }
        }
    }
}
